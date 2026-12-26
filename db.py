"""State for the job application system. Multi-user, SQLite, no ORM, no JSON
columns -- see schema.sql for the tables and the flow they encode.

Two rules every function here follows:
    - one statement that must be atomic is one statement (the queue claim is a
      single conditional UPDATE, never a read-then-write);
    - anything touching more than one table runs inside tx(), so a reader
      never sees a half-written result (an analysis marked done without its
      requirements).

Everything private is keyed by user_id, never by email. The user's master
document is not here: it is a JSON file per user (master.py). `jobs` is the one
shared table: public listings, one row per posting.
"""

import contextlib
import hashlib
import os
import re
import sqlite3
import time

import ats
import companies

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("JOBSEARCH_DATA") or os.path.join(ROOT, "data")
DB_PATH = os.environ.get("JOBSEARCH_DB") or os.path.join(DATA_DIR, "app.db")
SCHEMA_PATH = os.path.join(ROOT, "schema.sql")
MAX_ATTEMPTS = 3

# Seeds the first admin so a fresh database is never locked out of its own
# app. Same env var the login gate has always used.
ADMIN_EMAIL = (os.environ.get("ALLOWED_LOGIN_EMAIL") or "admin@local").lower()

_ready = False


def _init(con):
    global _ready
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    _allow_linkedin_source(con)
    with open(SCHEMA_PATH) as f:
        con.executescript(f.read())
    con.execute("INSERT OR IGNORE INTO users (email, role, added_ts) VALUES (?, 'admin', ?)",
                (ADMIN_EMAIL, time.time()))
    _ready = True


def _allow_linkedin_source(con):
    """A database made before LinkedIn support has a CHECK on jobs.source that rejects
    'linkedin', and SQLite cannot alter a CHECK. Relaxing one is the documented case where
    editing the stored table definition is safe: no row changes, only a wider list."""
    row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
    if row is None or "'linkedin'" in row["sql"]:
        return
    old = "'ashby', 'manual'"
    if old not in row["sql"]:
        return
    version = con.execute("PRAGMA schema_version").fetchone()[0]
    con.execute("PRAGMA writable_schema = ON")
    con.execute("UPDATE sqlite_master SET sql = REPLACE(sql, ?, ?) WHERE type='table' AND name='jobs'",
                (old, "'ashby', 'linkedin', 'manual'"))
    con.execute(f"PRAGMA schema_version = {version + 1}")
    con.execute("PRAGMA writable_schema = OFF")


def connect():
    """Autocommit connection (isolation_level=None): a bare execute() is its
    own transaction, and multi-statement work opts in via tx(). Foreign keys
    are per-connection in SQLite, so they're switched on here every time."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=5, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    # The same classifiers ats.py already has, callable from SQL so the
    # Postings filter runs in the WHERE clause instead of a Python loop.
    con.create_function("IS_TARGET_TITLE", 1, lambda title: 1 if ats.is_target_title(title or "") else 0)
    con.create_function("HAS_TAG", 3, lambda company, source, tag: 1 if tag in companies.tags_for(company, source) else 0)
    con.create_function("SENIORITY_TIER", 1, lambda title: ats.title_seniority_tier(title or ""))
    if not _ready:
        _init(con)
    return con


@contextlib.contextmanager
def tx():
    """BEGIN IMMEDIATE ... COMMIT, rolled back if the body raises."""
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
        except BaseException:
            con.execute("ROLLBACK")
            raise
        con.execute("COMMIT")
    finally:
        con.close()


def _all(sql, *params):
    con = connect()
    try:
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    finally:
        con.close()


def _one(sql, *params):
    rows = _all(sql, *params)
    return rows[0] if rows else None


def _run(sql, *params):
    """One autocommit statement. Returns rowcount."""
    con = connect()
    try:
        return con.execute(sql, params).rowcount
    finally:
        con.close()


# ── users ───────────────────────────────────────────────────────────────
def users_all():
    return _all("SELECT * FROM users ORDER BY role, added_ts")


def users_get(email):
    return _one("SELECT * FROM users WHERE email = ?", (email or "").strip().lower())


def users_add(email):
    """Whitelist one email. Re-adding is a no-op. Never grants admin."""
    _run("INSERT INTO users (email, added_ts) VALUES (?, ?) ON CONFLICT(email) DO NOTHING",
         email.strip().lower(), time.time())
    return users_get(email)


def users_remove(email):
    """Deletes the user and, by cascade, everything they own. Admins can't be removed."""
    _run("DELETE FROM users WHERE email = ? AND role != 'admin'", email.strip().lower())


