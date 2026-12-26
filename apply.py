"""Fill (and optionally submit) applications on Greenhouse, Lever and Ashby forms.

No LLM is involved: the standard fields (name, email, phone, links, resume, cover
letter) come from your master document and the PDFs the worker already made, so a
batch costs no tokens. Anything the script cannot answer from your profile or from
`data/apply_answers.json` is left blank and reported; it never guesses.

    python3 apply.py --limit 10                 # fill 10 forms, YOU press Submit in each tab
    python3 apply.py --limit 10 --submit        # also press Submit when every required field is filled
    python3 apply.py --dry-run                  # list what would be applied to, open nothing

It drives a real, visible Chromium with its own profile (data/browser_profile), not
your everyday Chrome, and never touches LinkedIn. A job is recorded as applied only
after the page shows a confirmation, so a form you abandon stays in the queue.
CAPTCHAs are not solved: such a tab is left open for you, as is the page of any job
that cannot be filled. The run ends once every tab is confirmed or closed.

answers file (optional), first match wins, matched against the question text:
    [{"match": "authori[sz]ed to work", "answer": "Yes"},
     {"match": "notice period",          "answer": "30 days"}]
"""
import argparse
import contextlib
import json
import os
import random
import re
import time

import db
import master
from companies import COMPANIES

APPLY_ATS = ("greenhouse", "lever", "ashby", "linkedin")
MAX_BATCH = 10
SLUGS = {(name, ats): slug for name, ats, slug in COMPANIES}
CONFIRMED = re.compile(r"thank you for (applying|your application)|application (was )?sent|your application was sent|application (has been )?(submitted|received)|"
                       r"successfully submitted|we('ve| have) received your application", re.I)
CAPTCHA = "iframe[src*='recaptcha'], iframe[src*='hcaptcha'], .g-recaptcha, .h-captcha, [data-sitekey]"
DECLINE = re.compile(r"decline|prefer not|do not wish|don'?t wish|not to (say|answer|disclose)", re.I)
DEMOGRAPHIC = re.compile(r"gender|race|ethnic|veteran|disabilit|hispanic|sexual orientation|pronoun", re.I)
SUBMIT = "button[type=submit], input[type=submit], button:has-text('Submit application'), button:has-text('Submit')"

# question text -> profile value. Order matters: first match wins.
RULES = [
    (r"first.?name|given name", "first"),
    (r"last.?name|family name|surname", "last"),
    (r"^(full |legal |your )?name\b", "name"),
    (r"e-?mail", "email"),
    (r"phone|mobile", "phone"),
    (r"linked.?in", "linkedin"),
    (r"git.?hub", "github"),
    (r"website|portfolio|personal (site|url)", "portfolio"),
]


def apply_url(job):
    """The page that holds the form, built from the listing the fetcher stored."""
    url, ext = job["url"], job["external_id"]
    if job["source"] == "lever":
        return url.rstrip("/") + "/apply"
    if job["source"] == "ashby":
        return url.rstrip("/") + "/application"
    slug = SLUGS.get((job["company"], "greenhouse"))      # company-hosted pages embed the board; go to the board
    return f"https://job-boards.greenhouse.io/{slug}/jobs/{ext}" if slug else url


def load_answers(path=None):
    path = path or os.path.join(db.DATA_DIR, "apply_answers.json")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        rows = json.load(f)
    return [(re.compile(r["match"], re.I), str(r["answer"])) for r in rows]


def values_from_profile(profile):
    name = profile.get("name", "").strip()
    first, _, last = name.partition(" ")
    return {"name": name, "first": first, "last": last or first, "email": profile.get("email", ""),
            "phone": profile.get("phone", ""), "linkedin": profile.get("linkedin", ""),
            "github": profile.get("github", ""), "portfolio": profile.get("portfolio", "")}


def answer_for(label, values, answers):
    """The text to type for a question, or None. Your answers file beats the built-in rules."""
    for rx, ans in answers:
        if rx.search(label):
            return ans
    for pattern, key in RULES:
        if re.search(pattern, label, re.I) and values.get(key):
            return values[key]
    return None


