# vidshrink: what was measured

Evidence behind `vidshrink_core.py`'s defaults. Measured 2026-12-08 on this
laptop (ffmpeg 8.1.1, x265, SVT-AV1 3.1.2, libvpx, Intel QuickSync).

## Test material

Two real clips from this library, plus a synthetic set for edge cases:

| clip | what | stream |
|---|---|---|
| `canon6d` | Canon 6D `MVI_9660.MOV`, 10 s | H.264 1280×720 50p, 27.6 Mb/s, PCM audio, full-range `yuvj420p`, timecode track |
| `mts` | Camcorder `00011.MTS` (AVCHD), 15.7 s slice | H.264 1440×1080 **interlaced** 25i, 10.7 Mb/s, AC-3, PGS subtitles |

The Canon 6D records `.MOV`, not `.AVI`. The `.AVI` clips in the library come
from the older PowerShots (Motion-JPEG + 8-bit PCM). Those are the truly
oversized files: about 25 Mb/s for 640×480, and they shrink more than 10×.

Synthetic: Xvid AVI, H.263 3GP + AMR, interlaced MPEG-2 MPG, WMV2, an already
HEVC MP4, a 321×241 FFV1 MKV, plus decoys (`go.mod`, `types.d.mts`, a
garbage `.avi`, a dot-directory).

## Calibration: four encoders, equal VMAF

Each clip was encoded at four quality values per encoder, video only, and
scored with VMAF (v0.6.1, whole clip, by frame index) against the same
filtered source.

Video size as a percentage of the source file:

| encoder | q | canon6d | VMAF | mts | VMAF | time canon / mts |
|---|---|---|---|---|---|---|
| x265 medium | 20 | 55% | 88.8 | 176% | 92.4 | 38 s / 58 s |
| | 23 | 37% | 86.1 | 117% | 92.0 | |
| | 26 | 24% | 81.6 | 75% | 91.1 | |
| | 29 | 15% | 75.5 | 47% | 89.3 | 26 s / 38 s |
| SVT-AV1 p6 | 24 | 88% | 90.6 | 191% | 92.5 | 16 s / 34 s |
| | 30 | 56% | 89.6 | 119% | 92.2 | |
| | 36 | 34% | 87.3 | 69% | 91.6 | |
| | 42 | 20% | 83.6 | 39% | 90.4 | 19 s / 27 s |
| libvpx-vp9 good/2 | 26 | 94% | 89.3 | 174% | 89.0 | 72 s / 82 s |
| | 32 | 63% | 88.1 | 111% | 88.7 | |
| | 38 | 41% | 85.2 | 67% | 87.6 | |
| | 44 | 25% | 79.8 | 38% | 85.2 | 57 s / 57 s |
| hevc_qsv medium | 20 | 62% | 88.8 | 129% | 92.2 | 7 s / 7 s |
| | 24 | 35% | 85.0 | 68% | 91.2 | |
| | 28 | 19% | 78.4 | 34% | 87.7 | |
| | 32 | 11% | 69.9 | 18% | 80.2 | 5 s / 5 s |

Size at the VMAF that x265 reaches at **q25** (the "Balanced" preset),
interpolated in log-size:

| | canon6d (VMAF 83.1) | mts (VMAF 91.4) |
|---|---|---|
| x265 q25 | 9.4 MB (1.00) | 18.3 MB (1.00) |
| SVT-AV1 | 6.4 MB (**0.68**) at q43 | 13.1 MB (**0.72**) at q37 |
| hevc_qsv | 10.1 MB (1.07) at q25 | 16.7 MB (0.91) at q23 |
| VP9 | 11.5 MB (1.22) at q40 | can't get there: tops out at 89.0 |

So:

- **AV1 is about 30% smaller than HEVC at the same quality**, and SVT-AV1 at
  preset 6 is *faster* than x265 medium. The catch is playback: Android 10+,
  recent TVs and browsers, VLC. HEVC plays on far more hardware, and on
  Windows it needs the HEVC extension.
- **VP9 is last**: bigger than HEVC, the slowest by far, and on the noisy MTS
  it never reaches the HEVC encodes' quality. It is there for WebM workflows,
  not for efficiency. That matches the GIF bake-off.
- **QuickSync HEVC is 5–10× faster and only 0–10% bigger** than x265 medium.
  For a big batch that's a reasonable trade.

### Presets

x265 22/25/28 is the anchor. The others were matched to it at equal VMAF,
averaging the two clips:

| quality | x265 | SVT-AV1 | VP9 | hevc_qsv |
|---|---|---|---|---|
| High | 22 | 31 | 34 | 21 |
| Balanced | 25 | 37 | 40 | 24 |
| Small | 28 | 43 | 46 | 27 |

NVENC and VA-API values, and AV1/VP9 on QuickSync, are educated guesses: no
NVIDIA driver is loaded, and those encoders weren't calibrated.

The SVT-AV1 column was first 34/40/46, matched with preset 6 and SVT's default
tune (PSNR). It was redone for preset 8 + tune VQ, below.

## SVT-AV1: tune and preset (second calibration)

Prompted by the Android app (`androidVideo/gifshrink`), where SVT-AV1 with
tune VQ beat libaom on both size and texture. Three more clips joined the two
above: a Samsung phone clip (2400×1080 H.264 with a −90° rotation, 37 MB), a
GoPro clip (720p60, full range) and a Canon 1080p24 MOV (full range, very
static). Each encode was scored with VMAF and with **detail**: mean
|Laplacian| of full-range luma on every 10th frame, output ÷ source. Detail
is the local-contrast yardstick from the Android work. It catches the
smoothing that VMAF forgives, but ringing and blocking raise it too, so it is
read beside VMAF, never alone. Rotated sources have to be measured with width
and height swapped: ffmpeg autorotates on decode. Missing that gave a
nonsense 13% on the first try.

Same preset, same CRF, tune VQ (`tune=0`) against the default PSNR tune
(`tune=1`):

| clip, CRF | VQ size / VMAF / detail | PSNR size / VMAF / detail |
|---|---|---|
| phone 36 | 20.9 MB / 90.7 / **84.7%** | 20.1 MB / 90.7 / 75.3% |
| phone 42 | 12.9 MB / 84.1 / **78.3%** | 12.4 MB / 84.2 / 68.3% |
| GoPro 36 | 9.4 MB / 93.6 / **77.6%** | 9.0 MB / 93.7 / 66.3% |
| GoPro 42 | 6.2 MB / 88.1 / **71.7%** | 5.9 MB / 88.5 / 61.5% |

VQ costs about 4% in size, VMAF can't tell the two apart, and VQ keeps about
10 points more texture. vidshrink and recompress.py pass
`-svtav1-params tune=0`.

Presets, tune VQ, same CRF:

| clip, CRF | preset 6 | preset 8 | preset 10 |
|---|---|---|---|
| phone 36 | 19.7 MB / 91.0 / 29 s | 20.9 MB / 90.7 / 17-26 s | 21.9 MB / 89.0 / 9 s |
| phone 42 | 12.0 MB / 84.5 / 30 s | 12.9 MB / 84.1 / 19 s | 13.4 MB / 81.3 / 8 s |
| GoPro 36 | 9.1 MB / 94.4 / 36 s | 9.4 MB / 93.6 / 13 s | 9.0 MB / 90.4 / 6 s |
| GoPro 42 | 5.7 MB / 88.8 / 25 s | 6.2 MB / 88.1 / 15 s | 5.8 MB / 84.0 / 6 s |

At equal VMAF, preset 6 is 4-6% smaller than 8 and 1.6-2.7x slower. Preset 10
is about 2x faster than 8 but 13-22% bigger at equal VMAF, which is roughly
hevc_qsv's size. So the speeds are now Fast = 10, Balanced = 8 and
Thorough = 6. They used to be 8/6/4. The Android app defaults to preset 6,
but its clips are small and short. On 1080p and larger files here, 6 costs
up to 2.7x the time for 4-6%.

Against x265 `medium` q25 (the Balanced anchor), SVT-AV1 preset 8 at equal VMAF:

| clip | x265 q25 | SVT-AV1 p8 | CRF |
|---|---|---|---|
| phone | 20.1 MB, 48 s | 19.8 MB (−2%), ~20 s | 37 |
| GoPro | 8.3 MB, 45 s | 7.1 MB (−14%), ~14 s | 40 |
| Canon 1080p | 1.11 MB, 15 s | 0.85 MB (−24%), 5 s | 36 |
| Canon 6D | 7.7 MB, 31 s | 6.2 MB (−20%), 8 s | 41 |
| camcorder | 17.5 MB, 33 s | 15.3 MB (−13%), 10 s | 36 |

