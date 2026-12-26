"""LinkedIn, driven at human pace in a visible browser that you log in to yourself.

    python3 linkedin.py login                       # once: opens LinkedIn, you sign in (nothing is stored by us)
    python3 linkedin.py jobs --limit 25             # add new matching jobs to the central jobs table
    python3 linkedin.py people --jobs 12,15,40      # find up to 5 people to ask at those companies, draft messages
    python3 linkedin.py outreach --id 7             # open that person's profile with the draft typed in; YOU press Send

Why it is built this way. LinkedIn's terms forbid bots and scraping, and an account that bursts
through profiles or sends identical messages gets restricted. So: one visible browser with your
own login, short randomised pauses, small per-run and per-day caps, a hard stop the moment
LinkedIn shows a login wall or checkpoint, and nothing is ever sent by the program. It types the
draft; you read it and press Send. Use it for a handful of targeted people, not for volume.

LinkedIn changes its markup often. The page-reading code is isolated in the EXTRACT_* scripts
below so a broken selector is a one-place fix.
"""
import argparse
import os
import random
import re
import sys
import time
from urllib.parse import parse_qs, quote, urlencode, urlparse

import ats
import db
import master

PROFILE_DIR = os.path.join(db.DATA_DIR, "browser_profile")      # shared with apply.py: one login for both
MARKER = os.path.join(db.DATA_DIR, "linkedin_logged_in")
NOTE_LIMIT = 200                       # connection-request note length that works on every account type
MAX_OPENED_PER_DAY = 15                # profiles opened for outreach per day
MAX_COMPANIES_PER_RUN = 6
PEOPLE_PER_JOB = 5
MAX_PAGES_PER_KEYWORD = 8               # LinkedIn shows 25 results a page
DEFAULT_KEYWORDS = ["software engineer backend", "data engineer", "SDE 2"]
DEFAULT_LOCATION = "Bengaluru, Karnataka, India"


class Blocked(Exception):
    """LinkedIn put up a login wall or checkpoint. Stop at once; do not retry."""


# ── pure helpers (tested without a browser) ──────────────────────────────
_HIRING = re.compile(r"\b(we(?:'re| are) hiring|i(?:'m| am) hiring|is hiring|are hiring|now hiring|hiring (?:for|a|an|engineers?)|"
                     r"open (?:roles?|positions?)|join (?:my|our) team|looking for (?:an? )?(?:\w+ ){0,3}(?:engineer|developer)|"
                     r"dm me|send (?:me )?your (?:resume|cv)|drop your (?:resume|cv))\b", re.I)


def _company_tokens(company):
    name = re.sub(r"\b(inc|llc|ltd|labs|technologies|systems|software|corp)\b\.?", "", company, flags=re.I).strip()
    return {company.lower(), name.lower()} - {""}


def is_hiring_post(text, company):
    """A post counts if it names the company and says it is hiring."""
    low = (text or "").lower()
    return bool(_HIRING.search(text or "")) and any(t in low for t in _company_tokens(company))


_RECRUITER = re.compile(r"recruit|talent|\bhr\b|human resources|people (?:partner|operations)|hiring manager|"
                        r"engineering manager|(?:head|director|vp) of (?:engineering|data)|\bcto\b|founder", re.I)
_ENGINEER = re.compile(r"engineer|developer|\bsde\b|\bswe\b|architect", re.I)


def works_at(headline, company):
    """The headline names the company, other than as a past employer ("ex-Acme")."""
    text = (headline or "").lower()
    names = "|".join(re.escape(t) for t in sorted(_company_tokens(company), key=len, reverse=True))
    text = re.sub(rf"\b(?:ex|former(?:ly)?|previously)\b[\s@:-]*(?:at\s+)?(?:{names})(?!\w)", "", text)
    return bool(re.search(rf"(?<!\w)(?:{names})(?!\w)", text))


