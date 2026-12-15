"""ledger: vidshrink's permanent history, in SQLite (standard library only).

Live batches keep their crash-safe JSON files (vidshrink_core.Job). This
database is the history and the index beside them:

- batches: name, source, phone, settings, state, counts, bytes in / out /
  saved, kept after the batch itself is deleted (deleted_at);
- files: every file of every batch, its source facts, result (status, size,
  quality and how it was measured), the decision, what was applied, notes,
  time spent;
- handled: what this app has already dealt with, so a rescan or a phone copy
  can leave it out: the results it wrote, the originals the user chose to
  keep, and files pushed back to a phone. Matched by path, size and mtime,
  else by content fingerprint (size + SHA-1 of the first and last 64 KiB),
  so a file that was moved or renamed is still recognised;
- statistics are queries over these tables (stats()).

Everything goes through Job.save(): the JSON is written, then sync() writes
the batch row and the rows of the files that changed since the last sync.
The database lives beside the jobs folder: ~/.local/share/vidshrink/vidshrink.db
(Windows: %APPDATA%\\vidshrink\\vidshrink.db).

A database error never stops an encode or an apply: it is reported once on
stderr (last_error keeps it) and the batch goes on. WAL mode with a 5 s busy
timeout lets the GUI and a CLI run share it; each thread has its own
connection.
"""
import hashlib
import json
import os
import sqlite3
import sys
import threading
import time

SCHEMA_VERSION = 2          # 2: files.scores (photo checks)
BUSY_TIMEOUT_S = 5.0     # how long a write waits for another process's (GUI + CLI at once)
FP_CHUNK = 64 * 1024

_tls = threading.local()
_lock = threading.Lock()
_synced = {}              # job id -> {rel: row tuple last written}
APPLIED = 23              # index of "applied" in a files row tuple (_item_row)
_reported = set()
last_error = None
_path_override = None     # tests


def db_path():
    if _path_override:
        return _path_override
    from vidshrink_core import data_dir          # lazy: the core imports this module
    return os.path.join(os.path.dirname(data_dir()), "vidshrink.db")


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY, name TEXT, created TEXT, source_root TEXT,
    phone_serial TEXT, phone_model TEXT, settings TEXT, state TEXT,
    n_total INTEGER, n_done INTEGER, n_failed INTEGER, n_pending INTEGER,
    n_applied INTEGER, n_skipped INTEGER,
    bytes_in INTEGER, bytes_out INTEGER, bytes_saved INTEGER, bytes_applied_saved INTEGER,
    secs REAL, updated TEXT, deleted_at TEXT);
CREATE TABLE IF NOT EXISTS files (
    batch_id TEXT NOT NULL, rel TEXT NOT NULL, kind TEXT, src_path TEXT,
    size INTEGER, mtime REAL, codec TEXT, width INTEGER, height INTEGER, duration REAL,
    source_class TEXT, source_signals TEXT,
    status TEXT, target TEXT, out_size INTEGER, metric TEXT, quality REAL, q REAL,
    attempts TEXT, notes TEXT, flags TEXT, error TEXT,
    decision TEXT, applied TEXT, final_path TEXT, secs REAL, updated TEXT,
    scores TEXT,
    PRIMARY KEY (batch_id, rel));
CREATE INDEX IF NOT EXISTS files_status ON files(status);
CREATE TABLE IF NOT EXISTS handled (
    id INTEGER PRIMARY KEY, path TEXT, size INTEGER, mtime REAL, fp TEXT,
    role TEXT, batch_id TEXT, rel TEXT, serial TEXT, phone_path TEXT, at TEXT);
