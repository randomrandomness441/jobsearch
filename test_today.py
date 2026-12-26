"""The Today screen at the HTTP layer: real handler, throwaway database and data
directory. tasks is a stand-in, so no
browser is ever launched. Run: python3 test_today.py"""
import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

_tmp = tempfile.mkdtemp()
os.environ.pop("JOBSEARCH_DB", None)
os.environ.update(JOBSEARCH_DATA=_tmp, ALLOWED_LOGIN_EMAIL="admin@x.com", SESSION_SECRET="sess-secret",
                  GENERATE_LINK_SECRET="link-secret", GOOGLE_OAUTH_CLIENT_ID="test-client")

import auth  # noqa: E402
import db  # noqa: E402
import pipeline  # noqa: E402
import server  # noqa: E402
import tasks  # noqa: E402
import today  # noqa: E402
import worker  # noqa: E402

def cookie(email):
    return {"Cookie": "session=" + auth.make_session_cookie(email)}


class TodayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        shutil.rmtree(_tmp, ignore_errors=True)

    def setUp(self):
        for t in ("outreach", "contact", "analysis", "application", "jobs", "users"):
            db._run(f"DELETE FROM {t}" + (" WHERE role != 'admin'" if t == "users" else ""))
        shutil.rmtree(pipeline.FILES_DIR, ignore_errors=True)
        while not worker._queue.empty():
            worker._queue.get()
        self.uid = db.users_get("admin@x.com")["id"]
        if os.path.exists(today._path(self.uid)):
            os.remove(today._path(self.uid))
        self.admin = cookie("admin@x.com")
        self.started, self.running = [], False
        self.stub(tasks, "start", lambda kind, argv: self.started.append((kind, argv)) or True)
        self.stub(tasks, "status", lambda: {"running": self.running, "kind": "apply"})
        self.stub(worker, "autogen_on", lambda: False)

    def stub(self, mod, name, fake):
        real = getattr(mod, name)
        setattr(mod, name, fake)
        self.addCleanup(setattr, mod, name, real)

    def call(self, path, body=None, headers=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, headers=headers or self.admin)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def get(self):
        code, body = self.call("/api/today")
        self.assertEqual(code, 200, body)
        return body

    def ids(self, track):
        return [r["job_id"] for r in self.get()[track]]

    def skip(self, job_id, track):
        code, body = self.call("/api/today/skip", {"job_id": job_id, "track": track})
        self.assertEqual(code, 200, body)

    def job(self, ext, score=None, source="greenhouse", title=None, company=None):
        """A posting; with a score it has a finished resume."""
        jid = db.jobs_add(source, ext, company or f"Co {ext}", title or f"Engineer {ext}", "https://x",
                          "Python role", "Pune")[0]
        if score is not None:
            db.analysis_ensure(self.uid, jid)
            db.analysis_claim(self.uid, jid)
            db.analysis_complete(self.uid, jid, score, "good", "zai", "files/r.pdf", "files/c.pdf",
                                 requirements=[], gaps=[], projects=[], items=[])
        return jid

    def outreach(self, job_id, name, status="draft", post="", headline=""):
        contact = db.contact_add("Acme", name, f"https://li/{name}", headline, post_text=post)
        db.outreach_ensure(self.uid, job_id, contact, "note", "message")
        oid = db._one("SELECT id FROM outreach WHERE contact_id = ? AND job_id = ?", contact, job_id)["id"]
        db.outreach_set_status(self.uid, oid, status)
        return oid

    # ── order and sticky refill, for both tracks ─────────────────────────
    def check_sticky(self, track, finish):
        jobs = [self.job(f"j{i}", 50 + i) for i in range(12)]
        best = jobs[::-1]
        self.assertEqual(self.ids(track), best[:5])
        late = self.job("late", 99)                 # a better job does not push into an open batch
        finish(best[0])
        self.skip(best[1], track)
        self.assertEqual(self.ids(track), best[2:5])
        for jid in best[2:4]:
            finish(jid)
        self.assertEqual(self.ids(track), [best[4]])
        self.skip(best[4], track)
        self.assertEqual(self.ids(track), [late, *best[5:9]])

    def test_apply_is_ranked_sticky_and_refills(self):
        self.check_sticky("apply", lambda j: self.assertEqual(
            self.call("/api/jobs/mark-applied", {"job_id": j})[0], 200))

    def test_refer_is_ranked_sticky_and_refills(self):
        self.check_sticky("refer", lambda j: self.outreach(j, f"p{j}", "sent"))

    def test_the_tracks_are_independent(self):
        a, b = self.job("a", 90), self.job("b", 80)
        manual = self.job("m", 70, source="manual")
        self.assertEqual((self.ids("apply"), self.ids("refer")), ([a, b], [a, b, manual]))
        db.application_mark_applied(self.uid, a)            # applied: still worth a referral
        self.skip(b, "apply")
        self.assertEqual(self.ids("refer"), [a, b, manual])
        self.outreach(a, "Ann", "sent")
        self.skip(b, "refer")
        self.assertEqual((self.ids("apply"), self.ids("refer")), ([], [manual]))
        c = self.job("c", 60)
        self.assertEqual((self.ids("apply"), self.ids("refer")), ([c], [manual]))
        self.outreach(c, "Cat", "sent")                     # asked: can still be applied to
        self.assertEqual(self.ids("apply"), [c])

    def test_refer_takes_one_job_per_company(self):
        low = self.job("l", 60, company="Acme")
        high = self.job("h", 90, company="acme")
        other = self.job("o", 70)
        self.assertEqual(self.ids("refer"), [high, other])
        self.assertEqual(self.ids("apply"), [high, other, low])

    # ── what is left out ─────────────────────────────────────────────────
    def test_applied_and_duplicate_listings_are_excluded(self):
        sent = self.job("li1", 80, source="linkedin", title="Backend", company="A")
        self.job("gh1", 85, title="Backend", company="A")
        self.job("li2", 80, source="linkedin", title="Platform", company="B")
        board = self.job("gh2", 70, title="Platform", company="B")
        db.application_mark_applied(self.uid, sent)
        self.assertEqual(self.ids("apply"), [board])        # one copy of B, nothing of A

    def test_a_copy_of_a_batch_job_applied_elsewhere_closes_it(self):
        listed = self.job("li", 80, source="linkedin", title="Backend", company="A")
        self.assertEqual(self.ids("apply"), [listed])
        copy = self.job("gh", 80, title="Backend", company="A")
        db.application_mark_applied(self.uid, copy)
        self.assertEqual(self.ids("apply"), [])

    def test_skip_deletes_nothing(self):
        jid = self.job("s", 80)
        os.makedirs(pipeline.FILES_DIR)
        kept = os.path.join(pipeline.FILES_DIR, "r.pdf")
        open(kept, "w").close()
        row = db.analysis_get(self.uid, jid)
        self.skip(jid, "apply")
        self.skip(jid, "refer")
        self.assertEqual((self.ids("apply"), self.ids("refer")), ([], []))
        self.assertTrue(os.path.exists(kept))
        self.assertEqual(db.analysis_get(self.uid, jid), row)

    # ── the rows ─────────────────────────────────────────────────────────
    def test_row_shapes(self):
        jid = self.job("r", 90, company="Acme")
        base = {"job_id": jid, "company": "Acme", "title": "Engineer r", "url": "https://x", "score": 90}
        self.assertEqual(self.get(), {"apply": [{**base, "why": "good", "resume": "ready"}],
                                      "refer": [{**base, "people": []}],
                                      "daily_limit": 15, "limit_reached": False,
                                      "task": {"running": False, "kind": None}})
        first = self.outreach(jid, "Ann", "opened", headline="EM at Acme")
        self.outreach(jid, "Bob", post="We are hiring, mail bob.k@acme.co.in.")
        bob, ann = self.get()["refer"][0]["people"]                 # a hiring post goes first
        self.assertEqual((bob["name"], bob["email"]), ("Bob", "bob.k@acme.co.in"))
        self.assertEqual(ann, {"outreach_id": first, "name": "Ann", "headline": "EM at Acme",
                               "profile_url": "https://li/Ann", "message": "message", "note": "note",
                               "status": "opened", "email": None})
        self.running = True
        self.assertEqual(self.get()["task"], {"running": True, "kind": "apply"})

    def test_a_referral_job_is_done_only_when_everyone_is_sent_or_skipped(self):
        jid, other = self.job("a", 90), self.job("b", 80)
        ann, bob, cat = (self.outreach(jid, n) for n in ("Ann", "Bob", "Cat"))
        for oid, status in ((ann, "sent"), (bob, "skipped"), (cat, "opened")):
            db.outreach_set_status(self.uid, oid, status)
            self.assertEqual(self.ids("refer"), [jid, other])
        self.assertEqual([p["status"] for p in self.get()["refer"][0]["people"]], ["sent", "skipped", "opened"])
        db.outreach_set_status(self.uid, cat, "sent")
        self.assertEqual(self.ids("refer"), [other])

    def test_at_most_five_people_and_those_still_to_ask_are_kept(self):
        jid = self.job("a", 90)
        for i in range(7):
            self.outreach(jid, f"P{i}", "sent" if i < 3 else "draft")
        self.assertEqual([p["name"] for p in self.get()["refer"][0]["people"]], ["P0", "P3", "P4", "P5", "P6"])

    def test_daily_limit_is_reported(self):
        jid = self.job("a", 90)
        for i in range(15):
            self.assertFalse(self.get()["limit_reached"])
            self.outreach(jid, f"P{i}", "opened")
        self.assertTrue(self.get()["limit_reached"])

    def test_resumes_queues_only_batch_jobs_without_one(self):
        ready, fresh, failed, cleared = self.job("r", 90), self.job("n"), self.job("f"), self.job("c")
        db.analysis_ensure(self.uid, failed)
        db.analysis_claim(self.uid, failed)
        db.analysis_fail(self.uid, failed, "llm", "boom", permanent=True)
        db.analysis_clear(self.uid, cleared)
        for bad in ([], None, ["1"], [True], [9999], [ready, 9999]):
            self.assertEqual(self.call("/api/today/resumes", {"job_ids": bad})[0], 400, bad)
        self.assertTrue(worker._queue.empty())
        every = [ready, fresh, failed, cleared]
        self.assertEqual(self.call("/api/today/resumes", {"job_ids": every}), (200, {"queued": 3}))
        self.assertEqual(sorted(worker._queue.get()[3] for _ in range(3)), sorted([fresh, failed, cleared]))
        self.assertEqual({r["job_id"]: r["resume"] for r in self.get()["apply"]},
                         {ready: "ready", fresh: "making", failed: "making", cleared: "making"})
        self.assertEqual(self.call("/api/today/resumes", {"job_ids": every}), (200, {"queued": 0}))

    def test_apply_button_never_asks_to_submit(self):
        jid = self.job("r", 90)
        self.assertEqual(self.call("/api/apply/run", {"job_ids": [jid]})[0], 200)
        (_, argv), = self.started
        self.assertNotIn("--submit", argv)

    # ── who and bad input ────────────────────────────────────────────────
    def test_only_the_admin(self):
        db.users_add("member@x.com")
        for who in ("member@x.com", "guest@x.com"):
            self.assertEqual(self.call("/api/today", headers=cookie(who))[0], 403, who)
            for action in ("resumes", "skip"):
                self.assertEqual(self.call(f"/api/today/{action}", {}, cookie(who))[0], 403, (who, action))
        self.assertFalse(os.path.exists(today._path(self.uid)))

    def test_bad_skip_changes_nothing(self):
        jid = self.job("q", 80)
        for bad, want in (({}, 400), ({"job_id": "1", "track": "apply"}, 400), ({"job_id": jid}, 400),
                          ({"job_id": jid, "track": "both"}, 400), ({"job_id": 999, "track": "apply"}, 404), ([], 400)):
            self.assertEqual(self.call("/api/today/skip", bad)[0], want, bad)
        self.assertEqual((self.ids("apply"), self.ids("refer")), ([jid], [jid]))

    def test_cross_site_post_is_refused(self):
        jid = self.job("q", 80)
        code, _ = self.call("/api/today/skip", {"job_id": jid, "track": "apply"},
                            {**self.admin, "Origin": "https://evil.example"})
        self.assertEqual(code, 403)
        self.assertEqual(self.ids("apply"), [jid])


if __name__ == "__main__":
    unittest.main(verbosity=2)
