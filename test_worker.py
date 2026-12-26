"""Tests for worker.py: queue ordering, claim-based dedup, refill from the DB,
restart recovery, and fetch -> pending rows. process_one and the network are
stubbed. Run: python3 test_worker.py"""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

_tmp = tempfile.mkdtemp()
os.environ["JOBSEARCH_DATA"] = _tmp
os.environ["ALLOWED_LOGIN_EMAIL"] = "admin@x.com"
os.environ.pop("JOBSEARCH_DB", None)

import db  # noqa: E402
import linkedin  # noqa: E402
import llm  # noqa: E402
import master  # noqa: E402
import notify_telegram  # noqa: E402
import pipeline  # noqa: E402
import server  # noqa: E402
import tasks  # noqa: E402
import worker  # noqa: E402

PROFILE = {"name": "T", "title": "SWE", "email": "t@x.com", "phone": "1", "linkedin": "l", "github": "g",
           "education": "e"}


def mkjob(ext, source="greenhouse", title="Senior Software Engineer", loc="Bengaluru, India"):
    return db.jobs_add(source, ext, "Acme", title, f"https://x/{ext}", "desc", loc)[0]


class WorkerTest(unittest.TestCase):
    def setUp(self):
        for t in ("analysis", "jobs", "users"):
            db._run(f"DELETE FROM {t}" + (" WHERE role != 'admin'" if t == "users" else ""))
        self.uid = db.users_get("admin@x.com")["id"]
        master.delete(self.uid)
        while not worker._queue.empty():
            worker._queue.get()
        self.processed = []
        self._real = (pipeline.process_one, worker._notify)
        pipeline.process_one = lambda u, j: (self.processed.append((u, j)), self._finish(u, j))[1]
        worker._notify = lambda *a: self.notified.append(a)
        self.notified = []

    def _finish(self, u, j):
        db.analysis_fail(u, j, "llm", "stub", permanent=True)      # any terminal state will do
        return "failed"

    def tearDown(self):
        pipeline.process_one, worker._notify = self._real

    def test_enqueue_claims_once(self):
        j = mkjob("1")
        db.analysis_ensure(self.uid, j)
        self.assertTrue(worker.enqueue(self.uid, j, manual=False))
        self.assertFalse(worker.enqueue(self.uid, j, manual=True))   # already in_process: not queued again
        self.assertEqual(worker._queue.qsize(), 1)

    def test_manual_goes_ahead_of_auto_but_not_ahead_of_running(self):
        autos = [mkjob(str(i)) for i in range(3)]
        for j in autos:
            db.analysis_ensure(self.uid, j)
            worker.enqueue(self.uid, j, manual=False)
        man = mkjob("m", source="manual")
        db.analysis_ensure(self.uid, man)
        worker.enqueue(self.uid, man, manual=True)
        while worker.run_once(wait=0.01):
            pass
        self.assertEqual([j for _, j in self.processed], [man] + autos)   # manual first, autos in arrival order

    def test_empty_queue_refills_from_pending_and_retry_rows(self):
        a, b, c = mkjob("1"), mkjob("2"), mkjob("3")
        for j in (a, b, c):
            db.analysis_ensure(self.uid, j)
        db._run("UPDATE analysis SET status = 'retry', attempts = 1 WHERE job_id = ?", b)
        db._run("UPDATE analysis SET status = 'done', resume_path = 'x', cover_path = 'y', finished_ts = 1 WHERE job_id = ?", c)
        self.assertTrue(worker.run_once(wait=0.01))
        self.assertTrue(worker.run_once(wait=0.01))
        self.assertFalse(worker.run_once(wait=0.01))                     # done row was never picked up
        self.assertEqual({j for _, j in self.processed}, {a, b})

    def test_refill_claims_at_most_one_batch_and_prefers_manual(self):
        for i in range(worker.BATCH + 5):
            db.analysis_ensure(self.uid, mkjob(f"a{i}"))
        man = mkjob("m", source="manual")
        db.analysis_ensure(self.uid, man)
        worker.run_once(wait=0.01)
        self.assertEqual(self.processed[0][1], man)
        in_process = db._one("SELECT COUNT(*) AS n FROM analysis WHERE status = 'in_process'")["n"]
        self.assertEqual(in_process, worker.BATCH - 1)                  # claimed batch minus the one already run
        self.assertEqual(db._one("SELECT COUNT(*) AS n FROM analysis WHERE status = 'pending'")["n"], 5 + 1)

    def test_polling_the_same_rows_twice_never_double_queues(self):
        for i in range(3):
            db.analysis_ensure(self.uid, mkjob(str(i)))
        for row in db.analysis_pending():
            worker.enqueue(row["user_id"], row["job_id"], False)
        for row in db.analysis_pending():                                  # claimed rows are no longer pending
            worker.enqueue(row["user_id"], row["job_id"], False)
        self.assertEqual(worker._queue.qsize(), 3)

    def test_a_crash_inside_process_one_releases_the_row(self):
        j = mkjob("1")
        db.analysis_ensure(self.uid, j)
        pipeline.process_one = lambda u, j: 1 / 0
        self.assertTrue(worker.run_once(wait=0.01))
        a = db.analysis_get(self.uid, j)
        self.assertEqual((a["status"], a["error_kind"]), ("retry", "internal"))   # not stuck in_process
        self.assertIsNone(worker._current)

    def test_start_recovers_in_process_rows(self):
        j = mkjob("1")
        db.analysis_ensure(self.uid, j)
        db.analysis_claim(self.uid, j)
        self.assertEqual(db.analysis_reset_interrupted(), 1)
        self.assertEqual(db.analysis_get(self.uid, j)["status"], "retry")
        self.assertTrue(worker.run_once(wait=0.01))

    def test_ready_users_and_fetch_creates_rows_only_for_them(self):
        bob = db.users_add("bob@x.com")["id"]
        for k, v in PROFILE.items():
            master.profile_set(self.uid, k, v)
        master.point_bank_add(self.uid, "Acme", "SWE", "2020", None, "did a thing")
        self.assertEqual([u["id"] for u in worker.ready_users()], [self.uid])   # bob has no master doc
        import fetch_ats
        real = fetch_ats.main
        fetch_ats.main = lambda: (mkjob("f1"), mkjob("f2"),
                                  {"new": 2, "seen": 0, "errors": 0, "skipped_location": 0, "skipped_title": 0,
                                   "skipped_age": 0})[2]
        try:
            self.assertTrue(worker.run_fetch())
        finally:
            fetch_ats.main = real
        self.assertEqual(worker.fetch_state["rows_created"], 2)             # whatever the fetch stored, for the ready user only
        self.assertEqual({r["user_id"] for r in db._all("SELECT user_id FROM analysis")}, {self.uid})
        self.assertTrue(worker.fetch_state["ok"])
        self.assertIsNone(db._one("SELECT 1 AS x FROM analysis WHERE user_id = ?", bob))

    def test_a_user_with_an_unreadable_master_document_is_simply_not_ready(self):
        for k, v in PROFILE.items():
            master.profile_set(self.uid, k, v)
        master.point_bank_add(self.uid, "Acme", "SWE", "2020", None, "did a thing")
        self.assertEqual([u["id"] for u in worker.ready_users()], [self.uid])
        with open(master.path(self.uid), "w") as f:
            f.write("not json")
        self.assertEqual(worker.ready_users(), [])                          # no crash, no rows created for them

    def test_fetch_failure_is_reported_not_raised(self):
        import fetch_ats
        real = fetch_ats.main
        fetch_ats.main = lambda: 1 / 0
        try:
            worker.run_fetch()
        finally:
            fetch_ats.main = real
        self.assertFalse(worker.fetch_state["ok"])
        self.assertIn("ZeroDivisionError", worker.fetch_state["error"])
        self.assertFalse(worker.fetch_state["running"])                     # the flag always clears

    def test_notify_only_for_auto_jobs_with_a_telegram_config(self):
        real_notify = self._real[1]
        sent = []
        real_done, real_fail = notify_telegram.send_generation_complete, notify_telegram.send_generation_failed
        notify_telegram.send_generation_complete = lambda job, r, c, **kw: sent.append(("done", job["id"], r, c))
        notify_telegram.send_generation_failed = lambda job, why, **kw: sent.append(("failed", job["id"], why))
        os.environ["JOBSEARCH_BASE_URL"] = "https://app"
        try:
            auto, man = mkjob("1"), mkjob("2", source="manual")
            for j in (auto, man):
                db.analysis_ensure(self.uid, j)
            real_notify(self.uid, auto, "done")                              # no telegram config yet
            self.assertEqual(sent, [])
            db.telegram_config_set(self.uid, "tok", "chat")
            real_notify(self.uid, man, "done")                               # manual: owner is on the page
            real_notify(self.uid, auto, "retry")                             # not final
            self.assertEqual(sent, [])
            real_notify(self.uid, auto, "done")
            self.assertEqual(sent[0][:2], ("done", auto))
            self.assertIn(f"user={self.uid}&job_id={auto}&kind=resume&exp=", sent[0][2])
            db.analysis_claim(self.uid, auto)
            db.analysis_fail(self.uid, auto, "timeout", "timeout", permanent=True)
            real_notify(self.uid, auto, "failed")
            self.assertEqual(sent[1], ("failed", auto, "timeout"))
        finally:
            notify_telegram.send_generation_complete, notify_telegram.send_generation_failed = real_done, real_fail


