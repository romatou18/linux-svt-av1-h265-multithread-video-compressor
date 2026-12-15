#!/usr/bin/env python3
"""
phonesync -- recompress the videos on an Android phone with vidshrink, over adb.

vidshrink_gui.py does all of this itself (Source page -> "Phone over USB").
From a terminal:

    1. pull    copy the videos of a phone folder into a local folder, dates kept
    2. vidshrink on that local folder: encode, review, apply
    3. push    send back only what vidshrink changed, delete the originals those
               replaced, and refresh the phone's media index

    phonesync.py pull DCIM/Camera ~/phone/Camera        # -r for sub-folders
    vidshrink.py new ~/phone/Camera --run ...           # then review + apply
    phonesync.py status ~/phone/Camera                  # what push would do
    phonesync.py push ~/phone/Camera
    phonesync.py copies                                 # local copies left over

Why not mount the phone? KDE's kio-fuse refuses mtp: URLs outright; jmtpfs
mounts it, but every file written through it is dated "now" (MTP cannot set a
date), there is no recycle bin, and its directory cache goes stale after a move
-- vidshrink's apply then believes a file vanished. adb reads and writes files
directly, keeps dates, and can ask Android to re-index a file.

The local folder remembers where each file came from (.phonesync.json). push
changes a phone file only while it is still exactly as pulled (same size and
date), and a new file only lands under a name that is free. Each upload goes to a
hidden temp name first and is moved into place once its byte count matches, so a
pulled cable leaves the phone as it was.
"""

import argparse
import collections
import concurrent.futures
import json
import os
import shlex
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from vidshrink_core import (VIDEO_EXTS, NO_WINDOW, IS_WINDOWS, norm_only, selected,  # noqa: E402
                            human, hms, size_floor, count_text, parse_size,
                            VIDEO_EXAMINE_MIN, PHOTO_EXAMINE_MIN)
import imgshrink  # noqa: E402

# What a phone copy holds: videos, the JPEG and PNG photos vidshrink takes,
# and what it turns photos into (IMG_1.jpg -> IMG_1.heic is a rename on push).
MEDIA_EXTS = VIDEO_EXTS + imgshrink.IMAGE_EXTS + imgshrink.OUTPUT_EXTS

MANIFEST = ".phonesync.json"
# Never fill the phone: MediaProvider and the camera misbehave near 0 bytes free.
PHONE_MARGIN = 300 * 1024 * 1024
# Folders worth offering first, relative to internal storage (shown if present).
COMMON_FOLDERS = ("DCIM/Camera", "DCIM", "Movies", "DCIM/Screen recordings", "Download",
                  "Pictures", "Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Video",
                  "Android/media/org.telegram.messenger/Telegram/Telegram Video",
                  "Telegram/Telegram Video")


# Measured on a Galaxy A34 over USB 2 (adb pull), 2026-12; USB 3 phones go faster.
USB2_RATE = 33e6            # bytes/s, for time estimates
LOCAL_SPARE = 1 << 30       # disk space a copy always leaves free on the PC
PHONE_FIND_TIMEOUT = 900    # s for one `find` over a phone folder (86,000 files: 21-40 s)
MANIFEST_SAVE_EVERY_SECONDS = 2.0   # a copy's manifest is written at most this often during a pull or a send
# Send to phone, in batches (push): measured on a Galaxy over USB 2, see VIDSHRINK_NOTES.
PUSH_BATCH_FILES = 100              # files checked, uploaded and moved into place together
PUSH_BATCH_BYTES = 256 << 20        # and at most this much per batch (~13 s over USB 2)
PUSH_STREAMS = 2                    # `adb push` commands at once (two: ~20 MB/s, one: ~18)
PUSH_FILES_PER_COMMAND = 25         # files per `adb push` command (progress moves this often)
PHONE_FILES_PER_COMMAND = 50        # paths per mv or rm command in a phone script
PUSH_BYTES_PER_SECOND = 18e6        # PC -> phone over USB 2, measured 18-21 MB/s (estimates)
PUSH_SECONDS_PER_FILE = 0.01        # on top: what the overlap does not hide, and the scans
PUSH_STAGING = ".vidshrink-up"      # hidden folder beside the destination files, uploaded into
ADB_SHELL_COMMAND_MAX_CHARS = 24_000   # one phone script at most (adb allows 65,502; Windows less)


class PhoneError(Exception):
    pass


def sh(*words):
    """Quote for the device shell: adb joins its arguments with spaces and hands
    them to sh, so a path with a space, quote or $ must be quoted here."""
    return " ".join(shlex.quote(w) for w in words)


def is_video(name):
    return os.path.splitext(name)[1].lower() in VIDEO_EXTS


def is_media(name):
    return os.path.splitext(name)[1].lower() in MEDIA_EXTS


# ---------------------------------------------------------------- adb

_ADB = []


def adb_path():
    """The adb on PATH (the one your shell uses, so its server version matches),
    else the Android SDK's. None if neither exists."""
    if not _ADB:
        cands = [shutil.which("adb")]
        sdk = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk") if IS_WINDOWS \
            else os.path.expanduser("~/Android/Sdk")
        cands.append(os.path.join(sdk, "platform-tools", "adb.exe" if IS_WINDOWS else "adb"))
        _ADB.append(next((c for c in cands if c and os.path.isfile(c)), None))
    return _ADB[0]


def _run(args, timeout=None):
    exe = adb_path()
    if not exe:
        raise PhoneError("adb not found -- install Android platform-tools "
                         "(Fedora: sudo dnf install android-tools)")
    return subprocess.run([exe] + list(args), capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)


def devices():
    """[(serial, state, model)] -- state 'device' is usable; 'unauthorized' means
    the phone is waiting for you to accept the USB-debugging prompt."""
    r = _run(["devices", "-l"], timeout=30)
    out = []
    for ln in r.stdout.splitlines()[1:]:
        parts = ln.split()
        if len(parts) < 2:
            continue
        model = next((p.split(":", 1)[1].replace("_", " ") for p in parts[2:]
                      if p.startswith("model:")), "")
        out.append((parts[0], parts[1], model))
    return out