def rank_people(people, company):
    """Who to ask, best first: people with a hiring post, then recruiters and hiring managers,
    then engineers. The last two only if their headline names the company. One entry per profile."""
    best = {}
    for p in people:
        if p["text"] and is_hiring_post(p["text"], company):
            rank = 0
        else:
            p = {**p, "text": "", "post_url": ""}       # not a hiring post: the draft must not mention it
            if not works_at(p["headline"], company):
                continue
            if _RECRUITER.search(p["headline"]):
                rank = 1
            elif _ENGINEER.search(p["headline"]):
                rank = 2
            else:
                continue
        url = p["profile_url"]
        if url not in best or rank < best[url][0]:
            best[url] = (rank, p)
    return [p for _, p in sorted(best.values(), key=lambda x: x[0])]


def first_name(name):
    parts = re.sub(r"[^\w\s.'-]", " ", name or "").split()
    parts = [p for p in parts if p.lower().rstrip(".") not in ("dr", "mr", "ms", "mrs", "prof")]
    return parts[0] if parts else "there"


def age_hours(text):
    """'2 hours ago', 'Reposted 20 hours ago', '3 minutes ago', '1 week ago' -> hours, or None if unreadable."""
    m = re.search(r"(\d+)\s*(second|minute|hour|day|week|month)s?\s+ago", text or "", re.I)
    if not m:
        return None
    return int(m.group(1)) * {"second": 1 / 3600, "minute": 1 / 60, "hour": 1, "day": 24, "week": 168, "month": 720}[m.group(2).lower()]


def draft_messages(profile, job, contact):
    """(note, message): a short connection note (<= NOTE_LIMIT) and a longer direct message. Plain
    templates filled from your own profile, no LLM, and nothing in them that your profile doesn't say."""
    hi = f"Hi {first_name(contact['name'])}"
    title = profile.get("title", "").strip() or "software engineer"
    yrs = str(profile.get("years_experience", "")).strip()
    who = f"a {title} with {yrs} years of experience" if yrs else f"a {title}"
    role, company = job["title"], job["company"]
    saw = f"saw your post about hiring at {company}" if contact.get("post_text") else f"I'm reaching out about {company}"
    candidates = [
        f"{hi}, {saw}. I'm {who} interested in the {role} role. Happy to share my resume if useful.",
        f"{hi}, {saw}. I'm {who} interested in the {role} role. Would love a pointer.",
        f"{hi}, I'm interested in the {role} role at {company}. Happy to share my resume.",
        f"{hi}, I'm interested in the {role} role at {company}. Would love a quick pointer.",
    ]
    note = next((c for c in candidates if len(c) <= NOTE_LIMIT), candidates[-1][:NOTE_LIMIT].rsplit(" ", 1)[0])
    links = " ".join(f"{k}: {profile[k]}" for k in ("linkedin", "github", "portfolio") if profile.get(k))
    message = (f"{hi},\n\n{saw[0].upper() + saw[1:]}. I'm {who}, and I'm interested in the {role} role"
               f"{' (' + job['url'] + ')' if job.get('url') else ''}. "
               f"I'd be grateful if you could point me to the right person or let me know if there's anything "
               f"you'd suggest. I can send my resume and a short cover note.\n\n"
               f"{links}\n\nThanks,\n{profile.get('name', '')}").strip()
    return note, message


def draft_for(user_id, job, contact):
    return draft_messages(master.profile_all(user_id), job, contact)


# ── reading LinkedIn pages (the only code that knows LinkedIn's markup) ──
# LinkedIn's current job search hides class names and puts the job id at the end of each card's
# `componentkey` attribute ("...-4503667479"); older layouts link to /jobs/view/<id>. Read both.
EXTRACT_JOB_IDS = """() => [...new Set([
    ...[...document.querySelectorAll('[componentkey]')].map(e => (e.getAttribute('componentkey').match(/-(\\d{10})$/) || [])[1]),
    ...[...document.querySelectorAll('a[href*="/jobs/view/"]')].map(a => (a.href.match(/\\/jobs\\/view\\/(\\d+)/) || [])[1]),
    ...[...document.querySelectorAll('[data-occludable-job-id], [data-job-id]')].map(e => e.getAttribute('data-occludable-job-id') || e.getAttribute('data-job-id'))
  ].filter(Boolean))]"""

