"""Tests for linkedin.py, the outreach tables, the apply/outreach API and the Easy Apply walk.
LinkedIn itself is never contacted: page readers run against local fixtures shaped like its markup,
and the API tests stub the child process. Run: python3 test_linkedin.py"""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

_tmp = tempfile.mkdtemp()
os.environ["JOBSEARCH_DATA"] = _tmp
os.environ["ALLOWED_LOGIN_EMAIL"] = "admin@x.com"
for k in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"):
    os.environ.pop(k, None)

import apply  # noqa: E402
import db  # noqa: E402
import linkedin  # noqa: E402
import master  # noqa: E402
import server  # noqa: E402
import tasks  # noqa: E402

PROFILE = {"name": "Asha Rao", "title": "Backend Engineer", "years_experience": "4.5", "email": "asha@x.com",
           "phone": "1", "linkedin": "https://linkedin.com/in/asha", "github": "https://github.com/asha", "portfolio": ""}
JOB = {"title": "Software Engineer II, Backend", "company": "Affirm", "url": "https://www.linkedin.com/jobs/view/1/"}


class Drafts(unittest.TestCase):
    def test_hiring_detection(self):
        self.assertTrue(linkedin.is_hiring_post("We're hiring backend engineers at Affirm in Bengaluru!", "Affirm"))
        self.assertTrue(linkedin.is_hiring_post("Cockroach is hiring. DM me.", "Cockroach Labs"))
        self.assertFalse(linkedin.is_hiring_post("We're hiring backend engineers at Stripe", "Affirm"))
        self.assertFalse(linkedin.is_hiring_post("Loved working at Affirm, great team", "Affirm"))

    def test_first_name(self):
        self.assertEqual(linkedin.first_name("Dr. Priya Nair 🚀"), "Priya")
        self.assertEqual(linkedin.first_name(""), "there")

    def test_note_fits_and_is_truthful(self):
        for post in ("we are hiring", ""):
            note, msg = linkedin.draft_messages(PROFILE, JOB, {"name": "Sam Lee", "post_text": post})
            self.assertLessEqual(len(note), linkedin.NOTE_LIMIT)
            self.assertTrue(note.startswith("Hi Sam"))
            self.assertIn("Software Engineer II, Backend", msg)
            self.assertIn("https://github.com/asha", msg)
            self.assertNotIn("portfolio", msg)                       # empty profile field is not mentioned
            self.assertEqual("saw your post" in note, bool(post))
        self.assertIn("4.5 years", note)

    def test_long_title_still_fits(self):
        job = {**JOB, "title": "Senior Software Engineer, Distributed Data Platform and Real-Time Streaming Infrastructure"}
        note, _ = linkedin.draft_messages({**PROFILE, "years_experience": ""}, job, {"name": "Sam", "post_text": "x"})
        self.assertLessEqual(len(note), linkedin.NOTE_LIMIT)
        self.assertNotIn("years", note)                              # no experience claim without the data


def found(name, headline, text=""):
    return {"name": name, "profile_url": f"https://l/in/{name}", "headline": headline, "text": text, "post_url": "p" if text else ""}


class People(unittest.TestCase):
    def test_order_and_company_filter(self):
        ranked = linkedin.rank_people([
            found("eng", "Software Engineer at Affirm"),
            found("rec", "Technical Recruiter @ Affirm"),
            found("em", "Engineering Manager, Affirm"),
            found("post", "Staff Engineer", "We're hiring at Affirm!"),     # headline need not name it
            found("other", "Recruiter at Stripe"),
            found("past", "Engineer at Stripe | ex-Affirm"),
            found("substring", "Engineer at Affirmative"),
            found("sales", "Account Executive at Affirm"),
            found("chat", "Engineer at Affirm", "Great offsite"),
            found("eng", "Software Engineer at Affirm"),
        ], "Affirm")
        self.assertEqual([p["name"] for p in ranked], ["post", "rec", "em", "eng", "chat"])
        self.assertEqual((ranked[-1]["text"], ranked[-1]["post_url"]), ("", ""))