class Phone:
    def __init__(self, serial, model=""):
        self.serial, self.model = serial, model
        self._printf = None               # does the phone's find know -printf?

    def adb(self, *args, timeout=None):
        return _run(["-s", self.serial] + list(args), timeout=timeout)

    def shell(self, cmd, timeout=120):
        r = self.adb("shell", cmd, timeout=timeout)
        if r.returncode != 0 and "not found" in r.stderr and "device" in r.stderr:
            raise PhoneError(f"phone {self.serial} disconnected")
        return r.stdout

    def connected(self):
        try:
            return self.adb("get-state", timeout=10).stdout.strip() == "device"
        except (subprocess.TimeoutExpired, PhoneError):
            return False

    def is_dir(self, path):
        return self.shell(f"[ -d {sh(path)} ] && echo Y; true").strip() == "Y"

    def exists(self, path):
        return self.shell(f"[ -e {sh(path)} ] && echo Y; true").strip() == "Y"

    def stat(self, path):
        """(size, mtime) or None if the path is not a regular file."""
        out = self.shell(f"[ -f {sh(path)} ] && stat -c '%s %Y' {sh(path)}; true").split()
        return (int(out[0]), int(out[1])) if len(out) == 2 and out[0].isdigit() else None

    def free(self, path):
        out = self.shell(f"df -k {sh(path)} | tail -1").split()
        try:
            return int(out[3]) * 1024
        except (IndexError, ValueError):
            return None

    def media_scan(self, path):
        """Have MediaProvider (re)read path: a file, or a whole folder with its
        sub-folders. Re-reads replaced and moved files (size, date, dimensions)
        and drops the rows of deleted ones; otherwise the Gallery shows stale
        info or a dead thumbnail. ~1.5 s for one file, ~2.5 s for a folder of 100."""
        self.shell("content call --uri content://media --method scan_file --arg "
                   + shlex.quote(path), timeout=PHONE_FIND_TIMEOUT)

    def playback_profile(self):
        """What this phone's decoders declare they play (playback.py), or None."""
        import playback
        try:
            text = self.shell("dumpsys media.player", timeout=60)
        except (PhoneError, subprocess.TimeoutExpired):
            return None
        return playback.profile_from_dumpsys(self.model or self.serial, text)

    def storages(self):
        """[(label, path)]: internal storage, then any SD card."""
        out = [("Internal storage", "/sdcard")]
        for name in self.shell("ls /storage 2>/dev/null").split():
            if name not in ("emulated", "self") and "-" in name:
                out.append((f"SD card ({name})", f"/storage/{name}"))
        return out

    def list_dirs(self, path):
        out = self.shell(f"find -H {sh(path)} -mindepth 1 -maxdepth 1 -type d 2>/dev/null; true")
        return sorted((os.path.basename(p) for p in out.splitlines()
                       if p and not os.path.basename(p).startswith(".")), key=str.lower)

    def common_folders(self):
        """COMMON_FOLDERS that exist here (absolute paths), plus each SD card's DCIM."""
        cands = [f"/sdcard/{d}" for d in COMMON_FOLDERS]
        cands += [p + sub for _, p in self.storages()[1:] for sub in ("/DCIM/Camera", "/DCIM")]
        script = "; ".join(f"[ -d {sh(c)} ] && echo {sh(c)}" for c in cands) + "; true"
        return [ln for ln in self.shell(script).splitlines() if ln]

    def list_media(self, root, recursive):
        """{rel: (size, mtime)} for the videos and photos under root (rel uses
        '/'), hidden folders skipped (.thumbnails, .trashed-*, .pending-*:
        Android's own)."""
        depth = "" if recursive else "-maxdepth 1"
        # One find printing size, time and path. NOT `-exec stat {} +`: toybox
        # 0.8.12 (Android 14) silently ran it on a fraction of the files (7,359
        # lines for 86,734 files on an SD card's DCIM). Older finds without
        # -printf: the same through xargs -0.
        if self._printf is None:
            self._printf = self.shell("find /sdcard -maxdepth 0 -printf Y 2>/dev/null; "
                                      "true").strip() == "Y"
        if self._printf:
            cmd = f"find -H {sh(root)} {depth} -type f -printf '%s %T@ %p\\n'"
        else:
            cmd = (f"find -H {sh(root)} {depth} -type f -print0 | "
                   "xargs -0 stat -c '%s %Y %n'")
        out = self.shell(cmd + " 2>/dev/null; true", timeout=PHONE_FIND_TIMEOUT)
        found = {}
        prefix = root.rstrip("/") + "/"
        for line in out.splitlines():
            parts = line.split(" ", 2)
            if len(parts) != 3 or not parts[0].isdigit() or not parts[2].startswith(prefix):
                continue
            rel = parts[2][len(prefix):]
            if any(c.startswith(".") for c in rel.split("/")) or not is_media(rel):
                continue
            try:
                found[rel] = (int(parts[0]), int(float(parts[1])))   # whole seconds, as %Y
            except ValueError:
                continue
        return found

    list_videos = list_media          # the name before photos came in


def normalize_remote(path):
    path = "/" + path.strip().strip("/") if path.strip().strip("/") else "/sdcard"
    for alias in ("/storage/emulated/0", "/storage/self/primary", "/mnt/sdcard"):
        if path == alias or path.startswith(alias + "/"):
            path = "/sdcard" + path[len(alias):]
    if not path.startswith(("/sdcard", "/storage/")):
        path = "/sdcard" + path            # "DCIM/Camera" means internal storage
    return path


def mirror_path(base, phone, remote_root):
    """<base>/<model>-<serial>/<folder>, the folder as it reads on the phone."""
    root = normalize_remote(remote_root)
    if root == "/sdcard" or root.startswith("/sdcard/"):
        sub = "Internal storage" + root[len("/sdcard"):]
    else:                                  # /storage/XXXX-XXXX/...
        sub = "SD card " + root[len("/storage/"):]
    dev = "-".join(x for x in (phone.model.replace(" ", "_"), phone.serial) if x)
    return os.path.join(base, dev, *sub.split("/"))


# ---------------------------------------------------------------- manifest

def load_manifest(local):
    p = os.path.join(local, MANIFEST)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_manifest(local, man):
    p = os.path.join(local, MANIFEST)
    tmp = p + ".tmp"
    # Built in one go (the C encoder): json.dump(f) writes piece by piece in
    # pure Python, 6x slower, and Send to phone saves after every file.
    text = json.dumps(man, indent=1, sort_keys=True)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, p)


def mark_copied_again(local, rels):
    """Files whose copy here was dropped (local: False) and that were copied
    back from the phone (by a batch run): the manifest records them as here
    again, in one write."""
    with _busy(local):
        man = load_manifest(local)
        if not man:
            return
        for rel in rels:
            m = man["files"].get(rel)
            if m is not None:
                m.pop("local", None)
        save_manifest(local, man)


def _local(local, rel):
    return os.path.join(local, *rel.split("/"))


# ---------------------------------------------------------------- registry
# Every local copy is recorded the moment pull starts filling it, so one left
# behind -- the app closed or crashed before its batch was applied or deleted, or
# the copy base was changed since -- can still be listed and deleted later. The
# copy base folders are searched too (list_copies), for copies made before this
# registry existed or whose record was lost.

_BUSY = set()          # copies a pull or push of this process is working on


class _busy:
    def __init__(self, local):
        self.key = os.path.abspath(local)

    def __enter__(self):
        _BUSY.add(self.key)

    def __exit__(self, *exc):
        _BUSY.discard(self.key)


def is_busy(local):
    return os.path.abspath(local) in _BUSY


def registry_path():
    from vidshrink_core import data_dir
    return os.path.join(os.path.dirname(data_dir()), "phone_copies.json")


def _load_registry():
    try:
        with open(registry_path(), encoding="utf-8") as f:
            return json.load(f).get("copies", {})
    except (OSError, ValueError, AttributeError):
        return {}


def _save_registry(copies):
    from vidshrink_core import atomic_write_json
    atomic_write_json(registry_path(), {"version": 1, "copies": copies})


def register_copy(local, man, base=None):
    copies = _load_registry()
    key = os.path.abspath(local)
    e = copies.get(key, {})
    e.update(serial=man["serial"], model=man.get("model", ""), remote_root=man["remote_root"])
    if base:
        e["base"] = os.path.abspath(base)
    e.setdefault("created", time.strftime("%Y-%m-%d %H:%M"))
    copies[key] = e
    _save_registry(copies)