# One job's own page. Title and company come from the tab title ("Title | Company | LinkedIn"), which survives
# redesigns; location and age from the "Place · 2 hours ago · ..." line; the text from under "About the job".
EXTRACT_JOB = """() => {
  const clean = e => ((e && (e.innerText ?? e.textContent)) || '').trim().replace(/\\s+/g, ' ');
  const parts = document.title.split(' | ').map(x => x.trim());
  const h1 = clean(document.querySelector('h1'));
  const title = h1 || parts[0] || '';
  const company = (parts.length >= 3 ? parts[parts.length - 2] : '') || clean(document.querySelector('a[href*="/company/"]'));
  const isLine = e => /·/.test(e.innerText || '') && /\\b(ago|reposted)\\b/i.test(e.innerText || '') && (e.innerText || '').length < 220;
  // start at the title and climb until a block holds the "Place · 2 hours ago" line: that is the job's own
  // top card, not a "similar jobs" card further down the page
  let box = [...document.querySelectorAll('h1, p, h2, a, span')].find(e => clean(e) === title), line = null;
  for (let i = 0; box && !line && i < 6; i++, box = box.parentElement)
    line = [...box.querySelectorAll('p, span, div')].filter(isLine).sort((x, y) => x.innerText.length - y.innerText.length)[0];
  const bits = line ? clean(line).split('·').map(x => x.trim()).filter(x => x && x !== company) : [];
  const location = (bits[0] || '').replace(/\\s*\\((on-site|hybrid|remote)\\)\\s*$/i, '');
  const posted = bits.find(x => /\\bago\\b|reposted/i.test(x)) || '';
  const head = [...document.querySelectorAll('h2, h3')].find(h => /^about the job$/i.test(clean(h)));
  let description = '';
  if (head) {
    // the blocks after the heading, widening one level at a time until there is a real description
    let n = head, i = 0, text = '';
    while (n && i++ < 6) {
      const parts = [];
      for (let sib = n.nextElementSibling; sib; sib = sib.nextElementSibling) parts.push(sib.innerText || '');
      text = parts.join('\\n').trim();
      if (text.length >= 400) break;
      n = n.parentElement;
    }
    description = text;
  } else {
    const d = document.querySelector('#job-details, [class*="jobs-description"], article');
    description = d ? d.innerText.trim() : '';
  }
  const easy = [...document.querySelectorAll('button, a')].some(b => /^easy apply/i.test((b.innerText || '').trim()));
  return {title, company, location, posted, description, easy};
}"""

# Posts and people share one shape: a container holding an /in/ profile link.
EXTRACT_PEOPLE = """() => {
  const seen = new Set(), out = [];
  const boxes = document.querySelectorAll('[data-urn], .feed-shared-update-v2, [role="listitem"], li.reusable-search__result-container, li');
  boxes.forEach(box => {
    const a = box.querySelector('a[href*="/in/"]');
    if (!a) return;
    const url = a.href.split('?')[0];
    if (seen.has(url)) return;
    const clean = t => t.replace(/\\s*[•·].*$/s, '').replace(/^(.+?)\\s+\\1$/, '$1').trim();   // "Sam Lee Sam Lee • 2nd" -> "Sam Lee"
    const shown = a.querySelector('span[aria-hidden="true"]') || a;
    const lines = shown.innerText.split('\\n').map(clean).filter(s => s && !/^(1st|2nd|3rd)/.test(s));
    if (!lines.length) return;
    const post = box.querySelector('[class*="update-components-text"], [class*="feed-shared-text"], [class*="commentary"]');
    const postLink = box.querySelector('a[href*="/feed/update/"]');
    const headline = box.querySelector('[class*="actor__description"], [class*="entity-result__primary-subtitle"]');
    seen.add(url);
    out.push({name: lines[0], profile_url: url, headline: headline ? headline.innerText.trim().split('\\n')[0] : (lines[1] || ''),
              text: post ? post.innerText.trim() : '', post_url: postLink ? postLink.href.split('?')[0] : ''});
  });
  return out;
}"""