# Runs in the page: tag every visible control with an index and report its question text.
COLLECT = """(rootSel) => {
  const root = rootSel ? document.querySelector(rootSel) : document;
  const out = [];
  if (!root) return out;
  const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  root.querySelectorAll('input, textarea, select').forEach((e, i) => {
    const t = (e.type || '').toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset'].includes(t)) return;
    if (t !== 'file' && !vis(e)) return;
    let label = e.getAttribute('aria-label') || '';
    if (!label && e.id) { const l = document.querySelector('label[for="' + CSS.escape(e.id) + '"]'); if (l) label = l.innerText; }
    if (!label) { const l = e.closest('label'); if (l) label = l.innerText; }
    if (!label) { const g = e.closest('fieldset, .field, [class*=field], [class*=question], [class*=Question]');
                  if (g) { const l = g.querySelector('legend, label, [class*=label]'); if (l) label = l.innerText; } }
    if (!label) label = e.placeholder || e.name || '';
    e.setAttribute('data-apply-idx', i);
    out.push({idx: i, tag: e.tagName.toLowerCase(), type: t, label: label.trim().replace(/\\s+/g, ' '),
              required: e.required || e.getAttribute('aria-required') === 'true' || /\\*\\s*$/.test(label.trim()),
              combo: e.getAttribute('role') === 'combobox', filled: t === 'checkbox' || t === 'radio' ? e.checked : !!e.value,
              name: e.name || '', value: e.value || ''});
  });
  return out;
}"""


# Enter in a combobox that ignores it would submit the form. Swallow that while we press it.
HOLD_SUBMIT = """() => { window.__hold = e => { e.preventDefault(); e.stopImmediatePropagation(); };
  addEventListener('click', window.__hold, true); addEventListener('submit', window.__hold, true); }"""
RELEASE_SUBMIT = "() => { removeEventListener('click', window.__hold, true); removeEventListener('submit', window.__hold, true); }"


def fill_page(page, values, answers, files, root=None):
    """Fill what we can. Returns {'filled': [...], 'missing': [questions left blank], 'captcha': bool}."""
    filled, missing, seen_radio = [], [], set()
    for f in page.evaluate(COLLECT, root):
        loc = page.locator(f'[data-apply-idx="{f["idx"]}"]')
        label, kind = f["label"], f["type"]
        try:
            if kind == "file":
                path = files["cover"] if re.search(r"cover", label + f["name"], re.I) else files["resume"]
                if not f["filled"] and (re.search(r"resume|cv|cover|attach", label + f["name"], re.I) or f["required"]):
                    loc.set_input_files(path)
                    filled.append(label or "file")
                continue
            if f["filled"] and kind not in ("radio", "checkbox"):
                continue
            if kind in ("radio", "checkbox"):
                ans = answer_for(label, values, answers)
                if ans and re.fullmatch(ans, f["value"], re.I) and not f["filled"]:
                    loc.check()
                    filled.append(label)
                elif f["required"] and f["name"] not in seen_radio and not f["filled"]:
                    seen_radio.add(f["name"])
                    missing.append(label)
                continue
            if f["tag"] == "select":
                opts = loc.locator("option").all_inner_texts()
                ans = answer_for(label, values, answers)
                if ans is None and DEMOGRAPHIC.search(label):
                    ans = next((o for o in opts if DECLINE.search(o)), None)
                pick = next((o for o in opts if ans and ans.lower() == o.strip().lower()), None) \
                    or next((o for o in opts if ans and ans.lower() in o.lower()), None)
                if pick:
                    loc.select_option(label=pick)
                    filled.append(label)
                elif f["required"]:
                    missing.append(label)
                continue
            ans = answer_for(label, values, answers)
            if ans is None:
                if f["required"]:
                    missing.append(label)
                continue
            if f["combo"]:                          # React-select style: type, then take the first match
                loc.click()
                loc.fill(ans)
                page.evaluate(HOLD_SUBMIT)
                page.keyboard.press("Enter")
                page.evaluate(RELEASE_SUBMIT)
            else:
                loc.fill(ans)
            filled.append(label)
        except Exception as e:                      # one odd control must not sink the whole form
            if f["required"]:
                missing.append(f"{label} ({type(e).__name__})")
    missing = list(dict.fromkeys(missing))              # a custom dropdown shows up as several controls
    return {"filled": filled, "missing": missing, "captcha": page.locator(CAPTCHA).count() > 0}


def confirmed(page):
    try:
        return bool(CONFIRMED.search(page.inner_text("body", timeout=2000)))
    except Exception:
        return False


def pending_jobs(user_id, min_score, limit, job_ids=None):
    ids = ""
    if job_ids:
        ids = f"AND j.id IN ({','.join('?' * len(job_ids))}) "
    return db._all(
        "SELECT j.*, a.score, a.resume_path, a.cover_path FROM analysis a JOIN jobs j ON j.id = a.job_id "
        "LEFT JOIN application p ON p.user_id = a.user_id AND p.job_id = a.job_id "
        f"WHERE a.user_id = ? AND a.status = 'done' AND p.id IS NULL AND a.score >= ? "
        f"AND j.source IN ({','.join('?' * len(APPLY_ATS))}) {ids}ORDER BY a.score DESC, j.posted_ts DESC LIMIT ?",
        user_id, min_score, *APPLY_ATS, *(job_ids or []), limit)


