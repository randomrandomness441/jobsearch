# Lupin

![Lupin demo: postings, scoring, tailored resume, applications, gaps](docs/lupin-demo.gif)

A personal job-application pipeline. It pulls postings from Greenhouse, Lever and
Ashby boards, keeps only the ones worth applying to, and for each one generates a
tailored resume and cover letter (PDF + DOCX) from a master document that only you
edit. Python standard library, SQLite and vanilla JS; the one third-party
dependency is `python-docx`.

## How it works

```
fetch (every 15 min) ──► jobs table ──► analysis row per (user, job): pending
                                              │
                         one sequential worker claims rows (manual before auto)
                                              ▼
                  score requirements ─► select evidence ─► draft resume + cover letter
                                              │
                         render docx ─► pdf (LibreOffice) ─► Telegram notification
```

- **Fetch-time filtering.** All validation happens when postings are fetched, once:
  location is remote / Bengaluru / Bangalore; the title must be software engineer
  (any level), backend engineer, data engineer, SDE 1-3, member of technical staff
  or MTS; manager/director/VP and intern/co-op/forward-deployed/applied-AI titles
  are dropped; postings older than 30 days are dropped. Years of experience in the
  description are ignored. See `ats.py` and `fetch_ats.py`.
- **One shared `jobs` table, one `analysis` row per (user, job).** Status goes
  `pending → in_process → done | failed`, with retry and clear. A unique constraint
  and an atomic conditional `UPDATE` claim mean a listing is never processed twice.
- **Strictly sequential worker.** A single thread fills an in-memory priority queue
  from the database (manual requests before automatic ones) and calls
  `pipeline.process_one` for each row; the manual path uses the same function.
  Limit of 4 minutes per listing, up to 3 attempts, failure reason (e.g. `timeout`)
  stored on the row, start/end times and metrics saved in the database.
- **Three LLM calls per posting:** score the requirements, select supporting points,
  draft the documents. A gaps view clusters the requirements you could not evidence.
- **Master document** is `data/master/<user_id>.json`, written only by you (Profile
  tab or by hand). No LLM ever touches it. Point ids are stable; analysis rows refer
  to them.
- **Files** live at `data/files/<user>/<company>/<posting_id>/`. Download links can
  be signed and expire after 7 days.
- **Login** is none in local mode (only an API key set, loopback only); otherwise
  Google OAuth with a signed session cookie. Logged-in users who are not
  on the allow-list are guests and can only browse shared postings.

## Applying

`apply.py` fills the application form for jobs that already have a resume and cover
letter, on Greenhouse, Lever and Ashby. It uses Playwright and no LLM, so a batch
costs no tokens. One-time setup: `pip install -r requirements.txt && playwright install chromium`.

```
python3 apply.py --dry-run             # which jobs it would do (highest score first, score >= 60)
python3 apply.py --limit 10            # opens a visible browser, fills 10 forms, YOU press Submit
python3 apply.py --limit 10 --submit   # also presses Submit when every required field is filled
```

- Name, email, phone, links, resume and cover letter come from your master document
  and the generated PDFs. Gender/race/veteran/disability dropdowns pick "decline".
- Anything else is left blank and printed, never invented. To pre-answer recurring
  questions, create `data/apply_answers.json`:
  `[{"match": "authori[sz]ed to work", "answer": "Yes"}, {"match": "notice period", "answer": "30 days"}]`
- A job is recorded as applied only after the page shows a confirmation, so forms you
  abandon stay in the queue. CAPTCHAs are not solved; that tab is left for you.
- It uses its own browser profile (`data/browser_profile`), not your Chrome, and does
  not touch LinkedIn (bot rules there can get the account restricted).
- Form markup changes. If a site stops filling, `fill_page` in `apply.py` is the one place to fix.

## LinkedIn, selecting jobs, and reaching out

Everything runs in a visible browser that you log in to yourself, one task at a time, from the web UI.

- **LinkedIn tab**: *Open LinkedIn to log in* (once), then *Scan for jobs*. New postings that pass the same
  title/location filter join the central Postings list (`source = linkedin`) and get a tailored resume like any other.