The median CRF is 37, hence Balanced = 37. x265 22 and 28 sit about 5-6 CRF
either side on the Canon 6D and camcorder ladders, so High = 31 and Small = 43.
The phone clip is the one where AV1 barely wins on size. It still wins 2.5x
on time.

## The same q is not the same saving

At x265 q25 the Canon clip loses **~70%** of its size, while the AVCHD clip
*grows* at q23 and only drops 25% at q26. AVCHD is already a well-tuned H.264
at a modest bitrate, and it is noisy. Camera MOV/AVI files are all-intra or
near-intra at huge bitrates.

So a fixed CRF can't promise a saving, and size can't be chased without
wrecking quality. vidshrink does neither blindly:

- **`min_saving` (default 20%) with up to 2 retries.** If the output isn't at
  least 20% smaller, the file is re-encoded with q + 3 (HEVC) or + 6
  (AV1/VP9), never past the encoder's maximum. The steps are about one
  "preset" apart in the table above. The retries are listed in the review
  notes.
- **A retry stands only at VMAF ≥ 90 (`retry_vmaf_floor`, since 2026-12-09).**
  Each stronger encode is measured as soon as it is done. At or above the floor
  it is kept (and its VMAF reused, not measured twice); below it, or if VMAF
  cannot be measured, the encode before it is put back, and the note says
  what the stronger one would have saved and scored. A blurry file that saves
  25% is worse than a sharp one that saves 15%. 90 is recompress.py's floor.
  With VMAF off there are no retries at all: nothing could check them. The
  previous encode waits as `*.part.keep.*` beside the new one, so a crash or
  Stop mid-retry leaves nothing behind (`recover()` clears `.part.` files).
  Why: the phone app's AV1 encoder showed what an unchecked squeeze does (a
  bitrate cap left one clip at VMAF 63.6), and a retry is the same squeeze,
  chosen on size alone.
- **The floor is absolute, so noisy footage loses its retries.** VMAF
  ceilings on this library's camcorder clips are 89–92 even at q20 (next
  section). A clip that scores under 90 at every setting has every retry
  turned down, even when the stronger encode looks the same to the eye. The
  AVCHD clip below passed at 90.1, so only just. For such a folder, lower the
  floor: the Format page's **kept only at VMAF ≥** box beside "Retry if saving
  under" (50–100), or `new --retry-vmaf 85`. Like Resolution, the box goes back
  to 90 for every new batch, so a lowered quality guard never carries over
  unseen.
- **Nothing is replaced automatically.** A file that still came out big
  shows up in Review with its saving in red, and "Keep smaller" keeps the
  original.

Retry tests, 2026-12-09, on synthetic 1280×720 8 s clips (testsrc2), HEVC,
min_saving set high to force a retry. "Measured" counts VMAF runs per file:

| case | attempts (size, VMAF) | kept | measured |
|---|---|---|---|
| smooth clip, floor 50 | q25 2.8 MB, q28 2.0 MB (94.5) | q28 | 1 (reused) |
| same, floor 99.9 | q25 2.8 MB, q28 2.0 MB (94.5) | q25, VMAF 96.28 | 2 |
| noisy clip, real floor 90 | q25 7.9 MB, q28 1.9 MB (92.15) | q28 | 1 |
| VMAF off | q25 2.8 MB | q25, not retried, noted | 0 |
| stronger encode fails | q25 2.8 MB, q28 failed | q25, noted | 1 |
| Stop during the retry | q25 2.8 MB | back to pending, no files left | 0 |
| QSV / NVENC, floor 50 | q24→q27 (97.55) / q27→q30 (95.08) | the retry | 1 |

### Quality check modes (2026-12-15)

`measure_vmaf` (on/off) became `vmaf`: `every` / `retries` / `off`
(`VMAF_MODES`, `vmaf_mode()`). Batches saved before keep working:
`measure_vmaf: true` reads as `every`, `false` as `off`. The GUI has the same
three-way combo on the Format page and live on the Encode page (from the next
file); the CLI has `--vmaf every|retries|off`, with `--no-vmaf` kept as `off`.

Why a middle mode: VMAF on a 15 s window can take as long as the encode
itself, but the retries need it, and with VMAF off they are lost.
"Only when retrying" keeps the retries' safety and skips the score on files
that save enough at the first try, which is most of them.

Same synthetic clip and harness as above, HEVC CPU. "Measured" counts VMAF runs:

| mode | case | kept | measured | Review |
|---|---|---|---|---|
| every | saves enough | q25, VMAF 96.28 | 1 | 96.3 |
| retries | saves enough | q25 | 0 | – |
| retries | min_saving 97, floor 50 | q28 (94.5) | 1 (the retry) | 94.5 |
| off | min_saving 97 | q25, not retried, noted | 0 | – |

In `retries` mode a rejected retry puts the first encode back unscored (its
Review cell shows "–"); the note still gives the retry's score.

## VMAF on this footage

Ceilings are low: about 89–92 even at q20. Both clips are noisy, and VMAF
scores noise that an encoder smooths away as damage. The same effect is
documented in VMAF_NOTES.md for low-light phone footage. So in the Review
table VMAF is a **relative** signal (which files suffered more than the
others), not a pass/fail. The colour coding is green ≥ 90, amber ≥ 80, red
below. VMAF is measured on a 15 s window in the middle of each file, and the
side-by-side frames are there for judging by eye. The zoom (100–400%,
centre) is the useful part.

## ffmpeg 8 behaviours that would have bitten

- **`format=yuv420p` doesn't convert full range to limited.** Canon and
  PowerShot clips are `yuvj420p` (full range). Without an explicit
  `scale=in_range=full:out_range=limited`, the output is flagged limited but
  carries full-range values: crushed blacks, clipped whites, washed-out
  colour on every player. The filter is added whenever the source is full
  range. The VMAF reference gets the same conversion, otherwise the score
  compares different levels.
- **Interlaced sources** (AVCHD, DV, MPEG-2) go through
  `bwdif=mode=send_frame`: one frame per frame, so 25i stays 25p and the
  frame count is unchanged, which keeps VMAF's frame-index alignment honest.
  The review deinterlaces the original's preview the same way players do.
- **Odd dimensions** (321×241) are cropped by one pixel, not scaled. The VMAF
  reference keeps the same crop. An earlier version scaled the reference
  instead and scored a good encode as 61.8; it now scores 96.
- **Subtitle/data streams are dropped.** The AVCHD PGS track can't be muxed
  into MP4 and made the whole encode fail.

## Audio

- Already AAC (or Opus for WebM) at a sane rate: copied.
- PCM (Canon, PowerShot) and AC-3/MP2/WMA: AAC at up to 160 kb/s stereo
  (96 kb/s mono, 48 kb/s per channel for surround), or Opus for WebM.
- Small lossy tracks are never inflated: a lossy source gets at most 1.25× its
  own bitrate (floor 32 kb/s mono / 48 stereo). AMR-NB at 12 kb/s from an old
  phone becomes ≤ 32 kb/s AAC, not 160.

## Metadata carried over

- `creation_time` from the source, else exiftool's `DateTimeOriginal` (AVCHD
  and Canon AVI keep one), else the file mtime. The Camcorder clip got
  2016-04-08T22:03:22Z this way.
- Canon MOV → MP4: the timecode track is rebuilt (`-timecode`), and the
  vendor atoms (`CNCV`, `CNDM`, `CNTH`, …) are grafted with `mp4meta` like
  `recompress.py` does, so exiftool still sees the camera model and settings.
- The file mtime is copied, so date-sorted folders stay in order.

## CPU threads and GPU pipelines

Measured on the i7-11850H (8 cores / 16 threads, turbo off, so 2.5 GHz) with
its UHD graphics.

**SVT-AV1 threads.** The automatic level of parallelism (`lp` 5) was the fastest
setting every time. `lp=6` was 5-9% slower and `-threads 16` slower still. How
much of the CPU one encode can use depends on the frame size:

| source | CPU busy, one encode | per file, 2 at once | 3 at once |
|---|---|---|---|
| 1080x2400 phone | ~1070% | 0.88x the time (1.14x throughput) | |
| 1280x720 50p Canon 6D | ~680% | 0.70x (1.43x) | |
| 640x480 noisy MJPEG | ~570% | 0.66x (1.5x) | 0.58x (1.7x) |