# ── telegram ────────────────────────────────────────────────────────────
def telegram_config_get(user_id):
    return _one("SELECT * FROM telegram_config WHERE user_id = ?", user_id)


def telegram_config_set(user_id, bot_token, chat_id):
    _run("INSERT INTO telegram_config (user_id, bot_token, chat_id, updated_ts) VALUES (?,?,?,?) "
         "ON CONFLICT(user_id) DO UPDATE SET bot_token=excluded.bot_token, "
         "chat_id=excluded.chat_id, updated_ts=excluded.updated_ts",
         user_id, bot_token, chat_id, time.time())


# ── jobs (shared) ───────────────────────────────────────────────────────
def manual_external_id(company, title, text):
    """A manual job has no ATS id, so its identity is its content: pasting the
    same posting twice lands on the same (company, external_id) row."""
    norm = re.sub(r"\s+", " ", f"{company}|{title}|{text}".strip().lower())
    return hashlib.sha256(norm.encode()).hexdigest()[:16]


def jobs_add(source, external_id, company, title, url, description_raw, location="", posted_ts=None):
    """Returns (job_id, is_new). A posting seen before only has last_seen_ts
    bumped (and location filled in if it was blank) -- nothing is inserted."""
    now = time.time()
    with tx() as con:
        cur = con.execute(
            "INSERT INTO jobs (source, external_id, company, title, url, description_raw, location, "
            "posted_ts, first_seen_ts, last_seen_ts) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(company, external_id) DO NOTHING",
            (source, external_id, company, title, url, description_raw, location, posted_ts, now, now))
        if cur.rowcount:
            return cur.lastrowid, True
        con.execute("UPDATE jobs SET last_seen_ts = ?, location = CASE WHEN location = '' THEN ? ELSE location END "
                    "WHERE company = ? AND external_id = ?", (now, location, company, external_id))
        row = con.execute("SELECT id FROM jobs WHERE company = ? AND external_id = ?",
                          (company, external_id)).fetchone()
        return row["id"], False


def jobs_get(job_id):
    return _one("SELECT * FROM jobs WHERE id = ?", job_id)


_LIST_COLS = ("j.id, j.source, j.company, j.title, j.url, j.location, j.posted_ts, j.first_seen_ts, "
              "j.last_seen_ts, a.status, a.score, a.reason, a.attempts, a.error_kind, a.error_msg, "
              "a.started_ts, a.finished_ts")


# k is another listing of the same opening as j.
_TWIN = ("LOWER(k.company) = LOWER(j.company) AND k.id != j.id AND LOWER(TRIM(k.title)) = LOWER(TRIM(j.title)) "
         "AND (k.source = 'linkedin' OR j.source = 'linkedin' OR (LOWER(k.location) = LOWER(j.location) "
         "AND k.description_raw = j.description_raw AND LENGTH(j.description_raw) > 200))")


def jobs_twins(job_ids):
    """{job_id: ids of the other listings of that opening}, for those that have any."""
    ids, out = list(job_ids), {}
    if ids:
        for r in _all(f"SELECT j.id, k.id AS twin FROM jobs j JOIN jobs k ON {_TWIN} "
                      f"WHERE j.id IN ({','.join('?' * len(ids))})", *ids):
            out.setdefault(r["id"], set()).add(r["twin"])
    return out


