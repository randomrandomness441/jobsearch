"""Tests for apply.py: field matching, answers file, URL building, queue selection, and a
real headless browser filling local forms shaped like Greenhouse / Lever / Ashby.
Run: python3 test_apply.py"""
import contextlib
import io
import os
import re
import tempfile
import types
import unittest
from unittest import mock

_tmp = tempfile.mkdtemp()
os.environ["JOBSEARCH_DATA"] = _tmp
os.environ["ALLOWED_LOGIN_EMAIL"] = "admin@x.com"

import apply  # noqa: E402
import db  # noqa: E402

PROFILE = {"name": "Asha Rao", "email": "asha@x.com", "phone": "+91 99999 00000",
           "linkedin": "https://linkedin.com/in/asha", "github": "https://github.com/asha", "portfolio": ""}
V = apply.values_from_profile(PROFILE)
ANS = [(re.compile("authori[sz]ed to work", re.I), "Yes"), (re.compile("notice period", re.I), "30 days")]

GREENHOUSE = """<form>
<label for=first_name>First Name *</label><input id=first_name required>
<label for=last_name>Last Name *</label><input id=last_name required>
<label for=email>Email *</label><input id=email type=email required>
<label for=phone>Phone</label><input id=phone>
<label for=resume>Resume/CV *</label><input id=resume type=file required>
<label for=cover>Cover Letter</label><input id=cover type=file>
<label for=li>LinkedIn Profile</label><input id=li>
<label for=q1>Are you legally authorized to work in India? *</label>
<select id=q1 required><option value="">Select</option><option>Yes</option><option>No</option></select>
<label for=g>Gender</label><select id=g><option value="">Select</option><option>Male</option><option>Decline To Self Identify</option></select>
<label for=q2>Why do you want to work here? *</label><textarea id=q2 required></textarea>
</form>"""
LEVER = """<form><label>Full name <input name=name required></label><label>Email <input name=email required></label>
<label>Current notice period <input name=n required></label><input type=file name=resume required></form>"""


def mkjob(ext, company="Acme", source="greenhouse", url="https://x"):
    return db.jobs_add(source, ext, company, "Backend Engineer", url, "d", "Bengaluru, India")[0]


class Pure(unittest.TestCase):
    def test_profile_split(self):
        self.assertEqual((V["first"], V["last"]), ("Asha", "Rao"))
        self.assertEqual(apply.values_from_profile({"name": "Cher", "email": "c@x"})["last"], "Cher")

    def test_answer_rules(self):
        self.assertEqual(apply.answer_for("Email *", V, []), "asha@x.com")
        self.assertEqual(apply.answer_for("LinkedIn Profile", V, []), "https://linkedin.com/in/asha")
        self.assertIsNone(apply.answer_for("Website", V, []))          # empty profile value: leave blank
        self.assertIsNone(apply.answer_for("Why do you want to work here?", V, []))
        self.assertEqual(apply.answer_for("Current notice period", V, ANS), "30 days")

    def test_answers_file_beats_rules(self):
        rx = [(re.compile("email", re.I), "other@x.com")]
        self.assertEqual(apply.answer_for("Email", V, rx), "other@x.com")

    def test_apply_url(self):
        lever = {"source": "lever", "url": "https://jobs.lever.co/a/1", "external_id": "1", "company": "A"}
        ashby = {"source": "ashby", "url": "https://jobs.ashbyhq.com/a/1/", "external_id": "1", "company": "A"}
        gh = {"source": "greenhouse", "url": "https://www.cockroachlabs.com/careers/job/?gh_jid=9", "external_id": "9",
              "company": "Cockroach Labs"}
        self.assertEqual(apply.apply_url(lever), "https://jobs.lever.co/a/1/apply")
        self.assertEqual(apply.apply_url(ashby), "https://jobs.ashbyhq.com/a/1/application")
        self.assertEqual(apply.apply_url(gh), "https://job-boards.greenhouse.io/cockroachlabs/jobs/9")


class Queue(unittest.TestCase):
    def test_selection(self):
        uid = db.users_get("admin@x.com")["id"]
        ids = {k: mkjob(k, source=s) for k, s in [("a", "greenhouse"), ("b", "greenhouse"), ("c", "greenhouse"), ("m", "manual")]}
        for k, score in [("a", 90), ("b", 40), ("c", 70), ("m", 99)]:
            db.analysis_ensure(uid, ids[k])
            db._run("UPDATE analysis SET status='done', score=?, resume_path='r.pdf', cover_path='c.pdf', finished_ts=1 "
                    "WHERE user_id=? AND job_id=?", score, uid, ids[k])
        db.application_mark_applied(uid, ids["c"])
        got = [j["external_id"] for j in apply.pending_jobs(uid, 60, 10)]
        self.assertEqual(got, ["a"])            # b below score, c already applied, m not an ATS we fill