LI_DIALOG = "dialog, [role=dialog]"          # LinkedIn uses a native <dialog>
ATS_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com")


READY = """() => { const d = document.querySelector('dialog, [role=dialog]');
  return !!d && (!!d.querySelector('input, select, textarea') ||
                 [...d.querySelectorAll('button')].some(b => /submit application/i.test(b.innerText))); }"""
SIGNATURE = "() => { const d = document.querySelector('dialog, [role=dialog]'); return d ? d.innerText.slice(0, 300) : ''; }"


def fill_easy_apply(page, values, answers, files):
    """Walk LinkedIn's Easy Apply dialog one step at a time. Stops on a step with an unanswered
    required question, or on the last step, where 'Submit application' is waiting for you."""
    rep = {"filled": [], "missing": [], "captcha": False}
    for _ in range(12):
        try:
            page.wait_for_function(READY, timeout=15000)        # the dialog opens before its form has loaded
        except Exception:
            break
        step = fill_page(page, values, answers, files, root=LI_DIALOG)
        rep["filled"] += step["filled"]
        rep["missing"] += step["missing"]
        if step["missing"]:
            break
        nxt = page.get_by_role("button", name=re.compile(r"^(Next|Review|Continue)", re.I))
        if not nxt.count():
            break
        before = page.evaluate(SIGNATURE)
        nxt.first.click()
        try:
            page.wait_for_function("(b) => { const d = document.querySelector('dialog, [role=dialog]'); return !d || d.innerText.slice(0, 300) !== b; }",
                                   arg=before, timeout=10000)    # wait for the next step to replace this one
        except Exception:
            break
        time.sleep(random.uniform(0.8, 1.8))
    rep["missing"] = list(dict.fromkeys(rep["missing"]))
    rep["at_submit"] = page.get_by_role("button", name=re.compile(r"Submit application", re.I)).count() > 0
    return rep


def open_and_fill(ctx, job, values, answers, files):
    """Open one job's form in a new tab and fill it. Returns (page, report, press_submit, via)."""
    page = ctx.new_page()
    if job["source"] != "linkedin":
        page.goto(apply_url(job), wait_until="domcontentloaded", timeout=45000)
        page.wait_for_selector("input, textarea", timeout=20000)
        rep = fill_page(page, values, answers, files)
        return page, rep, lambda: page.locator(SUBMIT).last.click(), "company_site"

    page.goto(job["url"], wait_until="domcontentloaded", timeout=45000)
    if any(x in page.url for x in ("/login", "/authwall", "/checkpoint", "/uas/")):
        raise RuntimeError("LinkedIn is logged out: run `python3 linkedin.py login`")
    page.wait_for_load_state("load")
    easy = page.get_by_role("button", name=re.compile(r"^Easy Apply", re.I))
    if easy.count():
        easy.first.click()
        page.wait_for_selector(LI_DIALOG, timeout=15000)
        rep = fill_easy_apply(page, values, answers, files)
        rep["missing"] = rep["missing"] + ([] if rep["at_submit"] or rep["missing"] else ["could not reach the final step"])
        return page, rep, lambda: page.get_by_role("button", name=re.compile(r"Submit application", re.I)).click(), "linkedin"

    ext = page.get_by_role("link", name=re.compile(r"^Apply", re.I)).or_(page.get_by_role("button", name=re.compile(r"^Apply$", re.I)))
    if not ext.count():
        raise RuntimeError("no Apply button on the page (closed or already applied?)")
    with ctx.expect_page(timeout=20000) as popup:
        ext.first.click()
    site = popup.value
    page.close()
    site.wait_for_load_state("domcontentloaded")
    host = site.url.split("/")[2] if "//" in site.url else ""
    if not any(h in host for h in ATS_HOSTS):
        return site, {"filled": [], "missing": [f"company site ({host}) is not one I can fill; the tab is open for you"],
                      "captcha": False}, None, "company_site"
    site.wait_for_selector("input, textarea", timeout=20000)
    return site, fill_page(site, values, answers, files), lambda: site.locator(SUBMIT).last.click(), "company_site"