def unregister_copy(local):
    copies = _load_registry()
    if copies.pop(os.path.abspath(local), None) is not None:
        _save_registry(copies)


def _find_mirrors(base, depth=12):
    """Folders under base holding a manifest (not looking inside one)."""
    base = os.path.abspath(base)
    for d, dirs, names in os.walk(base):
        if MANIFEST in names:
            dirs[:] = []
            yield d
            continue
        if d[len(base):].count(os.sep) >= depth:
            dirs[:] = []
        dirs[:] = [x for x in dirs if not x.startswith(".")]


def _tree_bytes(path):
    """Everything under path: videos, half-pulled .part files, the batches'
    .vidshrink staging (encoded results not applied yet)."""
    total = 0
    for d, _, names in os.walk(path):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(d, n))
            except OSError:
                pass
    return total


def media_counts(local):
    """{"videos", "photos"} held locally (counted apart: never "N videos" for photos)."""
    rels = local_media(local)
    photos = sum(1 for r in rels if r.lower().endswith(imgshrink.IMAGE_EXTS + imgshrink.OUTPUT_EXTS))
    return {"videos": len(rels) - photos, "photos": photos}


def copy_info(local, man=None):
    """What a local copy holds: {"videos", "photos", "media_bytes", "bytes",
    "pending", "pending_gain", "sent", "files"}."""
    man = man or load_manifest(local) or {"files": {}}
    _, b_media = local_bytes(local)
    n_pend, gain = pending(local) if man.get("remote_root") else (0, 0)
    return {**media_counts(local), "media_bytes": b_media, "bytes": _tree_bytes(local),
            "pending": n_pend, "pending_gain": gain, "files": len(man["files"]),
            "sent": sum(1 for m in man["files"].values() if m.get("local") is False)}