def recommended_url(show_all_href, hours, start=0):
    """The "Jobs where you're more likely to hear back" list (Premium), filtered by age. LinkedIn
    picks the keywords and area from your profile; they are read off that section's "Show all" link."""
    q = parse_qs(urlparse(show_all_href).query)
    params = {k: q[k][0] for k in ("keywords", "geoId") if k in q}
    params.update(origin="QUALIFICATION_LANDING", f_TPR=f"r{int(hours) * 3600}", start=start)
    return "https://www.linkedin.com/jobs/search-results/?" + urlencode(params, quote_via=quote)


FIND_SHOW_ALL = """() => {
  const a = [...document.querySelectorAll('a[href*="QUALIFICATION_LANDING"]')]
    .find(a => /show all/i.test(a.textContent));
  return a ? a.href : '';
}"""


def _show_all_href(page):
    _goto(page, "https://www.linkedin.com/jobs/")
    page.mouse.move(600, 500)
    for _ in range(8):                                           # the section loads as you scroll
        href = page.evaluate(FIND_SHOW_ALL)
        if href:
            return href
        page.mouse.wheel(0, 900)
        _pause(1, 2)
    raise SystemExit('Could not find "Jobs where you\'re more likely to hear back" on your LinkedIn Jobs page '
                     '(it needs Premium). Use the keyword search instead.')


# ── browser plumbing ─────────────────────────────────────────────────────
def _pause(lo=2.5, hi=6.0):
    time.sleep(random.uniform(lo, hi))


def _guard(page):
    """Raise Blocked on a login wall or checkpoint."""
    url = page.url
    if any(s in url for s in ("/checkpoint", "/authwall", "/login", "/uas/")):
        if os.path.exists(MARKER):
            os.remove(MARKER)
        raise Blocked(f"LinkedIn asked for a login or verification ({url.split('?')[0]}). "
                      "Run `python3 linkedin.py login`, solve anything it asks, and retry later.")


def _goto(page, url):
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    _guard(page)
    _pause(1.5, 3.5)


class Browser:
    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self.ctx = self._pw.chromium.launch_persistent_context(PROFILE_DIR, headless=False, viewport=None,
                                                               args=["--start-maximized"])
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        return self

    def __exit__(self, *a):
        self.ctx.close()
        self._pw.stop()


def login():
    with Browser() as b:
        b.page.goto("https://www.linkedin.com/login")
        print("Sign in in the browser window (including any verification). Waiting up to 10 minutes...")
        b.page.wait_for_url(re.compile(r"linkedin\.com/(feed|jobs|in/|mynetwork|messaging)"), timeout=600000)
        os.makedirs(db.DATA_DIR, exist_ok=True)
        open(MARKER, "w").close()
        print("Logged in. The session is kept in data/browser_profile.")


def logged_in():
    return os.path.exists(MARKER)


def _require_login():
    if not logged_in():
        raise SystemExit("Not logged in to LinkedIn yet: run `python3 linkedin.py login` first.")


