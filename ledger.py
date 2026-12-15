"""ledger: vidshrink's batches and their history, in SQLite (standard library only).

Batches live here (vidshrink_core.Job reads and writes them through this
module): a finished file is one row written, in about a millisecond, whatever
the batch's size. Batches made before (JSON files in the jobs folder) are
imported once and their files moved to jobs/imported/.

- batches: name, source, phone, settings, state, counts, bytes in / out /
  saved, and the batch's full record (record: its data without the files);
  kept after the batch itself is deleted (deleted_at);
- files: every file of every batch, its source facts, result (status, size,
  quality and how it was measured), the decision, what was applied, notes,
  time spent, its full record (record) and its place in the batch (position);
- handled: what this app has already dealt with, so a rescan or a phone copy
  can leave it out: the results it wrote, the originals the user chose to
  keep, and files pushed back to a phone. Matched by path, size and mtime,
  else by content fingerprint (size + SHA-1 of the first and last 64 KiB),
  so a file that was moved or renamed is still recognised;
- statistics are queries over these tables (stats()).

Everything goes through Job.save(): write_batch() writes the batch row and
the rows of the files that changed, in one transaction. The columns and the
record of a row are written from the same item at the same time, so the
batch and its history cannot disagree.
The database lives beside the jobs folder: ~/.local/share/vidshrink/vidshrink.db
(Windows: %APPDATA%\\vidshrink\\vidshrink.db).

Writing or reading a batch raises on a database error: the batch lives
here. The history extras (the handled index, statistics) never stop an encode
or an apply: their errors are reported once on stderr (last_error keeps it). WAL mode with a 5 s busy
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

SCHEMA_VERSION = 3          # 2: files.scores (photo checks); 3: batches live here (record, position)
BUSY_TIMEOUT_S = 5.0     # how long a write waits for another process's (GUI + CLI at once)
FP_CHUNK = 64 * 1024
BACKUP_BEFORE_STORE = ".before-0.1.1"   # the database's copy taken before batches moved in

_tls = threading.local()
_lock = threading.Lock()
_schema_checked = set()   # database paths whose tables this process has checked
_synced = {}              # job id -> {rel: the file's record as last written or read}
_applied = {}             # job id -> {rel: its "applied" as last written or read}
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
    secs REAL, updated TEXT, deleted_at TEXT, record TEXT);
CREATE TABLE IF NOT EXISTS files (
    batch_id TEXT NOT NULL, rel TEXT NOT NULL, kind TEXT, src_path TEXT,
    size INTEGER, mtime REAL, codec TEXT, width INTEGER, height INTEGER, duration REAL,
    source_class TEXT, source_signals TEXT,
    status TEXT, target TEXT, out_size INTEGER, metric TEXT, quality REAL, q REAL,
    attempts TEXT, notes TEXT, flags TEXT, error TEXT,
    decision TEXT, applied TEXT, final_path TEXT, secs REAL, updated TEXT,
    scores TEXT, record TEXT, position INTEGER,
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
        if path in _schema_checked:            # a new thread's connection: nothing to set up
            _tls.conn, _tls.path = c, path
            return c
        c.executescript(SCHEMA)
        cols = {r[1] for r in c.execute("PRAGMA table_info(files)")}
        if "scores" not in cols:                   # a version 1 database
            c.execute("ALTER TABLE files ADD COLUMN scores TEXT")
        if "record" not in cols:                   # version 2: batches lived in JSON files
            _backup(c, path + BACKUP_BEFORE_STORE)
            c.execute("ALTER TABLE files ADD COLUMN record TEXT")
            c.execute("ALTER TABLE files ADD COLUMN position INTEGER")
        if "record" not in {r[1] for r in c.execute("PRAGMA table_info(batches)")}:
            c.execute("ALTER TABLE batches ADD COLUMN record TEXT")
        c.execute("INSERT OR REPLACE INTO meta VALUES ('schema', ?)", (str(SCHEMA_VERSION),))
        _schema_checked.add(path)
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


def _backup(c, to):
    """A copy of the database as it is (SQLite's backup: whole even while
    another process uses it), kept beside it; never overwrites an earlier one."""
    if os.path.exists(to):
        return
    dst = sqlite3.connect(to)
    try:
        c.backup(dst)
    finally:
        dst.close()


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


def write_batch(job, only=None):
    """Write the batch row and the rows of its files that changed, in one
    transaction. only: the rels that may have changed (the photo stage saves
    several times a second); None compares every file with what was last
    written or read. Raises on a database error: the batch lives here."""
    c = connect()
    seen = _synced.setdefault(job.id, {})
    applied_seen = _applied.setdefault(job.id, {})
    items = job.items if only is None else [it for it in job.items if it["rel"] in only]
    records = {it["rel"]: json.dumps(it) for it in items}
    changed = [it for it in items if seen.get(it["rel"]) != records[it["rel"]]]
    position = {it["rel"]: k for k, it in enumerate(job.items)} if changed else {}
    stamp = now()
    batch_row = _batch_row(job) + (json.dumps({k: v for k, v in job.data.items()
                                               if k != "items"}),)
    # Files applied since the last save: their "handled" rows, fingerprints
    # read here, before the write lock is taken.
    handled = []
    for it in changed:
        if it.get("applied") and applied_seen.get(it["rel"]) != it["applied"]:
            try:
                handled += _handled_rows(c, job, it, stamp)
            except OSError as e:           # the handled index is an extra: never fails a save
                _report(e)
    # The write lock covers the row writes only.
    c.execute("BEGIN IMMEDIATE")
    try:
        c.execute("INSERT INTO batches (id, name, created, source_root, phone_serial,"
                  " phone_model, settings, state, n_total, n_done, n_failed, n_pending,"
                  " n_applied, n_skipped, bytes_in, bytes_out, bytes_saved, bytes_applied_saved,"
                  " secs, updated, record) VALUES (" + ",".join("?" * 21) + ")"
                  " ON CONFLICT(id) DO UPDATE SET name=excluded.name, created=excluded.created,"
                  " source_root=excluded.source_root, phone_serial=excluded.phone_serial,"
                  " phone_model=excluded.phone_model, settings=excluded.settings,"
                  " state=excluded.state, n_total=excluded.n_total, n_done=excluded.n_done,"
                  " n_failed=excluded.n_failed, n_pending=excluded.n_pending,"
                  " n_applied=excluded.n_applied, n_skipped=excluded.n_skipped,"
                  " bytes_in=excluded.bytes_in, bytes_out=excluded.bytes_out,"
                  " bytes_saved=excluded.bytes_saved,"
                  " bytes_applied_saved=excluded.bytes_applied_saved, secs=excluded.secs,"
                  " updated=excluded.updated, record=excluded.record", batch_row)
        c.executemany("INSERT OR REPLACE INTO files (batch_id, rel, kind, src_path, size, mtime,"
                      " codec, width, height, duration, source_class, source_signals, status,"
                      " target, out_size, metric, quality, q, attempts, notes, flags, error,"
                      " decision, applied, final_path, secs, scores, updated, record, position)"
                      " VALUES (" + ",".join("?" * 30) + ")",
                      [_item_row(job, it) + (stamp, records[it["rel"]], position[it["rel"]])
                       for it in changed])
        for row in handled:
            c.execute("DELETE FROM handled WHERE path = ? AND role = ?", (row[0], row[4]))
        c.executemany("INSERT INTO handled (path, size, mtime, fp, role, batch_id, rel, at)"
                      " VALUES (?,?,?,?,?,?,?,?)", handled)
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise
    for it in changed:
        seen[it["rel"]] = records[it["rel"]]
        applied_seen[it["rel"]] = it.get("applied")


def load_batch(batch_id):
    """The batch's data with its files (in order), as written; None if the
    database has no such batch (or only its history, from before version 3)."""
    c = connect()
    c.execute("BEGIN")                   # both reads see the same state of the batch
    try:
        row = c.execute("SELECT record FROM batches WHERE id = ? AND record IS NOT NULL",
                        (batch_id,)).fetchone()
        rows = c.execute("SELECT rel, record FROM files WHERE batch_id = ?"
                         " AND record IS NOT NULL ORDER BY position", (batch_id,)).fetchall()
    finally:
        c.execute("COMMIT")
    if row is None:
        return None
    data = json.loads(row[0])
    data["items"] = [json.loads(record) for _, record in rows]
    # What is in the database now: a later save writes only what this process changes.
    _synced[batch_id] = {rel: record for rel, record in rows}
    _applied[batch_id] = {it["rel"]: it.get("applied") for it in data["items"]}
    return data


def batch_ids():
    """The batches that exist (not deleted), newest first."""
    return [r[0] for r in batch_names()]


def batch_names():
    """(id, name) of the batches that exist (not deleted), newest first: the
    batch rows only, without reading their files."""
    return connect().execute(
        "SELECT id, name FROM batches WHERE deleted_at IS NULL AND record IS NOT NULL"
        " ORDER BY id DESC").fetchall()


def import_json_batches(jobs_dir, load_json):
    """Batches made before version 3 lived in JSON files in jobs_dir: write each
    into the database once, then move its file to jobs_dir/imported/ (kept as
    a backup, never deleted). load_json(path) gives a Job. A file that cannot
    be read stays where it is, and is reported."""
    try:
        names = sorted(n for n in os.listdir(jobs_dir)
                       if n.endswith(".json") and not n.startswith("."))
    except OSError:
        return 0
    have = {r[0] for r in connect().execute("SELECT id FROM batches WHERE record IS NOT NULL")}
    done_dir = os.path.join(jobs_dir, "imported")
    n = 0
    for name in names:
        path = os.path.join(jobs_dir, name)
        try:
            job = load_json(path)
            if job.id not in have:
                _synced.pop(job.id, None)
                _applied.pop(job.id, None)
                write_batch(job)
                n += 1
            else:
                # Written by an older version after the import (a window left
                # open): the database's copy stays; this file is kept beside.
                _report(ValueError(f"{name}: this batch is already in the database; the file "
                                   f"was kept in {done_dir}, not imported again"))
        except (OSError, ValueError, KeyError, sqlite3.Error) as e:
            _report(e)
            continue
        os.makedirs(done_dir, exist_ok=True)
        kept = os.path.join(done_dir, name)
        if os.path.exists(kept):               # never overwrite a kept file
            kept = os.path.join(done_dir, f"{name[:-5]}.{time.strftime('%Y%m%d-%H%M%S')}.json")
        os.replace(path, kept)
    return n


def _handled_rows(c, job, it, stamp):
    """The "handled" rows an applied file adds: the result it wrote, the original
    kept. Rows already there for this batch and file are not repeated."""
    src = os.path.join(job.data["source_root"], it["rel"])
    final = it.get("final")
    act = it.get("applied")
    paths = []
    if act in ("replaced", "kept both") and final:
        paths.append((final, RESULT))
    if act in ("kept original", "kept both"):
        paths.append((src, KEPT))
    rows = []
    for path, role in paths:
        if not os.path.isfile(path) or c.execute(
                "SELECT 1 FROM handled WHERE path = ? AND role = ? AND batch_id = ? AND rel = ?",
                (path, role, job.id, it["rel"])).fetchone():
            continue
        st = os.stat(path)
        rows.append((path, st.st_size, st.st_mtime, fingerprint(path, st.st_size), role,
                     job.id, it["rel"], stamp))
    return rows


def mark_deleted(job_id):
    """The batch was deleted: it is no longer listed; its history stays."""
    connect().execute("UPDATE batches SET deleted_at = ? WHERE id = ?", (now(), job_id))
    _synced.pop(job_id, None)
    _applied.pop(job_id, None)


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