def _job_filter(user_id, status=None, eng_only=True, level_tiers=None, min_score=None, q_text="",
                company="", source="", since_ts=None, exclude_applied=True, dedup=False):
    """FROM/WHERE for the Postings list, joined to THIS user's analysis row.
    status 'none' means no analysis row at all. A manual job always passes the
    engineering-title filter -- a job added by hand is wanted by definition."""
    where, params = ["1=1"], [user_id]
    if status == "none":
        where.append("a.status IS NULL")
    elif status:
        where.append("a.status = ?")
        params.append(status)
    if eng_only:
        where.append("(j.source = 'manual' OR IS_TARGET_TITLE(j.title) = 1)")
    if level_tiers:
        where.append(f"SENIORITY_TIER(j.title) IN ({','.join('?' * len(level_tiers))})")
        params.extend(level_tiers)
    if min_score is not None:
        # An unscored posting always passes -- "score >= ?" alone would drop
        # every one of them, since NULL compares false.
        where.append("(a.score IS NULL OR a.score >= ?)")
        params.append(float(min_score))
    if q_text:
        where.append("(LOWER(j.company) LIKE ? OR LOWER(j.title) LIKE ?)")
        params.extend([f"%{q_text}%"] * 2)
    if company:
        where.append("LOWER(j.company) = ?")
        params.append(company)
    if source == "manual":
        where.append("j.source = 'manual'")
    elif source == "auto":
        where.append("j.source != 'manual'")
    elif source:
        where.append("HAS_TAG(j.company, j.source, ?) = 1")
        params.append(source)
    if since_ts is not None:
        where.append("j.first_seen_ts >= ?")
        params.append(since_ts)
    if exclude_applied:
        where.append("NOT EXISTS (SELECT 1 FROM application p WHERE p.user_id = ? AND p.job_id = j.id)")
        params.append(user_id)
    if dedup and not status:      # a status filter asks about particular records
        # The same opening can arrive twice (LinkedIn and the company's board,
        # or a board listing it twice with the same text). Show one: the board's copy over
        # LinkedIn's, then the one that already has documents, then the oldest.
        # LinkedIn words locations differently, so it matches on company+title.
        where.append(f"NOT EXISTS (SELECT 1 FROM jobs k LEFT JOIN analysis b ON b.job_id = k.id AND b.user_id = ? "
                     f"WHERE {_TWIN} AND (k.source = 'linkedin', COALESCE(b.status, '') != 'done', k.id) "
                     f"< (j.source = 'linkedin', COALESCE(a.status, '') != 'done', j.id))")
        params.append(user_id)
        if exclude_applied:     # applied to one copy means applied to the opening
            where.append(f"NOT EXISTS (SELECT 1 FROM jobs k JOIN application p ON p.job_id = k.id AND p.user_id = ? "
                         f"WHERE {_TWIN})")
            params.append(user_id)
    return "FROM jobs j LEFT JOIN analysis a ON a.job_id = j.id AND a.user_id = ? WHERE " + " AND ".join(where), params


def jobs_page(user_id, page=1, per_page=10, **filters):
    """(total_matched, total_unfiltered, rows) for one page, newest first."""
    frm, params = _job_filter(user_id, **filters)
    total = _one(f"SELECT COUNT(*) AS n {frm}", *params)["n"]
    rows = _all(f"SELECT {_LIST_COLS} {frm} ORDER BY j.first_seen_ts DESC, a.score DESC NULLS LAST, j.id DESC "
                "LIMIT ? OFFSET ?", *params, per_page, (page - 1) * per_page)
    return total, _one("SELECT COUNT(*) AS n FROM jobs")["n"], rows


def jobs_companies(user_id, **filters):
    """One row per company over the same filter: posting count, best score,
    and the title that earned it."""
    frm, params = _job_filter(user_id, **filters)
    return _all(
        f"SELECT j.company, COUNT(*) AS count, MAX(a.score) AS best_score, "
        f"(SELECT j2.title FROM jobs j2 JOIN analysis a2 ON a2.job_id = j2.id AND a2.user_id = ? "
        f" WHERE j2.company = j.company ORDER BY a2.score DESC NULLS LAST LIMIT 1) AS best_title "
        f"{frm} GROUP BY j.company ORDER BY best_score DESC NULLS LAST, j.company", user_id, *params)


# ── analysis: the queue's source of truth ───────────────────────────────
def analysis_ensure(user_id, job_id):
    """Make sure this user has a work item for this job. Never touches an
    existing one -- the (user_id, job_id) key is the whole dedup."""
    return _run("INSERT INTO analysis (user_id, job_id, created_ts) VALUES (?,?,?) ON CONFLICT DO NOTHING",
                user_id, job_id, time.time())


def analysis_enqueue_missing(users=None):
    """For each user (default: all), a pending analysis row for every fetched
    posting they don't have one for yet. Nothing is filtered here: the fetch
    only stores postings worth a resume. Idempotent -- run it after every
    fetch. Manual jobs are skipped; whoever added one enqueues it explicitly.
    Returns how many rows were created."""
    created = 0
    for user in (users if users is not None else users_all()):
        with tx() as con:
            cur = con.execute(
                "INSERT INTO analysis (user_id, job_id, created_ts) "
                "SELECT ?, j.id, ? FROM jobs j WHERE j.source != 'manual' AND NOT EXISTS "
                "(SELECT 1 FROM analysis a WHERE a.user_id = ? AND a.job_id = j.id) ORDER BY j.first_seen_ts",
                (user["id"], time.time(), user["id"]))
            created += cur.rowcount
    return created