# ── 1. jobs → the central jobs table ─────────────────────────────────────
def scan_jobs(user_id, keywords, location, limit=25, remote=False, hours=168, recommended=False):
    _require_login()
    added = skipped = 0
    with Browser() as b:
        looked = set()
        show_all = _show_all_href(b.page) if recommended else ""
        for kw in (["recommended"] if recommended else keywords):
            for start in range(0, 25 * MAX_PAGES_PER_KEYWORD, 25):
                if added >= limit:
                    break
                url = (recommended_url(show_all, hours, start) if recommended else
                       f"https://www.linkedin.com/jobs/search/?keywords={quote(kw)}&location={quote(location)}"
                       f"&f_TPR=r{int(hours) * 3600}&sortBy=DD&start={start}" + ("&f_WT=2" if remote else ""))
                _goto(b.page, url)
                for _ in range(3):                               # let the list lazy-load, like scrolling would
                    b.page.mouse.wheel(0, 1500)
                    _pause(1, 2)
                ids = [i for i in b.page.evaluate(EXTRACT_JOB_IDS) if i not in looked]
                print(f"'{kw}' from {start}: {len(ids)} new listings", flush=True)
                if not ids:
                    break                                        # past the last page
                looked.update(ids)
                for jid in ids:
                    if added >= limit:
                        break
                    if db._one("SELECT 1 AS x FROM jobs WHERE source = 'linkedin' AND external_id = ?", jid):
                        continue
                    _goto(b.page, f"https://www.linkedin.com/jobs/view/{jid}/")
                    j = b.page.evaluate(EXTRACT_JOB)
                    if not j["title"] or not j["company"]:
                        skipped += 1
                        continue
                    age = age_hours(j["posted"])
                    if not ats.is_wanted(j["title"], j["location"], j["description"]) or (age is not None and age > hours):
                        skipped += 1
                        continue
                    if db._one("SELECT 1 AS x FROM jobs WHERE LOWER(company) = LOWER(?) AND LOWER(title) = LOWER(?)",
                               j["company"], j["title"]):
                        skipped += 1                            # already have it, e.g. from the company's own board
                        print(f"  = already have {j['company']} - {j['title']}")
                        continue
                    db.jobs_add("linkedin", jid, j["company"], j["title"], f"https://www.linkedin.com/jobs/view/{jid}/",
                                j["description"], j["location"], None if age is None else time.time() - age * 3600)
                    added += 1
                    print(f"  + {j['company']} - {j['title']} ({j['location']}, {j['posted']}){'  [Easy Apply]' if j['easy'] else ''}")
                    _pause()
    db.analysis_enqueue_missing()
    print(f"\nadded {added} job(s), skipped {skipped} that did not match your title/location filter.")
    return added


# ── 2. people who mention hiring ─────────────────────────────────────────
def scan_people(user_id, job_ids):
    """Tops each job up to PEOPLE_PER_JOB people; anyone already listed for it is left as they are."""
    _require_login()
    by_company, have = {}, {}
    for j in filter(None, map(db.jobs_get, job_ids)):
        have[j["id"]] = {o["profile_url"] for o in db.outreach_list(user_id, [j["id"]])}
        if len(have[j["id"]]) < PEOPLE_PER_JOB:
            by_company.setdefault(j["company"], []).append(j)
    companies = list(by_company)[:MAX_COMPANIES_PER_RUN]
    if len(by_company) > len(companies):
        print(f"Capped at {MAX_COMPANIES_PER_RUN} companies per run; run again for the rest.")
    found = 0
    if companies:
        with Browser() as b:
            for company in companies:
                found += _people_at(b.page, user_id, company, by_company[company], have)
                _pause(4, 9)
    print(f"\n{found} people found. Open the Outreach tab to review the drafts.")
    return found


def _people_at(page, user_id, company, jobs, have):
    """Search hiring posts, then recruiters, then engineers, stopping once every job is full."""
    searches = [f"https://www.linkedin.com/search/results/content/?keywords={quote(f'hiring {company}')}"
                f"&datePosted=%22past-week%22&sortBy=%22date_posted%22"]
    searches += [f"https://www.linkedin.com/search/results/people/?keywords={quote(f'{company} {role}')}"
                 for role in ("recruiter", "engineer")]
    seen, ranked = [], []
    for i, url in enumerate(searches):
        if i:
            if all(sum(p["profile_url"] not in have[j["id"]] for p in ranked) >= PEOPLE_PER_JOB - len(have[j["id"]])
                   for j in jobs):
                break
            _pause()
        _goto(page, url)
        seen += page.evaluate(EXTRACT_PEOPLE)
        ranked = rank_people(seen, company)
    added = set()
    for j in jobs:
        fresh = [p for p in ranked if p["profile_url"] not in have[j["id"]]][:PEOPLE_PER_JOB - len(have[j["id"]])]
        for p in fresh:
            cid = db.contact_add(company, p["name"], p["profile_url"], p["headline"], p["post_url"], p["text"])
            note, msg = draft_for(user_id, j, {"name": p["name"], "post_text": p["text"]})
            db.outreach_ensure(user_id, j["id"], cid, note, msg)
            added.add(p["profile_url"])
    print(f"{company}: {len(added)} new people")
    return len(added)