def good_reply(*a, **kw):
    llm._local.provider = "zai"
    return json.dumps({"requirements": [{"requirement": "Python", "importance": "required", "presence": "yes",
                                         "depth": "named", "evidence_item_id": None, "weight": 100, "earned": 64}],
                       "missing": [], "project_assessment": [], "reason": "Good fit."}), "zai"


class IdleScoreTest(unittest.TestCase):
    """Automatic generation off: the idle worker scores, and only scores."""

    def setUp(self):
        for t in ("analysis", "jobs", "users"):
            db._run(f"DELETE FROM {t}" + (" WHERE role != 'admin'" if t == "users" else ""))
        self.uid = db.users_get("admin@x.com")["id"]
        master.delete(self.uid)
        self.ready(self.uid)
        while not worker._queue.empty():
            worker._queue.get()
        worker._score_failures.clear()
        worker._score_streak, worker._score_not_before = 0, 0.0
        self.calls, self.notified, self.processed = [], [], []
        self.reply = good_reply
        self.patch(llm, "llm_json_call", self.llm)
        self.patch(worker, "autogen_on", lambda: False)
        self.patch(worker, "_notify", lambda *a: self.notified.append(a))
        self.patch(tasks, "start", lambda *a: self.fail("run_once must never start a browser task"))

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def ready(self, uid):
        for k, v in PROFILE.items():
            master.profile_set(uid, k, v)
        master.point_bank_add(uid, "Acme", "SWE", "2020", None, "did a thing")

    def llm(self, system, messages, tuning, **kw):
        self.calls.append((tuning, messages[0]["content"]))
        return self.reply()

    def row(self, ext, age=0, source="greenhouse"):
        j = mkjob(ext, source=source)
        db._run("UPDATE jobs SET first_seen_ts = ? WHERE id = ?", 1000 - age, j)
        db.analysis_ensure(self.uid, j)
        return j

    def get(self, j, uid=None):
        return db.analysis_get(uid or self.uid, j)

    def test_scores_newest_first_and_leaves_the_row_pending(self):
        old, new = self.row("old", age=100), self.row("new")
        self.assertTrue(worker.run_once(wait=0.01))
        self.assertEqual((self.get(new)["score"], self.get(old)["score"]), (64, None))
        self.assertTrue(worker.run_once(wait=0.01))
        self.assertFalse(worker.run_once(wait=0.01))                      # nothing left: no re-scoring
        a = self.get(old)
        self.assertEqual((a["status"], a["score"], a["reason"], a["attempts"], a["provider"]),
                         ("pending", 64, "Good fit.", 0, "zai"))
        self.assertEqual([r["requirement"] for r in a["requirements"]], ["Python"])
        self.assertEqual((a["resume_path"], a["cover_path"], a["steps"], a["projects"], a["gaps"]),
                         (None, None, [], [], []))
        self.assertEqual([t for t, _ in self.calls], ["score", "score"])  # no select or draft
        self.assertEqual(self.notified, [])
        self.assertFalse(os.path.exists(pipeline.FILES_DIR))
        self.assertTrue(db.analysis_claim(self.uid, old))                  # a resume can still be made

    def test_only_ready_users_are_scored(self):
        bob = db.users_add("bob@x.com")["id"]
        j = self.row("1")
        db.analysis_ensure(bob, j)
        while worker.run_once(wait=0.01):
            pass
        self.assertEqual((len(self.calls), self.get(j)["score"], self.get(j, bob)["score"]), (1, 64, None))

    def test_nothing_is_scored_while_automatic_generation_is_on(self):
        self.patch(worker, "autogen_on", lambda: True)
        self.patch(pipeline, "process_one", lambda u, j: db.analysis_fail(u, j, "llm", "stub", permanent=True))
        self.patch(pipeline, "score_only", lambda *a: self.fail("scored with autogen on"))
        self.row("1")
        while worker.run_once(wait=0.01):
            pass

    def test_manual_resume_jobs_go_before_scoring(self):
        self.patch(pipeline, "process_one",
                   lambda u, j: (self.processed.append((j, len(self.calls))),
                                 db.analysis_fail(u, j, "llm", "stub", permanent=True))[1])
        self.row("a")
        man = self.row("m", source="manual", age=500)        # in the database
        clicked = self.row("c", age=900)
        worker.enqueue(self.uid, clicked, manual=True)       # a Generate click, in the queue
        while worker.run_once(wait=0.01):
            pass
        self.assertEqual(self.processed, [(clicked, 0), (man, 0)])
        self.assertEqual(len(self.calls), 1)

    def test_a_failing_llm_backs_off_and_gives_up_without_using_resume_attempts(self):
        self.reply = lambda: (None, None)
        j = self.row("1")
        self.assertTrue(worker.run_once(wait=0.01))
        for _ in range(3):
            self.assertFalse(worker.run_once(wait=0.01))                  # waiting it out, no spinning
        self.assertEqual(len(self.calls), 1)
        delays = []
        for _ in range(5):
            delays.append(worker._score_not_before - time.time())
            worker._score_not_before = 0                                  # as if the wait had passed
            worker.run_once(wait=0.01)
        self.assertEqual(len(self.calls), worker.SCORE_TRIES)             # never the same job forever
        self.assertAlmostEqual(delays[0], worker.SCORE_BACKOFF, delta=2)
        self.assertAlmostEqual(delays[1], worker.SCORE_BACKOFF * 2, delta=2)
        a = self.get(j)
        self.assertEqual((a["status"], a["attempts"], a["score"], a["error_kind"]), ("pending", 0, None, None))

    def test_a_job_that_keeps_failing_does_not_block_older_ones(self):
        bad, ok = self.row("bad"), self.row("ok", age=10)
        db._run("UPDATE jobs SET description_raw = 'BROKEN' WHERE id = ?", bad)
        self.reply = lambda: ("not json", "zai") if "BROKEN" in self.calls[-1][1] else good_reply()
        for _ in range(8):
            worker._score_not_before = 0
            worker.run_once(wait=0.01)
        self.assertEqual((self.get(bad)["score"], self.get(ok)["score"], len(self.calls)), (None, 64, 4))

    def test_an_empty_or_raising_reply_is_a_failure_not_a_zero(self):
        j = self.row("1")
        for reply in (lambda: ("{}", "zai"), lambda: 1 / 0):
            self.reply, worker._score_not_before = reply, 0
            worker.run_once(wait=0.01)
            self.assertIsNone(self.get(j)["score"])
            self.assertGreater(worker._score_not_before, time.time())
        self.assertIsNone(llm.remaining())                                # the budget was cleared

    def test_a_score_never_overwrites_a_row_claimed_meanwhile(self):
        j = self.row("1")
        self.reply = lambda: (db.analysis_claim(self.uid, j), good_reply())[1]
        worker.run_once(wait=0.01)
        self.assertEqual((self.get(j)["status"], self.get(j)["score"], self.get(j)["requirements"]),
                         ("in_process", None, []))