CREATE INDEX IF NOT EXISTS handled_fp ON handled(size, fp);
CREATE INDEX IF NOT EXISTS handled_path ON handled(path);
CREATE INDEX IF NOT EXISTS handled_phone ON handled(serial, phone_path);
"""

# handled.role
RESULT = "result"                 # a file this app wrote (replaced or kept beside)
KEPT = "original_kept"            # an original the user chose to keep after review
PHONE = "phone"                   # a file pushed back to a phone


def _report(e):
    global last_error
    last_error = f"{type(e).__name__}: {e}"
    if last_error not in _reported:
        _reported.add(last_error)
        print(f"vidshrink history database: {last_error} (the batch goes on)", file=sys.stderr)


def connect():
    """This thread's connection, created (and the schema checked) on first use."""
    c = getattr(_tls, "conn", None)
    path = db_path()
    if c is not None and getattr(_tls, "path", None) == path:
        return c
    os.makedirs(os.path.dirname(path), exist_ok=True)
    c = sqlite3.connect(path, timeout=BUSY_TIMEOUT_S, isolation_level=None,
                        check_same_thread=False)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute(f"PRAGMA busy_timeout={int(BUSY_TIMEOUT_S * 1000)}")
    with _lock:
        c.executescript(SCHEMA)
        cols = {r[1] for r in c.execute("PRAGMA table_info(files)")}
        if "scores" not in cols:                   # a version 1 database
            c.execute("ALTER TABLE files ADD COLUMN scores TEXT")
        c.execute("INSERT OR REPLACE INTO meta VALUES ('schema', ?)", (str(SCHEMA_VERSION),))
    _tls.conn, _tls.path = c, path
    return c


def safe(fn):
    """Database trouble is reported, never raised into an encode."""
    def wrap(*a, **k):
        try:
            return fn(*a, **k)
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as e:
            _report(e)
            return None
    wrap.__name__, wrap.__doc__ = fn.__name__, fn.__doc__
    return wrap


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def fingerprint(path, size=None):
    """size + SHA-1 of the first and last 64 KiB: reads 128 KiB at most, and
    tells apart any two different camera files in practice."""
    size = os.path.getsize(path) if size is None else size
    h = hashlib.sha1()
    with open(path, "rb") as f:
        h.update(f.read(FP_CHUNK))
        if size > 2 * FP_CHUNK:
            f.seek(size - FP_CHUNK)
            h.update(f.read(FP_CHUNK))
        elif size > FP_CHUNK:
            h.update(f.read())
    return f"{size}:{h.hexdigest()}"


# ---------------------------------------------------------------- batches & files

def _item_row(job, it):
    info = it.get("info") or {}
    kind = info.get("kind") or "video"
    if it.get("ssim") is not None or it.get("exact"):
        metric, quality = ("exact", None) if it.get("exact") else ("ssim", it.get("ssim"))
    elif it.get("vmaf") is not None:
        metric, quality = "vmaf", it.get("vmaf")
    else:
        metric, quality = None, None
    try:
        target = job.item_target(it)
    except Exception:              # noqa: BLE001 -- an old batch without targets
        target = None
    src = os.path.join(job.data["source_root"], it["rel"])
    cls = it.get("source_class") or info.get("source_class")
    return (job.id, it["rel"], kind, src, it.get("size"), it.get("mtime"),
            info.get("vcodec") or info.get("codec"), info.get("width"), info.get("height"),
            info.get("duration"), cls.get("class") if isinstance(cls, dict) else cls,
            json.dumps(cls.get("reasons")) if isinstance(cls, dict) else None,
            it.get("status"), it.get("target") or target, it.get("out_size"), metric, quality,
            it.get("q"), json.dumps(it.get("attempts")) if it.get("attempts") else None,
            json.dumps(it.get("notes") or []), json.dumps(it.get("flags")) if it.get("flags") else None,
            it.get("error"), it.get("decision"), it.get("applied"), it.get("final"),
            it.get("secs"),
            # A photo's checks and every score they measured (texture, colour...).
            json.dumps(dict(it.get("scores") or {}, checks=it.get("checks")))
            if it.get("scores") else None)


def _batch_row(job):
    d = job.data
    c = job.counts()
    done = [it for it in job.items if it.get("out_size") and it.get("status") == "done"]
    bin_ = sum(it["size"] for it in done)
    bout = sum(it["out_size"] for it in done)
    applied = sum(it["size"] - it["out_size"] for it in job.items
                  if it.get("applied") == "replaced" and it.get("out_size"))
    secs = sum(it.get("secs") or 0 for it in job.items)
    ph = d.get("phone") or {}
    try:
        state = job.state()
    except Exception:              # noqa: BLE001
        state = None
    return (d["id"], d.get("name"), d.get("created"), d.get("source_root"), ph.get("serial"),
            ph.get("model"), json.dumps(d.get("settings")), state if isinstance(state, str)
            else json.dumps(state), c.get("total"), c.get("done"), c.get("failed"),
            c.get("pending"), c.get("applied"), c.get("skipped"), bin_, bout, bin_ - bout,
            applied, secs, now())