class Scan(unittest.TestCase):
    def setUp(self):
        for t in ("outreach", "contact", "analysis", "jobs"):
            db._run(f"DELETE FROM {t}")
        self.uid = db.users_get("admin@x.com")["id"]
        self.job = db.jobs_add("linkedin", "1", "Affirm", "Backend Engineer", "u", "d", "Bengaluru")[0]
        self.pages, self.visited = {}, []
        page = type("Page", (), {"evaluate": lambda s, js: self.pages.get(self.kind(), [])})()
        browser = type("B", (), {"__enter__": lambda s: s, "__exit__": lambda s, *a: None, "page": page})
        for name, fake in (("Browser", browser), ("_pause", lambda *a: None), ("_require_login", lambda: None),
                           ("_goto", lambda p, url: self.visited.append(url))):
            self.addCleanup(setattr, linkedin, name, getattr(linkedin, name))
            setattr(linkedin, name, fake)

    def kind(self):
        url = self.visited[-1]
        return "posts" if "/content/" in url else "recruiter" if "recruiter" in url else "engineer"

    def names(self):
        return sorted(r["name"] for r in db.outreach_list(self.uid, [self.job]))

    def test_five_at_most_and_a_second_search_tops_up_without_duplicates(self):
        self.pages = {"recruiter": [found(f"r{i}", "Recruiter at Affirm") for i in range(3)]}
        self.assertEqual(linkedin.scan_people(self.uid, [self.job]), 3)
        self.assertEqual(len(self.visited), 3)                              # still short: looked for engineers too
        self.pages["engineer"] = [found(f"e{i}", "Engineer at Affirm") for i in range(9)]
        self.assertEqual(linkedin.scan_people(self.uid, [self.job]), 2)
        self.assertEqual(self.names(), ["e0", "e1", "r0", "r1", "r2"])
        self.visited.clear()
        self.assertEqual(linkedin.scan_people(self.uid, [self.job]), 0)     # full: no browsing at all
        self.assertEqual(self.visited, [])

    def test_stops_searching_once_full(self):
        self.pages = {"posts": [found(f"p{i}", "x", "We're hiring at Affirm") for i in range(8)]}
        self.assertEqual(linkedin.scan_people(self.uid, [self.job]), 5)
        self.assertEqual(len(self.visited), 1)


class Age(unittest.TestCase):
    def test_age_hours(self):
        self.assertEqual(linkedin.age_hours("2 hours ago"), 2)
        self.assertEqual(linkedin.age_hours("Reposted 20 hours ago"), 20)
        self.assertAlmostEqual(linkedin.age_hours("30 minutes ago"), 0.5)
        self.assertEqual(linkedin.age_hours("1 week ago"), 168)
        self.assertIsNone(linkedin.age_hours("Promoted"))


class Tables(unittest.TestCase):
    def setUp(self):
        for t in ("outreach", "contact", "jobs"):
            db._run(f"DELETE FROM {t}")
        self.uid = db.users_get("admin@x.com")["id"]
        self.job = db.jobs_add("linkedin", "1", "Affirm", "Backend Engineer", "u", "d", "Bengaluru")[0]

    def test_contact_idempotent_and_keeps_post(self):
        a = db.contact_add("Affirm", "Sam", "https://l/in/sam", "EM", "p1", "we are hiring")
        b = db.contact_add("Affirm", "Sam", "https://l/in/sam", "EM")          # later found without a post
        self.assertEqual(a, b)
        self.assertEqual(db.outreach_list(self.uid), [])
        db.outreach_ensure(self.uid, self.job, a, "n", "m")
        self.assertEqual(db.outreach_list(self.uid)[0]["post_text"], "we are hiring")

    def test_edits_survive_a_second_find(self):
        c = db.contact_add("Affirm", "Sam", "https://l/in/sam")
        db.outreach_ensure(self.uid, self.job, c, "n", "m")
        oid = db.outreach_list(self.uid)[0]["id"]
        db.outreach_edit(self.uid, oid, "my edit", "my msg")
        db.outreach_ensure(self.uid, self.job, c, "regenerated", "regenerated")
        self.assertEqual(db.outreach_get(self.uid, oid)["note"], "my edit")
        self.assertEqual(len(db.outreach_list(self.uid)), 1)

    def test_status_and_daily_count(self):
        c = db.contact_add("Affirm", "Sam", "https://l/in/sam")
        db.outreach_ensure(self.uid, self.job, c, "n", "m")
        oid = db.outreach_list(self.uid)[0]["id"]
        self.assertEqual(db.outreach_opened_since(self.uid, linkedin.start_of_day()), 0)
        db.outreach_set_status(self.uid, oid, "opened")
        self.assertEqual(db.outreach_opened_since(self.uid, linkedin.start_of_day()), 1)
        with self.assertRaises(ValueError):
            db.outreach_set_status(self.uid, oid, "bogus")

    def test_other_users_rows_invisible(self):
        c = db.contact_add("Affirm", "Sam", "https://l/in/sam")
        db.outreach_ensure(self.uid, self.job, c, "n", "m")
        oid = db.outreach_list(self.uid)[0]["id"]
        self.assertIsNone(db.outreach_get(self.uid + 99, oid))

    def test_migration_widens_old_check(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, source TEXT NOT NULL CHECK (source IN "
                    "('greenhouse', 'lever', 'ashby', 'manual')))")
        con.execute("INSERT INTO jobs (source) VALUES ('lever')")
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute("INSERT INTO jobs (source) VALUES ('linkedin')")
        db._allow_linkedin_source(con)
        con.execute("INSERT INTO jobs (source) VALUES ('linkedin')")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 2)
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute("INSERT INTO jobs (source) VALUES ('bogus')")


