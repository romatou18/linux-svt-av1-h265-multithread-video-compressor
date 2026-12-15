# Changelog

The major fixes, with what was measured. The details are in
[VIDSHRINK_NOTES.md](VIDSHRINK_NOTES.md), under the headings named here.

## Since 0.1.1 (2026-12-15)

### Send to phone: batched, 35× faster
- **Before:** 3.6 s a photo, about 9 hours for 9,000. The copy itself was not
  the cost: each file made ~12 separate adb calls, including two media scans
  of ~1.5 s each.
- **Now:** batches of 100 files.
  - One call checks the whole batch on the phone.
  - Two `adb push` commands upload it into a hidden staging folder.
  - One script moves it into place and checks it, while the next batch
    uploads.
  - The media index is refreshed once per folder at the end.
- **Speed:** 100 photos in 10.4 s, about 100 ms a photo. Big files run at the
  USB 2 limit, ~18 MB/s.
- **Safety, unchanged:**
  - nothing half-sent is ever visible in the Gallery;
  - an original changed on the phone is left alone;
  - a taken name is never overwritten;
  - a crash is finished cleanly by the next send.
- **Tried and dropped:**
  - tar streams: no faster than `adb push`;
  - staging in `/data/local/tmp`: another file system, so a full copy
    through the media layer;
  - raw storage paths: closed to adb on Android 16.
- Notes: *Send to phone: batched, 35× faster*.

### Encode page: no full recount per progress tick
- **Before:** the window's main thread was busy 60% of the time during a run.
  It counted all 6,469 files (4 ms) on every event, ~65 a second, only to
  enable Review ▸.
- **Now:**
  - files are found through an index (`Job.item`);
  - the buttons and their counts refresh at most every 2 s, and at once on a
    click or a change of run state.
- **Measured:**
  - a progress tick went from 3.37 ms to 0.02 ms;
  - on the live run, the main thread went from 60% to 25% busy.
- Notes: *The Encode page recounted the whole batch on every progress tick*.

### `kill -USR1` prints every thread's stack
- In the GUI and the CLI, without stopping the run. Not on Windows.
- py-spy works too, without sudo: see README, *When it looks stuck or slow*.

## 0.1.1 (2026-12-15)

### Photo workers no longer wait for the batch file
- **Before:** the photo workers went busy and idle together in waves (htop).
  Each file's save wrote the whole 9 MB batch file while holding the batch's
  lock, so every slot queued behind it. The busy share was 42%.
- **Now:**
  - saves run in the background, at most once a second;
  - only the changed files are written to the history;
  - nothing slow runs under the lock.
- **Measured:** 11 of 12 workers at 96–101% busy, ~2.3× faster photos. A
  slot's worst wait went from 1.64 s to 2 ms.
- Notes: *Photo workers stood idle half the time*.

### Review and Apply in under a second; resizable columns
- **Before:**
  - a decision on 1,200 selected rows took 199 s;
  - "Undecided → Keep smaller" took 230 s;
  - Apply ran at ~1 file a second;
  - columns could not be resized.

  Qt re-measured every row on every cell change (167 ms a row), and Apply
  saved the whole batch after each file.
- **Now:**
  - columns are fitted once after changes, at most once a second, and can be
    resized by hand;
  - Apply saves at most once a second;
  - selection is built once.
- **Measured:**
  - a decision on 1,200 rows: 0.41 s;
  - Keep smaller on all: 0.6 s;
  - Apply of 1,200 "keep original": 0.2 s.
- Notes: *Review and Apply took minutes on a big batch*.

### Batches live in SQLite
- **Change:** each batch's files are rows in `vidshrink.db`, beside the
  history, and saving writes only the files that changed, in one transaction.
- **Import:** batch files from 0.1 are imported once, then kept in
  `jobs/imported/`. The database is backed up first
  (`vidshrink.db.before-0.1.1`).
- **Measured:** one file's save takes 11–12 ms, and a slot's worst wait is
  0.6 ms. A killed writer leaves a whole database.
- Notes: *Batches live in SQLite (version 0.1.1)*.

### Phone batches: dropped local copies
- **The problem:** after Apply, the local copies a batch is done with are
  deleted. A later "Change format" re-queued them, and they failed at once
  with "source file is gone" (1,044 on the user's batch).
- **Now:**
  - with the phone connected, each one is copied back from the phone when
    its turn comes, then encoded;
  - without the phone, it is left as it is, with the reason.
- **Measured:** all 1,044 copied back on the user's batch, without a failure.
- Notes: *Change format on a phone batch failed the files whose copies were
  dropped*.

## 0.1

Photos (JPEG XL, WebP, HEIC) with texture-aware checks, the history database,
camera footage support, subfolder choice for phone folders, and the
photos-only wording.