@safe
def sync(job, only=None):
    """Bring the batch row, the changed file rows and the handled rows in line
    with the job. Called by Job.save(). only: the rels that may have changed
    (the photo stage saves several times a second; building every row of a
    batch of 8,700 photos took up to 0.3 s); None compares every item."""
    c = connect()
    seen = _synced.setdefault(job.id, {})
    items = job.items if only is None or not seen else [it for it in job.items if it["rel"] in only]
    rows = {it["rel"]: _item_row(job, it) for it in items}
    changed = [r for rel, r in rows.items() if seen.get(rel) != r]
    new_applied = [it for it in items if it.get("applied")
                   and (seen.get(it["rel"]) or (None,) * (APPLIED + 1))[APPLIED] != it["applied"]]
    stamp = now()
    c.execute("BEGIN")
    try:
        c.execute("INSERT OR REPLACE INTO batches (id, name, created, source_root, phone_serial,"
                  " phone_model, settings, state, n_total, n_done, n_failed, n_pending,"
                  " n_applied, n_skipped, bytes_in, bytes_out, bytes_saved, bytes_applied_saved,"
                  " secs, updated, deleted_at) VALUES (" + ",".join("?" * 20) + ", NULL)",
                  _batch_row(job))
        c.executemany("INSERT OR REPLACE INTO files (batch_id, rel, kind, src_path, size, mtime,"
                      " codec, width, height, duration, source_class, source_signals, status,"
                      " target, out_size, metric, quality, q, attempts, notes, flags, error,"
                      " decision, applied, final_path, secs, scores, updated) VALUES ("
                      + ",".join("?" * 28) + ")", [r + (stamp,) for r in changed])
        for it in new_applied:
            _record_applied(c, job, it)
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise
    seen.update((r[1], r) for r in changed)


def _record_applied(c, job, it):
    src = os.path.join(job.data["source_root"], it["rel"])
    final = it.get("final")
    act = it.get("applied")
    paths = []
    if act in ("replaced", "kept both") and final:
        paths.append((final, RESULT))
    if act in ("kept original", "kept both"):
        paths.append((src, KEPT))
    for path, role in paths:
        if not os.path.isfile(path) or c.execute(
                "SELECT 1 FROM handled WHERE path = ? AND role = ? AND batch_id = ? AND rel = ?",
                (path, role, job.id, it["rel"])).fetchone():
            continue
        st = os.stat(path)
        c.execute("DELETE FROM handled WHERE path = ? AND role = ?", (path, role))
        c.execute("INSERT INTO handled (path, size, mtime, fp, role, batch_id, rel, at)"
                  " VALUES (?,?,?,?,?,?,?,?)",
                  (path, st.st_size, st.st_mtime, fingerprint(path, st.st_size), role,
                   job.id, it["rel"], now()))


@safe
def mark_deleted(job_id):
    """The batch's files were dropped; its history stays."""
    connect().execute("UPDATE batches SET deleted_at = ? WHERE id = ?", (now(), job_id))
    _synced.pop(job_id, None)


@safe
def record_phone(serial, phone_path, size, mtime, local=None, batch_id=None, rel=None):
    """A file pushed back to a phone: never copied from it again."""
    c = connect()
    c.execute("DELETE FROM handled WHERE serial = ? AND phone_path = ?", (serial, phone_path))
    c.execute("INSERT INTO handled (path, size, mtime, fp, role, batch_id, rel, serial,"
              " phone_path, at) VALUES (?,?,?,?,?,?,?,?,?,?)",
              (local, size, mtime, fingerprint(local) if local and os.path.isfile(local) else None,
               PHONE, batch_id, rel, serial, phone_path, now()))


# ---------------------------------------------------------------- "already handled"