try:
    from playwright import sync_api
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class Browser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.br = cls.pw.chromium.launch()
        cls.files = {}
        for k in ("resume", "cover"):
            p = os.path.join(_tmp, f"{k}.pdf")
            with open(p, "wb") as f:
                f.write(b"%PDF-1.4 test")
            cls.files[k] = p

    @classmethod
    def tearDownClass(cls):
        cls.br.close()
        cls.pw.stop()

    def page(self, html):
        p = self.br.new_page()
        p.set_content(html)
        return p

    def test_greenhouse_style(self):
        p = self.page(GREENHOUSE)
        rep = apply.fill_page(p, V, ANS, self.files)
        self.assertEqual(p.input_value("#first_name"), "Asha")
        self.assertEqual(p.input_value("#last_name"), "Rao")
        self.assertEqual(p.input_value("#email"), "asha@x.com")
        self.assertEqual(p.input_value("#li"), "https://linkedin.com/in/asha")
        self.assertEqual(p.input_value("#q1"), "Yes")
        self.assertIn("Decline", p.eval_on_selector("#g", "e => e.selectedOptions[0].text"))   # demographics: decline
        self.assertEqual(p.eval_on_selector("#resume", "e => e.files[0].name"), "resume.pdf")
        self.assertEqual(p.eval_on_selector("#cover", "e => e.files[0].name"), "cover.pdf")
        self.assertEqual(p.input_value("#q2"), "")                       # free text is never invented
        self.assertEqual(len(rep["missing"]), 1)
        self.assertIn("Why do you want", rep["missing"][0])
        self.assertFalse(rep["captcha"])

    def test_lever_style_and_answers(self):
        p = self.page(LEVER)
        rep = apply.fill_page(p, V, ANS, self.files)
        self.assertEqual(p.input_value("[name=name]"), "Asha Rao")
        self.assertEqual(p.input_value("[name=n]"), "30 days")
        self.assertEqual(rep["missing"], [])

    def test_no_answers_means_missing(self):
        p = self.page(LEVER)
        rep = apply.fill_page(p, V, [], self.files)
        self.assertEqual(rep["missing"], ["Current notice period"])

    def test_enter_in_a_combobox_never_submits(self):
        p = self.page("""<form onsubmit="window.sent = true; return false">
          <label>Full name <input role=combobox required></label><button type=submit>Submit</button></form>""")
        apply.fill_page(p, V, [], self.files)
        self.assertEqual(p.input_value("input"), "Asha Rao")
        self.assertFalse(p.evaluate("!!window.sent"))
        p.click("button")                                   # the user's own press still works
        self.assertTrue(p.evaluate("!!window.sent"))

    def test_captcha_flagged(self):
        p = self.page(LEVER + "<div class=g-recaptcha data-sitekey=x></div>")
        self.assertTrue(apply.fill_page(p, V, ANS, self.files)["captcha"])

    def test_confirmation_detected(self):
        self.assertTrue(apply.confirmed(self.page("<body>Thank you for applying to Acme!</body>")))
        self.assertFalse(apply.confirmed(self.page(GREENHOUSE)))


FORM = """<form onsubmit="fetch('/sent'); document.body.innerHTML = 'Thank you for applying'; return false">
<label>Full name <input required></label><button type=submit>Submit application</button></form>"""
SITE = {"/a/1/apply": FORM, "/a/2/apply": FORM,
        # nothing to fill, and its text already reads like a confirmation
        "/a/3/apply": "<p>Once your application has been received we reply.</p><a href=/a/1/apply target=_blank>Apply</a>"}