# ── 3. initiate: open the compose box with the draft typed in; you press Send ──
def start_of_day():
    t = time.localtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def open_outreach(user_id, outreach_id, wait_minutes=10):
    _require_login()
    o = db.outreach_get(user_id, outreach_id)
    if not o:
        raise SystemExit(f"no outreach row {outreach_id}")
    if db.outreach_opened_since(user_id, start_of_day()) >= MAX_OPENED_PER_DAY:
        raise SystemExit(f"Daily limit reached ({MAX_OPENED_PER_DAY} profiles). Come back tomorrow; "
                         "slow, targeted outreach is what keeps the account safe.")
    with Browser() as b:
        page = b.page
        _goto(page, o["profile_url"])
        how = None
        message_btn = page.get_by_role("button", name=re.compile(r"^Message", re.I))
        connect_btn = page.get_by_role("button", name=re.compile(r"^Connect$|Invite .* to connect", re.I))
        if message_btn.count() and not connect_btn.count():                      # already connected
            message_btn.first.click()
            _pause(1.5, 3)
            box = page.locator("div.msg-form__contenteditable, [role=textbox][contenteditable=true]").first
            box.click()
            page.keyboard.insert_text(o["message"])
            how = "message"
        elif connect_btn.count() or _open_more_and_find_connect(page):
            (connect_btn.first if connect_btn.count() else page.get_by_role("menuitem", name=re.compile("Connect", re.I)).first).click()
            _pause(1, 2)
            page.get_by_role("button", name=re.compile("Add a note", re.I)).click()
            _pause(0.8, 1.5)
            page.locator("textarea").first.fill(o["note"])
            how = "connection note"
        if how is None:
            print("No Connect or Message button found (maybe Follow-only). Profile is open; reach out by hand.")
        else:
            db.outreach_set_status(user_id, outreach_id, "opened")
            print(f"Your {how} to {o['name']} is typed in. Read it, edit if you like, and press Send yourself.")
        print(f"Leaving the window open for {wait_minutes} min; close it when you are done.")
        try:
            page.wait_for_event("close", timeout=wait_minutes * 60000)
        except Exception:
            pass


def _open_more_and_find_connect(page):
    more = page.get_by_role("button", name=re.compile(r"^More", re.I))
    if not more.count():
        return False
    more.first.click()
    _pause(0.8, 1.5)
    return page.get_by_role("menuitem", name=re.compile("Connect", re.I)).count() > 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login")
    j = sub.add_parser("jobs")
    j.add_argument("--keywords", default=",".join(DEFAULT_KEYWORDS))
    j.add_argument("--location", default=DEFAULT_LOCATION)
    j.add_argument("--remote", action="store_true")
    j.add_argument("--recommended", action="store_true",
                   help="the Premium 'more likely to hear back' list instead of a keyword search")
    j.add_argument("--limit", type=int, default=25)
    j.add_argument("--hours", type=int, default=168, help="only jobs posted within this many hours (24 = last day)")
    pp = sub.add_parser("people")
    pp.add_argument("--jobs", required=True, help="comma-separated job ids")
    o = sub.add_parser("outreach")
    o.add_argument("--id", type=int, required=True)
    for p in (j, pp, o):
        p.add_argument("--user", help="email (default: the admin)")
    a = ap.parse_args()
    if a.cmd == "login":
        return login()
    user = db.users_get(a.user) if a.user else next(u for u in db.users_all() if u["role"] == "admin")
    try:
        if a.cmd == "jobs":
            scan_jobs(user["id"], [k.strip() for k in a.keywords.split(",") if k.strip()], a.location, a.limit, a.remote, a.hours, a.recommended)
        elif a.cmd == "people":
            scan_people(user["id"], [int(x) for x in a.jobs.split(",") if x.strip()])
        else:
            open_outreach(user["id"], a.id)
    except Blocked as e:
        print(f"STOPPED: {e}")
        sys.exit(2)


if __name__ == "__main__":
    main()