def analysis_pending(limit=200):
    """Rows the poller may claim: pending or retry, manual jobs first, then
    newest first."""
    return _all(
        "SELECT a.user_id, a.job_id, (j.source = 'manual') AS manual FROM analysis a JOIN jobs j ON j.id = a.job_id "
        "WHERE a.status IN ('pending', 'retry') AND a.attempts < ? "
        "ORDER BY manual DESC, j.first_seen_ts DESC LIMIT ?", MAX_ATTEMPTS, limit)


def analysis_unscored(user_ids, skip=()):
    """The newest pending, never-scored job of any of these users as
    {user_id, job_id}, or None. skip: (user_id, job_id) pairs to pass over."""
    if not user_ids:
        return None
    rows = _all(
        "SELECT a.user_id, a.job_id FROM analysis a JOIN jobs j ON j.id = a.job_id JOIN users u ON u.id = a.user_id "
        f"WHERE a.status = 'pending' AND a.score IS NULL AND a.user_id IN ({','.join('?' * len(user_ids))}) "
        "AND TRIM(j.description_raw) != '' ORDER BY j.first_seen_ts DESC, j.id DESC, u.role LIMIT ?",
        *user_ids, len(skip) + 1)
    return next((r for r in rows if (r["user_id"], r["job_id"]) not in skip), None)


def analysis_set_score(user_id, job_id, score, reason, provider, requirements):
    """A score with no resume: the row stays pending. Writes nothing (returns
    False) if the row was claimed, cleared or scored in the meantime."""
    with tx() as con:
        cur = con.execute("UPDATE analysis SET score = ?, reason = ?, provider = ? "
                          "WHERE user_id = ? AND job_id = ? AND status = 'pending' AND score IS NULL",
                          (score, reason, provider, user_id, job_id))
        if cur.rowcount != 1:
            return False
        _put_requirements(con, user_id, job_id, requirements)
    return True


def _put_requirements(con, user_id, job_id, requirements):
    con.execute("DELETE FROM analysis_requirement WHERE user_id = ? AND job_id = ?", (user_id, job_id))
    con.executemany(
        "INSERT INTO analysis_requirement (user_id, job_id, pos, requirement, importance, presence, depth, "
        "evidence_point_id, weight, earned) VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(user_id, job_id, i, r["requirement"], r["importance"], r["presence"], r["depth"],
          r.get("evidence_point_id"), r["weight"], r["earned"]) for i, r in enumerate(requirements)])


def analysis_claim(user_id, job_id):
    """pending|retry -> in_process, counting the attempt. One conditional
    UPDATE, so of any number of claimers exactly one gets True."""
    return _run("UPDATE analysis SET status = 'in_process', attempts = attempts + 1, queued_ts = ? "
                "WHERE user_id = ? AND job_id = ? AND status IN ('pending', 'retry') AND attempts < ?",
                time.time(), user_id, job_id, MAX_ATTEMPTS) == 1


def analysis_start(user_id, job_id):
    _run("UPDATE analysis SET started_ts = ? WHERE user_id = ? AND job_id = ?", time.time(), user_id, job_id)


def analysis_attempt(user_id, job_id):
    row = _one("SELECT attempts FROM analysis WHERE user_id = ? AND job_id = ?", user_id, job_id)
    return row["attempts"] if row else 0


def analysis_step_add(user_id, job_id, attempt, step, started_ts, duration_ms, ok, provider=None,
                      usage=None, error=None):
    """One pipeline step's timing and token usage. Written as each step ends,
    so a failed attempt still leaves its metrics behind."""
    u = usage or {}
    _run("INSERT OR REPLACE INTO analysis_step (user_id, job_id, attempt, step, started_ts, duration_ms, "
         "provider, prompt_tokens, completion_tokens, reasoning_tokens, cached_tokens, ok, error) "
         "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
         user_id, job_id, attempt, step, started_ts, duration_ms, provider, u.get("prompt_tokens"),
         u.get("completion_tokens"), u.get("reasoning_tokens"), u.get("cached_tokens"), 1 if ok else 0, error)