def run(user_id, limit=10, min_score=60, submit=False, dry_run=False, wait_minutes=480, job_ids=None):
    limit = min(limit, MAX_BATCH)
    if job_ids and len(job_ids) > MAX_BATCH:
        raise SystemExit(f"At most {MAX_BATCH} applications per batch.")
    jobs = pending_jobs(user_id, min_score, limit, job_ids)
    values = values_from_profile(master.load(user_id)["profile"])
    if not values["name"] or not values["email"]:
        raise SystemExit("Profile needs at least a name and an email (Profile tab or data/master/<id>.json).")
    answers = load_answers()
    print(f"{len(jobs)} job(s) to apply to (score >= {min_score}, {'auto-submit' if submit else 'you submit'})")
    for j in jobs:
        print(f"  {j['score']:>3}  {j['company']} - {j['title']}  [{j['source']}]")
    if dry_run or not jobs:
        return
    from playwright.sync_api import sync_playwright
    tabs = []                                            # (job, pages, via, url that already looked confirmed)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(os.path.join(db.DATA_DIR, "browser_profile"), headless=False,
                                                    viewport=None, args=["--start-maximized"])
        for j in jobs:
            files = {"resume": os.path.join(db.DATA_DIR, j["resume_path"]), "cover": os.path.join(db.DATA_DIR, j["cover_path"])}
            before, press_submit, ready, via = ctx.pages, None, False, "company_site"
            try:
                page, rep, press_submit, via = open_and_fill(ctx, j, values, answers, files)
                ready = not rep["missing"] and not rep["captcha"] and press_submit is not None
                note = ("CAPTCHA, solve it yourself" if rep["captcha"] else
                        f"needs you: {'; '.join(rep['missing'])}" if rep["missing"] else "ready")
                print(f"  {j['company']} - {j['title']}: filled {len(rep['filled'])}, {note}")
            except Exception as e:
                print(f"  BY HAND {j['company']} - {j['title']}: {type(e).__name__}: {str(e)[:100]}")
                page = left_open(ctx, before, [p for t in tabs for p in t[1]], j)
                if page is None:
                    continue
            # a job description can read like a confirmation; do not count the page we opened
            stale = page.url if confirmed(page) else None
            if submit and ready:
                press_submit()
            pages = []
            follow(page, pages)
            tabs.append((j, pages, via, stale))
            time.sleep(random.uniform(4, 10))            # a person does not open forms back to back
        deadline = time.time() + wait_minutes * 60
        print(f"\nReview the tabs{'' if submit else ' and press Submit in each'}. Waiting up to {wait_minutes} min for confirmations...")
        done, closed = set(), set()
        while time.time() < deadline and len(done) + len(closed) < len(tabs):
            # Playwright hears of closed and new tabs only while it is being called
            with contextlib.suppress(Exception):         # fails once the whole browser is closed
                ctx.cookies()
            for j, pages, via, stale in tabs:
                if j["id"] in done or j["id"] in closed:
                    continue
                if any(not p.is_closed() and p.url != stale and confirmed(p) for p in pages):
                    db.application_mark_applied(user_id, j["id"], via)
                    done.add(j["id"])
                    print(f"  applied: {j['company']} - {j['title']}")
                elif all(p.is_closed() for p in pages):
                    closed.add(j["id"])
            time.sleep(3)
        ctx.close()
    print(f"\n{len(done)} of {len(tabs)} confirmed and recorded. The rest stay in the queue.")


def follow(page, pages):
    """Watch a job's tab and any tab opened from it (an Apply link on a company site)."""
    pages.append(page)
    page.on("popup", lambda popup: follow(popup, pages))


def left_open(ctx, before, watched, job):
    """The tab to leave for a job that could not be filled, or None if the browser is gone."""
    new = [p for p in ctx.pages if p not in before and p not in watched and not p.is_closed()]
    if new and new[-1].url.startswith(("http", "chrome-error")):
        return new[-1]
    try:
        page = new[-1] if new else ctx.new_page()
    except Exception:
        return None
    try:
        page.goto(job["url"], wait_until="domcontentloaded", timeout=45000)
    except Exception:
        pass                                             # the empty tab still stands for the job
    return page


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--user", help="email of the user (default: the admin)")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--min-score", type=int, default=60)
    ap.add_argument("--submit", action="store_true", help="press Submit when every required field is filled")
    ap.add_argument("--jobs", help="comma-separated job ids to apply to (max 10)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--wait", type=int, default=480, help="minutes to wait for confirmations")
    a = ap.parse_args()
    user = db.users_get(a.user) if a.user else next(u for u in db.users_all() if u["role"] == "admin")
    run(user["id"], a.limit, a.min_score, a.submit, a.dry_run, a.wait,
        [int(x) for x in a.jobs.split(",") if x.strip()] if a.jobs else None)