class HandledIndex:
    """The handled table in memory, for a scan: a candidate is matched by its
    path (same size and mtime), else by fingerprint, read only when its size
    is one a handled file has."""

    def __init__(self):
        self.by_path, self.by_fp, self.sizes, self.phone = {}, {}, set(), {}
        rows = _rows("SELECT path, size, mtime, fp, role, batch_id, serial, phone_path"
                     " FROM handled") or []
        for path, size, mtime, fp, role, batch, serial, ppath in rows:
            rec = {"role": role, "batch": batch}
            if path:
                self.by_path[os.path.normcase(path)] = (size, mtime, rec)
            if fp:
                self.by_fp[fp] = rec
                self.sizes.add(size)
            if serial and ppath:
                self.phone[(serial, ppath)] = (size, rec)

    def __len__(self):
        return len(self.by_path) + len(self.phone)

    def match(self, path, size, mtime=None):
        """{"role", "batch"} if this file was handled, else None."""
        hit = self.by_path.get(os.path.normcase(path))
        if hit and hit[0] == size and (mtime is None or abs((hit[1] or 0) - mtime) < 2):
            return hit[2]
        if size in self.sizes:
            try:
                return self.by_fp.get(fingerprint(path, size))
            except OSError:
                return None
        return None

    def phone_match(self, serial, phone_path, size):
        hit = self.phone.get((serial, phone_path))
        return hit[1] if hit and (size is None or hit[0] == size) else None


def handled_index():
    return HandledIndex()


@safe
def _rows(sql, args=()):
    return connect().execute(sql, args).fetchall()


# ---------------------------------------------------------------- import

@safe
def import_jobs(jobs):
    """Bring batches made before the database existed into it, once each."""
    c = connect()
    have = {r[0] for r in c.execute("SELECT id FROM batches")}
    n = 0
    for job in jobs:
        if job.id not in have:
            sync(job)
            n += 1
    return n


# ---------------------------------------------------------------- statistics

GROUPS = {
    "batch": "f.batch_id",
    "month": "substr(b.created, 1, 7)",
    "kind": "coalesce(f.kind, 'video')",
    "target": "coalesce(f.target, '?')",
    "source": "coalesce(f.source_class, 'unclassified')",
    "status": "f.status",
}


@safe
def stats(by="month", include_deleted=True):
    """Totals and one row per group: files, done, failed, bytes in / out,
    saved (all results, and applied replacements only), quality, time.
    by: batch, month, kind, target, source, status."""
    key = GROUPS[by]
    where = "" if include_deleted else "WHERE b.deleted_at IS NULL"
    sql = f"""
        SELECT {key} AS g, count(*),
               sum(f.status = 'done'), sum(f.status = 'failed'),
               sum(CASE WHEN f.status = 'done' AND f.out_size THEN f.size END),
               sum(CASE WHEN f.status = 'done' AND f.out_size THEN f.out_size END),
               sum(CASE WHEN f.applied = 'replaced' THEN f.size - f.out_size END),
               avg(CASE WHEN f.metric = 'vmaf' THEN f.quality END),
               min(CASE WHEN f.metric = 'vmaf' THEN f.quality END),
               avg(CASE WHEN f.metric = 'ssim' THEN f.quality END),
               min(CASE WHEN f.metric = 'ssim' THEN f.quality END),
               sum(f.secs), max(b.name)
        FROM files f LEFT JOIN batches b ON b.id = f.batch_id {where}
        GROUP BY g ORDER BY g"""
    out = []
    for g, n, done, failed, bin_, bout, applied, vavg, vmin, savg, smin, secs, name in \
            connect().execute(sql).fetchall():
        out.append({"group": g, "name": name if by == "batch" else None, "files": n,
                    "done": done or 0, "failed": failed or 0, "bytes_in": bin_ or 0,
                    "bytes_out": bout or 0, "saved": (bin_ or 0) - (bout or 0),
                    "applied_saved": applied or 0, "vmaf_avg": vavg, "vmaf_min": vmin,
                    "ssim_avg": savg, "ssim_min": smin, "secs": secs or 0})
    return out


@safe
def failures(limit=200):
    """The latest failed files with their reasons."""
    return [{"batch": b, "rel": r, "error": e, "when": u} for b, r, e, u in connect().execute(
        "SELECT batch_id, rel, error, updated FROM files WHERE status = 'failed'"
        " ORDER BY updated DESC LIMIT ?", (limit,)).fetchall()]


@safe
def totals():
    t = {"files": 0, "done": 0, "failed": 0, "bytes_in": 0, "bytes_out": 0, "saved": 0,
         "applied_saved": 0, "secs": 0}
    for r in stats("status") or []:
        for k in t:
            t[k] += r[k] or 0
    t["batches"] = (_rows("SELECT count(*) FROM batches") or [[0]])[0][0]
    t["handled"] = (_rows("SELECT count(*) FROM handled") or [[0]])[0][0]
    return t