def analysis_complete(user_id, job_id, score, reason, provider, resume_path, cover_path,
                      requirements, gaps, projects, items):
    """in_process -> done together with every detail row, in one transaction.
    Raises (and writes nothing) if the row is no longer in_process."""
    with tx() as con:
        for t in ("analysis_gap", "analysis_project", "analysis_item"):
            con.execute(f"DELETE FROM {t} WHERE user_id = ? AND job_id = ?", (user_id, job_id))
        _put_requirements(con, user_id, job_id, requirements)
        con.executemany("INSERT INTO analysis_gap (user_id, job_id, pos, gap, why, example) VALUES (?,?,?,?,?,?)",
                        [(user_id, job_id, i, g["gap"], g.get("why", ""), g.get("example", ""))
                         for i, g in enumerate(gaps)])
        con.executemany("INSERT INTO analysis_project (user_id, job_id, point_id, name, worth_including, reason) "
                        "VALUES (?,?,?,?,?,?)",
                        [(user_id, job_id, p["point_id"], p["name"], 1 if p["worth_including"] else 0,
                          p.get("reason", "")) for p in projects])
        con.executemany("INSERT INTO analysis_item (user_id, job_id, pos, point_id, kind, text) VALUES (?,?,?,?,?,?)",
                        [(user_id, job_id, i, it["point_id"], it["kind"], it["text"]) for i, it in enumerate(items)])
        cur = con.execute(
            "UPDATE analysis SET status = 'done', score = ?, reason = ?, provider = ?, resume_path = ?, "
            "cover_path = ?, finished_ts = ?, error_kind = NULL, error_msg = NULL "
            "WHERE user_id = ? AND job_id = ? AND status = 'in_process'",
            (score, reason, provider, resume_path, cover_path, time.time(), user_id, job_id))
        if cur.rowcount != 1:
            raise RuntimeError("analysis is no longer in_process; nothing was saved")


def analysis_fail(user_id, job_id, kind, msg, permanent=False):
    """in_process -> retry, or -> failed once the attempts are used up (or
    immediately for a permanent error that retrying can't fix). Returns the
    status it landed on."""
    now = time.time()
    with tx() as con:
        row = con.execute("SELECT attempts FROM analysis WHERE user_id = ? AND job_id = ? AND status = 'in_process'",
                          (user_id, job_id)).fetchone()
        if row is None:
            return None
        final = permanent or row["attempts"] >= MAX_ATTEMPTS
        status = "failed" if final else "retry"
        con.execute("UPDATE analysis SET status = ?, error_kind = ?, error_msg = ?, finished_ts = ? "
                    "WHERE user_id = ? AND job_id = ?",
                    (status, kind, msg[:500], now if final else None, user_id, job_id))
    return status


def analysis_reset_interrupted():
    """Startup, single process: whatever was in_process died with the previous
    one. Back to retry, or failed if that was its last attempt. Returns count."""
    now = time.time()
    with tx() as con:
        con.execute("UPDATE analysis SET status = 'failed', error_kind = 'interrupted', "
                    "error_msg = 'server restarted mid-run', finished_ts = ? "
                    "WHERE status = 'in_process' AND attempts >= ?", (now, MAX_ATTEMPTS))
        return con.execute("UPDATE analysis SET status = 'retry' WHERE status = 'in_process'").rowcount


def _reset(con, user_id, job_id, status):
    """Wipe one analysis back to a blank row with this status. Returns
    (ok, old_folder_paths). Refuses while a worker has it."""
    row = con.execute("SELECT status, resume_path, cover_path FROM analysis WHERE user_id = ? AND job_id = ?",
                      (user_id, job_id)).fetchone()
    if row and row["status"] == "in_process":
        return False, []
    old = [p for p in (row["resume_path"], row["cover_path"]) if p] if row else []
    for t in ("analysis_requirement", "analysis_gap", "analysis_project", "analysis_item", "analysis_step"):
        con.execute(f"DELETE FROM {t} WHERE user_id = ? AND job_id = ?", (user_id, job_id))
    con.execute(
        "INSERT INTO analysis (user_id, job_id, status, created_ts) VALUES (?,?,?,?) "
        "ON CONFLICT(user_id, job_id) DO UPDATE SET status = excluded.status, created_ts = excluded.created_ts, "
        "attempts = 0, error_kind = NULL, error_msg = NULL, queued_ts = NULL, started_ts = NULL, "
        "finished_ts = NULL, score = NULL, reason = NULL, provider = NULL, resume_path = NULL, cover_path = NULL",
        (user_id, job_id, status, time.time()))
    return True, old


