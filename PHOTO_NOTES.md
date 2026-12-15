# Photos: imgshrink.py — notes and measurements

`imgshrink.py` recompresses JPEG and PNG photos to **JPEG XL**, **WebP** or
**HEIC**. It is a port of the photo pipeline of GIF Shrink, the Android app
(`~/dev/labs/androidVideo/gifshrink`, `image/ImageInspector.kt`, `Ssim.kt`,
`ImagePlan.kt`, `PhotoRunner.kt`). The algorithms and constants are the app's,
so its calibrated quality targets hold here too.

Status (2026-12-15): the module, its worker mode and the parallelism
benchmark are done and tested; vidshrink's batches (GUI and CLI) do not use it
yet. The integration, the per-batch defaults and the source classifier come next.

## Per photo

1. **Headers only**, no pixel decoded (`inspect`):
   - size, colour components, PNG bit depth;
   - the JPEG's quality, estimated from its luminance quantization table;
   - EXIF and ICC present, progressive or baseline;
   - what a re-encode would destroy. Those photos are left alone, with the reason:
     - a motion photo's video (XMP `MotionPhoto`/`MicroVideo`, or a Samsung SEF `MotionPhoto` entry);
     - depth / Live Focus data (SEF `DualShot`, `Live_Focus`, `Bokeh`…);
     - an Ultra HDR gain map (XMP `hdrgm:`);
     - an MPF secondary picture;
     - an animated PNG's frames.
   - Other Samsung trailer entries are named in the notes ("Samsung extras not
     carried"). `Image_UTC_Data`, on most Samsung photos, is harmless: EXIF has the time.
2. **JPEG → JPEG XL, lossless:** `cjxl` repacks the JPEG's own coefficients.
   - `djxl` must rebuild the JPEG **byte for byte** (SHA-256).
   - EXIF, ICC and every other byte come back with it.
   - Kept if it saves at least 5%: it costs no quality at all.
3. **Otherwise, pixels.**
   - Decoded and turned **upright**: the EXIF orientation is applied, then set to 1. Android
     ignores EXIF orientation in WebP (measured in the app: a rotated photo came out on its side).
   - The ICC profile is kept.
   - Transparency is filled with white only for HEIC, and flagged.
   - CMYK JPEGs (print files) are skipped: their colours would change.
4. **Quality search** on a mosaic of 16 native-resolution 256 px tiles, spread over the photo
   and snapped to the 16 px block grid.
   - Each trial is encoded, decoded back and compared with the original by luma SSIM.
     SSIM always measures the compressed result.
   - The top of the range goes first; then a binary search, at most 7 trials. The smallest
     passing result wins.
5. **One full encode** at the chosen quality.
   - exiftool copies EXIF and XMP (date, GPS, camera), with Orientation 1, the new size and
     no stale thumbnail.
   - The file time is restored.
6. **Gates on the written file:**
   - decoded again, it must have the same shape;
   - SSIM on full-resolution tiles ≥ target − 0.005, or identical pixels for lossless;
   - the capture date and location must still be there.
7. **Kept only if at least 15% smaller** (`MIN_SAVING`, the app's 0.85 keep fraction).
   Otherwise the outcome is "not worth it" and the original stays.

### Tiers

| tier | SSIM target | about JPEG |
|---|---|---|
| Small | 0.955 | q80 |
| Balanced | 0.970 | q90 |
| High | 0.985 | q95 |

The targets were calibrated in the app on a real Samsung photo. Its mosaic
scored 0.954 at JPEG q80, 0.972 at q90 and 0.996 at q95. SSIM is harsh on
smoothed sensor noise, so these read lower than "looks identical" suggests.
**Custom** is a fixed encoder quality: no search and no floors; the scores are
still measured and recorded.

These are the **Brightness** check's floors. Since 2026-12-15 a batch can tick
other checks too (texture, colour, ssimulacra2), each with its own floors per
tier: see "Checks beyond brightness" below.

### Formats

| | quality range | alpha | lossless | tool |
|---|---|---|---|---|
| JPEG XL | 50–95 (distance `0.1 + (100−q)·0.09`, effort 7) | yes | JPEG repack; PNG `-d 0` | `cjxl`/`djxl` (Fedora `libjxl-utils`) |
| WebP | 50–95 (method 4) | yes | `-z 6` equivalent, exact colour under transparency | Pillow (libwebp) |
| HEIC | 30–95 | no (filled white) | no | `pillow-heif` (bundles libheif + x265) |

- **16-bit PNG:**
  - lossless JXL straight from the file keeps the depth, checked by ImageMagick (`compare -metric AE`);
  - lossless WebP is refused: it holds 8 bits per channel.
- **Samsung Gallery cannot show `.jxl`** (measured in the app).

## Port parity (tested 2026-12-15)

- **SSIM:** the numpy version (integral images) was checked against a
  line-by-line Python transcription of `Ssim.kt` on random planes of
  64×64, 53×37, 8×8, 17×9, 7×5 and 3×100. They agree to 15 decimals, so the
  app's calibrated targets apply unchanged. The luma on white matches bit for bit.
- **The app's own test properties all pass:**
  - SSIM: identity scores exactly 1.0, more noise scores lower, colour under alpha 0 is
    ignored, one damaged region lowers the tile score;
  - tiles and search: 16 aligned tiles on 12 MP, a 1024×1024 mosaic, fewer columns on thin
    images, one 144 px tile on 200×150, the search lands at q81 for the model's q80
    threshold in 5 trials, an unreachable target returns q95 unreached;
  - JPEG quality estimated within 2 for IJG q50–100, progressive included;
  - EXIF, PNG alpha, palette tRNS and APNG detected;
  - hand-built MPF, motion XMP, `hdrgm`, and SEF trailers (UTC harmless, MotionPhoto,
    Background_Distortion, other extras named).
- **One deliberate difference: the mosaic's layout when there are fewer than 16 tiles.**
  - The app lays the tiles 4 wide whatever their number. A photo with 6 tiles (800×600)
    then leaves 2 empty cells. An empty cell is identical in the reference and in every
    trial, so it scores a perfect 1.0 and lifts the mosaic's score.
  - Measured on an 800×600 PNG with transparency → HEIC Balanced (2026-12-15): the
    search accepted q40 at 0.973 on the mosaic, but the same encode scored 0.964 on the
    real tiles. The final check (target − 0.005 = 0.965) then failed the photo.
  - Here the mosaic keeps the grid the tiles came from (3×2 for 800×600, 2×4 for a tall
    600×3000), so there are no empty cells. The same photo now passes: q44, 0.973.
  - For 16 tiles (any photo of 1024 px or more on both sides) both layouts are the same,
    so the app's calibration is unchanged. **The app likely has the same effect on small
    images**; worth checking there.

## End-to-end tests (WebP, 2026-12-15)

Synthetic photo-like JPEGs (`gen.py` in the scratch tests):
- 1/f "natural" texture, hard-edged shapes, a smooth sky, lens blur and sensor noise;
- 4000×3000 at q95 4:2:0, 3.7–4.4 MB, like a phone camera;
- EXIF camera, date and GPS; every third one has Orientation 6.

| case | result |
|---|---|
| q95, Orientation 6, Balanced | q93 after 5 trials, SSIM 0.9797 on full-res tiles, 4.37 → 3.38 MB. Written 3000×4000 upright, Orientation 1, date, GPS, camera and new width in EXIF, mtime restored |
| same, Small / High | q90 2.62 MB / q95 3.84 MB: saves 12%, "not worth it" |
| custom q60 | 0.49 MB, SSIM 0.84 recorded, no search |
| q70 web-size copy | q78, 0.26 → 0.15 MB |
| PNG with alpha → lossless WebP | identical pixels, 0.72 → 0.55 MB |
| flat screenshot PNG → lossless WebP | identical pixels, −97% |
| 16-bit PNG → lossless WebP | skipped: 8 bits per channel |
| CMYK JPEG, animated PNG, XMP motion photo | skipped, each with its reason |
| HEIC without pillow-heif | skipped, with the install command |

Time per 12 MP photo, WebP Balanced, one at a time: about 6 s.
- Most of it is libwebp itself (single-threaded): 5 trials on the 1 MP mosaic, then the
  full encode.
- Luma is computed on the 16 tiles only, and the reference's SSIM sums once per search
  (both measured: −1.5 s).

## How many photos at once (WebP, 2026-12-15)

The method was the user's: start at 8 photos at once, then go up or down by halving steps
(4 and 12, then ±2, then ±1). Within 3% of the best, the smaller count wins.

Bench setup:
- `imgshrink.py bench DIR --search 8`;
- 48 synthetic 12 MP photos, WebP Balanced;
- i7-11850H (8 cores, 16 threads), vidshrink's default CPU budget of 14 threads, nice 10;
- each worker a separate process.

**Steady** is the rate of a long batch: workers ÷ mean seconds per photo. **Run** is the
48-photo run itself; it also pays for the last round, when only a few photos are left and
most workers wait. Worker counts that do not divide 48 lose most there.

| photos at once | steady / min | run / min | mean s per photo | peak memory |
|---|---|---|---|---|
| 4 | 39.1 | 38.7 | 6.14 | 1.3 GB |
| 8 (start) | 66.2 | 61.3 | 7.25 | 2.5 GB |
| 10 | 76.4 | 70.2 | 7.85 | 2.9 GB |
| 11 | 80.3 | 75.2 | 8.22 | 3.3 GB |
| 12 (search's pick) | 83.1 | 78.2 | 8.66 | 3.5 GB |
| 13 | 89.4 | 80.2 | 8.72 | 3.9 GB |
| 14 (= CPU budget) | 90.6 | 79.5 | 9.27 | 4.2 GB |

Order of the search:
- 8, then 4 and 12: 12 best;
- then 10 and 14: 12 kept, because 14 was within 3% on the run rate;
- then 11 and 13: 12 kept again, 13 within 3%.

The search used the run rate, which penalises 13 and 14 for their 48-photo tail. On the
steady rate, which is what a long batch sees, 13–14 are best: about 9% above 12 and 37%
above 8.

**Conclusion for WebP: one photo per CPU thread of the batch's budget.**
- libwebp encodes a photo on one thread, so photos at once is the only parallelism.
- Each photo's own time grows as more share the CPU (6.1 s alone at 4, 9.3 s at 14:
  hyper-threads and the memory bus), but the total keeps rising up to the budget.
- Past 14 there is nothing to gain: the batch is held to 14 logical CPUs.

**Memory sets the other limit: about 300 MB per 12 MP photo in flight**, so 25 bytes per
source pixel.
- 14 photos at once peaked at 4.2 GB.
- A 50 MP photo needs about 1.3 GB.
- This machine runs **without active swap** (`free`: 0 B). Running out of memory would let
  the kernel kill a program, perhaps not this one.
- So `auto_workers()` takes the smaller of:
  - the CPU budget;
  - 60% of the free memory (`MemAvailable`) divided by the photo's estimate.

  12 MP photos with 7 GB free give 12; 50 MP photos give 3.
- `bench` refuses to run a count that would not fit, and says so.

## In vidshrink batches (2026-12-15)

The wizard and `vidshrink.py` take photos in the same batches as videos.

**Scan.** `scan()` sends `.jpg .jpeg .jpe .png` to `probe_image()`: `inspect()` plus
Pillow's EXIF Orientation, both from the header. The info dict has the video fields the
pages read (`vcodec` "jpeg"/"png", width, height, zero duration...) plus `kind: "image"`,
`megapixels`, `jpeg_quality`, `alpha`, `bit_depth`, `orient` and `keep_reason`. Photos
have their own size floor.

**Settings.** `photo_jpeg` and `photo_png`, each one of `PHOTO_CHOICES`:
"<format>" (lossy, searched), "<format>-lossless", or "keep". Then `photo_quality`
(small / balanced / high / custom), `photo_q`, `photo_min_saving` and `photo_parallel`.
`photo_plan()` turns them into the options `encode_photo()` takes.

| batch | JPEG | PNG | why |
|---|---|---|---|
| phone | HEIC, lossy | WebP, lossless | what Samsung Gallery shows |
| computer | JPEG XL lossless repack | JPEG XL, lossless | most compact exact form |

The defaults are the user's choice. The GUI remembers the last choice per kind of batch;
the CLI defaults to the computer row.

**Running.** `Runner._run()` runs a photo stage, then a video stage.
- Photo slots: `photo_parallel_for()`, i.e. `auto_workers()` sized for the batch's
  largest photo.
- Each slot runs one `imgshrink.Worker` (`imgshrink.py serve`, its own process group).
  The worker does the whole photo: search, encode, metadata, checks. The Runner only
  stores the result.
- Threads per photo = budget ÷ photos at once (x265 pools, cjxl/djxl threads).
- Scratch files go under `<staging>/.scratch`, cleared before and after the stage.
- Pause and resume signal the worker's process group (cjxl and exiftool too). Stop kills
  it and puts the photo back to pending; the next photo starts a fresh worker.
- Progress within a photo is its steps (decoding, each trial, encoding, metadata,
  checking). The batch bar counts megapixels, and the ETA comes from the stage's pace
  so far.

**Results.**

| outcome | item | staged |
|---|---|---|
| done | `ssim`, `exact`, `q`, `trials`, `flags`, `out_info` | `<stem>.<ext>` |
| "skipped", "not worth it" | status "skipped", `keep` = the reason | nothing |
| failed | the reason | nothing |

The ledger records the metric: `exact`, or `ssim` with its value.

**Saving the batch.** A photo batch can finish several photos a second, and each save
rewrites the whole JSON. `Job.save_soon()` writes at most once a second, a timer writes
what is left, and `flush()` runs at the end. A crash loses at most a second of results;
those photos are simply done again.

**Apply.** "keep new" moves `IMG_1.heic` into `IMG_1.jpg`'s place, and the original goes
to the recycle bin; "keep both" leaves it beside. A photo's name never doubles its
extension (`IMG_1.heic.heic`). `phonesync` lists and pulls the ticked photo types and
counts `.heic/.webp/.jxl` as media. So on push, `IMG_1.jpg` → `IMG_1.heic` is a rename,
like `X.MOV` → `X.mp4`. A photo is checked by its first bytes (`sniff()`) before upload,
where a video is checked by ffprobe.

**Review.** `preview_png()` decodes both sides the way a viewer shows them: upright,
transparency over white, HEIC and JPEG XL included. ffmpeg would not reliably apply EXIF
rotation and may not decode JPEG XL or HEIC.

**exiftool outlives its parent.** `exiftool -stay_open True -@ -` does not exit when its
input closes (measured: still running 30 minutes after its test process died). A worker
killed before `close()` left one behind.
- Each worker's exiftool now gets `PR_SET_PDEATHSIG` (Linux): it gets SIGTERM when the
  thread that started it ends.
- Workers themselves end on stdin EOF, so a crashed GUI leaves none.
- Windows has no equivalent: a killed worker there can leave one `exiftool.exe` running.

**Tests** (synthetic mixed folder: 7 camera-like JPEGs, a motion photo, PNG with alpha,
screenshot, 16-bit PNG, a clip; scratch data dirs), all passing:
- `t_mix.py`, 36 checks:
  - photos then videos;
  - repack exact; motion photo left with its reason;
  - pause freezes all 7 workers (state T); stop leaves photos pending, no `.part`, no
    scratch;
  - JSON on disk final after `flush()`; ledger metric "exact";
  - apply: `IMG_0001.jpg` → `IMG_0001.jxl`, mtime kept, rebuilds a JPEG; keep both;
  - phone defaults (HEIC at SSIM 0.970–0.976, lossless WebP); "keep" JPEGs left with
    the reason;
  - a later photo choice requeues them, and leaves the videos alone.
- CLI: `new --photo-jpeg heic --run`, `status`, `encoders`.
- Offscreen GUI, 24 checks:
  - Source photo types;
  - Select: photos listed under the 20 MB video floor, motion photo unticked;
  - Format: PC and phone defaults, the JXL warning for phone batches only;
  - Encode: SSIM column;
  - Review: both previews, rotated photo upright, Open buttons.

## HEIC: x265's preset (2026-12-15)

libheif's x265 plugin defaults to the "slow" preset. On one 12 MP synthetic photo at q50:

| preset | 1 thread | 4 threads | size | SSIM |
|---|---|---|---|---|
| slow | 25.4 s | 6.8 s | 0.82 MB | 0.9850 |
| medium | 13.8 s | 3.8 s | 0.88 MB | 0.9854 |

"fast" and "veryfast" measured the same as "medium".

What counts is size at equal quality after the search. On 6 photos, Balanced, 4 threads:
- slow: 104 s, 21.4 → 7.29 MB;
- medium: 63 s (1.65x faster), 7.59 MB (4% bigger).

"slow" stays the default (`HEIC_PRESET`), because the point is space saved.
`IMGSHRINK_HEIC_PRESET=medium` trades 4% for 1.65x.

## Phone round trip (Galaxy A34, 2026-12-15)

Four synthetic files were pushed to `Download/vidshrink-photo-test`: three 3 MP JPEGs, one
of them Orientation 6 and one backdated to 2023, plus a screenshot PNG. Then: pull, a batch
with the phone defaults, "keep new" for all, apply, push.

- **Pull:** 4 copied, dates kept.
- **Encode:**
  - the JPEGs became HEIC at SSIM 0.971–0.972 (1.2 MB → 0.5 MB; 620 KB → 52 KB);
  - the screenshot became lossless WebP (9.9 KB → 314 B).
- **Push:**
  - planned as 4 renames (`IMG_0000.jpg` → `IMG_0000.heic`...), all sent;
  - the phone's folder then held only the `.heic` and `.webp` files;
  - the 2023 date survived on the phone;
  - the HEIC pulled back was 1500×2000 upright, Orientation 1, DateTimeOriginal kept.
- Whether Samsung Gallery shows them: the user's check.

The phone was first reached over wireless debugging. That connection dropped while the
batch ran (the phone slept); over USB it ran through.

## How many at once: JPEG XL and HEIC (2026-12-15)

The same bench: 21 synthetic 12 MP photos, budget 14 threads, threads per photo = 14 ÷
photos at once.

| format | photos × threads | steady / min | mean s per photo | peak memory |
|---|---|---|---|---|
| JPEG XL lossy, Balanced | 2 × 7 | 12.3 | 9.7 | 1.6 GB |
| | 4 × 3 | 17.9 | 13.4 | 2.5 GB |
| | 7 × 2 | **21.7** | 19.4 | 4.3 GB |
| JPEG XL lossless repack | 2 × 7 | 118 | 1.0 | 0.7 GB |
| | 4 × 3 | 208 | 1.2 | 1.4 GB |
| | 7 × 2 | 280 | 1.5 | 2.5 GB |
| | 14 × 1 | **340** | 2.5 | 5.1 GB |
| HEIC, Balanced (x265 slow) | 2 × 7 | 6.3 | 19.1 | 1.1 GB |
| | 4 × 3 | 6.2 | 38.4 | 1.9 GB |
| | 7 × 2 | 8.2 | 50.9 | 2.9 GB |
| | 8 × 1 (6 threads idle) | 6.7 | 71.8 | 3.1 GB |
| | 8 × 1–2 (`split_threads`) | **8.5** | 56.4 | 3.3 GB |

What it shows:
- **Same rule as WebP: more photos with fewer threads each wins, for every format.** cjxl
  and x265 do not scale across threads as well as separate photos do.
- **Memory per 12 MP photo in flight differs by format:**

  | format | per photo | bytes per pixel |
  |---|---|---|
  | WebP | 300 MB | 25 |
  | HEIC | 420–465 MB | 34 |
  | JPEG XL lossy | ~620 MB | 46 |
  | JPEG XL repack | ~360 MB | sized as lossy |

  So `auto_workers()` sizes a batch for the heaviest format it writes. With 6 GB free,
  12 MP photos give 8 at once for HEIC and 5 for JPEG XL.
- **The repack is cheap:** 23% smaller and byte-exact, at 340 photos a minute.
- **HEIC is the slowest:** 8 photos a minute for 12 MP, so a 10,000-photo library takes
  about 20 hours. Medium is 1.65x faster for files 4% bigger (see the preset section).
  14 HEIC at once was not run: it needs ~6.3 GB, and there was 6.2 GB free with no swap.
- **A warning about x265 under load.** A first HEIC run of 2 × 7 overlapped other heavy
  tests on the same CPUs and averaged 297 s a photo, against 38 s for 4 × 3 a little later.
  x265 with many threads per picture collapses when the CPU is oversubscribed; separate
  single- or two-threaded photos degrade gracefully. The number was discarded and the
  run repeated alone: 6.3 photos/min.
- **Every thread of the budget must be handed out.** With 8 photos on 14 threads,
  rounding down gave 1 thread each and left 6 idle (6.7 photos/min). `split_threads()`
  now gives six photos 2 threads and two photos 1 (8.5 photos/min). The Runner and
  `bench` both use it. This matters whenever memory caps the count below the budget.

## Where the time goes, and is native code worth it? (2026-12-15)

The question: would rewriting hot Python code in C++ or Rust speed things up
significantly? A profiling pass gave the answer: **no**.

Method:
- one 12 MP synthetic photo per path, `encode_photo` with threads=1;
- pinned to one spare CPU at nice 19, with the sibling hyper-thread busy, so the seconds
  run 20–75% slow and the shares are what count;
- `perf` is blocked here and py-spy is not installed, so timing wrappers plus cProfile.

| path | our Python | numpy (SSIM, luma) | array copies | in-process C (codec, Pillow) | subprocesses |
|---|---|---|---|---|---|
| WebP | 0.25% | 10–12% | 3.6% | 84–86% (libwebp) | 0.7% |
| HEIC | 0.03% | 1.3% | 0.4% | 98.2% (x265) | 0.1% |
| JPEG XL lossy | 0.1% | 4–4.5% | 1.3% | 5–7% (Pillow I/O) | 87–90% (cjxl 68%, djxl 20%) |
| JPEG XL repack | 0.2% | – | – | 0.9% | 99% (cjxl 67%, djxl 32%) |

- **Everything a native rewrite of our code could remove:** WebP 14.5%, JPEG XL 5.7%,
  HEIC 1.7%, repack 0.2%. A C kernel for luma + SSIM, compiled and timed, beat a better
  numpy version by only 0.13 s per photo (1.5% of WebP). No hot loop needs native code.
- **The copies between decoder and encoder already run in C** (Pillow, numpy). They cost
  3.6% of WebP and less elsewhere: page faults on fresh 36 MB buffers, not the copying.
  This CPU has no user-space DMA engine for RAM-to-RAM copies.
- **Nothing else is CPU-significant:**
  - ffmpeg progress parsing: 6 µs a block;
  - the MP4 chunk-offset fixup: 0.7 µs an entry, ~0.15 s for a 1-hour video;
  - the ledger fingerprint: 0.2 ms;
  - scan: ffprobe is 99.96% of it.

**Applied:**
- **djxl decodes to PPM, not PNG**, when the photo is plain 8-bit RGB without a colour
  profile. Writing PNG was ~75% of djxl's time: a 12 MP decode took 0.52 s instead of
  2.42 s, with identical pixels. About 17% of a lossy JPEG XL photo, measured in parts.
  Photos with transparency stay on PNG (Pillow cannot read djxl's PAM output), and so do
  photos with an ICC profile (PPM cannot carry one).
- **The repack's rebuild and the 16-bit check now pass `--num_threads`.** They used every
  core, oversubscribing the batch's share.

- **The SSIM works on 4×4 block sums** (uint16 luma, int32 sums; each 8×8 window at
  stride 4 is exactly 2×2 blocks) instead of int64 integral images. The integer sums are
  the same, so the scores are identical to the last bit (tested on 9 shapes, odd and
  tiny ones and alpha included, and a real photo); a 1 MP trial went from ~98 to 29 ms.

**Not applied yet, ranked:**
1. Fewer search trials, e.g. starting near the previous photo's q. Each trial is ~6% of a
   photo on every path, but the effect on results is unmeasured.
2. Skip `convert()` in `_pixels` when the mode already matches: ~−1% on WebP.

**Still to measure:**
- **Real photos.** Synthetic ones have plausible size and statistics, but a real phone or
  Canon folder may search differently.

## Checks beyond brightness (2026-12-15)

Brightness SSIM, the phone app's check, sees structure and blockiness. It does not see
colour at all, and it barely sees smoothing: the user found WebP's smoothing **very
visible at Small, visible at 1:1 at Balanced, hardly visible at High**. Four checks
now exist, and a batch ticks any combination (`photo_check`, e.g. `luma+texture`, the
default). A result must pass every ticked one, in the search (on the mosaic) and in the
final check (on the written file).

| check | measure | in the search | in the final check |
|---|---|---|---|
| `luma` | SSIM on brightness (the app's) | mosaic | 16 full-resolution tiles |
| `texture` | share of fine texture kept: Σ\|Y − 5×5 box blur\|, result ÷ original, over the blocks of 32 px that have texture (mean residual ≥ 3 grey levels); and the 10th percentile of the per-block ratios ("worst areas") | mosaic | **the whole photo**, in stripes of 512 rows |
| `color` | CIEDE2000 colour difference, 99th percentile of pixels | mosaic, every other pixel | 16 tiles, every pixel |
| `ssimulacra2` | the libjxl tool's score, 0–100 | mosaic | the 16 tiles as a mosaic |

**Texture** is the measure the phone app uses for videos (`tools/video_metrics.py`,
"texture"), the one that "matched what the user saw as flat" where VMAF said 93. Here it
works per block, so a flattened lawn shows even when the sky around it is fine. Like
the app's, it counts coding artefacts as texture: a blocky result can score over 100%.
Brightness catches those, which is one reason the default ticks both.

**When the final check fails** (the whole photo disagrees with the mosaic), a searched
photo is encoded again at q + half the way to the top, at most twice
(`VERIFY_RETRIES`), with a note. Before, it failed outright.

### What the formats keep at today's brightness-only tiers

The q the luma search picks per tier, and what that keeps (medians; KDE wallpapers
re-saved as JPEG q95 "camera originals" plus synthetic photos; HEIC and JPEG XL on 12
images, the search's 1 MP mosaic):

| format, tier | q | texture | worst areas | ΔE2000 p99 | ssimulacra2 |
|---|---|---|---|---|---|
| JPEG q95 re-save | – | 100% | 99.6% | 1.6 | 92.4 |
| JPEG q90 re-save | – | 104% | 102% | 2.6 | 87.8 |
| JPEG q80 re-save | – | 101% | 98% | 3.2 | 81.5 |
| WebP High (47 images) | 90 | 97% | 95% | 3.5 | 81.0 |
| WebP Balanced | 64 | 95% | 89% | 4.5 | 67.4 |
| WebP Small | 52 | 90% | 81% | 4.9 | 61.9 |
| HEIC High | 32 | 93% | 88% | 2.8 | 81.3 |
| HEIC Balanced | 32 | 89% | 82% | 3.2 | 73.8 |
| HEIC Small | 32 | 88% | 81% | 3.2 | 73.8 |
| JPEG XL High | 66 | 97% | 94% | 2.2 | 84.5 |
| JPEG XL Balanced | 52 | 92% | 86% | 2.5 | 77.7 |

On the 27 wallpapers alone, WebP kept 96% / 91% at High, 90% / 80% at Balanced and
88% / 76% at Small: the levels the user's eye graded "hardly", "visible at 1:1" and
"very visible".

- **HEIC smooths the most.** Brightness alone lets it drop to q32 (its range starts at
  30) even at High, and there it keeps less texture than WebP High. Part of HEIC's 64%
  saving ("How many at once: JPEG XL and HEIC") was smoothing.
- **JPEG keeps texture** at every quality (≥ 98% in the worst areas): it loses detail
  as blocking and ringing, not as smoothing.

### The floors (provisional)

| tier | texture | worst areas | ΔE2000 p99 ≤ | ssimulacra2 ≥ |
|---|---|---|---|---|
| High | 98% | ~~95%~~ 94% | 4.0 | 90 |
| Balanced | 96% | ~~91%~~ 88% | 5.0 | 85 |
| Small | 93% | ~~85%~~ 84% | 6.5 | 78 |

- **Texture**, first set from the user's eye on WebP at the luma tiers: High = nothing
  visible; Balanced = at least what WebP High kept ("hardly visible"); Small = between
  that and WebP Balanced. The worst-areas floors were then reset, with a stabilised
  ratio, from the eye test at 1:1 below (struck values: before).
- **ssimulacra2**: what 90% of the JPEG re-saves reached at the tier's JPEG quality
  (High q95 90.9, Balanced q90 85.7, Small q80 79.1), as the luma tiers are defined.
- **ΔE2000**: about what 90% of the JPEG re-saves stayed under (q95 2.8, q90 4.9, q80
  6.0), loosened by about 1: WebP and HEIC resample colour differently from libjpeg,
  which costs about that much on its own.
- Slack from mosaic to file (`SLACK`): texture 2 points, worst areas 3, ΔE 0.3,
  ssimulacra2 1, luma 0.005 as before.

**Tried and dropped: SSIM on the colour planes (Cb, Cr).** Floors taken from the JPEG
re-saves (0.988 at Balanced) failed WebP **even at q95** (0.983). WebP's colour
resampling differs from libjpeg's, and SSIM on nearly flat colour planes magnifies that.
CIEDE2000, built to match perceived colour difference, rated the same file 3.1
(passing). It is the colour check alone now.

**What the checks catch** (`scratchpad/img/t_checks.py`):
- **A picture with its hues rotated 90°:** brightness SSIM still 0.996, so luma passes it.
  ΔE2000 p99 is 66 and ssimulacra2 −34, so both fail it.
- **A 0.8 px Gaussian blur:** texture keeps 52% (worst areas 48%) and fails, while
  brightness SSIM is still 0.958.

**Effect on size**, one wallpaper photo, WebP Balanced:

| checks | q | size |
|---|---|---|
| luma (as before) | 84 | 462 KB |
| luma + texture (new default) | 87 | 553 KB (+20%) |
| color | 84 | 462 KB (ΔE 4.5) |
| ssimulacra2 | 95 | 974 KB (×2.1) |
| all four | 95 | 974 KB |

**Effect on savings**, `imgshrink.py calibrate` on 10 KDE wallpapers saved as JPEG q95
"originals" (the search's 1 MP mosaics; median saving against the original):

| format | tier | luma only | luma + texture | q (luma → +texture) | cannot pass |
|---|---|---|---|---|---|
| WebP | High | 82% | 53% | 78 → 95 | 5 of 10 |
| WebP | Balanced | 90% | 64% | 52 → 92 | 0 |
| WebP | Small | 90% | 76% | 52 → 84 | 0 |
| HEIC | High | 91% | 33% | 32 → 64 | 0 |
| HEIC | Balanced | 92% | 56% | 32 → 58 | 0 |
| HEIC | Small | 92% | 79% | 32 → 51 | 0 |
| JPEG XL | High | 78% | 60% | 56 → 87 | 1 of 10 |
| JPEG XL | Balanced | 85% | 63% | 52 → 86 | 0 |
| JPEG XL | Small | 85% | 77% | 52 → 74 | 0 |

- **Keeping the texture costs a lot of the saving**: the luma-only figures were bought
  largely with smoothing. Every result still saved well over 15%.
- **With texture judged, HEIC loses its lead**: at Balanced, WebP (64%) and JPEG XL (63%)
  save more than HEIC (56%). HEIC must climb from q32 to q58 to keep the texture.
- **WebP cannot reach High's texture floors on half the photos**, even at q95, the top
  of its range here: those would be left as they are.
- Wallpapers are smooth and clean, which flatters the luma-only savings (~90%). Real
  photos will differ: `calibrate` on them decides.

**Cost per 1 MP trial** (numpy; measured under load): luma ~30 ms, texture ~70 ms,
colour ~100 ms (CIEDE2000 on every other pixel: 0.34 s on all of them), ssimulacra2
~0.4 s (one thread, a subprocess). The final texture check on a whole 12 MP photo took 1.05 s
(other tests running), brightness and colour on its 16 tiles 0.5 s.

**Calibrating on real photos.** `imgshrink.py calibrate DIR --limit 20` measures, for
each format and tier, the q today's luma search picks, every score there, and the q and
size the chosen checks pick instead. It prints medians and the worst tenth, never file
names (`--save` writes per-photo rows, numbered). The floors above should be confirmed
or moved with it on real camera and phone photos.

**Limits:**
- **The floors are provisional.** They come from wallpapers (downscaled, clean) and
  synthetic photos (sharp edges and sensor noise, no real texture), not camera photos.
- **Colour detail itself is not judged.** WebP and HEIC store colour at half resolution;
  ΔE sees bleeding and shifts, not colour sharpness as such.
- **Colour is compared as sRGB** whatever the ICC profile. Both sides share the same
  error, so differences still show, but their size is approximate for Display P3.
- **ssimulacra2 runs one thread**, on top of the encoder's, not counted in the CPU budget.

### Real phone photos: WebP against JPEG XL (2026-12-15)

**The photos:**
- 27 from the user's Galaxy A34 camera folder (`DCIM/Camera`), 30 copied evenly across
  1,333, minus 3 motion photos;
- mostly 4032×1816, JPEG q95–96, 1.97 bits/pixel (median);
- measured on each photo's 16-tile mosaic, never viewed.

**Each format at fixed encoder qualities** (medians; saving against the original JPEG):

| format | q | saving | texture | worst areas | SSIM | ΔE2000 p99 | ssimulacra2 |
|---|---|---|---|---|---|---|---|
| WebP | 85 | 68% | 94.5% | 84.7% | 0.974 | 4.3 | 75.4 |
| WebP | 90 | 53% | 97.8% | 93.9% | 0.982 | 3.6 | 82.1 |
| WebP | 95 | 25% | 99.8% | 98.6% | 0.990 | 2.9 | 86.8 |
| WebP | 100 | −10% | 99.4% | 98.4% | 0.994 | 2.6 | 88.5 |
| JPEG XL | 80 | 69% | 94.7% | 88.6% | 0.976 | 3.5 | 82.2 |
| JPEG XL | 90 | 47% | 98.3% | 95.5% | 0.988 | 2.7 | 88.1 |
| JPEG XL | 95 | 19% | 99.9% | 98.8% | 0.995 | 2.1 | 91.5 |
| JPEG XL | 98 | −6% | 99.9% | 99.3% | 0.997 | 1.6 | 93.2 |

**Same texture kept, compared by size** (log-interpolated between the q steps):

| texture level | WebP saves | JPEG XL saves | JPEG XL smaller on |
|---|---|---|---|
| High's floors (98% and 95% worst areas) | 44% | 47% | 15 of 27 photos |
| 96% overall (Balanced) | 59% | 60% | 19 of 27 |
| 91% in the worst areas (Balanced) | 55% | 64% | 23 of 27 |

**At the same size:**
- **ssimulacra2:** JPEG XL scores 4.5–7.3 points higher, on all 27 photos.
- **Colour (ΔE):** JPEG XL's difference is lower at every quality.

**Today's High (brightness SSIM 0.985) on these photos:**
- **WebP:** picks q93, saves 34%, keeps 99.4% of the texture (97.4% in the worst areas).
- **JPEG XL:** picks q90, saves 47%, keeps 98.5% (95.3%).
- **Both already pass High's texture floors there:** the texture check changed neither
  q.
- **At Balanced and Small the texture check does change things:** it raised the sizes
  by 46–86%.

**Conclusions:**
- **Texture at High is a tie at equal size.** JPEG XL needs about 3% fewer bytes for
  High's floors. WebP keeps a little more texture at today's High only because it spends
  more bytes there (34% saved against 47%).
- **JPEG XL pulls ahead at lower qualities.** At Balanced's floor for the worst areas it
  is 14% smaller.
- **JPEG XL is better on everything else** at the same size: colour and ssimulacra2.
- **WebP above q95 and JPEG XL at q98 are bigger than the camera's own JPEG.** The WebP
  range's top of 95 is right.
- **For a phone batch, JPEG XL still cannot show in Samsung Gallery.** There, WebP High
  is the texture-safe choice.

### The user's eye at 1:1, and what changed (2026-12-15)

**The photo:**
- a detailed camera photo (mesh fabric with holes, 3D texture);
- 4000×1844, JPEG q95, 2.5 bits/pixel;
- encoded as WebP at known qualities, then compared with the original at 1:1 by the user.

Measured on the whole photo:

| WebP | saving | texture | worst areas (ratio) | worst areas (k = 2) | SSIM | user, at 1:1 |
|---|---|---|---|---|---|---|
| q78 | 73% | 95.3% | 76.5% | 84.8% | 0.950 | small loss |
| q81 | 69% | 95.8% | 79.5% | 86.6% | 0.957 | small loss |
| q84 | 63% | 96.5% | 83.4% | 89.0% | 0.964 | looks great |
| q87 | 54% | 97.9% | 91.9% | 94.7% | 0.973 | looks great |
| q90 | 43% | 98.3% | 93.5% | 95.7% | 0.979 | looks great |

**The low "worst areas" figures were all faint blocks.** The photo's blocks, sorted by how
strong their texture is:
- **Strong blocks (≥ 8 grey levels, 44% of the textured ones):** WebP q81 kept 97–98% of their
  texture.
- **The worst tenth:** 98% of it was faint blocks (3–5 grey levels) that lost a median of
  0.89 grey levels, below what the eye sees.

**Across the 27 phone photos, the same pattern:**
- **Detailed photos keep a larger share of their texture.** At WebP q85, the most textured
  third kept 97.5% (90% in the worst areas), the least textured third 90.8% (81%); rank
  correlation +0.73.
- **JPEG XL is far more even:** +0.45, and 95.0% kept on the least textured third.
- **This is why web downloads lose more.** They are already smoothed, so what is left is
  faint, and WebP removes faint texture first.

**Changes:**
- **Stabilised worst-areas ratio.** Each block's ratio is (result + k) ÷ (original + k), with
  k = 2 grey levels (`TEXTURE_K`), as SSIM adds C1 and C2:
  - a faint block losing a sliver (3.5 → 2.6) scores 84% instead of 74%;
  - wiped skin (3.5 → 1.0) still scores 55%;
  - the mesh (20 → 16) barely moves.

  The overall figure is unchanged; it is energy-weighted, so faint blocks weigh little in
  it anyway.
- **Worst-areas floors** from the table: Balanced 88% (between q81 and q84), Small 84% (lets
  q78 through), High 94% (a margin). The overall 96% at Balanced already split q81 from q84.
- **Brightness under Texture is a safety net one tier lower** (`LUMA_UNDER_TEXTURE`): 0.970,
  0.955 and 0.940. Brightness SSIM alone held this photo at q87 for Balanced and q93 for
  High: the user's perfect q84 scored 0.964, under the app's 0.970. Fine texture drops SSIM
  faster than it drops what the eye sees.

**Each option on this photo and the user's 3 smoothest phone photos** (5–9% textured
blocks), WebP, q and saving:

| photo | tier | texture alone | brightness + texture (app floors) | brightness one tier lower + texture |
|---|---|---|---|---|
| mesh | Balanced | q84, 63% | q87, 54% | q84, 63% |
| mesh | Small | q81, 69% | q81, 69% | q81, 69% |
| smooth 1 | Balanced | q93, 58% | q93, 58% | q93, 58% |
| smooth 2 | Balanced | q87, 78% | q87, 78% | q87, 78% |
| smooth 3 | Balanced | q84, 75% | q84, 75% | q84, 75% |

- **On smooth phone photos Texture alone did not slide to low qualities.** Even 5% textured
  blocks held q84–93, with SSIM ≥ 0.972.
- **The brightness net is for images with no texture to measure at all:** graphics and flat
  scans, where Texture passes anything.

**With the new floors, on the mesh photo** (Brightness + Texture, the default):

| | High | Balanced | Small |
|---|---|---|---|
| WebP | q87, 54% | **q84, 63%** | q81, 69% |
| JPEG XL | q90, 52% | q87, 62% | q78, 76% |

**Still one photo.** More eye tests at 1:1 would firm the floors up, especially on skin,
skies and web downloads.