try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

POSTS = """<div role="listitem" data-urn="urn:li:activity:1"><a href="https://www.linkedin.com/in/sam-lee?miniProfileUrn=x">Sam Lee
 Sam Lee • 2nd</a><div class="update-components-actor__description">Engineering Manager at Affirm</div>
 <div class="update-components-text">We're hiring backend engineers at Affirm! DM me.</div>
 <a href="https://www.linkedin.com/feed/update/urn:li:activity:1/?x=1">post</a></div>
<div role="listitem" data-urn="urn:li:activity:2"><a href="https://www.linkedin.com/company/affirm/">Affirm page</a>
 <div class="update-components-text">Company page post</div></div>"""
JOBPAGE = """<h1>Software Engineer II, Backend</h1><div class="job-details-jobs-unified-top-card__container">
 <a href="/company/affirm/">Affirm</a><div class="job-details-jobs-unified-top-card__primary-description-container">
 Affirm · Bengaluru, Karnataka, India · 2 days ago</div><button>Easy Apply</button></div>
 <div id="job-details">Build payment systems in Java.</div>"""
NEWLAYOUT = """<html><head><title>Senior Software Engineer | Okta | LinkedIn</title></head><body>
<div><p>Okta</p><p>Senior Software Engineer</p><p><span>Bengaluru, Karnataka, India</span> · <span><strong>3 hours ago</strong></span> · <span>Over 100 people clicked apply</span></p></div>
<h2>About the job</h2><div><p>Build identity systems.</p><p>xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx</p></div>
<div><p>Other job</p><p>Promoted · Posted 5 days ago</p></div></body></html>"""
EASY = """<div role=dialog>
<div id=s1><label for=ph>Mobile phone number *</label><input id=ph required><label for=em>Email address</label><input id=em>
<button type=button id=n1 onclick="s1.hidden=true;s2.hidden=false">Next</button></div>
<div id=s2 hidden><label for=ex>Years of Java experience *</label><input id=ex required>
<button type=button id=n2 onclick="s2.hidden=true;s3.hidden=false">Review</button></div>
<div id=s3 hidden><p>Review your application</p><button type=button>Submit application</button></div></div>
<input id=search placeholder="Search">"""


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class Pages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.br = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.br.close()
        cls.pw.stop()

    def page(self, html):
        p = self.br.new_page()
        p.set_content(html)
        return p

    def test_people_extraction(self):
        people = self.page(POSTS).evaluate(linkedin.EXTRACT_PEOPLE)
        self.assertEqual(len(people), 1)                                   # the company page is not a person
        p = people[0]
        self.assertEqual((p["name"], p["profile_url"]), ("Sam Lee", "https://www.linkedin.com/in/sam-lee"))
        self.assertEqual(p["headline"], "Engineering Manager at Affirm")
        self.assertIn("hiring backend", p["text"])
        self.assertEqual(p["post_url"], "https://www.linkedin.com/feed/update/urn:li:activity:1/")

    def test_job_extraction(self):
        j = self.page(JOBPAGE).evaluate(linkedin.EXTRACT_JOB)
        self.assertEqual((j["title"], j["company"]), ("Software Engineer II, Backend", "Affirm"))
        self.assertEqual(j["location"], "Bengaluru, Karnataka, India")
        self.assertTrue(j["easy"])
        self.assertIn("payment systems", j["description"])

    def test_job_extraction_new_layout(self):
        j = self.page(NEWLAYOUT).evaluate(linkedin.EXTRACT_JOB)
        self.assertEqual((j["title"], j["company"]), ("Senior Software Engineer", "Okta"))
        self.assertEqual((j["location"], j["posted"]), ("Bengaluru, Karnataka, India", "3 hours ago"))   # not the card below
        self.assertTrue(j["description"].startswith("Build identity systems"))

    def test_job_ids_from_componentkeys(self):
        ids = self.page('<div componentkey="auto-binding-abc-4503667479"></div><div componentkey="x-250568553"></div>'
                        ).evaluate(linkedin.EXTRACT_JOB_IDS)
        self.assertEqual(ids, ["4503667479"])                              # 10 digits: a job, not a company id

    def test_job_ids(self):
        ids = self.page('<a href="/jobs/view/111/?a=1">x</a><li data-occludable-job-id="222"></li><a href="/jobs/view/111/">y</a>'
                        ).evaluate(linkedin.EXTRACT_JOB_IDS)
        self.assertEqual(sorted(ids), ["111", "222"])

    def test_easy_apply_walk_stops_at_final_step_and_ignores_page_search_box(self):
        files = {"resume": __file__, "cover": __file__}
        v = apply.values_from_profile(PROFILE)
        ans = [(__import__("re").compile("java", __import__("re").I), "4")]
        p = self.page(EASY)
        rep = apply.fill_easy_apply(p, v, ans, files)
        self.assertEqual(p.input_value("#ph"), "1")
        self.assertEqual(p.input_value("#em"), "asha@x.com")
        self.assertEqual(p.input_value("#ex"), "4")
        self.assertTrue(rep["at_submit"])
        self.assertEqual(rep["missing"], [])
        self.assertEqual(p.input_value("#search"), "")                     # outside the dialog: untouched

    def test_easy_apply_stops_on_unanswered_question(self):
        p = self.page(EASY)
        rep = apply.fill_easy_apply(p, apply.values_from_profile(PROFILE), [], {"resume": __file__, "cover": __file__})
        self.assertFalse(rep["at_submit"])
        self.assertEqual(rep["missing"], ["Years of Java experience *"])   # step 1 filled, step 2 is stuck
        self.assertTrue(p.locator("#s2").is_visible())
        self.assertFalse(p.locator("#s3").is_visible())