def analysis_regenerate(user_id, job_id):
    """Back to pending with all results dropped. (ok, old_files) -- the caller
    deletes the files after this commits."""
    with tx() as con:
        return _reset(con, user_id, job_id, "pending")


def analysis_clear(user_id, job_id):
    """Drop results and files but don't queue anything: status 'cleared'."""
    with tx() as con:
        return _reset(con, user_id, job_id, "cleared")


def analysis_get(user_id, job_id):
    """The analysis row with its requirements, gaps, projects and steps, or None."""
    a = _one("SELECT * FROM analysis WHERE user_id = ? AND job_id = ?", user_id, job_id)
    if a is None:
        return None
    key = (user_id, job_id)
    a["requirements"] = _all("SELECT * FROM analysis_requirement WHERE user_id = ? AND job_id = ? ORDER BY pos", *key)
    a["gaps"] = _all("SELECT gap, why, example FROM analysis_gap WHERE user_id = ? AND job_id = ? ORDER BY pos", *key)
    a["projects"] = _all("SELECT point_id, name, worth_including, reason FROM analysis_project "
                         "WHERE user_id = ? AND job_id = ?", *key)
    a["steps"] = _all("SELECT * FROM analysis_step WHERE user_id = ? AND job_id = ? ORDER BY attempt, started_ts", *key)
    return a


def analysis_done_count(user_id):
    return _one("SELECT COUNT(*) AS n FROM analysis WHERE user_id = ? AND status = 'done'", user_id)["n"]


def analysis_gaps(user_id):
    """Every (job_id, gap) this user has, for clustering."""
    return _all("SELECT job_id, gap FROM analysis_gap WHERE user_id = ? AND gap != '' ORDER BY job_id, pos", user_id)


def gap_clusters_set(user_id, clusters):
    """Replace this user's clusters: [{label, job_ids}]. All or nothing."""
    now = time.time()
    with tx() as con:
        con.execute("DELETE FROM gap_cluster WHERE user_id = ?", (user_id,))
        for c in clusters:
            cid = con.execute("INSERT INTO gap_cluster (user_id, label, computed_ts) VALUES (?,?,?)",
                              (user_id, c["label"], now)).lastrowid
            con.executemany("INSERT INTO gap_cluster_job (cluster_id, job_id) VALUES (?,?) ON CONFLICT DO NOTHING",
                            [(cid, j) for j in c["job_ids"]])


def gap_clusters_get(user_id):
    """{clusters: [{label, count, job_ids}], computed_ts}, or None if never computed."""
    rows = _all("SELECT c.id, c.label, c.computed_ts, j.job_id FROM gap_cluster c "
                "LEFT JOIN gap_cluster_job j ON j.cluster_id = c.id WHERE c.user_id = ? ORDER BY c.id", user_id)
    if not rows:
        return None
    by_id = {}
    for r in rows:
        c = by_id.setdefault(r["id"], {"label": r["label"], "job_ids": []})
        if r["job_id"] is not None:
            c["job_ids"].append(r["job_id"])
    clusters = [{**c, "count": len(c["job_ids"])} for c in by_id.values()]
    return {"clusters": sorted(clusters, key=lambda c: -c["count"]), "computed_ts": rows[0]["computed_ts"]}


# ── applications: the user's own funnel ─────────────────────────────────
def application_mark_applied(user_id, job_id, applied_via="other", referral_name="", referral_note=""):
    """Idempotent: marking the same job twice returns the first application's
    id instead of creating a second."""
    now = time.time()
    with tx() as con:
        cur = con.execute(
            "INSERT INTO application (user_id, job_id, applied_via, applied_ts, referral_name, referral_note) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(user_id, job_id) DO NOTHING",
            (user_id, job_id, applied_via, now, referral_name, referral_note))
        if cur.rowcount:
            con.execute("INSERT INTO application_event (application_id, seq, ts, status, note) VALUES (?,1,?,?,?)",
                        (cur.lastrowid, now, "applied", f"via {applied_via}"))
            return cur.lastrowid
        return con.execute("SELECT id FROM application WHERE user_id = ? AND job_id = ?",
                           (user_id, job_id)).fetchone()["id"]