- **Postings tab**: tick up to 10 jobs, then **Apply to selected** (fills the forms; you press Submit unless you tick the
  box) or **Find people to reach out to**. LinkedIn jobs use Easy Apply or follow the Apply link to a Greenhouse/Lever/Ashby form.
- **Outreach tab**: one block per job, with the people who posted about hiring at that company, and an editable draft per
  person (200-character connection note, plus a longer message for existing connections). **Initiate** opens their profile
  with the draft typed in; you read it and press Send. Then *Mark sent*.

The same things from a terminal: `python3 linkedin.py login | jobs | people --jobs 1,2 | outreach --id 7`.

**Risk, plainly.** LinkedIn's terms forbid automation and scraping; accounts that burst through profiles get restricted.
So it works slowly and small: randomised pauses, 25 jobs per scan, 6 companies per people-search, 15 profiles a day,
a hard stop at any login wall or checkpoint, and nothing is ever sent by the program. Drafts come from templates filled
with your own profile, with no LLM, and they claim only what your profile says. LinkedIn changes its markup often; the
page-reading scripts (`EXTRACT_*` in `linkedin.py`) are the one place to fix when something stops matching.

## Layout

| File | Role |
| --- | --- |
| `schema.sql`, `db.py` | tables, transactions, queue claim, recovery of interrupted rows |
| `ats.py`, `fetch_ats.py`, `companies.py` | title/location classifiers, board fetchers, company list |
| `worker.py` | the single worker thread and the fetch thread |
| `linkedin.py`, `tasks.py` | LinkedIn job scan, people search, outreach drafts; one-at-a-time browser task runner |
| `apply.py` | fills (and optionally submits) Greenhouse/Lever/Ashby forms with Playwright |
| `pipeline.py`, `llm.py` | the three-step generation, time budget, retries, LLM client |
| `master.py` | per-user master document (JSON, atomic writes) |
| `resume_render.py`, `generate.py` | docx building and PDF conversion |
| `server.py`, `auth.py`, `links.py` | HTTP API, login, signed links |
| `static/` | the single-page UI |

## Running

Requirements: Python 3.10+, LibreOffice (`soffice`) for PDFs.

```
git clone https://github.com/randomrandomness441/jobsearch.git && cd jobsearch
pip install -r requirements.txt
export ZAI_API_KEY=...               # or ANTHROPIC_API_KEY=... -- the only thing you must set
python3 server.py                    # open http://localhost:8777
```

That runs in **local mode**: one user, no login, reachable only from your own
machine. Open the Profile tab, fill in your master document, then add a job or
press "Fetch new".

Optional extras:

```
export TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=...   # notify when a resume is ready
# Multi-user / hosted: Google login. Setting the client id turns local mode off.
export GOOGLE_OAUTH_CLIENT_ID=... GOOGLE_OAUTH_CLIENT_SECRET=...
export ALLOWED_LOGIN_EMAIL=you@example.com            # the admin
export SESSION_SECRET=...                             # signs session cookies
export HOST=0.0.0.0                                   # refused without Google login
```

Data goes to `data/` (override with `JOBSEARCH_DATA`). Nothing in it is committed.

## Tests

```
python3 run_tests.py          # everything
python3 run_tests.py --fast   # skips the ~40s real-PDF render test
```

The suites use a throwaway database and data directory, a fake LLM and a real HTTP
server on an ephemeral port. They check behavior, so removing a feature makes its
tests fail.

| Suite | What it pins down |
| --- | --- |
| `test_ats.py` | one generated test per title case: accepted, rejected, manager tier, location |
| `test_fetch.py` | what gets stored, what is skipped and counted, age limit, dedupe |
| `test_db.py` | state machine, claim atomicity, retries, restart recovery, cascades |
| `test_master.py` | validation, atomic writes, stable point ids |
| `test_worker.py` | priority order, refill, nothing processed twice |
| `test_linkedin.py` | drafts, hiring detection, outreach tables, DB migration, page readers on fixtures, Easy Apply walk, API limits |
| `test_apply.py` | field matching, answers file, queue selection, real browser filling local forms |
| `test_pipeline.py` | budget, retries, error kinds, real docx → pdf render |
| `test_server.py` | auth, guests, downloads and signed links, path containment, every route |
| `test_jobparse.js` | the paste-a-posting title/location guesser |