class DailyScanTest(unittest.TestCase):
    def setUp(self):
        self.stamp = os.path.join(db.DATA_DIR, "linkedin_scan_ts")
        if os.path.exists(self.stamp):
            os.unlink(self.stamp)
        self.started, self.free = [], True
        for p in (mock.patch.object(tasks, "start", lambda k, a: self.free and not self.started.append((k, a))),
                  mock.patch.object(linkedin, "logged_in", lambda: True),
                  mock.patch.dict(os.environ)):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("JOBSEARCH_AUTOSCAN", None)

    def test_it_starts_once_a_day_and_the_time_survives_on_disk(self):
        self.assertTrue(worker.daily_scan())
        self.assertFalse(worker.daily_scan())
        self.assertEqual(len(self.started), 1)
        with open(self.stamp, "w") as f:
            f.write(str(time.time() - worker.SCAN_EVERY_SECONDS - 1))
        self.assertTrue(worker.daily_scan())
        self.assertEqual(len(self.started), 2)

    def test_same_arguments_as_the_server_builds_for_recommended(self):
        seen = []
        handler = mock.Mock(_start_task=lambda k, a: seen.append((k, a)))
        server.Handler._browser_post(handler, "/api/linkedin/scan-jobs",
                                     {"recommended": True, "limit": 100, "hours": 24},
                                     None, db.users_get("admin@x.com"))
        worker.daily_scan()
        self.assertEqual(self.started, seen)

    def test_not_while_another_task_runs_and_it_tries_again_after(self):
        self.free = False
        self.assertFalse(worker.daily_scan())
        self.assertFalse(os.path.exists(self.stamp))
        self.free = True
        self.assertTrue(worker.daily_scan())

    def test_not_when_logged_out_or_turned_off(self):
        with mock.patch.object(linkedin, "logged_in", lambda: False):
            self.assertFalse(worker.daily_scan())
        os.environ["JOBSEARCH_AUTOSCAN"] = "0"
        self.assertFalse(worker.daily_scan())
        self.assertEqual(self.started, [])


class FetchLoopTest(unittest.TestCase):
    def run_loop(self, autofetch):
        import threading
        calls = []
        real = (worker.run_fetch, os.environ.get("JOBSEARCH_AUTOFETCH"))
        me = []                                  # an earlier test's loop thread is still alive; count only ours
        worker.run_fetch = lambda: calls.append(1) if threading.current_thread() in me else None
        os.environ["JOBSEARCH_AUTOFETCH"] = autofetch
        worker._fetch_wanted.clear()
        t = threading.Thread(target=worker._fetch_loop, daemon=True)
        me.append(t)
        t.start()
        time.sleep(0.2)
        before = len(calls)
        worker.fetch_now()
        time.sleep(0.3)
        worker.run_fetch = real[0]
        if real[1] is None:
            os.environ.pop("JOBSEARCH_AUTOFETCH")
        return before, len(calls)

    def test_with_autofetch_off_nothing_runs_until_fetch_is_asked_for(self):
        self.assertEqual(self.run_loop("0"), (0, 1))

    def test_with_autofetch_on_it_runs_at_once_and_again_when_asked(self):
        self.assertEqual(self.run_loop("1"), (1, 2))


if __name__ == "__main__":
    unittest.main(verbosity=2)