class Api(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        for t in ("outreach", "contact", "application", "analysis", "jobs"):
            db._run(f"DELETE FROM {t}")
        self.uid = db.users_get("admin@x.com")["id"]
        self.started = []
        self._real = tasks.start
        tasks.start = lambda kind, argv: (self.started.append((kind, argv)), True)[1]

    def tearDown(self):
        tasks.start = self._real

    def call(self, path, body=None):
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def done_job(self, ext, score=80, source="greenhouse"):
        j = db.jobs_add(source, ext, "Acme", "Backend Engineer", "https://x", "d", "Bengaluru")[0]
        db.analysis_ensure(self.uid, j)
        db._run("UPDATE analysis SET status='done', score=?, resume_path='r.pdf', cover_path='c.pdf', finished_ts=1 "
                "WHERE user_id=? AND job_id=?", score, self.uid, j)
        return j

    def test_apply_validates_and_starts(self):
        a = self.done_job("a")
        code, body = self.call("/api/apply/run", {"job_ids": [a]})
        self.assertEqual(code, 200)
        kind, argv = self.started[0]
        self.assertEqual((kind, argv[0]), ("apply", "apply.py"))
        self.assertIn(str(a), argv)
        self.assertNotIn("--submit", argv)                                 # review mode unless asked
        self.assertEqual(self.call("/api/apply/run", {"job_ids": [a], "submit": True})[0], 200)
        self.assertIn("--submit", self.started[1][1])

    def test_apply_rejects_bad_requests(self):
        ids = [self.done_job(str(i)) for i in range(11)]
        self.assertEqual(self.call("/api/apply/run", {"job_ids": ids})[0], 400)          # more than 10
        self.assertEqual(self.call("/api/apply/run", {"job_ids": []})[0], 400)
        self.assertEqual(self.call("/api/apply/run", {"job_ids": ["1; rm -rf"]})[0], 400)  # not integers
        fresh = db.jobs_add("greenhouse", "z", "Acme", "t", "u", "d")[0]                  # no resume yet
        self.assertEqual(self.call("/api/apply/run", {"job_ids": [fresh]})[0], 400)
        applied = ids[0]
        db.application_mark_applied(self.uid, applied)
        self.assertEqual(self.call("/api/apply/run", {"job_ids": [applied]})[0], 400)
        self.assertEqual(self.started, [])

    def test_busy_returns_409(self):
        tasks.start = lambda kind, argv: False
        self.assertEqual(self.call("/api/apply/run", {"job_ids": [self.done_job("a")]})[0], 409)
        self.assertEqual(self.call("/api/linkedin/login", {})[0], 409)

    def test_recommended_scan_uses_linkedins_list_with_an_age_filter(self):
        url = linkedin.recommended_url("https://www.linkedin.com/jobs/search-results/?keywords=Data%20Engineer"
                                       "&origin=QUALIFICATION_LANDING&originToLandingJobPostings=1,2&geoId=9", 48, 25)
        self.assertEqual(url, "https://www.linkedin.com/jobs/search-results/?keywords=Data%20Engineer&geoId=9"
                              "&origin=QUALIFICATION_LANDING&f_TPR=r172800&start=25")
        self.call("/api/linkedin/scan-jobs", {"recommended": True})
        self.assertIn("--recommended", self.started[0][1])

    def test_scan_jobs_clamps_limit(self):
        self.call("/api/linkedin/scan-jobs", {"limit": 9999, "keywords": "backend engineer", "location": "Pune"})
        argv = self.started[0][1]
        self.assertEqual(argv[argv.index("--limit") + 1], "100")

    def test_outreach_flow(self):
        job = db.jobs_add("linkedin", "9", "Affirm", "Backend Engineer", "u", "d")[0]
        self.assertEqual(self.call("/api/outreach/find", {"job_ids": [job]})[0], 200)
        self.assertEqual(self.call("/api/outreach/find", {"job_ids": [999]})[0], 404)
        c = db.contact_add("Affirm", "Sam", "https://l/in/sam", "EM", "p", "hiring")
        db.outreach_ensure(self.uid, job, c, "n", "m")
        code, body = self.call("/api/outreach/list")
        self.assertEqual(body["rows"][0]["name"], "Sam")
        oid = body["rows"][0]["id"]
        self.assertEqual(self.call("/api/outreach/edit", {"id": oid, "note": "x" * 201, "message": "m"})[0], 400)
        self.assertEqual(self.call("/api/outreach/edit", {"id": oid, "note": "mine", "message": "m"})[0], 200)
        self.assertEqual(self.call("/api/outreach/status", {"id": oid, "status": "bogus"})[0], 400)
        self.assertEqual(self.call("/api/outreach/initiate", {"id": oid})[0], 200)
        self.assertEqual(self.started[-1][1][:2], ["linkedin.py", "outreach"])
        self.assertEqual(self.call("/api/outreach/initiate", {"id": oid + 50})[0], 404)

    def test_daily_limit_blocks_initiate(self):
        job = db.jobs_add("linkedin", "9", "Affirm", "Backend Engineer", "u", "d")[0]
        ids = []
        for i in range(linkedin.MAX_OPENED_PER_DAY):
            c = db.contact_add("Affirm", f"P{i}", f"https://l/in/p{i}")
            db.outreach_ensure(self.uid, job, c, "n", "m")
        for r in db.outreach_list(self.uid):
            db.outreach_set_status(self.uid, r["id"], "opened")
        c = db.contact_add("Affirm", "Extra", "https://l/in/extra")
        db.outreach_ensure(self.uid, job, c, "n", "m")
        extra = [r for r in db.outreach_list(self.uid) if r["name"] == "Extra"][0]["id"]
        self.assertEqual(self.call("/api/outreach/initiate", {"id": extra})[0], 429)


if __name__ == "__main__":
    unittest.main()