def application_add_event(user_id, app_id, status, note=""):
    """Append a funnel stage and make it the current status. Raises if the
    application isn't this user's."""
    with tx() as con:
        if con.execute("SELECT 1 FROM application WHERE id = ? AND user_id = ?", (app_id, user_id)).fetchone() is None:
            raise ValueError(f"no application with id={app_id} for this user")
        con.execute("INSERT INTO application_event (application_id, seq, ts, status, note) "
                    "VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM application_event WHERE application_id = ?), ?, ?, ?)",
                    (app_id, app_id, time.time(), status, note))
        con.execute("UPDATE application SET status = ? WHERE id = ?", (status, app_id))


def application_all(user_id):
    """This user's applications, newest first, each with its events and
    whether generated files exist for the job."""
    apps = _all(
        "SELECT p.*, j.company, j.title, a.score, (a.status = 'done') AS has_files FROM application p "
        "JOIN jobs j ON j.id = p.job_id LEFT JOIN analysis a ON a.job_id = p.job_id AND a.user_id = p.user_id "
        "WHERE p.user_id = ? ORDER BY p.applied_ts DESC", user_id)
    events = _all("SELECT e.* FROM application_event e JOIN application p ON p.id = e.application_id "
                  "WHERE p.user_id = ? ORDER BY e.application_id, e.seq", user_id)
    for a in apps:
        a["events"] = [e for e in events if e["application_id"] == a["id"]]
    return apps


# ── LinkedIn: people who mention hiring, and the outreach drafts for them ──
OUTREACH_STATUSES = ("draft", "opened", "sent", "skipped")


def contact_add(company, name, profile_url, headline="", post_url="", post_text=""):
    """Idempotent on (company, profile_url); returns the contact id."""
    with tx() as con:
        con.execute("INSERT INTO contact (company, name, headline, profile_url, post_url, post_text, found_ts) "
                    "VALUES (?,?,?,?,?,?,?) ON CONFLICT(company, profile_url) DO UPDATE SET "
                    "post_url = CASE WHEN excluded.post_text != '' THEN excluded.post_url ELSE post_url END, "
                    "post_text = CASE WHEN excluded.post_text != '' THEN excluded.post_text ELSE post_text END",
                    (company, name, headline, profile_url, post_url, post_text, time.time()))
        return con.execute("SELECT id FROM contact WHERE company = ? AND profile_url = ?",
                           (company, profile_url)).fetchone()["id"]


def outreach_ensure(user_id, job_id, contact_id, note, message):
    """Creates the draft once; a later find never overwrites text the user edited."""
    return _run("INSERT OR IGNORE INTO outreach (user_id, job_id, contact_id, note, message, created_ts) "
                "VALUES (?,?,?,?,?,?)", user_id, job_id, contact_id, note, message, time.time())


def outreach_list(user_id, job_ids=None):
    sql = ("SELECT o.*, c.name, c.headline, c.profile_url, c.post_url, c.post_text, j.company, j.title "
           "FROM outreach o JOIN contact c ON c.id = o.contact_id JOIN jobs j ON j.id = o.job_id "
           "WHERE o.user_id = ?")
    params = [user_id]
    if job_ids:
        sql += f" AND o.job_id IN ({','.join('?' * len(job_ids))})"
        params += list(job_ids)
    return _all(sql + " ORDER BY j.company, j.id, (c.post_text != '') DESC, c.name", *params)


def outreach_get(user_id, outreach_id):
    return _one("SELECT o.*, c.name, c.profile_url, j.company, j.title FROM outreach o "
                "JOIN contact c ON c.id = o.contact_id JOIN jobs j ON j.id = o.job_id "
                "WHERE o.id = ? AND o.user_id = ?", outreach_id, user_id)


def outreach_edit(user_id, outreach_id, note, message):
    return _run("UPDATE outreach SET note = ?, message = ? WHERE id = ? AND user_id = ?",
                note, message, outreach_id, user_id)


def outreach_set_status(user_id, outreach_id, status):
    if status not in OUTREACH_STATUSES:
        raise ValueError(f"status must be one of {OUTREACH_STATUSES}")
    return _run("UPDATE outreach SET status = ?, opened_ts = CASE WHEN ? = 'opened' THEN ? ELSE opened_ts END "
                "WHERE id = ? AND user_id = ?", status, status, time.time(), outreach_id, user_id)


def outreach_opened_since(user_id, since_ts):
    return _one("SELECT COUNT(*) AS n FROM outreach WHERE user_id = ? AND opened_ts >= ?", user_id, since_ts)["n"]