def list_copies(bases=()):
    """Every local copy known to the registry or found under bases (and under
    the bases of registered copies). Records of copies deleted by hand are
    dropped; copies found but not recorded are recorded. Returns dicts sorted by
    path: {"path", "serial", "model", "remote_root", "base", "created", "damaged",
    + copy_info()}."""
    copies = _load_registry()
    changed = False
    scan = {os.path.abspath(b) for b in bases if b}
    scan |= {e["base"] for e in copies.values() if e.get("base")}
    for b in sorted(scan):
        if not os.path.isdir(b):
            continue
        for p in _find_mirrors(b):
            if p not in copies:
                copies[p] = {"base": b}
                changed = True
    out = []
    for p, e in sorted(copies.items()):
        if not os.path.isfile(os.path.join(p, MANIFEST)):
            del copies[p]
            changed = True
            continue
        try:
            man = load_manifest(p)
            damaged = False
        except (OSError, ValueError):
            man, damaged = None, True
        if man and not all(e.get(k) for k in ("serial", "remote_root")):
            e.update(serial=man["serial"], model=man.get("model", ""),
                     remote_root=man["remote_root"])
            e.setdefault("created", time.strftime(
                "%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(os.path.join(p, MANIFEST)))))
            changed = True
        row = {"path": p, "serial": e.get("serial", ""), "model": e.get("model", ""),
               "remote_root": e.get("remote_root", ""), "base": e.get("base"),
               "created": e.get("created", ""), "damaged": damaged, "busy": p in _BUSY}
        if damaged:
            row.update(**media_counts(p), media_bytes=0, bytes=_tree_bytes(p),
                       pending=0, pending_gain=0, files=0, sent=0)
        else:
            row.update(copy_info(p, man))
        out.append(row)
    if changed:
        _save_registry(copies)
    return out


# ---------------------------------------------------------------- pull

def pull(phone, remote_root, local, exts=None, min_size=0, recursive=True,
         on_event=None, cancel=None, base=None, only=None, photo_min_size=None):
    """Copy the phone folder's videos and photos into local (dates kept).
    Resumable: what is already here, unchanged on the phone, is not copied again.
    Local copies whose original was deleted on the phone are removed, unless
    vidshrink changed them. local is recorded in the registry (with base, the
    folder that holds copies) before anything is copied.

    only: a choice of subfolders (vidshrink_core.norm_only), relative to
    remote_root; copies outside it are left alone, never removed.
    min_size: the smallest video copied; photo_min_size: the smallest photo
    (None = min_size). Photos have their own floor: web downloads are mostly
    100-500 KB, and the video floor (MBs) would leave every one on the phone.

    Returns {"found", "pulled", "bytes", "skipped", "removed", "conflicts",
             "errors", "cancelled"}.
    """
    with _busy(local):
        return _pull(phone, remote_root, local, exts, min_size, recursive, on_event, cancel, base,
                     norm_only(only) if recursive else None,
                     min_size if photo_min_size is None else photo_min_size)


def wanted(found, exts=None, min_size=0, photo_min_size=None, only=None):
    """The files of a phone listing ({rel: (size, mtime)}) that a pull copies: in
    the subfolder choice, of the ticked types, and at least the video floor
    (videos) or the photo floor (photos; None = the video floor). One rule for
    the copy, its dry run and the wizard's count, so they cannot disagree."""
    want = {e.lower() for e in exts} if exts else None
    pf = min_size if photo_min_size is None else photo_min_size
    return {r: v for r, v in found.items()
            if selected(r, only)
            and (want is None or os.path.splitext(r)[1].lower() in want)
            and v[0] >= size_floor(r, min_size, pf)}


def _pull(phone, remote_root, local, exts, min_size, recursive, on_event, cancel, base, only,
          photo_min_size):
    on_event = on_event or (lambda e: None)
    root = normalize_remote(remote_root)
    if not phone.is_dir(root):
        raise PhoneError(f"no such folder on the phone: {root}")
    os.makedirs(local, exist_ok=True)
    man = load_manifest(local)
    if man and (man["remote_root"] != root or man["serial"] != phone.serial):
        raise PhoneError(f"{local} already mirrors {man['remote_root']} on {man['serial']}")
    man = man or {"version": 1, "serial": phone.serial, "model": phone.model,
                  "remote_root": root, "files": {}}
    save_manifest(local, man)
    register_copy(local, man, base)

    on_event({"type": "list", "root": root})
    found = {r: v for r, v in phone.list_media(root, recursive).items() if selected(r, only)}
    res = {"found": len(found), "pulled": 0, "bytes": 0, "skipped": 0, "done_before": 0,
           "removed": 0, "conflicts": [], "errors": [], "cancelled": False}

    # Deleted on the phone since an earlier pull: drop the copy unless it changed here.
    for rel, m in list(man["files"].items()):
        in_scope = (recursive or "/" not in rel) and selected(rel, only)
        if not in_scope or rel in found:
            continue
        lp = _local(local, rel)
        if m.get("local") is False:             # already sent back, nothing local left
            del man["files"][rel]
        elif os.path.exists(lp) and os.path.getsize(lp) == m["size"]:
            os.unlink(lp)
            del man["files"][rel]
            res["removed"] += 1
    save_manifest(local, man)

    todo = []
    # found: everything on the phone in the choice (the removal pass above must
    # see files under the floors too); this copies what the criteria take.
    for rel, (size, mtime) in sorted(wanted(found, exts, min_size, photo_min_size).items()):
        known = man["files"].get(rel)
        lp = _local(local, rel)
        if known and (known["size"], known["mtime"]) == (size, mtime):
            # Here already -- or sent back by an earlier batch and its local copy
            # dropped (local: False): either way, not copied again.
            res["done_before" if known.get("local") is False else "skipped"] += 1
            continue
        if known and known.get("local") is False:
            todo.append((rel, size, mtime))     # changed on the phone since: fetch again
            continue
        if known and (not os.path.exists(lp) or os.path.getsize(lp) != known["size"]):
            res["conflicts"].append(rel)        # changed on the phone AND here
            continue
        todo.append((rel, size, mtime))

    need = sum(s for _, s, _ in todo)
    free = shutil.disk_usage(local).free
    if need > free - LOCAL_SPARE:
        raise PhoneError(f"not enough disk space for the local copy: {human(need)} to copy, "
                         f"{human(free)} free in {local} (keeping {human(LOCAL_SPARE)} spare)")

    # Thousands of small photos: adb itself needs ~30 ms a file, so nothing here
    # may cost more per file. No fixed sleep (the wait returns when adb does),
    # progress at most 4 times a second, and the manifest (which grows with
    # every file) written at most every 2 s and at the end. A crash loses at
    # most 2 s of records: those files are copied again, nothing worse.
    t0, done, saved_at, said_at = time.time(), 0, time.time(), 0.0

    def progress(n, rel, cur, force=False):
        nonlocal said_at
        now = time.time()
        if force or now - said_at >= 0.25:
            said_at = now
            rate = (done + cur) / max(now - t0, 0.001)
            on_event({"type": "pull", "n": n, "of": len(todo), "rel": rel, "done": done + cur,
                      "total": need, "rate": rate, "eta": (need - done - cur) / max(rate, 1)})

    try:
        for n, (rel, size, mtime) in enumerate(todo, 1):
            if cancel and cancel.is_set():
                res["cancelled"] = True
                break
            dst = _local(local, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            # Dot-named while in flight: vidshrink never lists a half-copied file.
            part = os.path.join(os.path.dirname(dst), "." + os.path.basename(dst) + ".part")
            proc = subprocess.Popen([adb_path(), "-s", phone.serial, "pull", "-a", f"{root}/{rel}",
                                     part],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                    stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
            while True:
                try:
                    proc.wait(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if cancel and cancel.is_set():
                    proc.terminate()
                    proc.wait()
                    break
                progress(n, rel, os.path.getsize(part) if os.path.exists(part) else 0)
            err = proc.stderr.read() if proc.stderr else ""
            got = os.path.getsize(part) if os.path.exists(part) else -1
            if cancel and cancel.is_set():
                if os.path.exists(part):
                    os.unlink(part)
                res["cancelled"] = True
                break
            if proc.returncode != 0 or got != size:
                if os.path.exists(part):
                    os.unlink(part)
                res["errors"].append((rel, err.strip()[:200] or f"got {got} of {size} bytes"))
                if not phone.connected():
                    raise PhoneError("the phone was disconnected; plug it back in and try again "
                                     "(files copied so far are kept)")
                continue
            os.utime(part, (mtime, mtime))
            os.replace(part, dst)
            man["files"][rel] = {"size": size, "mtime": mtime}
            done += size
            res["pulled"] += 1
            res["bytes"] = done
            if time.time() - saved_at >= MANIFEST_SAVE_EVERY_SECONDS:
                save_manifest(local, man)
                saved_at = time.time()
            progress(n, rel, 0, force=n == len(todo))
    finally:
        save_manifest(local, man)
    return res


# ---------------------------------------------------------------- push

def local_media(local):
    out = set()
    for d, dirs, names in os.walk(local):
        dirs[:] = [x for x in dirs if not x.startswith(".")]   # .vidshrink staging
        for n in names:
            if not n.startswith(".") and is_media(n):
                out.add(os.path.relpath(os.path.join(d, n), local).replace(os.sep, "/"))
    return out


def plan(local, man=None):
    """[(action, original_rel, local_rel)]:
       replace  same name, new content        -> overwrite the phone file
       rename   original gone, one new file with its stem (X.MOV -> X.mp4)
                                              -> upload, then delete the original
       new      a video that was never on the phone (vidshrink "keep both")
       missing  deleted here, nothing replaced it -> left alone on the phone
    """
    man = man or load_manifest(local)
    if not man:
        return []
    files = man["files"]
    fresh = sorted(local_media(local) - set(files))
    by_stem = {}
    for r in fresh:
        by_stem.setdefault((os.path.dirname(r), os.path.splitext(os.path.basename(r))[0].lower()),
                           []).append(r)
    acts, claimed = [], set()
    for rel, m in sorted(files.items()):
        p = _local(local, rel)
        if m.get("local") is False and not os.path.exists(p):
            continue                            # on the phone, local copy dropped
        if os.path.exists(p):
            if os.path.getsize(p) != m["size"]:
                acts.append(("replace", rel, rel))
            continue
        key = (os.path.dirname(rel), os.path.splitext(os.path.basename(rel))[0].lower())
        cands = [c for c in by_stem.get(key, []) if c not in claimed]
        if len(cands) == 1:
            acts.append(("rename", rel, cands[0]))
            claimed.add(cands[0])
        else:
            acts.append(("missing", rel, None))
    acts += [("new", None, r) for r in fresh if r not in claimed]
    return acts


def drop_synced(local, rels=None):
    """Delete local copies that are identical to the phone's file (same size as
    the manifest records), keeping the manifest entry marked local: False so a
    later pull does not copy them again. rels limits it to those files; None
    means every file in sync. A file still waiting to be pushed differs in size
    and is kept. Returns (files, bytes) freed."""
    man = load_manifest(local)
    if not man:
        return 0, 0
    n, freed = 0, 0
    for rel in (sorted(man["files"]) if rels is None else rels):
        m = man["files"].get(rel)
        lp = _local(local, rel)
        if not m or m.get("local") is False or not os.path.isfile(lp) \
                or os.path.getsize(lp) != m["size"]:
            continue
        os.unlink(lp)
        m["local"] = False
        n, freed = n + 1, freed + m["size"]
    save_manifest(local, man)
    for d, dirs, files in sorted(os.walk(local), key=lambda x: -len(x[0])):
        if d != local and not dirs and not files:   # sub-folders emptied by the drop
            try:
                os.rmdir(d)
            except OSError:
                pass
    return n, freed


def remove_mirror(local, base=None):
    """Delete a whole local copy -- only a folder this module filled (it holds the
    manifest) -- then the <phone>/<storage>/... folders it leaves empty, never
    base itself. Nothing on the phone changes. Returns bytes freed."""
    if not os.path.isfile(os.path.join(local, MANIFEST)):
        return 0
    size = _tree_bytes(local)
    shutil.rmtree(local, ignore_errors=True)
    if not os.path.exists(local):
        unregister_copy(local)
    base = os.path.abspath(base or local)
    parent = os.path.dirname(os.path.abspath(local))
    while parent.startswith(base + os.sep):
        try:
            os.rmdir(parent)
        except OSError:
            break
        parent = os.path.dirname(parent)
    return size


def local_bytes(local):
    """(files, bytes) of the videos and photos still held locally."""
    vids = local_media(local)
    return len(vids), sum(os.path.getsize(_local(local, r)) for r in vids)


def pending(local):
    """(count, bytes_saved) of the changes push would send."""
    man = load_manifest(local)
    if not man:
        return 0, 0
    n, gain = 0, 0
    for act, orig, new in plan(local, man):
        if act != "missing":
            n += 1
            gain += (man["files"][orig]["size"] if orig else 0) - os.path.getsize(_local(local, new))
    return n, gain


def check_playable(path):
    """vidshrink verified it already; this only refuses to upload something that
    no longer opens (truncated by a crash, a stray non-video). A photo: its
    first bytes must match its extension (imgshrink.sniff)."""
    ext = os.path.splitext(path)[1].lower()
    if ext in imgshrink.IMAGE_EXTS + imgshrink.OUTPUT_EXTS:
        want = {".jpg": "jpeg", ".jpeg": "jpeg", ".jpe": "jpeg"}.get(ext, ext[1:])
        return os.path.getsize(path) > 0 and imgshrink.sniff(path) == want
    from vidshrink_core import tool
    r = subprocess.run([tool("ffprobe"), "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=codec_name:format=duration", "-of", "json", path],
                       capture_output=True, text=True, creationflags=NO_WINDOW)
    try:
        j = json.loads(r.stdout)
        return bool(j["streams"]) and float(j["format"]["duration"]) > 0
    except (ValueError, KeyError, TypeError):
        return False


def _scripts(head, lines):
    """Phone shell scripts: head, then as many of lines as fit in
    ADB_SHELL_COMMAND_MAX_CHARS, in order (usually one)."""
    scripts, cur, size = [], [], len(head)
    for line in lines:
        if cur and size + 1 + len(line) > ADB_SHELL_COMMAND_MAX_CHARS:
            scripts.append("\n".join([head] + cur))
            cur, size = [], len(head)
        cur.append(line)
        size += 1 + len(line)
    if cur:
        scripts.append("\n".join([head] + cur))
    return scripts


# What is at many paths, read by ONE `stat` command per PHONE_FILES_PER_COMMAND
# paths (a program started per path costs ~15 ms on the phone: seconds per
# batch). One line per path that exists: raw mode in hex, size, date, then the
# path exactly as given; nothing for a missing one (its error goes nowhere).
_STAT_FORMAT = "'%f %s %Y %n'"


def _stat_cmds(paths):
    return [f"stat -c {_STAT_FORMAT} -- "
            + " ".join(sh(p) for p in paths[i:i + PHONE_FILES_PER_COMMAND]) + " 2>/dev/null"
            for i in range(0, len(paths), PHONE_FILES_PER_COMMAND)]


def _parse_stats(out, paths):
    """{path: (size, mtime)} for a regular file, {path: None} for anything else
    there (a folder, a link), no key where nothing exists. A path holding a
    newline cannot be read back: it counts as missing (so is never touched)."""
    want, found = set(paths), {}
    for line in out.splitlines():
        parts = line.split(" ", 3)
        if len(parts) != 4 or parts[3] not in want:
            continue
        try:
            mode, size, mtime = int(parts[0], 16), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        found[parts[3]] = (size, mtime) if mode & 0o170000 == 0o100000 else None
    return found


def stat_many(phone, paths, before=""):
    """What is at each of paths (_parse_stats), in one adb call (more only past
    ADB_SHELL_COMMAND_MAX_CHARS). before: shell lines run first (cd, mkdir...)."""
    found = {}
    for script in _scripts(before or "true", _stat_cmds(paths)):
        found.update(_parse_stats(phone.shell(script), paths))
    return found


def push_seconds(files, nbytes):
    """About how long push takes for files totalling nbytes, over USB 2: the
    upload, plus moving each file into place (overlapped with the next batch's
    upload, so mostly hidden), plus one media scan per folder."""
    return nbytes / PUSH_BYTES_PER_SECOND + files * PUSH_SECONDS_PER_FILE


def push(local, on_event=None, cancel=None, serial=None):
    """Send what vidshrink changed in local back to the phone it came from, in
    batches of up to PUSH_BATCH_FILES files (and PUSH_BATCH_BYTES):

    1. One adb call checks the whole batch on the phone (what is at each
       destination, each original unchanged since it was copied) and one `df`
       the room.
    2. The files are uploaded, PUSH_STREAMS `adb push` commands at once, into a
       hidden staging folder (PUSH_STAGING) beside their destination: the
       Gallery never shows a half-sent file. adb keeps each file's date.
    3. One script moves them into place (`mv -f` over an unchanged original,
       `mv -n` for a new name: never over another file), checks every result,
       then the originals of renamed files are deleted (only if unchanged).
       This runs while the next batch uploads.
    4. The phone's media index is refreshed once per folder at the very end,
       not once per file (~1.5 s each: hours for thousands of photos).

    No per-file call to the phone anywhere. Events: {"type": "push", "n", "of",
    "rel", "action"} once per file as its upload starts (or as it is found
    already sent, or refused), then one with action "scan" per folder.

    Returns {"done", "of", "freed", "errors": [(rel, why)], "missing": [rel],
             "stopped": reason or None, "sent": [local rel now on the phone]}."""
    with _busy(local):
        return _push(local, on_event, cancel, serial)


_PHONE_GONE = "the phone was disconnected (or stopped answering)"


def _push(local, on_event, cancel, serial):
    on_event = on_event or (lambda e: None)
    man = load_manifest(local)
    if not man:
        raise PhoneError(f"{local} is not a phone copy (no {MANIFEST})")
    root = man["remote_root"]
    acts = plan(local, man)
    work = [x for x in acts if x[0] != "missing"]
    res = {"done": 0, "of": len(work), "freed": 0, "errors": [], "sent": [],
           "missing": [o for a, o, _ in acts if a == "missing"], "stopped": None}
    if not work and not man.get("unscanned"):
        return res
    phone = Phone(serial or man["serial"], man.get("model", ""))
    if not phone.connected():
        raise PhoneError(f"phone {man.get('model') or ''} ({man['serial']}) is not connected "
                         "over adb -- plug it in, unlock it, and try again")
    sends = [_Send(local, man, *w) for w in work]
    folders = sorted({f.folder for f in sends})
    try:
        _clean_staging(phone, root, folders)
        _push_files(phone, local, man, root, sends, res, on_event, cancel)
    except (PhoneError, subprocess.TimeoutExpired):
        res["stopped"] = _PHONE_GONE
    finally:
        try:
            if res["stopped"] != _PHONE_GONE:
                _clean_staging(phone, root, folders)
        finally:
            save_manifest(local, man)
    if man.get("unscanned") and res["stopped"] != _PHONE_GONE:
        try:
            _scan_folders(phone, root, man, len(work), on_event)
        except (PhoneError, subprocess.TimeoutExpired):
            pass                  # the folders stay listed: the next push scans them
        save_manifest(local, man)
    return res


def _clean_staging(phone, root, folders):
    """Remove the staging folders (and the upload temps of versions before 0.1.2)
    of the folders this push sends to: what a crash or a pulled cable left."""
    lines = []
    for d in folders:
        at = f"./{d}" if d else "."
        lines.append(f"rm -rf -- {sh(at + '/' + PUSH_STAGING)}; "
                     f"rm -f -- {sh(at)}/.*.phonesync.tmp 2>/dev/null")
    for script in _scripts(f"cd {sh(root)} || exit 1", lines):
        phone.shell(script + "\ntrue")


class _Send:
    """One file of a push: where it goes, what it replaces, what became of it."""

    def __init__(self, local, man, act, orig, new):
        self.act, self.orig, self.new = act, orig, new
        self.lp = _local(local, new)
        self.size = os.path.getsize(self.lp)
        self.m = man["files"][orig] if orig else None          # the original, as pulled
        self.mtime = int(self.m["mtime"] if self.m else os.path.getmtime(self.lp))
        folder, _, name = new.rpartition("/")
        self.folder = folder                                   # relative to the phone folder
        at = f"./{folder}" if folder else "."
        self.dest = f"{at}/{name}"                             # relative paths, from root
        self.staged = f"{at}/{PUSH_STAGING}/{name}"
        self.staging = man["remote_root"] + (f"/{folder}" if folder else "") + "/" + PUSH_STAGING
        self.orig_at = f"./{orig}" if orig else None
        self.landed = False     # already on the phone (sent before a crash)
        self.uploaded = False   # its upload ran (checked in staging by _finish_batch)
        self.upload_err = None  # what adb said, if its command failed
        self.error = None       # (rel, why) once refused or failed
        self.status = None      # set by _finish_batch: "ok", "kept" or an _FINISH_ERRORS key


_FINISH_ERRORS = {
    "short": "upload failed: its size or date on the phone is wrong",
    "changed": "changed on the phone since it was copied; left as it is",
    "taken": "a file of that name is already on the phone; not replaced",
    "wrong": "moved into place, but its size or date on the phone is wrong",
    "lost": "no answer from the phone",
}


def _push_files(phone, local, man, root, sends, res, on_event, cancel):
    left = collections.deque(sends)
    told = 0

    def tell(f):
        nonlocal told
        told += 1
        on_event({"type": "push", "n": told, "of": len(sends), "rel": f.orig or f.new,
                  "action": f.act})

    # Batch k is moved into place (its own adb calls, in this thread) while batch
    # k+1 uploads: the phone's work per file hides behind the USB transfer. The
    # manifest is changed only here, in this thread, and saved at most every
    # MANIFEST_SAVE_EVERY_SECONDS and at the end: after a crash, a file already
    # on the phone (same size and date) is recognised as sent and recorded then.
    saved_at = time.monotonic()
    finishing = None
    with concurrent.futures.ThreadPoolExecutor(1) as finisher:
        try:
            while left and not res["stopped"]:
                if cancel and cancel.is_set():
                    res["stopped"] = "cancelled"
                    break
                batch = [left.popleft()]
                nbytes = batch[0].size
                while (left and len(batch) < PUSH_BATCH_FILES
                       and nbytes + left[0].size <= PUSH_BATCH_BYTES):
                    nbytes += left[0].size
                    batch.append(left.popleft())
                send = _check_batch(phone, root, batch, left, res, tell)
                _upload_batch(phone, root, send, tell, cancel)
                if finishing is not None:
                    _record_batch(man, res, finishing.result(), root)
                finishing = finisher.submit(_finish_batch, phone, root, batch)
                if time.monotonic() - saved_at >= MANIFEST_SAVE_EVERY_SECONDS:
                    save_manifest(local, man)
                    saved_at = time.monotonic()
        finally:
            if finishing is not None:
                try:
                    _record_batch(man, res, finishing.result(), root)
                except (PhoneError, subprocess.TimeoutExpired):
                    res["stopped"] = _PHONE_GONE


def _check_batch(phone, root, batch, left, res, tell):
    """One adb call for the whole batch (and its staging folders made), one df.
    Returns the files to upload; the others are found already sent, refused,
    or put back at the front of left (no room yet: the batch's replacements
    free some). No room at all stops the push."""
    paths = sorted({f.dest for f in batch} | {f.orig_at for f in batch if f.orig_at})
    mk = " ".join(sorted({sh(f.staging) for f in batch}))
    st = stat_many(phone, paths, before=f"cd {sh(root)} || exit 1\nmkdir -p -- {mk}")
    send = []
    for f in batch:
        if st.get(f.dest) == (f.size, f.mtime):
            # Sent before a crash or a pulled cable, but not recorded: the file at
            # dest has exactly this size and the date push gives it.
            f.landed = True
        elif f.m and st.get(f.orig_at) != (f.m["size"], f.m["mtime"]):
            f.error = (f.orig, "changed or gone on the phone since it was copied; left as it is")
        elif f.act != "replace" and f.dest in st:
            f.error = (f.new, f"{root}/{f.new} already exists on the phone")
        elif not check_playable(f.lp):
            f.error = (f.new, "does not open here (damaged?); not sent")
        else:
            send.append(f)
            continue
        tell(f)
    free = phone.free(root)
    if free is not None:
        # A replacement needs room for the new copy before the old one goes.
        room, fits = free - PHONE_MARGIN, 0
        while fits < len(send) and send[fits].size <= room:
            room -= send[fits].size
            fits += 1
        if fits < len(send):
            if not fits:
                res["stopped"] = (f"the phone is too full ({human(free)} free) for "
                                  f"{send[0].new} ({human(send[0].size)})")
            left.extendleft(reversed(send[fits:]))
            for f in send[fits:]:
                batch.remove(f)
            send = send[:fits]
    return send


def _upload_batch(phone, root, files, tell, cancel):
    """Upload files into their staging folders: `adb push` of up to
    PUSH_FILES_PER_COMMAND files of one folder per command, PUSH_STREAMS commands
    at once. adb keeps each file's date, so it is set here first. Sets
    f.uploaded, or f.error. A cancel starts no more and ends those under way."""
    for f in files:
        if int(os.path.getmtime(f.lp)) != f.mtime:
            os.utime(f.lp, (f.mtime, f.mtime))
    by_folder = {}
    for f in files:
        by_folder.setdefault(f.folder, []).append(f)
    commands = [fs[i:i + PUSH_FILES_PER_COMMAND]
                for fs in by_folder.values() for i in range(0, len(fs), PUSH_FILES_PER_COMMAND)]
    live = set()

    def run(group):
        proc = subprocess.Popen([adb_path(), "-s", phone.serial, "push",
                                 *[f.lp for f in group], group[0].staging + "/"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        live.add(proc)
        try:
            return proc.communicate()[1], proc.returncode
        finally:
            live.discard(proc)

    waiting, running = collections.deque(commands), {}
    with concurrent.futures.ThreadPoolExecutor(PUSH_STREAMS) as pool:
        while waiting or running:
            cancelled = cancel is not None and cancel.is_set()
            if cancelled:
                for proc in list(live):
                    proc.terminate()
            while waiting and len(running) < PUSH_STREAMS and not cancelled:
                group = waiting.popleft()
                for f in group:
                    tell(f)
                running[pool.submit(run, group)] = group
            if not running:
                break
            done, _ = concurrent.futures.wait(running, timeout=0.25,
                                              return_when=concurrent.futures.FIRST_COMPLETED)
            for fut in done:
                group = running.pop(fut)
                err, code = fut.result()
                for f in group:
                    # Even if adb failed part way, most of the group may be there:
                    # each is checked in staging (size and date) by _finish_batch.
                    # Cut short by a cancel: left in staging, removed at the end.
                    f.uploaded = not cancelled
                    if code != 0:
                        f.upload_err = err.strip()[:200] or f"adb exited {code}"
    # Never started (a cancel): nothing of them on the phone, not told, not sent.


def _finish_batch(phone, root, batch):
    """Move a batch's uploaded files into place and check them: three adb calls
    for the whole batch, whatever its size. Sets f.status for each file
    uploaded or found already sent; returns the batch."""
    cd = f"cd {sh(root)} || exit 1"
    up = [f for f in batch if f.uploaded]
    # 1. What was uploaded (size and date), and the destinations as they are now.
    paths = sorted({f.staged for f in up} | {f.dest for f in up}
                   | {f.orig_at for f in batch if f.orig_at and (f.uploaded or f.landed)})
    st = stat_many(phone, paths, before=cd)
    move_f, move_n, drop = {}, {}, []
    for f in up:
        if st.get(f.staged) != (f.size, f.mtime):
            f.status = "short"
            drop.append(f.staged)
        elif f.act == "replace" and st.get(f.dest) != (f.m["size"], f.m["mtime"]):
            f.status = "changed"         # the original changed meanwhile: not ours to overwrite
            drop.append(f.staged)
        elif f.act != "replace" and f.dest in st:
            f.status = "taken"
            drop.append(f.staged)
        else:
            (move_f if f.act == "replace" else move_n).setdefault(f.folder, []).append(f)
    # 2. Move into place, one mv per folder and kind, then check each result.
    lines = []
    for flag, groups in (("-f", move_f), ("-n", move_n)):
        for folder, fs in groups.items():
            at = f"./{folder}" if folder else "."
            for i in range(0, len(fs), PHONE_FILES_PER_COMMAND):
                lines.append(f"mv {flag} -- "
                             + " ".join(sh(f.staged) for f in fs[i:i + PHONE_FILES_PER_COMMAND])
                             + f" {sh(at)}/")
    if drop:
        lines.append("rm -f -- " + " ".join(sh(x) for x in drop))
    moved = [f for groups in (move_f, move_n) for fs in groups.values() for f in fs]
    check = sorted({f.dest for f in moved} | {f.staged for f in moved})
    if lines or check:
        out = ""
        for script in _scripts(cd, lines + ["true"] + _stat_cmds(check)):
            out += phone.shell(script) + "\n"
        after = _parse_stats(out, check)
    else:
        after = {}
    for f in moved:
        if after.get(f.dest) == (f.size, f.mtime) and f.staged not in after:
            f.status = "ok"
        elif f.staged in after:            # mv -n left it: the name was taken meanwhile
            f.status = "taken"
        else:
            f.status = "wrong"
    # 3. The originals of renamed files: deleted only if unchanged since copied.
    gone = [f for f in batch if f.act == "rename" and (f.status == "ok" or f.landed)
            and st.get(f.orig_at) == (f.m["size"], f.m["mtime"])]
    for f in batch:
        if f.landed and f.status is None:
            f.status = "ok"
    if gone:
        rm = [f.orig_at for f in gone]
        out = ""
        for script in _scripts(cd, ["rm -f -- " + " ".join(sh(x) for x in rm[i:i + PHONE_FILES_PER_COMMAND])
                                    for i in range(0, len(rm), PHONE_FILES_PER_COMMAND)]
                               + ["true"] + _stat_cmds(rm)):
            out += phone.shell(script) + "\n"
        still = _parse_stats(out, rm)
        for f in gone:
            if f.orig_at in still:
                f.status = "kept"
    return batch


def _record_batch(man, res, batch, root):
    """Record a finished batch: in the manifest, the result, and the folders to
    re-index at the end."""
    for f in batch:
        if f.error:
            res["errors"].append(f.error)
        if f.status in ("ok", "kept"):
            if f.act == "rename":
                man["files"].pop(f.orig, None)
            man["files"][f.new] = {"size": f.size, "mtime": f.mtime}
            res["sent"].append(f.new)
            res["freed"] += (f.m["size"] if f.m else 0) - f.size
            res["done"] += 1
            folder = f"{root}/{f.folder}" if f.folder else root
            unscanned = man.setdefault("unscanned", [])
            if folder not in unscanned:
                unscanned.append(folder)
            if f.status == "kept":
                res["errors"].append((f.orig, f"{f.new} is on the phone but {f.orig} could not "
                                              "be deleted"))
        elif f.status is not None:
            why = _FINISH_ERRORS.get(f.status, f.status)
            if f.status == "short" and f.upload_err:
                why = f"upload failed: {f.upload_err}"
            res["errors"].append((f.orig if f.status == "changed" else f.new, why))


def _scan_folders(phone, root, man, of, on_event):
    """One media scan per folder that received files, at the end of the push:
    a scan reads sub-folders too, so a folder inside another one on the list is
    not scanned again. adb's renames reach the index only as bare rows (no size,
    date or dimensions) until then. The list is kept in the manifest
    ("unscanned"): a push cut short leaves it to the next one."""
    folders = sorted(set(man["unscanned"]))
    tops = [d for d in folders if not any(d.startswith(t + "/") for t in folders if t != d)]
    for d in tops:
        on_event({"type": "push", "n": of, "of": of, "action": "scan",
                  "rel": "updating the phone's media index (the Gallery): "
                         + (d[len(root) + 1:] or d)})
        phone.media_scan(d)
        man["unscanned"] = [x for x in man["unscanned"] if x != d and not x.startswith(d + "/")]
    del man["unscanned"]


# ---------------------------------------------------------------- CLI

def _pick(serial):
    devs = devices()
    ready = [(s, m) for s, st, m in devs if st == "device"]
    if serial:
        hit = [d for d in ready if d[0] == serial]
        if not hit:
            sys.exit(f"phone {serial} is not connected (or not authorised for adb)")
        return Phone(*hit[0])
    if len(ready) == 1:
        return Phone(*ready[0])
    if not ready:
        hint = (" -- unlock the phone and accept the USB debugging prompt"
                if any(st == "unauthorized" for _, st, _ in devs) else "")
        sys.exit("no phone found over adb" + hint)
    sys.exit("several phones connected; pick one with --serial " + " / ".join(s for s, _ in ready))


def _cli_pull(a):
    phone = _pick(a.serial)
    local = os.path.abspath(os.path.expanduser(a.local))
    if a.dry_run:
        root = normalize_remote(a.remote)
        only = norm_only(a.only)
        a.recursive = a.recursive or bool(only)
        found = {r: v for r, v in phone.list_media(root, a.recursive).items() if selected(r, only)}
        man = load_manifest(local) or {"files": {}}
        take = wanted(found, None, a.min_size, a.photo_min_size)
        todo = [(r, s) for r, (s, t) in sorted(take.items())
                if (man["files"].get(r, {}).get("size"), man["files"].get(r, {}).get("mtime")) != (s, t)]
        for r, s in todo:
            print(f"  would pull {r}  {human(s)}")
        print(f"{root}: {len(found)} file(s), {len(todo)} to pull ({human(sum(s for _, s in todo))})")
        return

    def ev(e):
        if e["type"] == "pull":
            print(f"\r  [{e['n']}/{e['of']}] {human(e['done'])} of {human(e['total'])} "
                  f"({human(e['rate'])}/s, {hms(e['eta'])} left)  ",
                  end="", flush=True)
    try:
        r = pull(phone, a.remote, local, min_size=a.min_size, photo_min_size=a.photo_min_size,
                 recursive=a.recursive or bool(a.only), on_event=ev, only=a.only)
    except PhoneError as e:
        sys.exit(str(e))
    print(f"\n{r['found']} file(s) on the phone: pulled {r['pulled']} ({human(r['bytes'])}), "
          f"{r['skipped']} already here"
          + (f", {r['done_before']} already sent back" if r["done_before"] else "")
          + (f", {r['removed']} removed (gone from the phone)"
                                            if r["removed"] else ""))
    for rel in r["conflicts"]:
        print(f"  [SKIP] {rel}: changed on the phone since it was pulled, and changed here too")
    for rel, why in r["errors"]:
        print(f"  [ERROR] {rel}: {why}")
    print(f"next: vidshrink on {local}, apply, then: phonesync.py push {shlex.quote(local)}")


def _cli_push(a, dry_run):
    local = os.path.abspath(os.path.expanduser(a.local))
    man = load_manifest(local)
    if not man:
        sys.exit(f"{local} was not filled by `phonesync.py pull` (no {MANIFEST})")
    acts = plan(local, man)
    print(f"{local} -> {man['remote_root']}")
    for act, orig, new in acts:
        if act == "missing":
            print(f"  [LEFT ALONE] {orig}: deleted here without a replacement")
            continue
        size = human(os.path.getsize(_local(local, new)))
        if act == "replace":
            print(f"  replace {orig}  {human(man['files'][orig]['size'])} -> {size}")
        elif act == "rename":
            print(f"  replace {orig}  {human(man['files'][orig]['size'])} -> {new} {size}")
        else:
            print(f"  add     {new}  {size}")
    n, gain = pending(local)
    print(f"{n} change(s), phone space {'freed' if gain >= 0 else 'used'}: {human(abs(gain))}")
    if dry_run:
        return
    if n:
        try:
            r = push(local, serial=a.serial,
                     on_event=lambda e: print(f"  [{e['n']}/{e['of']}] {e['rel']}", flush=True))
        except PhoneError as e:
            sys.exit(str(e))
        for rel, why in r["errors"]:
            print(f"  [NOT DONE] {rel}: {why}")
        if r["stopped"]:
            print(f"  [STOPPED] {r['stopped']}")
        print(f"pushed {r['done']}/{r['of']}, phone space freed: {human(r['freed'])}")
    if getattr(a, "drop_local", False):
        n_drop, b_drop = drop_synced(local)
        print(f"local copies deleted: {n_drop} ({human(b_drop)})")


def batches_using(local):
    """vidshrink batches whose source folder is this local copy."""
    from vidshrink_core import Job
    local = os.path.abspath(local)
    return [j for j in Job.list_all() if os.path.abspath(j.data["source_root"]) == local]


def _cli_copies(a):
    bases = [os.path.expanduser(b) for b in a.base]
    if a.delete:
        local = os.path.abspath(os.path.expanduser(a.delete))
        if not os.path.isfile(os.path.join(local, MANIFEST)):
            sys.exit(f"{local} is not a phone copy (no {MANIFEST})")
        users = batches_using(local)
        if users:
            sys.exit(f"batch \"{users[0].data['name']}\" uses {local}: delete the batch "
                     "(vidshrink.py forget, or the GUI's Batches page) first")
        n_pend, _ = pending(local)
        if n_pend and not a.yes:
            sys.exit(f"{n_pend} result(s) in {local} never reached the phone; send them with "
                     "`phonesync.py push`, or add --yes to delete them anyway")
        print(f"deleted {local} ({human(remove_mirror(local))})")
        return
    rows = list_copies(bases)
    if not rows:
        print("no local copies of phone folders")
        return
    for r in rows:
        users = batches_using(r["path"])
        print(f"{r['model'] or r['serial']}: {r['remote_root']}\n  {r['path']}\n"
              f"  {human(r['bytes'])} -- {count_text(r)} here, {r['sent']} sent back"
              + (f", {r['pending']} NOT SENT yet" if r["pending"] else "")
              + (", manifest unreadable" if r["damaged"] else "")
              + ("\n  used by: " + ", ".join(j.data["name"] for j in users) if users
                 else "\n  no batch uses it"))
    print(f"\ntotal {human(sum(r['bytes'] for r in rows))}; "
          "delete one with: phonesync.py copies --delete <folder>")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("Why not mount")[0].strip(),
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serial", help="adb serial when several phones are connected")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pull", help="copy a phone folder's videos and photos here, dates kept")
    p.add_argument("remote", help="phone folder, e.g. DCIM/Camera (relative = internal storage)")
    p.add_argument("local", help="local folder to fill (created if needed)")
    p.add_argument("-r", "--recursive", action="store_true", help="include sub-folders")
    p.add_argument("--only", action="append", metavar="SUB",
                   help="only this sub-folder of the phone folder and everything in it "
                        "(repeatable; implies -r)")
    # The same floors, units and defaults as the wizard's Source page and
    # `vidshrink.py new`: videos and photos apart.
    p.add_argument("--min-size", type=parse_size, default=VIDEO_EXAMINE_MIN, metavar="SIZE",
                   help=f"skip videos smaller than this (500K, 5M, 1G; default {human(VIDEO_EXAMINE_MIN)})")
    p.add_argument("--photo-min-size", type=parse_size, default=PHOTO_EXAMINE_MIN, metavar="SIZE",
                   help="skip photos smaller than this (default: every size)")
    p.add_argument("--dry-run", action="store_true", help="list what would be pulled")
    for name, hlp in (("status", "show what push would change (changes nothing)"),
                      ("push", "send vidshrink's results back to the phone")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("local", help="a folder filled by `pull`")
        if name == "push":
            p.add_argument("--dry-run", action="store_true", help="same as status")
            p.add_argument("--drop-local", action="store_true",
                           help="afterwards, delete every local copy identical to the "
                                "phone's file (kept: anything not sent)")
    p = sub.add_parser("copies", help="list the local copies of phone folders (also ones a "
                                      "crash left behind), or delete one")
    p.add_argument("--base", action="append", default=[],
                   help="also search this folder for copies (repeatable)")
    p.add_argument("--delete", metavar="FOLDER", help="delete this local copy (the phone is "
                   "not touched)")
    p.add_argument("--yes", action="store_true", help="delete even if results were never sent")
    a = ap.parse_args()
    if a.cmd == "copies":
        _cli_copies(a)
        return
    if not adb_path():
        sys.exit("adb not found (Fedora: sudo dnf install android-tools)")
    if a.cmd == "pull":
        _cli_pull(a)
    else:
        _cli_push(a, dry_run=(a.cmd == "status" or getattr(a, "dry_run", False)))


if __name__ == "__main__":
    main()
