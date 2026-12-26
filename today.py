"""The Today screen: two independent batches of five (apply, refer), best jobs
first, and their two writes (make resumes, skip).

A batch is sticky: it is stored in data/today_<user>.json and does not refill
until every job in it is applied to or skipped (for referrals: every person
found for it was asked or skipped, or the job was skipped). Forms are
filled by apply.py and people found by linkedin.py, through the server's
/api/apply and /api/outreach routes."""
import json
import os
import re
import threading

import apply as apply_mod
import db
import linkedin
import tasks
import worker

BATCH = 5
TRACKS = ("apply", "refer")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_lock = threading.RLock()          # the stored state is read, changed and written back


class Error(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


# ── stored state ────────────────────────────────────────────────────────
def _path(uid):
    return os.path.join(db.DATA_DIR, f"today_{uid}.json")


def _load(uid):
    try:
        with open(_path(uid)) as f:
            return json.load(f)
    except FileNotFoundError:
        return {t: {"batch": [], "skipped": []} for t in TRACKS}


def _save(uid, state):
    os.makedirs(db.DATA_DIR, exist_ok=True)
    with open(_path(uid) + ".tmp", "w") as f:
        json.dump(state, f)
    os.replace(_path(uid) + ".tmp", _path(uid))


# ── the two batches ─────────────────────────────────────────────────────
def _with_twins(job_ids):
    """The jobs plus every other listing of the same openings."""
    return set(job_ids).union(*db.jobs_twins(job_ids).values())


def _rows(uid, job_ids):
    if not job_ids:
        return []
    return db._all("SELECT j.id, j.company, j.title, j.url, a.status, a.score, a.reason FROM jobs j "
                   "LEFT JOIN analysis a ON a.job_id = j.id AND a.user_id = ? "
                   f"WHERE j.id IN ({','.join('?' * len(job_ids))})", uid, *job_ids)


def _by_score(rows):
    return sorted(rows, key=lambda r: (r["score"] is None, -(r["score"] or 0), r["id"]))


def _batch(uid, state, track):
    """The rows still open in this track's batch, refilling it only when none are."""
    done = "SELECT job_id FROM application WHERE user_id = ?" if track == "apply" else \
        "SELECT job_id FROM outreach WHERE user_id = ? GROUP BY job_id HAVING SUM(status IN ('draft', 'opened')) = 0"
    closed = _with_twins({r["job_id"] for r in db._all(done, uid)} | set(state[track]["skipped"]))
    left = _rows(uid, [i for i in state[track]["batch"] if i not in closed])
    if not left:
        picked, companies = [], set()
        every = db.jobs_page(uid, 1, 10 ** 9, eng_only=False, exclude_applied=False, dedup=True)[2]
        for r in _by_score(every):
            if r["id"] in closed or (track == "apply" and r["source"] not in apply_mod.APPLY_ATS):
                continue
            if track == "refer":
                if r["company"].lower() in companies:
                    continue
                companies.add(r["company"].lower())
            picked.append(r)
            if len(picked) == BATCH:
                break
        state[track]["batch"] = [r["id"] for r in picked]
        left = picked
    return _by_score(left)


def _open_batch(uid, track):
    with _lock:
        state = _load(uid)
        before = list(state[track]["batch"])
        rows = _batch(uid, state, track)
        if state[track]["batch"] != before:
            _save(uid, state)
        return rows


def _row(r):
    return {"job_id": r["id"], "company": r["company"], "title": r["title"], "url": r["url"], "score": r["score"]}


def _resume(status):
    if status == "done":
        return "ready"
    # pending and retry rows only move while automatic generation is on
    return "making" if status in (("in_process", "pending", "retry") if worker.autogen_on() else ("in_process",)) \
        else "none"


def _people(outreach):
    """A job's people, those with a hiring post first. Older data may hold more than the
    limit: then the ones still to ask are kept."""
    keep = sorted(outreach, key=lambda o: (o["status"] not in ("draft", "opened"), o["id"]))[:linkedin.PEOPLE_PER_JOB]
    out = []
    for o in sorted(keep, key=lambda o: (not o["post_text"], o["id"])):
        email = EMAIL.search(o["post_text"] or "")
        out.append({"outreach_id": o["id"], "name": o["name"], "headline": o["headline"] or "",
                    "profile_url": o["profile_url"], "message": o["message"], "note": o["note"],
                    "status": o["status"], "email": email.group(0) if email else None})
    return out


def overview(uid):
    apply_rows = [{**_row(r), "why": r["reason"] or "", "resume": _resume(r["status"])}
                  for r in _open_batch(uid, "apply")]
    refer = _open_batch(uid, "refer")
    asks = db.outreach_list(uid, [r["id"] for r in refer]) if refer else []
    s = tasks.status()
    return {"apply": apply_rows,
            "refer": [{**_row(r), "people": _people([o for o in asks if o["job_id"] == r["id"]])} for r in refer],
            "daily_limit": linkedin.MAX_OPENED_PER_DAY,
            "limit_reached": db.outreach_opened_since(uid, linkedin.start_of_day()) >= linkedin.MAX_OPENED_PER_DAY,
            "task": {"running": s["running"], "kind": s.get("kind") if s["running"] else None}}


# ── the writes ──────────────────────────────────────────────────────────
def resumes(user, b):
    """Queue a resume for each of these apply-batch jobs that has none."""
    uid = user["id"]
    ids = b.get("job_ids")
    if not isinstance(ids, list) or not ids or not all(type(i) is int for i in ids):
        raise Error("job_ids must be a non-empty list of job ids")
    status = {r["id"]: r["status"] for r in _open_batch(uid, "apply")}
    if not set(ids) <= set(status):
        raise Error("some of these are not in today's list; reload the page")
    queued = 0
    for job_id in dict.fromkeys(ids):
        if _resume(status[job_id]) != "none":
            continue
        db.analysis_ensure(uid, job_id)
        if status[job_id] in ("failed", "cleared"):     # the queue only takes pending or retry
            db.analysis_regenerate(uid, job_id)
        queued += worker.enqueue(uid, job_id, manual=True)
    return {"queued": queued}


def skip(user, b):
    """Hide a job from one track. Nothing is deleted."""
    uid, job_id, track = user["id"], b.get("job_id"), b.get("track")
    if type(job_id) is not int:
        raise Error("job_id must be a number")
    if track not in TRACKS:
        raise Error("track must be apply or refer")
    if db.jobs_get(job_id) is None:
        raise Error("no such job", 404)
    state = _load(uid)
    if job_id not in state[track]["skipped"]:
        state[track]["skipped"].append(job_id)
        _save(uid, state)
    return {"ok": True}


ACTIONS = {f.__name__: f for f in (resumes, skip)}


def act(name, user, body):
    if not isinstance(body, dict):
        raise Error("request body must be a JSON object")
    with _lock:
        return ACTIONS[name](user, body)
