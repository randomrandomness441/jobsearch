"""Tests for apply.py: field matching, answers file, URL building, queue selection, and a
real headless browser filling local forms shaped like Greenhouse / Lever / Ashby.
Run: python3 test_apply.py"""
import os
import re
import tempfile
import unittest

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

    def test_captcha_flagged(self):
        p = self.page(LEVER + "<div class=g-recaptcha data-sitekey=x></div>")
        self.assertTrue(apply.fill_page(p, V, ANS, self.files)["captcha"])

    def test_confirmation_detected(self):
        self.assertTrue(apply.confirmed(self.page("<body>Thank you for applying to Acme!</body>")))
        self.assertFalse(apply.confirmed(self.page(GREENHOUSE)))


if __name__ == "__main__":
    unittest.main()