class Stop(Exception):
    pass


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class Run(unittest.TestCase):
    """apply.run() end to end in a headless browser; every request is answered locally.
    The user's moves happen while run() sleeps in its waiting loop."""

    def run_apply(self, exts, user, submit=False):
        uid = db.users_get("admin@x.com")["id"]
        ids = []
        for ext in exts:
            jid = mkjob(f"{self.id()}-{ext}", company=self.id(), source="lever", url=f"https://jobs.test/a/{ext}")
            db.analysis_ensure(uid, jid)
            db._run("UPDATE analysis SET status='done', score=?, resume_path='r.pdf', cover_path='c.pdf', finished_ts=1 "
                    "WHERE user_id=? AND job_id=?", 90 - len(ids), uid, jid)
            ids.append(jid)
        seen = {"sent": 0, "waits": 0}
        real_pw, real_time = sync_api.sync_playwright, apply.time

        def serve(route):
            path = "/" + route.request.url.split("/", 3)[3]
            seen["sent"] += path == "/sent"
            route.fulfill(content_type="text/html", body=SITE.get(path, "<p>gone</p>"))

        @contextlib.contextmanager
        def headless():
            with real_pw() as pw:
                def launch(profile, **kw):
                    # lets a page close its own tab, standing in for the user's close button
                    seen["ctx"] = pw.chromium.launch_persistent_context(
                        profile, headless=True, args=["--blink-settings=allowScriptsToCloseWindows=true"])
                    seen["ctx"].route("**/*", serve)
                    return seen["ctx"]
                yield types.SimpleNamespace(chromium=types.SimpleNamespace(launch_persistent_context=launch))

        def sleep(seconds):
            if seconds != 3:            # the pause between two forms
                return
            seen["waits"] += 1
            if seen["waits"] > 10:
                raise Stop("run() is still waiting")
            tabs = [p for p in seen["ctx"].pages if p.url.startswith("https://jobs.test")]
            user(seen["waits"], tabs)

        sync_api.sync_playwright = headless
        apply.time = types.SimpleNamespace(time=real_time.time, sleep=sleep)
        try:
            with mock.patch.object(apply.master, "load", return_value={"profile": PROFILE}), \
                    contextlib.redirect_stdout(io.StringIO()):
                apply.run(uid, min_score=0, submit=submit, job_ids=ids)
        finally:
            sync_api.sync_playwright, apply.time = real_pw, real_time
        applied = {a["job_id"] for a in db.application_all(uid)}
        return [i in applied for i in ids], seen

    def test_unfillable_tab_stays_open_and_nothing_is_submitted(self):
        real_sleep = apply.time.sleep

        def user(turn, tabs):
            if turn == 1:       # "4" has no form at all, "3" has no fields: both stay open
                self.assertEqual(sorted(p.url.split("/a/")[1] for p in tabs), ["1/apply", "3/apply", "4/apply"])
                self.assertEqual(tabs[0].input_value("input"), "Asha Rao")
            elif turn == 2:     # closed from the browser side, as by the user: playwright is not told at once
                for p in tabs:
                    p.evaluate("setTimeout(() => window.close(), 100)")
                real_sleep(0.5)

        # "4" waits for a form that never appears; do not sit through the real 20s
        real = apply.open_and_fill

        def quick(ctx, job, *a):
            if not job["url"].endswith("/4"):
                return real(ctx, job, *a)
            ctx.new_page().goto(apply.apply_url(job))
            raise TimeoutError("no form")

        with mock.patch.object(apply, "open_and_fill", quick):
            applied, seen = self.run_apply(["1", "3", "4"], user)
        self.assertEqual((applied, seen["sent"]), ([False, False, False], 0))
        self.assertLess(seen["waits"], 6)

    def test_closing_the_only_tab_ends_the_run_even_if_it_is_never_read(self):
        real_sleep = apply.time.sleep

        def user(turn, tabs):
            if turn == 1:
                tabs[0].evaluate("setTimeout(() => window.close(), 100)")
                real_sleep(0.5)

        applied, seen = self.run_apply(["3"], user)        # "3" already reads like a confirmation
        self.assertEqual(applied, [False])
        self.assertLess(seen["waits"], 4)

    def test_ends_when_every_tab_is_confirmed_or_closed(self):
        def user(turn, tabs):
            if turn == 2:
                tabs[0].click("button")
                tabs[1].close()

        applied, seen = self.run_apply(["1", "2"], user)
        self.assertEqual((applied, seen["sent"]), ([True, False], 1))
        self.assertLess(seen["waits"], 6)

    def test_a_tab_opened_from_a_job_tab_is_watched_too(self):
        def user(turn, tabs):
            if turn == 1:
                with tabs[0].expect_popup() as popup:
                    tabs[0].click("a")
                popup.value.wait_for_load_state()
                tabs[0].close()
            elif turn == 3:
                tabs[0].fill("input", "Asha Rao")
                tabs[0].click("button")

        applied, _ = self.run_apply(["3"], user)
        self.assertEqual(applied, [True])

    def test_submit_flag_presses_submit(self):
        applied, seen = self.run_apply(["1"], lambda turn, tabs: None, submit=True)
        self.assertEqual((applied, seen["sent"]), ([True], 1))


if __name__ == "__main__":
    unittest.main()