**Two files at once.** So vidshrink now encodes up to two files at the same
time: the `parallel` setting, set with "Files at once" on the Format page or
`--parallel 1|2` on `new` / `run`. Automatic means 2 for the CPU encoders, QSV
and VA-API, and 1 for NVENC, which is untested. Pause, Stop and closing the app
act on every running ffmpeg, the VMAF passes included. After a stop, both files
in progress go back to pending and their partial outputs are deleted.

Measured as N identical encodes started together:

| | 1 at once | 2 at once, per file |
|---|---|---|
| CPU (SVT-AV1 / x265) | | 1.22-1.59x throughput, larger for smaller frames |
| QSV, phone clip | 15.1 s | 13.1 s (1.15x) |
| QSV, Canon 6D 720p | 5.8 s | 5.1 s (1.13x) |
| QSV, 640x480 MJPEG (CPU decode) | 3.9 s | 3.3 s (1.18x) |
| VA-API, phone clip | 12.9 s | 11.1 s (1.16x) |
| VA-API, Canon 6D 720p | 5.5 s | 4.9 s (1.12x) |
| VA-API, 640x480 MJPEG (CPU decode) | 4.6 s | 3.0 s (1.5x) |

The GPU's encoder is the limit, so a second GPU stream adds little on its own.
A whole batch still gains, because the decode check and VMAF of one file run
while the next one encodes. A 10-file test library, end to end:

| encoder | 1 at once | 2 at once |
|---|---|---|
| SVT-AV1 | 72.5 s | 47.0 s (1.54x) |
| hevc_qsv | 65.6 s | 43.7 s (1.50x) |
| hevc_vaapi | 63.8 s | 46.2 s (1.38x) |

Outputs and VMAF scores were identical with 1 or 2 at once.

**Hardware decode for SVT-AV1** (`-hwaccel vaapi`, frames copied back to RAM):
5-7% faster on Canon 6D H.264, 4% on the phone clip, nothing on the AVCHD clip
behind `bwdif`. So it is used for H.264, HEVC, MPEG-2, VP8, VP9 and AV1 sources
that are not being deinterlaced. ffmpeg decodes in software anyway when the GPU
lacks the codec.

**QSV / VA-API: frames stay in video memory.** For a source the GPU decodes
that needs no CPU-only filter, decode, rotation (`vpp_qsv` / `transpose_vaapi`),
downscale, full->limited range (`out_range=limited`) and encode all run on the
GPU. On the phone clip hevc_qsv went from 212% CPU to 16% at the same speed.
The GPU's range conversion matched `scale=in_range=full:out_range=limited` on
the GoPro clip: identical levels (YLOW 65.3-65.4, YHIGH 184.3) and the same
PSNR against the CPU reference.

Files that keep the CPU path:
- interlaced sources (the encode and the VMAF reference both use `bwdif`; the
  GPU deinterlacers differ from it);
- odd sizes (the CPU path crops one row or column);
- mirrored or odd-angle rotation;
- codecs the GPU does not decode (MPEG-4 Part 2, H.263, WMV...);
- MJPEG. The GPU decodes it, but camera MJPEG's full-range levels come out
  wrong on the GPU path: 1% luma 29 instead of 42, and 27 dB PSNR against the
  CPU reference. VP8, by contrast, was added to the GPU path after checking it:
  51 dB on both QSV and VA-API;
- batches analysed before this change (no orientation recorded).

A GPU encode that fails (H.264 4:2:2, for one) is retried on the CPU path, and
the file gets the note "the GPU could not decode this file; decoded on the
CPU". With frames on the GPU, ffmpeg skips autorotate without a word, which is
why the rotation is applied explicitly.

## End-to-end results on the test set (HEVC, Balanced)

Sizes as the tool shows them (MB = 2^20 bytes):

| file | before | after | VMAF |
|---|---|---|---|
| Canon 6D MOV (720p50, PCM) | 32.7 MB | 8.0 MB | 81.8 |
| AVCHD MTS (1080i, AC-3) | 20.1 MB | 11.3 MB (q25 → retried at q28) | 90.1 |
| PowerShot MJPEG AVI | 17.9 MB | 1.5 MB | 93.3 |
| Xvid AVI | 7.9 MB | 689 KB | 95.7 |
| MPEG-2 MPG (interlaced) | 5.9 MB | 999 KB | 88.6 |
| WMV2 | 923 KB | 222 KB | 99.3 |
| FFV1 321×241 | 604 KB | 23 KB (320×240) | 96.2 |

The MTS shows why the retry exists. At q25 it came out 17.8 MB, only 11%
smaller. One automatic retry at q28 took it to 11.3 MB (−44%) at VMAF 90.1,
still at the clip's VMAF ceiling (and above the retry floor of 90, so it would
still stand today). 3 min 12 s for 15.7 s of 1080i with x265
medium, both passes included.

## Phones: adb, not MTP

Tested 2026-12-08 on a Galaxy A34 (Android 16, USB 2), with synthetic clips in
`Download/` only.

**MTP mounts.**

- **KDE's kio-fuse** won't mount it at all:
  `SchemeNotSupported: KIOFuse does not support mounting of URLs with a scheme of mtp`.
  This is deliberate on KDE's part.
- **jmtpfs** first needs KDE's MTP daemon (`kmtpd`, inside `kiod6`) to let go
  of the USB interface (`libusb_claim_interface() reports device is busy`).
  Once mounted, vidshrink runs on it: the folder check passes, and encoding
  with staging on the phone works, though 30–45% slower per file even on 3 MB
  clips, since every open goes over MTP. Then it breaks down:
  - **Dates.** Every file written through the mount is dated "now". `utime()`
    returns success and changes nothing, because MTP can't set a modification
    date. Staged outputs and replaced videos lose their date.
  - **No recycle bin.** The default apply fails ("the recycle bin is not
    available on this drive"), as designed.
  - **Stale directory cache.** In apply, vidshrink moved `.vidshrink/<id>/X.mp4`
    to `X.mp4`. The move happened on the phone, but jmtpfs still listed `X.mp4`
    in neither folder. When the recycle bin then failed, vidshrink's undo got
    `ENOENT`, and the phone ended up holding both `X.MOV` and `X.mp4`.

  A mount that lies about renames and dates isn't something to let vidshrink
  replace originals on.

**adb** reads and writes the phone's files directly:

- **Speed.** `adb pull -a` runs at about 33 MB/s on USB 2, so the 9.3 GB Camera
  folder takes about 5 minutes. It keeps the date.
- **Dates on upload.** `touch -d @epoch` sets them. Never use `touch -t`,
  because toybox applies the current UTC offset, which puts dates from the
  other DST half an hour out.
- **Indexing.** `content call --uri content://media --method scan_file --arg <path>`
  makes MediaProvider re-read a replaced file (new `_size`; `date_modified`
  and `duration` correct) and drop the row of a deleted one, including
  directory rows. Without the scan, a file pushed by adb only gets a
  placeholder row with no size or date.
- **`/sdcard` is a symlink.** `find /sdcard -mindepth 1 -maxdepth 1` lists
  nothing; `find -H` is needed.
- **`find -exec stat {} +` lost most files (fixed 2026-12-15).** On the A34
  (Android 14, toybox 0.8.12) it printed 7,359 lines for the 86,734 files
  under the SD card's `DCIM`, silently, exit status hidden by `; true`.
  Folders with subfolders were the ones hit, so "Include subfolders" looked
  ignored. The phone listing now uses `find -printf '%s %T@ %p\n'` (one
  process, 86,734 lines, 21–40 s), or `find -print0 | xargs -0 stat` where
  `-printf` is missing (also complete; checked once per phone). Sizes and
  dates match `stat` exactly, so existing copies are not fetched again. The
  cleanup of upload temps uses `find -delete` for the same reason.
- **Hidden files.** Android keeps `.trashed-*` and `.pending-*` files in
  DCIM/Camera (2 of 311 here). Both phonesync and vidshrink skip dot-names.

So the wizard's phone mode copies with adb, runs vidshrink on the local copy
unchanged, and pushes back only what changed. The local copy carries a
manifest (`.phonesync.json`: phone serial, folder, and each file's size and
date as pulled). The manifest is what makes the push safe:

- **Tracking changes.** Comparing the copy against the manifest tells
  replaced, renamed (`X.MOV` → `X.mp4`), added ("keep both") and deleted files
  apart, without consulting the batch.
- **Leaving phone-side edits alone.** A phone file whose size or date moved
  since the pull is not touched.
- **Resuming.** A push that stopped part-way (cable, full phone) simply
  resumes on the next run.

The interrupted push was tested by simulating a disconnect during Apply: the
local apply stands, the Review page reports "3 results have not reached the
phone yet", and **Send to phone** completed it.

**Local copies after a crash.** A mirror can outlive its use: the app closed
between Analyse and creating the batch, or crashed between the local apply and
the push, or between the push and deleting the local copies. Three pieces
cover that:

- **A registry.** `~/.local/share/vidshrink/phone_copies.json` records each
  mirror when `pull` starts filling it, before any file lands. `list_copies`
  merges it with a search of the copy folders, recording mirrors it finds and
  dropping records of mirrors deleted by hand. The search is needed for copies
  made before the registry existed; the registry is needed for copies under a
  copy folder the settings no longer point to.
- **A "landed" check in push.** A crash after an upload's `mv` but before the
  manifest update used to leave a phone file that looks "changed since the
  copy", which push refuses to touch. That file left the result queued forever
  with an error. Push now first checks whether the destination already has
  exactly this size and the date it would get. If so, the upload counts as
  done; for a rename, the original is deleted only if it still matches the
  manifest. Stale `.*.phonesync.tmp` files are deleted at the start of each push.
- **Idempotent cleanup.** `drop_synced` deletes only local files whose size
  equals the manifest's, which means identical to the phone's file. Reopening a
  phone batch simply runs it again for the batch's applied files.

Tested on the A34 with synthetic clips, one scenario per crash point:
- Crash before any batch existed: after a restart the copy is listed as left
  over, and deleting it works.
- Crash after the local apply: the panel shows "3 results never reached the
  phone", and Send to phone from the panel completes it.
- Crash after the push: reopening the batch deleted the five synced copies.
- Crash mid-push, with two uploads landed and MOVTEST.MOV not yet deleted:
  the next push finished 3/3 with no errors.

**Codec for a phone that keeps its videos.** The A34 lists
`c2.mtk.hevc.decoder` (hardware) but only `c2.android.av1*` (software) for
AV1. H.265 is the battery-friendly choice there; AV1 plays, decoded on the CPU.

## Phone playback: declared decoder limits (playback.py)

**The symptom.** 2400×1080 AV1 files (Galaxy S22+ camera size) showed a black
screen on the A34 in Samsung Gallery and in Android's own player (VideoView).
The same files play in Google Photos and in Samsung's video player, and they
decode cleanly on the PC. The files are fine; the black screen depends on the
app, but the Gallery is the app that matters.

**The cause.** What the decoders declare, read with
`adb shell dumpsys media.player` (the figures apps get from MediaCodecList):

| decoder | hw | size | blocks (16×16) | blocks/s | in practice |
|---|---|---|---|---|---|
| c2.android.av1-dav1d.decoder | no | 2048×2048 | 8192 | 245,760 | 2048×1024 @ 30 |
| c2.android.av1.decoder (libgav1) | no | 1280×1280 | 3600 | 108,000 | 1280×720 @ 30 |
| c2.mtk.hevc.decoder | yes | 4096×4096 | 34,816 | — | up to 4096×2176 |
| c2.mtk.avc.decoder | yes | 4096×4096 | 34,816 | — | |

2400×1080 is 150×68 = 10,200 blocks, above 8192 at any frame rate. 1920×1080
is 8160 blocks, which is 244,800 blocks/s at 30 fps: just in. At 60 fps it is
twice the limit.

dav1d's measured speed on this phone, from the same listing, is 119–263 fps at
720p, roughly 40–90 fps at 2400×1080. So players that ignore the declared
limit do keep up at 30 fps.

Two traps in the listing:
- **A misspelled key.** MediaTek's XML spells it `block-per-second-range`.
  Android reads only `blocks-per-second-range`, so for the hardware decoders
  it falls back to limits derived from the codec level. playback.py does the
  same and ignores the misspelled key. Reading it would put warnings on 4K
  H.265 that no app gives.
- **A second set of limits.** The vendor `/vendor/etc/media_codecs_c2.xml`
  re-declares `c2.android.av1.decoder` with lower limits. The swcodec APEX file
  alone would give the wrong answer, so ask Android (dumpsys), not the XML files.

**The check** is VideoCapabilities.areSizeAndRateSupported:
- width and height within the size range;
- block count, and block count × frame rate, within their limits;
- the bitrate within its range.

The frame rate is rounded down, as ExoPlayer does, so a phone's
variable-rate 30.03 fps clip counts as 30. A video passes if any one
decoder accepts it.

**Policy: hold the file and ask, file by file.** The first version only warned.
But the Gallery is the everyday app, and it shows these files black. So now
such a file is not encoded in that format (status `needs_choice`) until the
user picks one of:
- **keep the original:** status `skipped`, nothing encoded;
- **downscale to fit:** per-file `max_side`, 2048 first, then lower until the
  declared blocks per second fit the frame rate;
- **H.265:** a per-file override of the format and the encoder, on the GPU
  if possible.

`hold_unplayable()` runs when a batch is created, when it is resumed, and at
the start of every Runner run. `_encode()` also checks again before
encoding, so no route encodes a held file. A held file whose problem went away
(the format was changed to H.265) goes back to the queue. Answers survive a
settings change as long as the format stays the same.

A batch's profile:
- **Phone batch:** that phone's own decoder list, read over adb when the batch
  is created and stored in the job, so later checks need no phone.
- **Other batches:** AOSP's dav1d limits (`playback.GENERIC`), the same on
  every phone without AV1 hardware. Only AV1 is checked, since H.264 and H.265
  hardware limits vary too much to guess.

Synthetic tests, encoded AV1 with SVT-AV1:

| clip | held? | downscale offered | result of the choice |
|---|---|---|---|
| 2400×1080 at 30 fps | yes | 2048×922 | H.265 chosen: 2400×1080 HEVC |
| 2400×1080 at 30 fps, rotated to portrait | yes | 922×2048 | downscale chosen: 922×2048 AV1 |
| 1920×1080 at 60 fps | yes | 1280×720 | keep the original: skipped |
| 1920×1080 at 30 fps | no | | AV1 1920×1080 |
| 1280×720 at 60 fps | no | | AV1 1280×720 |

The same five as H.265, or at 720p: none held.

## Resolution limit: the short side (portrait bug, fixed 2026-12-09)

`max_height` used to be applied as `scale=-2:<max_h>` after autorotate, on
the condition "coded height > max_h". On portrait phone video that shrank the
picture to a sliver.

Measured on synthetic clips, on every encoder path (CPU, QSV GPU, VA-API GPU,
NVENC, SVT-AV1):

| source | setting | before | after |
|---|---|---|---|
| 2400×1080 stored with a 90° tag (phone camera) | 720p | 324×720 | 720×1600 |
| 1080×2400 stored upright (screen recording) | 720p | 324×720 | 720×1600 |
| 1080×2400 stored upright | 1080p | 486×1080 | unchanged |
| 3840×2160 | 720p / 1080p | 1280×720 / 1920×1080 | same |

The fix:
- **The cap is on the short side,** the usual meaning of "720p". The short
  side is min(width, height), which no rotation tag changes, so whether to
  scale is decided correctly whatever the tag says.
- **The CPU filter computes the size from the frame after autorotate:**
  `scale=w='trunc(iw*F/2+0.5)*2'…`, with F = max_h/min(iw,ih), or the
  long-side cap max_side/max(iw,ih), whichever is smaller.
- **The GPU paths get the same size** from `scaled_size()`. A rotated source
  that needs scaling still takes the CPU path.

**Never without asking.** Every planned downscale is listed with its old and
new size and needs an explicit yes:
- GUI: at Create, Save (changed format) and Resume, with No as the default.
- CLI: `new` and `run` ask, or take `--yes`, and refuse without a terminal.

`downscale_ok` records the agreement in the job; a settings change clears it.
Results that came out smaller carry a "DOWNSCALED from … to …" note. Review
marks them ↓, and Apply names every original that would be replaced by a
smaller version.

### Non-square pixels (fixed 2026-12-15)

The short side was measured on the **stored** frame. With non-square pixels
that is not the picture people see. A 1920×1080 clip with pixels 27:80 is
shown 648×1080, portrait; at "480p" it came out 854×480 stored, i.e. 288×480
shown: a third of the asked size. PAL 16:9 DVDs (720×576, SAR 64:45, shown
1024×576) were scaled on 576 instead of their shown 576 short side, which
happened to agree, but their confirmation dialog showed 720×576.

The fix:
- `probe` records `sar` ("64:45"; None for square or unknown pixels).
- `display_size()`/`displayed()` apply rotation, then the pixel aspect to the
  width (ffmpeg's convention after autorotate). The short/long side caps, the
  planned-downscale list, the confirmation dialog and the "DOWNSCALED" note
  all use the shown size.
- The CPU filter uses `iw*sar` (ffmpeg's scale filter exposes `sar`, 1 when
  the stream declares none).
- `_finish` now **fails a result whose shown shape differs from the
  source's by more than 1.5%**. This is the lesson from the phone app (GIF
  Shrink), where a lost pixel aspect stretched a portrait clip while passing
  every other check. Forcing `setsar=1` onto the 27:80 clip is caught:
  "picture shape changed: shown 648×1080, output shown 1920×1080".

ffmpeg itself keeps the pixel aspect on every path. Measured 2026-12-15 on
synthetic clips, HEVC CPU / QSV / VA-API / NVENC and SVT-AV1:

| source (stored, SAR, shown) | "480p" output stored | SAR | shown |
|---|---|---|---|
| 720×576, 64:45, 1024×576 | 600×480 (all paths) | 64:45 | 853×480 |
| 1920×1080, 27:80, 648×1080 | 1422×800 (all paths) | CPU 80:237, GPU 27:80 | 480×800 (GPU: 0.08% rounding drift) |

Without a size limit every path gives back the stored size and SAR unchanged.

## Camera footage: GoPro telemetry, Canon .THM dates (2026-12-15)

**GoPro telemetry was dropped** until now: `build_command` mapped only the
picture and the audio. GoPro writes GPS, accelerometer and gyro samples in a
`meta` track (`gpmd`, handler "GoPro MET"), which GoPro Player's horizon
levelling and GPS overlays need. Now:
- `probe` lists the data tracks other than timecode (`info["data"]`). The
  timecode track is still rebuilt with `-timecode`: ffmpeg cannot copy `tmcd`.
- MP4 outputs map them with `-c:d copy`, the rule `recompress.py`'s
  `stream_plan()` already used. The note says "telemetry kept: GoPro MET".
- WebM cannot hold them: the Format page shows an orange warning naming the
  files, and the note says "telemetry not carried".
- If the muxer refuses the track, the encode runs again without it (after the
  GPU → CPU decode fallback), and the note says "telemetry NOT carried: the
  MP4 muxer refused it". `it["telemetry"]` is `kept` / `dropped`.
- `_finish` counts the data packets of source and output
  (`ffprobe -count_packets`). A missing track fails the file; a different
  codec tag or packet count is noted.
- **Not yet tested on a real GoPro file.** ffmpeg cannot create a `gpmd` track
  from scratch here (no raw data demuxer it will mux into MP4), so the tests
  forced a fake track description: the command maps it, WebM warns, and a
  refused mux falls back with its note. Still to do on a real clip: packets
  kept, the codec tag still `gpmd`, and GoPro Player reading the result.

**Canon `.THM` date.** Older Canon cameras write `MVI_1234.THM` beside
`MVI_1234.AVI` or `.MOV`: a small JPEG whose EXIF has the capture date the
movie may lack. `capture_time()` now reads it when the movie itself gives
exiftool no date, before falling back to the file mtime. Test: a synthetic
MJPEG AVI with mtime 2020-01-01 and a THM dated 2009:07:14 15:42:10 got
`creation_time` 2009-07-14T03:42:10Z (camera clock read in this machine's
zone, NZST); without the THM, the mtime.

**Not videos to vidshrink:** GoPro `.LRV` (low-res previews) and `.THM`
(thumbnails), and `.360` (spherical, two streams to stitch) are not in
`VIDEO_EXTS`, so they are never listed or touched. Apply leaves the `.THM`
beside the new `.mp4`.

## NVENC (RTX A3000 Laptop, driver 620.73.04)

Measured 2026-12-08, the day the driver went in.

**Speed and CPU** on a 10 s 1080p H.264 clip → `hevc_nvenc` p5:

| path | wall | CPU (user+sys) |
|---|---|---|
| CPU decode → NVENC | 1.98 s | 5.5 s |
| NVDEC, frames back to system memory → NVENC | 1.84 s | 2.4 s |
| NVDEC → NVENC in video memory | 1.72 s | 0.9 s |
| hevc_qsv in video memory, for reference | 5.54 s | 1.1 s |

On 4K 10-bit HEVC: 3.5 s wall with 1.5 s of CPU, against 8.7 s for QSV.

**This ffmpeg build has no CUDA filters** (only `hwupload_cuda`), so the all-GPU
path takes only files that need no filter: upright, limited range (vidshrink
converts full range to limited; recompress keeps full range, and NVENC carries
the pc flag through with the same levels as QSV), and no downscale. With CUDA
frames, autorotate is skipped silently and the rotation tag is dropped. A
90°-rotated clip came out 1920×1080 with no rotation, with or without
`-noautorotate`. Rotated files therefore decode on NVDEC and come back to
system memory.

**Quality scale.** NVENC was matched to `hevc_qsv` at equal VMAF on the three
calibration clips (the same cuts as the second calibration; the QSV q28
re-runs reproduced the earlier sizes and VMAF exactly on phone and Canon):

| clip | NVENC cq for QSV q24 VMAF | NVENC size vs QSV at equal VMAF |
|---|---|---|
| phone | ≈ 27 | +4–5% |
| GoPro (q28 point) | ≈ 31.6 | +12% |
| Canon 1080p, near-static | ≈ 31.9 | +34% |

The offset is steady at +3.5 to 4. The size penalty grows as motion falls,
because NVENC spends bits on calm scenes that QSV doesn't. Preset p7 against
p5 at cq26: same size, +0.1 VMAF, 1.5× the time. vidshrink's NVENC presets are
QSV's plus 3.5 (24/27/30). recompress defaults to QSV, with NVENC on request
at cq 31 (27–35).

**Two files at once:** 4 files took 96 s one at a time and 65 s two at once
(1.48×), so Automatic is now 2 for NVENC as for the others. A single NVENC
engine is shared, but one file's VMAF overlaps the next file's encode.

**AV1:** Ampere has no AV1 encoder (`av1_nvenc`: "No capable devices found").
NVDEC does decode AV1.

## History database (ledger.py, 2026-12-15)

**Why a database beside the JSON.** A batch's JSON file is its crash-safe
working state, written atomically on every change, and deleted with the
batch. Nothing remembered what was done once a batch was gone, so a rescan
offered the same files again, results included. The history database keeps
that memory. The JSON stays the source of truth for a live batch.

**One hook.** `Job.save()` writes the JSON, then calls `ledger.sync(job)`.
Every change goes through `save()`: encode results, decisions, Apply, held
files. So the database follows without separate hooks.
- `sync` keeps the last row it wrote per file in memory and writes only the
  files that changed, in one transaction with the batch row.
- `Job.delete()` sets `deleted_at` and keeps the rows.
- `Job.list_all()` imports batches older than the database, once each.

**Tables.**

| table | contents |
|---|---|
| `batches` | name, created, source root, phone, settings, state, counts, bytes in/out/saved, saved by replacements actually applied, seconds |
| `files` | per file: kind, size, codec, size in pixels, duration, status, target, output size, quality and its metric (`vmaf`, `ssim`, `exact`), encoder q, attempts, notes, error, decision, applied action, final path |
| `handled` | path, size, mtime, fingerprint, role (`result`, `original_kept`, `phone`), batch, phone serial and path |

The `files` table also has empty `source_class`/`source_signals` columns, for
the source classifier.

**Recognising handled files.**
- The same path with the same size and time matches at once.
- Otherwise the file's fingerprint is compared, read only when its size equals
  a handled file's size.
- Fingerprint: size + SHA-1 of the first and last 64 KiB (128 KiB read).
- Tested: a kept original moved to another folder and renamed is still
  recognised; a file of the same size with other content is not.

**Failure policy.**
- WAL journal, `synchronous=NORMAL`, 5 s busy timeout: the GUI and a CLI run
  can share the database.
- One connection per thread.
- Any database error is reported once on stderr and kept in
  `ledger.last_error`. The encode, the save and the Apply go on. Tested with a
  database path that cannot be created: the batch JSON was still saved.

**Not built yet:**
- the Statistics dialog and `vidshrink.py stats`. The queries exist:
  `stats(by)`, `totals()`, `failures()`;
- the phone "handled" rows from `phonesync` pushes. `record_phone()` exists, but
  the push does not call it yet; it comes with multi-folder phone batches.

Coalesced saves came with photos in batches: photo results go through
`Job.save_soon()`, at most one JSON write (and one `sync`) a second, with a
final `flush()`. Videos still save on every change. See
[PHOTO_NOTES.md](PHOTO_NOTES.md#in-vidshrink-batches-2026-12-15).

## Photos in the same batches (2026-12-15)

A batch can hold photos beside videos. The Runner encodes them first, in a
stage of their own: many at once, one `imgshrink.py serve` worker process per
slot, the CPU budget split between them. Then come the videos, as before. The
video settings (target, Resolution, VMAF, retries, playback hold) never apply
to photos: they have their own (`photo_jpeg`, `photo_png`, `photo_quality`...).
Design, results and tests: [PHOTO_NOTES.md](PHOTO_NOTES.md#in-vidshrink-batches-2026-12-15).

`photo_check` picks how lossy photos are judged: `luma` (the app's brightness SSIM),
`texture`, `color`, `ssimulacra2`, joined by `+`; new batches get `luma+texture`, and
a batch made before the setting existed keeps `luma`. Each photo keeps `scores` (every
measured value) and `checks`; the history database stores them in `files.scores`
(schema 2: a version 1 database gets the column on first open). Floors and
measurements: [PHOTO_NOTES.md](PHOTO_NOTES.md#checks-beyond-brightness-2026-12-15).

## Choosing subfolders (2026-12-15)

The Source page's **Choose subfolders…** (CLI `--only SUB`, repeatable)
limits a batch to some subfolders of the chosen folder.

**How a choice is stored** (`vidshrink_core.norm_only`): a list of
`[folder, deep]`, folders relative to the top folder (`""` is the top itself).
- `deep`: the folder and everything below it, including subfolders added
  later. A ticked folder in the tree.
- not deep: only the files directly in the folder. The tree's "Files directly
  in …" row.
- `None`: everything. A choice that ends up covering the top folder deep
  becomes `None`; a folder inside a deep one is dropped.

`selected(rel, only)` decides for a file and `descend(dir, only)` for a
folder; `scan(only=…)` does not even walk folders outside the choice.

**Phone.**
- The local copy still mirrors the top folder, and the manifest is unchanged.
  `pull(only=…)` copies only chosen files.
- A copy whose original was deleted on the phone is removed only if it is
  inside the choice: a batch of one album must not delete the copies of
  another.
- The listing behind the tree and behind the Source page's file count is
  shared and kept 10 minutes. Both may ask at once; the second waits for the
  first. Refresh clears it.

**The tree** (`SubfolderDialog`) is built from the same listing, so it shows
only folders with files of the ticked types. On the SD card's `DCIM` (86,164
media files, 644 rows) it is built in 0.34 s; a tick and recount takes under
0.1 s.

**The choice is remembered per top folder** (QSettings `subfolders`, with the
folder it belongs to). Another folder, or "Include subfolders" off, means
everything again (or the top folder only).

**Limitation.** One top folder per batch. Folders on both the internal storage
and the SD card cannot be combined in one batch yet: make two batches.


## Photos from the phone: one size rule, and a faster copy (2026-12-15)

**The bug.** A phone folder of 8,718 JPEGs (median 185 KB) gave "no valid
photo". The copy (`phonesync.pull`) applied the Source page's *video* floor
(5 MB then) to every file, so not one photo was copied; the count on the
Source page used a third rule of its own. Now one function decides what a
pull takes, `phonesync.wanted(found, exts, min_size, photo_min_size, only)`,
and the copy, `pull --dry-run` and the wizard's phone count all call it.
Each kind has its own floor (`core.size_floor`).

**The copy speed.** Each file cost a fixed 0.25 s sleep while polling `adb
pull`, plus a rewrite of the manifest (thousands of entries). Now the poll
returns as soon as adb exits (`proc.wait(timeout=0.25)`), the manifest is
written at most every 2 s and once at the end (`finally`), and progress
events are capped at 4 a second. Measured on the same 8,718 photos (1.85 GB):
399 s, about 28 ms per file, which is `adb pull`'s own start-up; batching
several files per adb call gained little.

**Photos-only batches spoke of video.** The settings summaries named the video
target, the encoder, VMAF and the video size floor whatever the batch held.
Now `core.contents(items)` counts the kinds and photo types, and every summary
(`describe_settings`, `count_text`, `contents_text`, `photo_settings_text`,
the GUI's Select/Format/Encode pages, `vidshrink.py new/status/scan`)
names only what is there. The "already in another format" count compared
photos with the video target: `Job.planned_target(item)` gives each item's
own target.

**Settings saved as lists.** QSettings stores an empty list as `@Invalid()`
and returns a one-item list as a plain string, so unticking every type, or
ticking just one, came back wrong. The ticked types are saved as JSON
(`video_types`, `photo_types`; the old `exts`/`photo_exts` are read once).

## One source per number (2026-12-15)

Values used in several places now have one definition, and photo and video
settings are kept apart:

| what | where |
|---|---|
| video / photo / shared setting defaults | `core.VIDEO_SETTING_DEFAULTS`, `PHOTO_SETTING_DEFAULTS`, `SHARED_SETTING_DEFAULTS` (merged as `DEFAULT_SETTINGS`); the GUI's boxes and `vidshrink.py new` start from them |
| photo formats per batch kind | `core.PHOTO_FORMAT_DEFAULTS` (was `PHOTO_DEFAULTS`) |
| bounds of the numeric settings | `core.SETTING_RANGES` (the GUI's boxes; `vidshrink.py new` refuses values outside them) |
| size floors | `core.VIDEO_EXAMINE_MIN` (1 MB) / `VIDEO_SELECT_MIN` (20 MB) / `PHOTO_EXAMINE_MIN` / `PHOTO_SELECT_MIN` (0); `core.size_floor(item, video_min, photo_min)` picks one |
| quality / speed / encoder choices | `core.VIDEO_QUALITIES`, `SPEEDS` (from the encoder tables), `BACKENDS` |
| saving percentage, downscale list | `core.saved_pct`, `core.downscale_lines` |
| timeouts, minimum video length, mtime slack | `core.PROBE_TIMEOUT`, `PROBE_RETRY_TIMEOUT`, `TOOL_CHECK_TIMEOUT`, `MIN_VIDEO_DURATION`, `MTIME_SLACK` |
| photo tiers' JPEG equivalents, tiles, percentiles, memory share | `imgshrink.TIER_JPEG_Q`, `TILES`, `DE_PERCENTILE`, `TEXTURE_LOW_PERCENTILE`, `BLUR_AREA`, `MEMORY_SHARE`, `TYPICAL_MEGAPIXELS`, `DEFAULT_Q`, `TOOL_TIMEOUT` |
| CPUs left free | `cpulimit.SPARE` |
| "up to 1080p at 30 fps" | `playback.REFERENCE_FPS`, `playback.limit_text()` |
| SQLite wait | `ledger.BUSY_TIMEOUT_S` |
| phone copy | `phonesync.USB2_RATE`, `LOCAL_SPARE`, `PHONE_FIND_TIMEOUT` |

Help texts and tooltips are built from these, so they cannot drift. The
"Photos at once" tooltip, for instance, had a fixed "300/450/600 MB per 12 MP
photo" (the measured working sets); it now shows what the automatic count
actually reserves, from `imgshrink.photo_memory`: the same per-pixel figures
plus each worker's 60 MB base, so 363/471/615 MB.

Two real bugs turned up on the way:
- `Job.change_settings` rebuilt the settings from the GUI's keys only, so a
  CLI-only setting (`retries`) was lost when the format was changed, and a
  finished photo without a recorded target was given the *video* target.
- HEIC's "transparency filled with white" note was written twice.

Smaller fixes on the way: the photo re-check counter is
`verify_retries` (it had the name of the video `retries` setting); "Files at
once" offers 1 to `core.MAX_PARALLEL`; the custom quality box takes each
encoder's own range (`core.quality_max`); `vidshrink.py new --help` groups
the options as videos and photos; `phonesync.py pull` takes `--min-size` and
`--photo-min-size` like the rest (it had `--min-mb` and `--photo-min-kb`).

## Photo workers stood idle half the time (fixed 2026-12-15)

**Seen.** In htop, the photo workers of a big batch worked together, paused
together, then started again together.

**Measured** on the user's running batch, 12 workers, CPU time of each worker
and its encoders sampled every 100 ms for 60 s: each worker was busy 42% of the
time, and in 46% of the samples nine workers in ten were idle at once. The idle
spells came in waves: 3-4 s all busy, then one by one idle, then 3-4 s all idle.

**Why.** Each photo slot (a thread of the main process, one worker process each)
reports a finished photo and takes the next one through `Runner._set`, under the
batch's lock. About once a second, the slot that came along wrote the whole
batch file and synced every history row while holding that lock. On a batch of
8,717 photos that took 0.9-1.9 s: `json.dump(f, indent=1)` writes piece by piece
in pure Python (~0.7-1.3 s for 9 MB), and `ledger.sync` rebuilt all 8,717 rows
(0.15-0.34 s). So the lock was held about half the time; every slot that finished
a photo meanwhile waited, and the slots fell into step behind it (a convoy).

The photo work itself already ran in separate processes, so the GIL was not the
cause, and a free-threaded Python would not have helped: the slots waited for a
lock, and for the disk.

**Fix.**
- The batch file is built with `json.dumps` (the C encoder) and written in one
  go: the same file, about 6x faster (120 ms for 9 MB).
- A photo slot never saves: `Job.save_soon()` only arms a background timer.
- Saves are spaced at least 1 s apart, and more for a big batch, so that they
  take at most a tenth of the time (`Job.SAVE_EVERY_SECONDS`,
  `SAVE_SHARE_AT_MOST`).
- The history database gets only the rows of the photos that changed
  (`Job.mark_changed`, `ledger.sync(only=...)`). An explicit `Job.save()`
  still compares every row.

**After**, same batch, 4 workers, 60 s, the user's own batch running alongside:

| | before | after |
|---|---|---|
| worker busy share | 0.71 | 0.88 |
| samples with half the workers or more idle | 13% | 0% |
| photos finished a second | 0.98 | 1.20 |

The remaining idle share is the worker's own waiting (exiftool, file writes)
and the other batch on the same CPUs.

**Next.** Each save still rewrites the whole batch (~120 ms for 8,700 photos,
growing with the batch). A binary format only divides that by 3-6 (pickle
81 ms, marshal 43 ms, measured); writing only what changed (an append-only
change journal replayed on load, or the batch's live state in SQLite) makes it
constant. Planned with the configuration work.

## Review and Apply took minutes on a big batch (fixed 2026-12-15)

**Seen** on a batch of 6,469 photos, 1,193 of them encoded:
- choosing a decision for many selected rows froze the window for minutes;
- Apply then managed about one file a second, even for "Keep original", which
  only deletes the staged result;
- during a batch, the table columns could not be resized, so long file names
  stayed cut.

**Measured, and why.** Both were one change costing the whole batch, done
once per file.

- **The tables.** Every table sized its columns with Qt's "resize to contents"
  mode. In that mode Qt measures the column's rows again on every cell change.
  - A Review row has six cells, so a decision cost **167 ms a row**: 1,200 rows
    took 3.5 minutes. Without that mode: 0.12 ms.
  - The Encode page paid it for each finished photo.
  - That mode is also what locked the column widths.
  - Selection, sorting and the history were measured too: no effect.
- **Apply** saved the whole batch after each file. That meant the 9.7 MB batch
  file plus the history rows, 1–2 s each in v0.1.
- **"Selected rows"** rebuilt the set of selected rows once for each file of
  the batch: 1,200 × 6,469 steps.

**Fix.**
- **Tables size their columns themselves** (`ColumnFitter`): once after a
  change, at most once a second.
  - Every column can be dragged; a column sized by hand keeps its width.
  - The file name column takes the room the others leave, at least 200 px. It
    can be widened past the window, and the table then scrolls sideways.
  - Double-clicking a column's edge fits it.
- **Apply saves at most once a second, plus at the end.** A crash loses at
  most that second's records.
  - Apply again finds a "Keep original" done: its result is gone and its
    original in place.
  - A replaced file is reported as "staged output is missing". The result is
    in place; only the record was lost.
- **Send to phone** writes the copy's manifest at most every 2 s, as the pull
  already did, instead of after each file. After a crash, a file already on the
  phone (same size and date) is recognised as sent.
- **Manifest writes are built in one go** (`json.dumps`), as the batch file is.
- **"Selected rows"** builds its set once.

**After**, same batch shape (6,469 photos, 1,200 encoded):

| | before | after |
|---|---|---|
| 1,200 selected rows → a decision | ~3.5 min | 0.41 s |
| All undecided → Keep smaller | minutes | 0.6 s with the step before |
| Apply, 1,200 × Keep original | ~20 min (v0.1) | 0.2 s |
| Encode page, one row update | ~167 ms | 0.06 ms |

**Rule kept from here on:** work done per file never rewrites the whole batch
or walks the whole table. Changes are gathered and written as a batch, at most
once a second, and flushed at the end.

## Batches live in SQLite (version 0.1.1, 2026-12-15)

**Why.** A batch was one JSON file, rewritten whole at each save:
- 9 MB for 8,700 photos;
- 0.7–1.9 s a save in v0.1, 120 ms after the photo-dispatch fix;
- and growing with the batch.

The history database (`ledger.py`, SQLite in WAL mode, shared by the wizard and
the command line) already held a row per batch and per file. A binary file
format was measured too (pickle 81 ms, marshal 43 ms for the same batch), but
it would still rewrite everything each time. RAM (tmpfs) was not faster than
the NVMe disk (9 ms against 4.5 ms for 9 MB), and it would lose resumability at
reboot.

**Design.**
- **Where a batch is kept.** `batches.record` holds a batch's data without its
  files. `files.record` holds each file exactly as `job.items` has it, and
  `files.position` keeps their order.
- **The history columns** (status, sizes, quality, decision…) are written from
  the same item, in the same transaction (`ledger.write_batch`).
- **What a save writes.** `Job.save(only_changed=True)` writes only the files
  marked changed (`Job.mark_changed`, called by `Runner._set` and Apply), plus
  the batch row. `Job.save()` compares every file with what was last written or
  read, for code that changes items directly (the wizard's decisions).
- **When the photo stage saves.** Its saves are still coalesced in the
  background (`save_soon`, at most once a second), since the batch row adds up
  every file.
- **Reading.** `ledger.load_batch` reads a batch and its files in one read
  transaction. `Job.find` matches ids and names on the batch rows and reads
  only the batch found.
- **Errors.** Saving or reading a batch raises on a database error, and a
  failed save keeps its changes for the next one. The history extras (the
  handled index, statistics) stay best-effort.
- **Unchanged:** the per-batch lock files (one encoder per batch, across
  processes), the staging folders, and the phone copies' manifests and list.

**Moving over.**
- At first start, each `jobs/*.json` not yet in the database is imported, and
  the file moves to `jobs/imported/` (`ledger.import_json_batches`).
- The first time a version 2 database is opened, it is copied with SQLite's
  backup call to `vidshrink.db.before-0.1.1`, then its tables gain the new
  columns.
- `vidshrink.py export <batch> [FILE]` writes a batch out as JSON, and
  `Job.load(path)` reads such a file.
- **Rehearsed on copies of the user's real data folder** (counts only printed):
  - the batch of 6,469 files came back identical, field for field;
  - the history kept all its rows: 6 batches, 6,610 file rows, 106 handled;
  - the database's integrity check came back "ok";
  - the backup has schema 2 and all 6,610 rows.

**Measured** on 8,717 photos:

| | |
|---|---|
| create the batch | 0.46 s |
| read it back | 0.24 s |
| one file's save, whatever the batch size | 12 ms (the batch row adds up every file) |
| a photo slot reporting a photo | worst 0.6 ms |

A writer killed mid-batch (SIGKILL) left a whole database with every save made
before the kill. The batch file of version 0.1 took 120 ms–1.9 s per save, and
grew with the batch.

**Cost.** Version 0.1 does not see batches made after the switch.

## Change format on a phone batch failed the files whose copies were dropped (fixed 2026-12-15)

**Seen.** On the user's batch (6,469 photos), "Change format" (Balanced →
High, with "redo the files done") was followed by hundreds of instant failures
saying "source file is gone". They looked like a 10× speed-up.

**Why.**
- After Apply on a phone batch, the local copies the batch is done with are
  deleted: results sent back, originals kept, and photos left as they are. The
  phone copy's manifest marks each one `local: False`.
- A change of photo settings re-queues every photo left as it is, since the
  new settings may judge it differently.
- 1,044 of them no longer had a copy here, so each failed at once.

Nothing was lost: their originals are on the phone. Measured on the same run,
the real encodes were ~2.3× faster than in the morning (each worker busy 96–101%
against 42%), which is the dispatch fix.

**Fix.** At the start of a run, `Runner._leave_dropped_copies` reads the
manifest once (`Job.dropped_local_copies`). Waiting files whose copy was
dropped, and those that failed with "source file is gone" for that reason, are
then left as they are with the reason (`DROPPED_COPY`), in one save. One
`dropped_copies` event tells the GUI and the CLI how many. A file missing for
any other reason still fails as before.

**Then, copied back** (same day). At the start of a run, with the phone
connected (`Runner._plan_dropped_copies`), such files wait.
- **The copy.** Each slot copies its own file back when its turn comes
  (`_copy_from_phone`), so the photo slots copy several at once.
  - It runs `adb pull -a` into a hidden `.part`, through `_run_tracked`, so
    Pause and Stop work as for an encode. A Stop puts the file back to wait.
  - The size is checked against the manifest and the date set, then the file
    is renamed into place.
- **The manifest** records the files copied back in one write at the end of
  the run (`phonesync.mark_copied_again`). A crash before that write only
  leaves them marked dropped, so they are not cleaned up automatically.
- **Without the phone** they are left as they are, as above, and copied the
  next time.
- **Tested on the phone** (a test folder, 8 synthetic photos left as they are,
  their copies dropped, then Change format):
  - 7 were copied back and encoded in 3.5 s;
  - the one removed from the phone failed with adb's "No such file or
    directory";
  - the manifest marked the 7 as here again, with the phone's sizes and dates;
  - no `.part` was left;
  - without the phone, all were left as they are, said once.

## Seeing what a running batch is doing (2026-12-15)

The stall and the Review freeze were both found by looking at thread stacks
while the program was slow. Two ways to do this now:
- **`kill -USR1 <pid>`.** The GUI and the CLI register
  `faulthandler.register(signal.SIGUSR1, all_threads=True)` in `main()`. Each
  thread's stack goes to stderr and the run goes on. Tested on an offscreen GUI
  and on a CLI photo run: the stacks were printed, the slots showed in
  `_encode_image`, and both kept running. Windows has no SIGUSR1, so it is
  skipped there.
- **py-spy 0.4.4** attaches to Python 3.14.7 without sudo here
  (`kernel.yama.ptrace_scope` is 0). On the user's running batch,
  `py-spy dump --nonblocking` showed each photo slot thread waiting in
  `Worker.run` while its worker process does the encode. This is the
  intended shape since the dispatch fix.

## The Encode page recounted the whole batch on every progress tick (fixed 2026-12-15)

**Seen.** py-spy watched the GUI for 20 s during the user's run (6,469
photos, 11 workers). The workers stayed at 94–98% busy, but the window's main
thread was busy 60% of the time:

| share | what |
|---|---|
| 27% | `EncodePage.on_event` → `Window.update_nav` → `can_next` → `Job.counts()`, a pass over every file (4 ms) on every event, about 65 a second, mostly progress ticks, only to know whether Review ▸ is enabled |
| 19% | Qt drawing |
| 7% | column fits, once a second |
| 5% | finding the event's file by a search of every file |

It never slowed the encodes, which run in worker processes. But its cost grew
with the batch: at about 20,000 photos the window would be busy all the time.

**Fix.**
- **`Job.item(rel)`** finds a file through an index built once. The Encode
  page and the Review page's current row use it.
- **Buttons follow the files at most every 2 s**
  (`BUTTONS_REFRESH_EVERY_SECONDS`). This covers Review ▸, Retry failed and
  Choose for held files…, with their counts in one full count each time.
  - Only file status events count, never progress ticks.
  - Run state events (start, pause, resume, stop, finish) and clicks refresh
    them at once.
- **Review ▸ is kept up to date in between:** a count of the files done,
  incremented as each one finishes.

**Measured** by replaying a run's events (300 files × 8 events) into an
offscreen Encode page holding 6,469 files:
- a progress tick went from 3.37 ms to 0.02 ms;
- the other events went from 4.00 to 0.31 ms;
- `Job.counts()` calls went from 2,400 to none.

Review ▸ still came on within 2 s of the first file done, and stayed off when
files only failed.

## Send to phone: batched, 35× faster (2026-12-15)

**Seen.** Send to phone took 3.6 s a photo. That is 1,448 s for 400 photos,
and about 9 hours for the user's 9,000.

**Where the time went.** It was not the copy. Uploading 100 photos (70 MB) one
`adb push` at a time takes 5.5 s. Each file also cost about 12 separate adb
calls:
- `stat` of the destination, then of the original;
- `exists`, then `df`;
- the push, then `stat` of the temp;
- `touch`, then `mv`;
- `stat` of the destination again, then of the original;
- `rm`;
- two media scans (`content call … scan_file`), ~1.5 s each.

**Measured on the phone** (Galaxy, Android 16, USB 2), 100 photos, 70 MB:

| upload method | time | notes |
|---|---|---|
| one `adb push` per file | 5.5 s | 12.8 MB/s |
| 4 per-file pushes at once | 4.1 s | 17.1 MB/s |
| one `adb push` of all 100 | 3.8 s | 18.7 MB/s |
| two pushes of 50 at once | 3.4 s | 20.7 MB/s |
| tar over `adb exec-in` | wrong | returns before the phone has unpacked (87 of 100 there) |
| tar over `adb shell -T` | 3.8 s | 18.5 MB/s; no gain over `adb push` |

| phone-side step, per file | internal | SD card (exFAT) |
|---|---|---|
| one `mv` per file | 45 ms | 49 ms |
| one `mv` for 50 files | 19 ms | 34 ms |
| one `stat` program per path | ~15 ms | |
| one media scan of a folder of 100 | 2.7 s (once) | 2.4 s (once) |

Also checked:
- **`adb push` keeps each file's date,** odd seconds included, on internal
  storage and on the exFAT SD card. So no `touch` is needed: the PC file gets
  the original's date first.
- **One `mv -n` with many files** moves the free names and leaves a taken one
  in place, unoverwritten.
- **Staging outside the media layer is closed to adb on Android 16:**
  `/mnt/media_rw`, `/mnt/pass_through`, `/data/media` and `/mnt/user`.
  Only `/data/local/tmp` is writable, and it is another file system: files
  staged there would have to be copied through the media layer anyway, which
  costs more than a move. Every create, move or delete in a user folder goes
  through Android's storage layer (MediaProvider), about 20–45 ms a file;
  without root this cannot be avoided, only batched and overlapped.

**Now** (`phonesync.push`), batches of `PUSH_BATCH_FILES` (100) files or
`PUSH_BATCH_BYTES` (256 MB):
1. **Check:** one adb call checks all the batch's destinations and
   originals, and makes its staging folders; one `df` checks the room.
2. **Upload:** into a hidden staging folder (`PUSH_STAGING`, `.vidshrink-up`)
   beside each destination. `PUSH_STREAMS` (2) `adb push` commands run at
   once, with `PUSH_FILES_PER_COMMAND` (25) files each.
3. **Finish** (`_finish_batch`), while the next batch uploads:
   - one `stat` of what was uploaded and of the destinations;
   - one `mv -f` per folder for replacements (only over an unchanged
     original), one `mv -n` for new names;
   - one `stat` to check every result;
   - one `rm` of the renamed originals (only if unchanged), and a `stat`
     that they are gone.

   Paths are read by one `stat` per 50 paths (`PHONE_FILES_PER_COMMAND`), not
   one program per path. That alone took 100 photos from 19.8 s to 10.4 s.
4. **Scan:** one media scan per folder at the very end. The folders are
   listed in the manifest (`unscanned`) until scanned, so a push cut short
   leaves them to the next one.

The manifest is changed only by the main thread, and saved every 2 s and at
the end.

**Tested on the phone** (my own test folders, removed after; 100 synthetic
photos, 92 renamed .jpg → .webp, 8 replaced, 1 new, 5 with odd names: spaces,
an apostrophe, accents, a leading `-`, `&` and `$`):
- 101 sent in 10.4 s on internal storage (103 ms a photo), against 3.6 s a
  photo before. Steps: check 0.45 s, upload 2.0 s, finish 5.6 s, scan 2.3 s.
- **Correct:**
  - every file is at the manifest's size and date, and the renamed
    originals are gone;
  - no staging folder is left, and nothing is left to scan;
  - the media index lists every result with its size;
  - a second push finds nothing to do.
- **Safe:**
  - an original changed on the phone after the copy is left as it is;
  - a name already taken on the phone is not overwritten, and its original
    is kept.
