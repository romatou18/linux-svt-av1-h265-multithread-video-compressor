#!/usr/bin/env python3
"""imgshrink: recompress photos to JPEG XL, WebP or HEIC, checked like the phone app.

A port of the photo pipeline of GIF Shrink, the Android app
(~/dev/labs/androidVideo/gifshrink: image/ImageInspector.kt, Ssim.kt,
ImagePlan.kt, PhotoRunner.kt). The algorithms and constants are the app's,
so its calibrated quality targets hold here too. Per photo:

1. Read the headers, without decoding a pixel: size, the JPEG's quality
   estimated from its quantization table, EXIF and ICC, and what a re-encode
   would destroy (a motion photo's video, a depth map, an Ultra HDR gain map,
   an animated PNG's frames). Those photos are left alone, with the reason.
2. JPEG -> JPEG XL in lossless mode is a repack of the JPEG's own data: the
   JPEG must rebuild from the JXL byte for byte, and EXIF, ICC and every other
   byte come back with it.
3. Otherwise decode, make the pixels upright (EXIF orientation applied, then
   set to 1: Android ignores EXIF orientation in WebP, measured in the app),
   and search the encoder quality on a mosaic of 16 native-resolution tiles:
   the lowest quality whose result passes every ticked check at the tier's
   floors, at most 7 trials. The checks (CHECKS; default luma + texture):
     luma         brightness SSIM, the app's: Small 0.955, Balanced 0.970,
                  High 0.985
     texture      the share of fine texture kept (the app's video "texture":
                  |Y - 5x5 blur|), overall and in the worst tenth of 32 px
                  blocks: the smoothing WebP and HEIC do to grass and hair
     color        CIEDE2000 colour difference, worst 1% of pixels
     ssimulacra2  the JPEG XL authors' perceptual score (libjxl-devtools)
   Beyond luma, the floors (FLOORS) are this project's own, provisional.
4. Encode the whole photo once at that quality; copy the EXIF (date, GPS,
   camera) with exiftool; keep the ICC profile; restore the file time.
5. Verify the written file: decoded again, same shape, the checks again
   (brightness and colour on full-resolution tiles, texture on the whole
   photo) with a little slack (lossless: identical pixels), the capture date
   and the location still there. A searched photo failing only the checks is
   encoded again at a higher quality, up to twice.
6. Keep it only if it is at least 15% smaller (lossless: 5%).

Usage, on its own (vidshrink's batches call it through `serve`):
    imgshrink.py tools                       what can encode here
    imgshrink.py inspect FILE...             header facts, quality estimate
    imgshrink.py one SRC OUT [--target webp] [--tier balanced | --q 80 | --lossless]
                                 [--check luma+texture]
    imgshrink.py calibrate DIR               where the checks' scores land on your
                                             photos (numbers only)
    imgshrink.py bench DIR --target webp --workers 8      photos at once
    imgshrink.py bench DIR --target webp --search 8       best count, by halving
"""
import argparse
import dataclasses
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

try:
    import numpy as np
except ImportError:              # reported by tools(); nothing works without it
    np = None
try:
    from PIL import Image, ImageOps
    from PIL import features as _pil_features
except ImportError:
    Image = ImageOps = _pil_features = None
try:
    import pillow_heif
except ImportError:
    pillow_heif = None

HERE = os.path.dirname(os.path.abspath(__file__))
IS_WINDOWS = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

# =============================================================== settings

IMAGE_EXTS = (".jpg", ".jpeg", ".jpe", ".png")

# The encoder's own quality scale, searched per photo; whether transparency
# survives (where it does not, see-through pixels are filled with white and
# the file is flagged). Ranges are the app's (ImageFormat).
FORMATS = {
    "jxl": {"label": "JPEG XL", "ext": ".jxl", "range": (50, 95), "alpha": True,
            "lossless": True},
    "webp": {"label": "WebP", "ext": ".webp", "range": (50, 95), "alpha": True,
             "lossless": True},
    "heic": {"label": "HEIC", "ext": ".heic", "range": (30, 95), "alpha": False,
             "lossless": False},
}

# Luma SSIM the result must keep, on native-resolution tiles. Calibrated in the
# app on a real Samsung camera photo: the mosaic scored 0.954 at JPEG q80, 0.972
# at q90, 0.996 at q95. SSIM is harsh on smoothed sensor noise, so these read
# lower than "looks identical" might suggest.
TIERS = {"small": 0.955, "balanced": 0.970, "high": 0.985}
TIER_JPEG_Q = {"small": 80, "balanced": 90, "high": 95}    # the JPEG quality each matches
TIER_LABELS = {t: f"{t.title()} (≈ JPEG q{q})" for t, q in TIER_JPEG_Q.items()}

# How a lossy result is judged against its original, in the quality search and in
# the final check. Any combination can be ticked; a result must pass all of them.
#   luma         SSIM on brightness: the phone app's check, its calibrated tiers
#   color        the CIEDE2000 colour difference in the worst 1% of pixels:
#                bleeding at edges, blotches, shifted colours
#   texture      the share of fine texture kept (the app's "texture": |Y - 5x5
#                blur|), overall and in the worst tenth of textured blocks; the
#                final check measures the whole photo
#   ssimulacra2  the JPEG XL authors' perceptual metric, 0-100 (libjxl-devtools)
CHECKS = ("luma", "color", "texture", "ssimulacra2")
CHECK_LABELS = {"luma": "Brightness", "color": "Colour", "texture": "Texture (fine detail)",
                "ssimulacra2": "ssimulacra2"}
CHECK_HELP = {
    "luma": "SSIM on brightness, as the phone app: structure and blockiness (with Texture "
            "ticked, a safety net one tier lower)",
    "color": "the CIEDE2000 colour difference in the worst 1% of pixels: bleeding at "
             "edges, blotchy or shifted colours",
    "texture": "the share of fine texture kept (grass, hair, fabric, skin), overall and "
               "in the worst areas; the final check measures the whole photo",
    "ssimulacra2": "the JPEG XL authors' perceptual score, colour and several scales "
                   "(needs libjxl-devtools)"}
DEFAULT_CHECKS = ("luma", "texture")
# A batch from before the checks were selectable was judged on brightness only.
LEGACY_CHECKS = ("luma",)

# Floors per tier for the checks beyond luma (whose floors are TIERS).
#   texture, texture_low: from the user's eye at 1:1 on a detailed camera photo
#     (mesh fabric, 4000x1844, JPEG q95), WebP encoded at known q, measured on the
#     whole photo (PHOTO_NOTES.md, "The user's eye at 1:1"):
#       q78 95.3% / 84.8%  "small loss"      q84 96.5% / 89.0%  "looks great"
#       q81 95.8% / 86.6%  "small loss"      q87 97.9% / 94.7%  "looks great"
#     Balanced = looks great (96% / 88%), Small = small loss allowed (93% / 84%),
#     High = a margin over Balanced (98% / 94%). Earlier, on WebP at the luma
#     tiers, the user saw smoothing very visible at Small, visible 1:1 at
#     Balanced, hardly at High. One photo: confirm on more (calibrate).
#   de99 (a ceiling): about what 90% of JPEG re-saves stay under at the tier's
#     JPEG quality (High q95 2.8, Balanced q90 4.9, Small q80 6.0; 27 KDE
#     wallpapers), loosened a little: WebP and HEIC resample colour unlike
#     libjpeg, which alone costs ~1 (WebP High 3.5 median). SSIM on the colour
#     planes was tried and dropped: it failed WebP even at q95 (0.983) over that
#     resampling, a false alarm.
#   s2: what 90% of JPEG re-saves reach at the tier's JPEG quality.
FLOORS = {"high": {"texture": 0.98, "texture_low": 0.94, "de99": 4.0, "s2": 90.0},
          "balanced": {"texture": 0.96, "texture_low": 0.88, "de99": 5.0, "s2": 85.0},
          "small": {"texture": 0.93, "texture_low": 0.84, "de99": 6.5, "s2": 78.0}}


def parse_checks(v):
    """The ticked checks in canonical order, from "luma+texture", a list, or None
    (the default). Nothing valid ticked: luma, the app's check."""
    if v is None:
        return DEFAULT_CHECKS
    names = v.replace(",", "+").split("+") if isinstance(v, str) else list(v)
    out = tuple(c for c in CHECKS if c in {n.strip().lower() for n in names})
    return out or LEGACY_CHECKS


def checks_text(checks):
    return "+".join(parse_checks(checks))


MIN_SAVING = 15            # % a lossy result must save (the app's MAX_KEEP_FRACTION 0.85)
DEFAULT_Q = 80             # encoder quality of the "Custom" choice until one is typed
LOSSLESS_MIN_SAVING = 5    # % a lossless one must save: it costs no quality at all
VERIFY_SLACK = 0.005       # the full file may score this much under its mosaic
TOOL_TIMEOUT = 600         # s for one external tool run (cjxl, djxl, exiftool, ssimulacra2)
# The same for each check's score (de99: over, it is a ceiling).
SLACK = {"ssim": VERIFY_SLACK, "de99": 0.3, "texture": 0.02,
         "texture_low": 0.03, "s2": 1.0}
# Brightness with Texture ticked: a safety net one tier lower. Fine texture
# drops SSIM faster than it drops what the eye sees: on a detailed camera photo
# the user found WebP q84 perfect at 1:1 (SSIM 0.964, under Balanced's 0.970),
# and Texture alone picked exactly q84. On the user's 3 smoothest phone photos
# Texture alone already held q84-93 (SSIM >= 0.972): the net is for images with
# nothing to measure texture on (graphics, flat scans), where Texture passes all.
LUMA_UNDER_TEXTURE = {"high": 0.970, "balanced": 0.955, "small": 0.940}
VERIFY_RETRIES = 2         # full-photo check failed: encode again this many times, higher q
MAX_TRIALS = 7
TILE, GRID = 256, 4
TILES = GRID * GRID        # tiles in the mosaic the quality search measures
JXL_EFFORT = 7             # libjxl's default ("squirrel"), as in the app

# =============================================================== inspection


class NotAnImage(Exception):
    pass


@dataclasses.dataclass
class ImageInfo:
    """What a photo is made of, from its headers (ImageInspector.ImageInfo)."""
    kind: str                       # "jpeg" or "png"
    width: int
    height: int
    jpeg_quality: int = 0           # IJG-equivalent, from the luminance table
    progressive: bool = False
    components: int = 3             # JPEG: 1 grey, 3 colour, 4 CMYK
    bit_depth: int = 8              # PNG: 16 for 16-bit files
    has_exif: bool = False
    has_icc: bool = False
    may_have_alpha: bool = False    # PNG declares alpha or tRNS; use needs a decode
    multi_picture: bool = False     # MPF secondary image: gain map, depth, other picture
    motion_photo: bool = False      # XMP (Google/Samsung) or a Samsung trailer entry
    depth_data: bool = False        # Samsung DualShot / Live Focus / Bokeh entries
    gain_map: bool = False          # Ultra HDR (XMP hdrgm)
    animated_png: bool = False
    samsung_extras: list = dataclasses.field(default_factory=list)

    def keep_reason(self):
        """Why a re-encode would destroy something beyond the picture, or None."""
        if self.motion_photo:
            return "motion photo: its video would be lost"
        if self.depth_data:
            return "depth / Live Focus data would be lost"
        if self.gain_map:
            return "Ultra HDR gain map would be lost"
        if self.multi_picture:
            return "holds a second picture (MPF: gain map, depth or preview) that would be lost"
        if self.animated_png:
            return "animated PNG: its frames would be lost"
        return None


PNG_SIG = b"\x89PNG\r\n\x1a\n"
SOF_MARKERS = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
PROGRESSIVE = {0xC2, 0xC6, 0xCA, 0xCE}
MOTION_XMP = ("MotionPhoto", "MicroVideo")
SEF_MOTION = ("MotionPhoto",)
SEF_DEPTH = ("DualShot", "Dual_Shot", "Depth", "Live_Focus", "Background_Distortion", "Bokeh")
SEF_HARMLESS = ("Image_UTC_Data",)      # on ordinary Samsung photos; EXIF has the time
# Sum of the IJG standard luminance quantization table (JPEG Annex K).
STD_LUMA_SUM = sum((16, 11, 10, 16, 24, 40, 51, 61, 12, 12, 14, 19, 26, 58, 60, 55,
                    14, 13, 16, 24, 40, 57, 69, 56, 14, 17, 22, 29, 51, 87, 80, 62,
                    18, 22, 37, 56, 68, 109, 103, 77, 24, 35, 55, 64, 81, 104, 113, 92,
                    49, 64, 78, 87, 103, 121, 120, 101, 72, 92, 95, 98, 112, 100, 103, 99))


def _u16(b, o):
    return (b[o] << 8) | b[o + 1]


def _u32be(b, o):
    return int.from_bytes(b[o:o + 4], "big")


def _u32le(b, o):
    return int.from_bytes(b[o:o + 4], "little")


def inspect(path):
    """ImageInfo from the headers of a JPEG or PNG. Raises NotAnImage."""
    with open(path, "rb") as f:
        f.seek(0, 2)
        length = f.tell()

        def read(off, n):
            if off < 0 or off >= length or n <= 0:
                return b""
            f.seek(off)
            return f.read(n)

        head = read(0, 8)
        if len(head) < 8:
            raise NotAnImage("too short")
        if head[:2] == b"\xff\xd8":
            return _jpeg(read, length)
        if head == PNG_SIG:
            return _png(read, length)
        raise NotAnImage("neither JPEG nor PNG")


def _jpeg(read, length):
    pos, w, h, q, comps = 2, 0, 0, 0, 3
    prog = exif = icc = mpf = motion = gain = False
    while pos + 4 <= length:
        hdr = read(pos, 4)
        if len(hdr) < 4 or hdr[0] != 0xFF:
            break
        m = hdr[1]
        if m == 0xFF:                               # fill byte
            pos += 1
            continue
        if m == 0xD8 or 0xD0 <= m <= 0xD7 or m == 0x01:   # no length
            pos += 2
            continue
        if m == 0xD9:
            break
        ln = _u16(hdr, 2)
        if ln < 2:
            break
        at, plen = pos + 4, ln - 2
        if m in SOF_MARKERS:
            b = read(at, 6)
            if len(b) >= 5:
                h, w = _u16(b, 1), _u16(b, 3)
            if len(b) >= 6:
                comps = b[5]
            prog = m in PROGRESSIVE
        elif m == 0xDB and q == 0:
            q = quality_from_dqt(read(at, plen))
        elif m == 0xE1:
            b = read(at, min(plen, 64 * 1024))
            if b.startswith(b"Exif\0\0"):
                exif = True
            if b.startswith(b"http://ns.adobe.com/xap/1.0/"):
                xmp = b.decode("latin-1")
                motion = motion or any(k in xmp for k in MOTION_XMP)
                gain = gain or "hdrgm:" in xmp
        elif m == 0xE2:
            b = read(at, min(plen, 16))
            mpf = mpf or b.startswith(b"MPF\0")
            icc = icc or b.startswith(b"ICC_PROFILE")
        elif m == 0xDA:                             # start of scan: headers are over
            break
        pos = at + plen
    if w <= 0 or h <= 0:
        raise NotAnImage("JPEG without a frame header")
    names = samsung_trailer(read, length) or []
    low = [n.lower() for n in names]
    return ImageInfo(
        kind="jpeg", width=w, height=h, jpeg_quality=q, progressive=prog, components=comps,
        has_exif=exif, has_icc=icc, multi_picture=mpf,
        motion_photo=motion or any(k.lower() in n for n in low for k in SEF_MOTION),
        depth_data=any(k.lower() in n for n in low for k in SEF_DEPTH),
        gain_map=gain,
        samsung_extras=[n for n in names
                        if not any(k.lower() in n.lower() for k in SEF_MOTION + SEF_DEPTH)
                        and n.lower() not in {k.lower() for k in SEF_HARMLESS}])


def quality_from_dqt(payload):
    """IJG-equivalent quality from the first quantization table (luminance).

    IJG scales its standard table by s = q < 50 ? 5000/q : 200 - 2q percent, so
    the ratio of sums between a file's table and the standard one recovers s,
    and s recovers q. Sums make the zig-zag order irrelevant. Non-IJG encoders
    (Samsung's camera, Canon) still get a meaningful "equivalent" figure.
    """
    if not payload:
        return 0
    pq = (payload[0] >> 4) & 0x0F
    total = 0
    for i in range(64):
        if pq == 0:
            if 1 + i >= len(payload):
                return 0
            total += payload[1 + i]
        else:
            if 2 + 2 * i >= len(payload):
                return 0
            total += _u16(payload, 1 + 2 * i)
    scale = total * 100.0 / STD_LUMA_SUM
    q = (200.0 - scale) / 2.0 if scale <= 100.0 else 5000.0 / scale
    return min(max(int(q), 1), 100)


def samsung_trailer(read, length):
    """Names of the entries in a Samsung SEF trailer, or None if there is none.

    From the end backwards: "SEFT", a u32 directory size, then the directory:
    "SEFH", version, count, and per entry a type, a backwards offset from the
    directory start and a length. Each entry's data begins with its type and
    its name. Reading names, not searching for strings, tells a harmless
    timestamp (Image_UTC_Data) from a motion photo's embedded video.
    """
    if length < 32:
        return None
    tail = read(length - 8, 8)
    if tail[4:8] != b"SEFT":
        return None
    dir_size = _u32le(tail, 0)
    dir_start = length - 8 - dir_size
    if dir_size < 12 or dir_start < 0:
        return None
    head = read(dir_start, 12)
    if head[:4] != b"SEFH":
        return None
    count = _u32le(head, 8)
    if not 0 <= count <= 64:
        return None
    names = []
    for i in range(count):
        entry = read(dir_start + 12 + i * 12, 12)
        if len(entry) < 12:
            break
        data_at = dir_start - _u32le(entry, 4)
        if data_at < 0:
            continue
        nh = read(data_at, 8)
        if len(nh) < 8:
            continue
        nlen = _u32le(nh, 4)
        if not 1 <= nlen <= 128:
            continue
        names.append(read(data_at + 8, nlen).decode("latin-1").rstrip("\0"))
    return names


def _png(read, length):
    pos, w, h, depth = 8, 0, 0, 8
    alpha = icc = exif = animated = False
    while pos + 8 <= length:
        hdr = read(pos, 8)
        if len(hdr) < 8:
            break
        ln, typ = _u32be(hdr, 0), hdr[4:8]
        if typ == b"IHDR":
            b = read(pos + 8, 13)
            w, h, depth = _u32be(b, 0), _u32be(b, 4), b[8]
            alpha = alpha or b[9] in (4, 6)
        elif typ == b"tRNS":
            alpha = True
        elif typ == b"iCCP":
            icc = True
        elif typ == b"eXIf":
            exif = True
        elif typ == b"acTL":
            animated = True
        elif typ in (b"IDAT", b"IEND"):
            break
        pos += 12 + ln
    if w <= 0 or h <= 0:
        raise NotAnImage("PNG without IHDR")
    return ImageInfo(kind="png", width=w, height=h, bit_depth=depth, has_exif=exif,
                     has_icc=icc, may_have_alpha=alpha, animated_png=animated)


# =============================================================== SSIM (Ssim.kt)
# Structural similarity on luma, the yardstick for "looks the same": 8x8
# windows on a stride of 4, Wang et al.'s constants (K1 0.01, K2 0.03, L 255).
# 1.0 identical, ~0.99 indistinguishable at 100% zoom, ~0.97 visible only on
# close inspection, under ~0.93 plainly degraded. Window sums come from
# integral images; the arithmetic per window is the app's, in doubles.

WIN, STEP = 8, 4
C1 = (0.01 * 255) ** 2
C2 = (0.03 * 255) ** 2


def luma(px):
    """BT.601 luma in the app's fixed point, as seen on a white page:
    transparent pixels count as white whatever colour they secretly hold."""
    if px.shape[2] == 4:
        p = px.astype(np.int32)
        y = (77 * p[..., 0] + 150 * p[..., 1] + 29 * p[..., 2]) >> 8
        a = p[..., 3]
        y = np.where(a == 255, y, (y * a + 255 * (255 - a)) // 255)
        return y.astype(np.uint8)
    q = px.astype(np.uint16)              # 255 * (77 + 150 + 29) = 65280: fits
    y = q[..., 0] * np.uint16(77)
    y += q[..., 1] * np.uint16(150)
    y += q[..., 2] * np.uint16(29)
    return (y >> 8).astype(np.uint8)


# The 8x8 windows step by 4, so each is exactly 2x2 blocks of 4x4 pixels: block
# sums once (exact in int32: 16 * 255^2 per block), then windows from blocks.
# The same integer sums as integral images, so the same scores to the last bit,
# at a quarter of the time (measured 2026-12-15: 96 -> 23 ms a 1 MP trial).
assert WIN == 2 * STEP


def _blocks(p, nbh, nbw):
    return p[:nbh * STEP, :nbw * STEP].reshape(nbh, STEP, nbw * STEP).sum(1, dtype=np.int32) \
        .reshape(nbh, nbw, STEP).sum(2, dtype=np.int32)


def _windows(b):
    return (b[:-1, :-1] + b[1:, :-1] + b[:-1, 1:] + b[1:, 1:]).astype(np.float64)


def _ssim_formula(sa, sb, saa, sbb, sab, n):
    ma, mb = sa / n, sb / n
    va, vb, cov = saa / n - ma * ma, sbb / n - mb * mb, sab / n - ma * mb
    return ((2 * ma * mb + C1) * (2 * cov + C2)) / ((ma * ma + mb * mb + C1) * (va + vb + C2))


class LumaRef:
    """A reference luma plane, its window sums computed once: a quality search
    compares one mosaic with up to 7 trials."""

    def __init__(self, a):
        self.a = a
        self.h, self.w = a.shape
        self.a16 = a.astype(np.uint16)
        if self.w >= WIN and self.h >= WIN:
            self.nb = ((self.h - WIN) // STEP + 2, (self.w - WIN) // STEP + 2)
            self.sa = _windows(_blocks(a, *self.nb))
            self.saa = _windows(_blocks(self.a16 * self.a16, *self.nb))

    def score(self, b):
        """Mean SSIM against a same-sized plane (Ssim.ofLuma)."""
        h, w = self.h, self.w
        if w < WIN or h < WIN:        # tiny: one window over the whole thing
            if np.array_equal(self.a, b):
                return 1.0
            a64, b64 = self.a.astype(np.int64), b.astype(np.int64)
            return float(_ssim_formula(a64.sum(), b64.sum(), (a64 * a64).sum(),
                                       (b64 * b64).sum(), (a64 * b64).sum(), float(w * h)))
        b16 = b.astype(np.uint16)
        s = _ssim_formula(self.sa, _windows(_blocks(b, *self.nb)), self.saa,
                          _windows(_blocks(b16 * b16, *self.nb)),
                          _windows(_blocks(self.a16 * b16, *self.nb)), float(WIN * WIN))
        return float(s.mean())


def ssim_luma(a, b):
    """Mean SSIM of two same-sized luma planes (Ssim.ofLuma)."""
    return LumaRef(a).score(b)


def ssim_tiles(a, b, tiles):
    """Mean SSIM over tiles of two luma planes, each tile scored on its own:
    the photo's sampled detail at native resolution, not an average
    dominated by sky (Ssim.overTiles)."""
    if not tiles:
        return 0.0
    return sum(ssim_luma(a[y:y + s, x:x + s], b[y:y + s, x:x + s]) for x, y, s in tiles) / len(tiles)


# ---- colour (the "color" check): CIEDE2000

_SRGB_LIN = None


def to_lab(px):
    """CIELAB (D65) of sRGB pixels, float32, transparency over white. A colour
    profile is not applied: phone photos are sRGB or close (Display P3 is
    compared as if it were sRGB, the same way on both sides)."""
    global _SRGB_LIN
    if _SRGB_LIN is None:
        c = np.arange(256, dtype=np.float64) / 255
        _SRGB_LIN = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4).astype(np.float32)
    rgb = _on_white(px)
    lin = _SRGB_LIN[rgb]
    m = np.array([[0.4124564, 0.3575761, 0.1804375],
                  [0.2126729, 0.7151522, 0.0721750],
                  [0.0193339, 0.1191920, 0.9503041]], np.float32)
    xyz = lin @ (m.T / np.array([0.95047, 1.0, 1.08883], np.float32)[None, :])
    f = np.where(xyz > 216 / 24389, np.cbrt(xyz), (24389 / 27 * xyz + 16) / 116)
    return np.stack([116 * f[..., 1] - 16, 500 * (f[..., 0] - f[..., 1]),
                     200 * (f[..., 1] - f[..., 2])], -1).astype(np.float32)


def _pow7(x):
    x2 = x * x
    return x2 * x2 * x2 * x


def ciede2000(lab1, lab2):
    """CIEDE2000 colour difference per pixel (Sharma, Wu, Dalal 2005), float32.
    About 1.0 is the smallest difference people notice side by side."""
    f = np.float32
    L1, a1, b1 = lab1[..., 0], lab1[..., 1], lab1[..., 2]
    L2, a2, b2 = lab2[..., 0], lab2[..., 1], lab2[..., 2]
    k7 = f(25.0 ** 7)
    c7 = _pow7((np.hypot(a1, b1) + np.hypot(a2, b2)) * f(0.5))
    g = f(1.5) - f(0.5) * np.sqrt(c7 / (c7 + k7))          # 1 + G
    a1p, a2p = g * a1, g * a2
    c1p, c2p = np.hypot(a1p, b1), np.hypot(a2p, b2)
    tau = f(2 * np.pi)
    h1p = np.arctan2(b1, a1p) % tau
    h2p = np.arctan2(b2, a2p) % tau
    zero = (c1p * c2p) == 0
    dh = h2p - h1p
    dh = np.where(dh > np.pi, dh - tau, np.where(dh < -np.pi, dh + tau, dh))
    dh[zero] = 0
    dl, dc = L2 - L1, c2p - c1p
    dhh = f(2) * np.sqrt(c1p * c2p) * np.sin(dh * f(0.5))
    lbar, cbar = (L1 + L2) * f(0.5), (c1p + c2p) * f(0.5)
    hs = h1p + h2p
    hbar = np.where(np.abs(h1p - h2p) <= np.pi, hs * f(0.5),
                    np.where(hs < tau, (hs + tau) * f(0.5), (hs - tau) * f(0.5)))
    hbar = np.where(zero, hs, hbar)
    d = f(np.pi / 180)
    t = (f(1) - f(0.17) * np.cos(hbar - 30 * d) + f(0.24) * np.cos(2 * hbar)
         + f(0.32) * np.cos(3 * hbar + 6 * d) - f(0.20) * np.cos(4 * hbar - 63 * d))
    e = (hbar / d - 275) / f(25)
    theta = (30 * d) * np.exp(-(e * e))
    cb7 = _pow7(cbar)
    rc = f(2) * np.sqrt(cb7 / (cb7 + k7))
    l50 = (lbar - 50) * (lbar - 50)
    sl = f(1) + f(0.015) * l50 / np.sqrt(20 + l50)
    sc, sh = f(1) + f(0.045) * cbar, f(1) + f(0.015) * cbar * t
    x, y, z = dl / sl, dc / sc, dhh / sh
    return np.sqrt(np.maximum(x * x + y * y + z * z - np.sin(2 * theta) * rc * y * z, 0))


# ---- texture (the "texture" check): the GIF Shrink app's local-contrast measure

BLUR_AREA = 25          # pixels in the 5x5 box blur the texture residual is measured against
DE_PERCENTILE = 99      # colour: the ΔE2000 of the worst (100 - this)% of pixels
TEXTURE_LOW_PERCENTILE = 10  # "worst areas": this percentile of the per-block texture kept
TEXTURE_BLOCK = 32      # px: texture is judged block by block, so a smoothed area shows
TEXTURE_MIN = 3.0       # mean |Y - blur| a block needs to count as textured (grey levels)
# Added to both sides of a block's ratio, in grey levels (as SSIM's C1, C2): a
# faint block losing less than the eye sees no longer counts as a large loss.
# On a detailed camera photo at WebP q81 the "worst areas" were all faint blocks
# (3-5 levels) that lost 0.9 of a level; the user saw q84 as perfect at 1:1.
TEXTURE_K = 2.0


def residual(y):
    """|Y - 5x5 box blur(Y)| x 25, int32, edges repeated: the fine texture a few
    pixels wide that an encoder smooths away (GIF Shrink tools/video_metrics.py,
    "texture": it matched what the user saw as flat where VMAF said 93)."""
    return _residual_valid(np.pad(y, 2, mode="edge"))


def _residual_valid(p):
    p = p.astype(np.int32)
    c = np.zeros((p.shape[0] + 1, p.shape[1]), np.int32)
    np.cumsum(p, 0, out=c[1:])
    r = c[5:] - c[:-5]
    c = np.zeros((r.shape[0], r.shape[1] + 1), np.int32)
    np.cumsum(r, 1, out=c[:, 1:])
    return np.abs(BLUR_AREA * p[2:-2, 2:-2] - (c[:, 5:] - c[:, :-5]))


def texture_blocks(y, n=TEXTURE_BLOCK, stripe=512):
    """Residual sums per n x n block, worked out a stripe of rows at a time so a
    50 MP photo needs tens of MB, not a GB."""
    p = np.pad(y, 2, mode="edge")
    h = (y.shape[0] // n) * n
    stripe = max(n, stripe // n * n)
    return np.concatenate([_block_sums(_residual_valid(p[r:min(r + stripe, h) + 4]), n)
                           for r in range(0, h, stripe)]) if h else np.zeros((0, y.shape[1] // n), np.int64)


def _block_sums(r, n=TEXTURE_BLOCK):
    h, w = (r.shape[0] // n) * n, (r.shape[1] // n) * n
    return r[:h, :w].reshape(h // n, n, w // n, n).sum((1, 3), dtype=np.int64)


class TextureRef:
    """The original's texture, block sums kept: a search compares it with up to
    7 trials. kept(): the share of the original's texture the result still has,
    over all textured blocks ("texture") and in its worst tenth of them
    ("texture_low": where an encoder flattened grass or hair while keeping the
    rest; each block's ratio has TEXTURE_K added to both sides)."""

    def __init__(self, y):
        self.bs = texture_blocks(y)
        self.mask = self.bs >= TEXTURE_MIN * BLUR_AREA * TEXTURE_BLOCK * TEXTURE_BLOCK

    def kept(self, y):
        a = self.bs[self.mask]
        if a.size == 0:               # nothing textured: nothing to lose
            return {"texture": 1.0, "texture_low": 1.0, "textured": 0.0}
        b = texture_blocks(y)[self.mask]
        k = TEXTURE_K * BLUR_AREA * TEXTURE_BLOCK * TEXTURE_BLOCK
        ratios = (b + k) / (a + k)
        return {"texture": round(float(b.sum() / a.sum()), 4),
                "texture_low": round(float(np.percentile(ratios, TEXTURE_LOW_PERCENTILE)), 4),
                "textured": round(float(self.mask.mean()), 3)}


def ssim_tiles_px(a, b, tiles):
    """ssim_tiles on pixels: luma only for the tiles, not the whole photo."""
    if not tiles:
        return 0.0
    return sum(ssim_luma(luma(a[y:y + s, x:x + s]), luma(b[y:y + s, x:x + s]))
               for x, y, s in tiles) / len(tiles)


# =============================================================== judging a result

def ssimulacra2_available():
    return bool(_tool("ssimulacra2"))


class Judge:
    """Scores a decoded result against the original with the ticked CHECKS and
    says whether it passes the tier: on the search's mosaic (setup(), trial())
    and on the written file (full(), with SLACK). Brightness SSIM is always
    measured, for the record. Scores are a dict: ssim, and per ticked check
    de99, texture/texture_low/textured, s2."""

    def __init__(self, checks=None, tier="balanced", ssim=None, codec=None):
        self.checks = parse_checks(checks)
        self.tier = tier if tier in TIERS else "balanced"
        self.ssim = float(ssim or (LUMA_UNDER_TEXTURE if "texture" in self.checks
                                   else TIERS)[self.tier])
        self.floors = FLOORS[self.tier]
        self.codec = codec
        self.ref_path = None
        if "ssimulacra2" in self.checks and not ssimulacra2_available():
            raise Skip("the ssimulacra2 check needs ssimulacra2: sudo dnf install "
                       "libjxl-devtools (Windows: the libjxl release zip)")

    def passes(self, sc, slack=False):
        """None when every ticked check passes, else the first reason why not."""
        def floor(k):
            base = self.ssim if k == "ssim" else self.floors[k]
            return base + (SLACK[k] if k == "de99" else -SLACK[k]) * bool(slack)
        if "luma" in self.checks and sc["ssim"] < floor("ssim"):
            return f"SSIM {sc['ssim']:.4f}, under {floor('ssim'):.3f}"
        if "color" in self.checks and sc["de99"] > floor("de99"):
            return (f"colour difference ΔE2000 {sc['de99']:.2f} (worst {100 - DE_PERCENTILE}% "
                    "of pixels), over "
                    f"{floor('de99'):g}")
        if "texture" in self.checks:
            if sc["texture"] < floor("texture"):
                return f"texture {sc['texture']:.1%} kept, under {floor('texture'):.0%}"
            if sc["texture_low"] < floor("texture_low"):
                return (f"texture {sc['texture_low']:.1%} kept in the worst areas, under "
                        f"{floor('texture_low'):.0%}")
        if "ssimulacra2" in self.checks and sc["s2"] < floor("s2"):
            return f"ssimulacra2 {sc['s2']:.1f}, under {floor('s2'):g}"
        return None

    def _ssimu2(self, a_path, b_px):
        b_path = self.codec._tmp("judge-b.ppm")
        try:
            Image.fromarray(_on_white(b_px)).save(b_path)
            r = subprocess.run([_tool("ssimulacra2"), a_path, b_path], capture_output=True,
                               text=True, timeout=TOOL_TIMEOUT, creationflags=NO_WINDOW)
            try:
                return round(float(r.stdout.split()[-1]), 2)
            except (IndexError, ValueError):
                raise RuntimeError(f"ssimulacra2: {(r.stderr or r.stdout).strip()[:200]}")
        finally:
            _unlink(b_path)

    # -- the search's mosaic
    def setup(self, mos):
        y = luma(mos)
        self.y_ref = LumaRef(y)
        if "color" in self.checks:
            self.lab_ref = to_lab(mos[::2, ::2])    # trials: every other pixel (the check: all)
        if "texture" in self.checks:
            self.tex_ref = TextureRef(y)
        if "ssimulacra2" in self.checks:
            self.ref_path = self.codec._tmp("judge-a.ppm")
            Image.fromarray(_on_white(mos)).save(self.ref_path)

    def trial(self, dec):
        y = luma(dec)
        sc = {"ssim": round(self.y_ref.score(y), 5)}
        if "color" in self.checks:
            de = ciede2000(self.lab_ref, to_lab(dec[::2, ::2]))
            sc["de99"] = round(float(np.percentile(de, DE_PERCENTILE)), 2)
        if "texture" in self.checks:
            sc.update(self.tex_ref.kept(y))
        if "ssimulacra2" in self.checks:
            sc["s2"] = self._ssimu2(self.ref_path, dec)
        return sc

    def close(self):
        if self.ref_path:
            _unlink(self.ref_path)
            self.ref_path = None

    # -- the written file
    def full(self, px, out, ts):
        """Scores of the written result: brightness and colour on the photo's
        full-resolution tiles (as the app), texture over the whole photo,
        ssimulacra2 on the tiles laid out as in the search."""
        sc = {"ssim": round(ssim_tiles_px(px, out, ts), 5)}
        if "color" in self.checks:
            de = np.concatenate([ciede2000(to_lab(px[y:y + n, x:x + n]),
                                           to_lab(out[y:y + n, x:x + n])).ravel()
                                 for x, y, n in ts])
            sc["de99"] = round(float(np.percentile(de, DE_PERCENTILE)), 2)
        if "texture" in self.checks:
            sc.update(TextureRef(luma(px)).kept(luma(out)))
        if "ssimulacra2" in self.checks:
            a = self.codec._tmp("judge-full.ppm")
            try:
                Image.fromarray(_on_white(mosaic(px, ts))).save(a)
                sc["s2"] = self._ssimu2(a, mosaic(out, ts))
            finally:
                _unlink(a)
        return sc


def _on_white(px):
    """RGB of px, any transparency composited on white (as the app's Ssim.kt and
    the colour check do, and what a format without alpha gets)."""
    if px.shape[2] != 4:
        return np.ascontiguousarray(px[..., :3])
    a = px[..., 3:4].astype(np.uint16)
    return ((px[..., :3] * a + 255 * (255 - a)) // 255).astype(np.uint8)


# =============================================================== plan (ImagePlan.kt)

def tiles(w, h):
    """A GRID x GRID spread of TILE-pixel tiles, one at the centre of each cell,
    snapped to multiples of 16 so they sit on the source's own block grid.
    Smaller images: one tile per cell that fits, or one tile covering it."""
    if w < TILE or h < TILE:
        s = min(w, h) // 16 * 16
        return [(0, 0, s)] if s >= 16 else []
    cols, rows = min(GRID, w // TILE), min(GRID, h // TILE)
    out = []
    for r in range(rows):
        for c in range(cols):
            cx, cy = (w * (2 * c + 1)) // (2 * cols), (h * (2 * r + 1)) // (2 * rows)
            x = min(max((cx - TILE // 2) // 16 * 16, 0), w - TILE)
            y = min(max((cy - TILE // 2) // 16 * 16, 0), h - TILE)
            out.append((x, y, TILE))
    return out


def mosaic(px, ts):
    """The tiles side by side, in the grid they were taken from (tiles()
    gives full rows): 4x4 for a photo, 3x2 for an 800x600 picture. The app
    used a 4-wide grid whatever the count, which leaves empty cells for 6
    tiles; an empty cell scores a perfect 1.0 in every trial and lifts the
    mosaic's score (0.973 on the mosaic against 0.964 on the real tiles,
    measured 2026-12-15). For 16 tiles both layouts are the same."""
    s = ts[0][2]
    cols = len({x for x, _, _ in ts})
    rows = (len(ts) + cols - 1) // cols
    m = np.full((rows * s, cols * s, px.shape[2]), 255, np.uint8)
    if px.shape[2] == 4:
        m[..., 3] = 0
    for i, (x, y, _) in enumerate(ts):
        r, c = divmod(i, cols)
        m[r * s:(r + 1) * s, c * s:(c + 1) * s] = px[y:y + s, x:x + s]
    return m


def search(lo, hi, target, evaluate, max_trials=MAX_TRIALS, ok=None):
    """The lowest quality whose result clears target, in at most max_trials
    encodes (ImagePlan.search). The top of the range goes first: if even that
    fails, the photo cannot meet this standard and the best attempt comes
    back unreached. Binary search assumes higher quality never scores worse,
    which holds to within noise; among passing trials the smallest file wins.
    Returns (best trial, reached, trials); a trial is (q, bytes, score, ...).
    ok(trial) decides whether a trial passes; by default score >= target."""
    ok = ok or (lambda t: t[2] >= target)
    trials = [evaluate(hi)]
    top = trials[0]
    if not ok(top):
        return top, False, trials
    best = top
    while hi - lo > 2 and len(trials) < max_trials:
        mid = (lo + hi) // 2
        t = evaluate(mid)
        trials.append(t)
        if ok(t):
            hi = mid
            if t[1] <= best[1]:
                best = t
        else:
            lo = mid + 1
    return best, True, trials


def jxl_distance(q):
    """cjxl's quality-to-distance curve: q90 -> 1.0 (visually lossless), q80 -> 1.9."""
    return round(0.1 + (100 - q) * 0.09, 3)


# =============================================================== codecs

def _tool(name):
    return shutil.which(name)


def _run(cmd, timeout=TOOL_TIMEOUT):
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                       timeout=timeout, creationflags=NO_WINDOW)
    if r.returncode != 0:
        err = (r.stderr or r.stdout or b"").decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(f"{os.path.basename(cmd[0])}: {err[-1] if err else f'exit {r.returncode}'}")
    return r


def _webp_ok():
    return bool(Image and _pil_features.check("webp"))


def tools():
    """What can encode and check photos here: {name: version or None}."""
    def ver(cmd):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            line = (r.stdout or r.stderr).strip().splitlines()
            return line[0] if line else "?"
        except (OSError, subprocess.TimeoutExpired):
            return None
    return {
        "numpy": np.__version__ if np else None,
        "pillow": Image.__version__ if Image else None,
        "webp": _pil_features.version("webp") if _webp_ok() else None,
        "heic": (f"pillow-heif {pillow_heif.__version__}, libheif "
                 f"{pillow_heif.libheif_version()}") if pillow_heif else None,
        "cjxl": ver([_tool("cjxl"), "--version"]) if _tool("cjxl") else None,
        "djxl": ver([_tool("djxl"), "--version"]) if _tool("djxl") else None,
        "exiftool": ver([_tool("exiftool"), "-ver"]) if _tool("exiftool") else None,
    }


def available_targets():
    """Formats that can be written AND read back for the checks here."""
    if np is None or Image is None:
        return []
    out = []
    if _tool("cjxl") and _tool("djxl"):
        out.append("jxl")
    if _webp_ok():
        out.append("webp")
    if pillow_heif:
        out.append("heic")
    return out


OUTPUT_EXTS = tuple(f["ext"] for f in FORMATS.values())

# x265's preset for HEIC. libheif's default is "slow". Kept as a variable,
# chosen by measurement (PHOTO_NOTES.md).
HEIC_PRESET = os.environ.get("IMGSHRINK_HEIC_PRESET", "slow")


def sniff(path):
    """The format a photo file really holds, from its first bytes: "jpeg",
    "png", "jxl", "webp", "heic", or None. Cheap: for a last check before a
    file leaves (phonesync push), not a proof that it decodes."""
    try:
        with open(path, "rb") as f:
            h = f.read(32)
    except OSError:
        return None
    if h[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if h[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if h[:2] == b"\xff\x0a" or h[:12] == b"\x00\x00\x00\x0cJXL \r\n\x87\n":
        return "jxl"
    if h[:4] == b"RIFF" and h[8:12] == b"WEBP":
        return "webp"
    if h[4:8] == b"ftyp" and h[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"heim", b"heis"):
        return "heic"
    return None


def preview_png(path, width=None):
    """PNG bytes of a photo the way a viewer shows it: upright, transparency
    over white (as the SSIM sees it), `width` pixels wide (None: full size).
    JPEG, PNG, WebP, HEIC and JPEG XL. None when it cannot be read here."""
    if Image is None or np is None:
        return None
    kind = sniff(path)
    try:
        if kind in ("jpeg", "png", "webp"):
            with Image.open(path) as im:
                if im.mode == "CMYK":
                    im = im.convert("RGB")
                px = _pixels(ImageOps.exif_transpose(im))
        elif kind in ("heic", "jxl") and kind in available_targets():
            c = Codec(kind, 2)
            try:
                px = c.decode_file(path)        # libheif applies the HEIF rotation itself
            finally:
                c.close()
        else:
            return None
        im = Image.fromarray(_on_white(px))
        if width and im.width > width:
            im = im.resize((width, max(1, round(im.height * width / im.width))),
                           Image.LANCZOS, reducing_gap=3.0)
        buf = io.BytesIO()
        im.save(buf, "PNG", compress_level=1)
        return buf.getvalue()
    except Exception:                  # noqa: BLE001 -- a preview must never raise
        return None


def missing_hint(target):
    return {
        "jxl": "JPEG XL needs cjxl and djxl: sudo dnf install libjxl-utils "
               "(Windows: the libjxl release zip, on the PATH)",
        "heic": "HEIC needs pillow-heif: pip install --user pillow-heif",
        "webp": "WebP needs Pillow built with libwebp: pip install --user pillow",
    }.get(target, "")


class Codec:
    """Encode an RGB/RGBA uint8 array to bytes, and decode bytes back to one."""

    def __init__(self, target, threads=1, scratch_parent=None):
        self.target, self.threads = target, max(1, int(threads))
        if scratch_parent:
            os.makedirs(scratch_parent, exist_ok=True)
        # Batches put this inside their staging folder: a killed worker's
        # leftovers go with the batch (and are cleared when it next runs).
        self.scratch = tempfile.mkdtemp(prefix="imgshrink-", dir=scratch_parent)

    def close(self):
        shutil.rmtree(self.scratch, ignore_errors=True)

    def encode(self, px, q, lossless=False, icc=None):
        return getattr(self, f"_enc_{self.target}")(px, q, lossless, icc)

    def decode(self, data):
        return getattr(self, f"_dec_{self.target}")(data)

    def decode_file(self, path):
        with open(path, "rb") as f:
            return self.decode(f.read())

    # ---- WebP: libwebp through Pillow, in-process
    def _enc_webp(self, px, q, lossless, icc):
        buf = io.BytesIO()
        # Lossless: cwebp's default level (-z 6 = method 4, quality 75), and the
        # colour under transparent pixels kept exactly, so pixels compare equal.
        kw = (dict(lossless=True, quality=75, method=4, exact=True) if lossless
              else dict(quality=int(q), method=4))
        if icc:
            kw["icc_profile"] = icc
        Image.fromarray(px).save(buf, "WEBP", **kw)
        return buf.getvalue()

    def _dec_webp(self, data):
        return _pixels(Image.open(io.BytesIO(data)))

    # ---- HEIC: libheif + x265 through pillow-heif, in-process
    def _enc_heic(self, px, q, lossless, icc):
        if lossless:
            raise RuntimeError("HEIC has no lossless mode here")
        im = Image.fromarray(px)
        if icc:
            im.info["icc_profile"] = icc
        buf = io.BytesIO()
        heif = pillow_heif.from_pillow(im)
        # x265's thread pool, else it takes every CPU for each photo at once.
        heif.save(buf, quality=int(q), enc_params={"x265:pools": str(self.threads),
                                                   "preset": HEIC_PRESET})
        return buf.getvalue()

    def _dec_heic(self, data):
        f = pillow_heif.open_heif(io.BytesIO(data), convert_hdr_to_8bit=True)
        return _pixels(f.to_pillow())

    # ---- JPEG XL: cjxl / djxl, through files
    def _tmp(self, name):
        return os.path.join(self.scratch, f"{os.getpid()}-{threading.get_ident()}-{name}")

    def _enc_jxl(self, px, q, lossless, icc):
        # PPM is raw and fast; PNG when there is alpha or a colour profile.
        # The decodes that follow (trials, the check) mirror this choice.
        self._jxl_plain = px.shape[2] == 3 and not icc
        src = self._tmp("in.png" if px.shape[2] == 4 or icc else "in.ppm")
        out = self._tmp("out.jxl")
        im = Image.fromarray(px)
        if src.endswith(".png"):
            im.save(src, compress_level=1, **({"icc_profile": icc} if icc else {}))
        else:
            im.save(src)
        try:
            return self.jxl_file(src, out, 0.0 if lossless else jxl_distance(q))
        finally:
            _unlink(src, out)

    def jxl_file(self, src, out, distance, repack=False):
        """cjxl on a file. repack: a JPEG's own coefficients, losslessly."""
        _run([_tool("cjxl"), src, out, "-d", f"{distance:g}", "-e", str(JXL_EFFORT),
              f"--num_threads={self.threads}", "--quiet"]
             + (["--lossless_jpeg=1"] if repack else []))
        with open(out, "rb") as f:
            return f.read()

    def _dec_jxl(self, data, alpha=None):
        # PPM when the photo being encoded is plain 8-bit RGB: writing PNG was
        # ~75% of djxl's time (12 MP: 3.30 s to PNG, 0.76 s to PPM, identical
        # pixels; ~17% of a lossy JPEG XL photo, measured 2026-12-15). PNG
        # otherwise: transparency (Pillow cannot read djxl's PAM) or a colour
        # profile (PPM cannot carry one).
        ext = "ppm" if getattr(self, "_jxl_plain", False) else "png"
        src, out = self._tmp("dec.jxl"), self._tmp(f"dec.{ext}")
        with open(src, "wb") as f:
            f.write(data)
        try:
            _run([_tool("djxl"), src, out, f"--num_threads={self.threads}", "--quiet"])
            with Image.open(out) as im:
                return _pixels(im)
        finally:
            _unlink(src, out)


def _unlink(*paths):
    for p in paths:
        try:
            os.unlink(p)
        except OSError:
            pass


def _pixels(im):
    """uint8 array, RGB or RGBA (alpha only when some pixel is see-through).
    16-bit greys keep their high byte; Pillow's own conversion would clip."""
    if im.mode in ("I;16", "I;16B", "I;16L", "I"):
        a = np.asarray(im).astype(np.uint32)
        top = 65535 if im.mode != "I" or a.max() > 255 else 255
        g = (a * 255 // top).astype(np.uint8) if top != 255 else a.astype(np.uint8)
        return np.repeat(g[..., None], 3, axis=2)
    alpha = im.mode in ("RGBA", "LA", "PA", "La", "RGBa") or "transparency" in im.info
    px = np.asarray(im.convert("RGBA" if alpha else "RGB"))
    if alpha and px[..., 3].min() == 255:
        px = np.ascontiguousarray(px[..., :3])
    return px


# =============================================================== metadata (exiftool)

def _die_with_parent():
    """preexec_fn (Linux): the child gets SIGTERM when the thread that started
    it ends. exiftool -stay_open ignores the end of its input (measured: still
    running after its parent was killed), so without this a parent killed
    before close() left an exiftool behind for good. On Windows nothing does
    this; a worker killed there can leave one exiftool.exe running."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(1, signal.SIGTERM)             # PR_SET_PDEATHSIG
    except Exception:                  # noqa: BLE001 -- not Linux, or no prctl
        pass


class ExifTool:
    """One exiftool kept running (-stay_open): a start costs ~0.2 s, a command
    a few ms. One per worker process. It must be close()d, or end with the
    thread that made it (Linux, _die_with_parent)."""

    def __init__(self):
        exe = _tool("exiftool")
        kw = {"preexec_fn": _die_with_parent} if sys.platform.startswith("linux") else {}
        self.p = (subprocess.Popen([exe, "-stay_open", "True", "-@", "-"], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   creationflags=NO_WINDOW, **kw) if exe else None)
        self.lock = threading.Lock()
        self.n = 0

    def run(self, *args):
        if self.p is None:
            raise RuntimeError("exiftool is not installed")
        with self.lock:
            # A numbered -execute: exiftool prints "{readyN}" even under -q, which
            # hides a plain "{ready}" (it would wait here forever).
            self.n += 1
            mark = f"{{ready{self.n}}}".encode()
            self.p.stdin.write(("\n".join(args) + f"\n-execute{self.n}\n").encode("utf-8"))
            self.p.stdin.flush()
            out = []
            while True:
                line = self.p.stdout.readline()
                if not line:
                    raise RuntimeError("exiftool exited")
                if line.strip() == mark:
                    break
                out.append(line)
            return b"".join(out).decode("utf-8", "replace")

    def facts(self, path):
        """Capture date and whether a location is there."""
        txt = self.run("-j", "-n", "-q", "-DateTimeOriginal", "-CreateDate",
                       "-GPSLatitude", "-GPSLongitude", path)
        try:
            rec = json.loads(txt[txt.index("["):])[0]
        except (ValueError, IndexError):
            rec = {}
        date = str(rec.get("DateTimeOriginal") or rec.get("CreateDate") or "") or None
        return {"date": date, "gps": rec.get("GPSLatitude") is not None}

    def copy(self, src, dst, width, height):
        """EXIF and XMP from src onto dst, for pixels written upright: Orientation
        1, the new size, no stale thumbnail."""
        txt = self.run("-m", "-q", "-overwrite_original", "-TagsFromFile", src, "-all:all",
                       "--IFD1:all", "--Orientation", "-Orientation#=1",
                       f"-ExifImageWidth={width}", f"-ExifImageHeight={height}", dst)
        if "error" in txt.lower():
            raise RuntimeError(txt.strip().splitlines()[-1])

    def close(self):
        if self.p and self.p.poll() is None:
            try:
                self.p.stdin.write(b"-stay_open\nFalse\n")
                self.p.stdin.flush()
                self.p.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                self.p.kill()


# =============================================================== one photo

def decode_source(path, info):
    """Upright uint8 pixels and the ICC profile. Raises Skip for what cannot
    be decoded faithfully."""
    with Image.open(path) as im:
        icc = im.info.get("icc_profile")
        if im.mode == "CMYK":
            raise Skip("CMYK JPEG (a print file): its colours would change")
        im = ImageOps.exif_transpose(im)
        return _pixels(im), icc


class Skip(Exception):
    """Left as it is, for a reason that is not a failure."""


def plan_for(info, target, mode):
    """What a photo goes through: "repack" (JPEG -> JXL, lossless),
    "lossless" (pixels, exactly), "search" (a tier) or "custom" (fixed q)."""
    if mode == "lossless":
        if target == "jxl" and info.kind == "jpeg":
            return "repack"
        if not FORMATS[target]["lossless"]:
            raise Skip(f"{FORMATS[target]['label']} has no lossless mode here")
        if info.bit_depth > 8 and target != "jxl":
            raise Skip(f"16-bit PNG: {FORMATS[target]['label']} holds 8 bits per channel")
        return "lossless"
    return "custom" if mode == "custom" else "search"


def encode_photo(src, part, opts, step=lambda what: None, exif=None, codec=None):
    """Recompress one photo into part. Never touches src.

    opts: target (jxl/webp/heic), mode (lossless/tier/custom), tier or ssim
    (an explicit target overrides the tier), q (custom), min_saving (%),
    lossless_min_saving (%), threads (per encoder).

    Returns a dict: status ("done", "skipped", "not_worth_it", "failed"),
    reason, out_size, width, height, plan, q, ssim, exact, trials, flags,
    notes, secs, scores, checks, verify_retries (full-photo re-encodes after a
    failed final check). Only "done" leaves part behind.
    """
    t0 = time.time()
    res = {"status": "failed", "reason": None, "out_size": None, "plan": None, "q": None,
           "ssim": None, "exact": False, "trials": [], "flags": [], "notes": [],
           "width": None, "height": None, "src_size": os.path.getsize(src)}
    own_exif, own_codec = exif is None, codec is None
    exif = exif or ExifTool()
    target = opts.get("target", "webp")
    codec = codec or Codec(target, opts.get("threads", 1))
    try:
        _encode_photo(src, part, opts, step, exif, codec, res)
    except Skip as e:
        res.update(status="skipped", reason=str(e))
    except NotAnImage as e:
        res.update(status="skipped", reason=f"not a JPEG or PNG ({e})")
    except MemoryError:
        res.update(status="failed", reason="did not fit in memory")
    except Exception as e:           # noqa: BLE001 -- one photo must never sink a batch
        res.update(status="failed", reason=f"{type(e).__name__}: {e}")
    finally:
        if own_exif:
            exif.close()
        if own_codec:
            codec.close()
    if res["status"] != "done":
        _unlink(part)
    res["secs"] = round(time.time() - t0, 3)
    return res


def _encode_photo(src, part, opts, step, exif, codec, res):
    target = codec.target
    mode = opts.get("mode", "tier")
    info = inspect(src)
    res["width"], res["height"] = info.width, info.height
    res["jpeg_quality"] = info.jpeg_quality or None
    why = info.keep_reason()
    if why:
        raise Skip(why)
    if target not in available_targets():
        raise Skip(f"{FORMATS[target]['label']} is not available: {missing_hint(target)}")
    plan = plan_for(info, target, mode)
    res["plan"] = plan
    size = res["src_size"]
    if info.samsung_extras:
        res["flags"].append("extras_dropped")
        res["notes"].append("Samsung extras not carried: " + ", ".join(info.samsung_extras))

    # ---- JPEG -> JPEG XL without losing a bit
    if plan == "repack":
        step("repacking losslessly")
        _unlink(part)
        codec.jxl_file(src, part, 0.0, repack=True)
        step("rebuilding the JPEG to prove it")
        back = codec._tmp("back.jpg")
        try:
            _run([_tool("djxl"), part, back, f"--num_threads={codec.threads}", "--quiet"])
            same = _sha256(back) == _sha256(src)
        finally:
            _unlink(back)
        if not same:
            res["reason"] = "the JPEG rebuilt from the JXL differs from the original"
            return
        res.update(exact=True, out_size=os.path.getsize(part))
        res["notes"].append("lossless repack: the JPEG rebuilds byte for byte")
        return _keep_if_worth(src, part, res, opts.get("lossless_min_saving", LOSSLESS_MIN_SAVING))

    # ---- pixels
    step("decoding")
    px, icc = decode_source(src, info)
    if px.shape[2] == 4 and not FORMATS[target]["alpha"]:
        px = _on_white(px)
        res["flags"].append("flattened")
        res["notes"].append(f"transparency filled with white ({FORMATS[target]['label']} has none)")
    h, w = px.shape[:2]
    res["width"], res["height"] = w, h
    if icc:
        res["flags"].append("icc")
    judge = None
    if plan in ("search", "custom"):
        judge = Judge(opts.get("check"), opts.get("tier", "balanced"), opts.get("ssim"), codec)
        res["checks"] = checks_text(judge.checks)
    lo, hi = FORMATS[target]["range"]
    if plan == "search":
        ts = tiles(w, h)
        if not ts:
            raise Skip(f"too small to judge ({w}×{h})")
        mos = mosaic(px, ts)
        judge.setup(mos)
        n = [0]

        def evaluate(q):
            n[0] += 1
            step(f"finding the quality · trial {n[0]} (q{q})")
            data = codec.encode(mos, q, icc=icc)
            dec = codec.decode(data)
            if dec.shape != mos.shape:
                dec = _fit(dec, mos.shape)
            sc = judge.trial(dec)
            return (q, len(data), sc["ssim"], judge.passes(sc) is None, sc)

        try:
            best, reached, trials = search(lo, hi, None, evaluate, ok=lambda t: t[3])
        finally:
            judge.close()
        res["trials"] = trials
        if not reached:
            res["reason"] = f"cannot pass even at q{best[0]}: {judge.passes(best[4])}"
            res["scores"] = best[4]
            return
        q = best[0]
    elif plan == "custom":
        q = int(opts.get("q") or DEFAULT_Q)
    else:
        q = None
    res["q"] = q

    for attempt in range(VERIFY_RETRIES + 1):
        step("encoding" + (f" at q{q}" if q else " losslessly"))
        if plan == "lossless" and target == "jxl" and info.kind == "png" and not info.has_exif:
            # Straight from the file: keeps 16-bit, ICC and gamma chunks as they are.
            # (A PNG with EXIF may be rotated: its pixels go through the upright copy.)
            _unlink(part)
            codec.jxl_file(src, part, 0.0)
        else:
            data = codec.encode(px, q, lossless=plan == "lossless", icc=icc)
            with open(part, "wb") as f:
                f.write(data)
        step("copying the metadata")
        if info.has_exif or info.kind == "jpeg":
            exif.copy(src, part, w, h)

        step("checking")
        res["out_size"] = os.path.getsize(part)
        v = _verify(src, part, px, info, plan, judge, codec, exif, res)
        if v == "ok":
            res["reason"] = None
            break
        # The mosaic passed but the whole photo did not: a little more quality.
        if v != "quality" or plan != "search" or q >= hi or attempt == VERIFY_RETRIES:
            return
        nq = min(hi, q + max(2, (hi - q + 1) // 2))
        res["notes"].append(f"q{q} failed the full-photo check ({res['reason']}); "
                            f"encoded again at q{nq}")
        res["verify_retries"] = attempt + 1    # not the video "retries" setting
        q = res["q"] = nq
    _keep_if_worth(src, part, res, opts.get("lossless_min_saving", LOSSLESS_MIN_SAVING)
                   if plan == "lossless" else opts.get("min_saving", MIN_SAVING))


def _fit(dec, shape):
    """A decoded trial cropped or padded to the mosaic's shape: padding is
    white, or clear with alpha, as in the app (a zeroed bitmap on white)."""
    h, w, c = shape
    dec = _rgba(dec) if c == 4 else dec[..., :3]
    out = np.full(shape, 255, np.uint8)
    if c == 4:
        out[..., 3] = 0
    d = dec[:h, :w]
    out[:d.shape[0], :d.shape[1]] = d
    return out


def _verify(src, part, px, info, plan, judge, codec, exif, res):
    """The gates on the written file: it decodes, has the same shape, the same
    pixels (lossless) or passes the ticked checks with SLACK (searched), and
    keeps the capture date and location. "ok", "quality" (the checks failed: a
    higher q may pass) or "fatal"; res["reason"] says why."""
    if plan == "lossless" and info.bit_depth > 8:
        ok = _same_pixels_16(src, part, codec)
        if ok is not True:
            res["reason"] = ok or "16-bit pixels differ"
            return "fatal"
        res["exact"] = True
    else:
        out = codec.decode_file(part)
        h, w = px.shape[:2]
        oh, ow = out.shape[:2]
        if (oh, ow) != (h, w):
            res["reason"] = f"shape {w}×{h} became {ow}×{oh}: orientation lost?"
            return "fatal"
        if plan == "lossless":
            a, b = px, out
            if a.shape[2] != b.shape[2]:
                a, b = _rgba(a), _rgba(b)
            if not np.array_equal(a, b):
                res["reason"] = "lossless output decodes to different pixels"
                return "fatal"
            res["exact"] = True
        else:
            ts = tiles(w, h)
            sc = judge.full(px, out, ts) if judge else \
                {"ssim": round(ssim_tiles_px(px, out, ts), 5)}
            res["ssim"] = sc["ssim"]
            res["scores"] = sc
            why = judge.passes(sc, slack=True) if (judge and plan == "search") else None
            if why:
                res["reason"] = why + " (whole photo)"
                return "quality"
    sf, of = exif.facts(src), exif.facts(part)
    if sf["date"] and sf["date"] != of["date"]:
        res["reason"] = f"capture date {sf['date']} became {of['date']}"
        return "fatal"
    if sf["gps"] and not of["gps"]:
        res["reason"] = "location lost"
        return "fatal"
    return "ok"


def _rgba(px):
    return px if px.shape[2] == 4 else np.dstack([px, np.full(px.shape[:2], 255, np.uint8)])


def _same_pixels_16(src, part, codec):
    """16-bit PNG -> lossless JXL: decoded back to 16-bit PNG, compared by
    ImageMagick (Pillow reads 16-bit colour as 8-bit)."""
    if not _tool("magick"):
        return "cannot check 16-bit pixels without ImageMagick"
    back = codec._tmp("back16.png")
    try:
        _run([_tool("djxl"), part, back, f"--num_threads={codec.threads}", "--quiet"])
        r = subprocess.run([_tool("magick"), "compare", "-metric", "AE", src, back, "null:"],
                           capture_output=True, text=True, timeout=TOOL_TIMEOUT)
        words = (r.stderr or r.stdout).split()     # "0" or "0 (0)": pixels that differ
        try:
            diff = float(words[0])
        except (IndexError, ValueError):
            return f"could not compare 16-bit pixels: {' '.join(words)[:80]}"
        return True if diff == 0 else f"16-bit pixels differ ({diff:g} pixels)"
    finally:
        _unlink(back)


def _keep_if_worth(src, part, res, min_saving):
    size, out = res["src_size"], res["out_size"]
    saved = (1 - out / size) * 100 if size else 0
    res["saving"] = round(saved, 1)
    if saved < min_saving:
        res.update(status="not_worth_it",
                   reason=f"saves {saved:.0f}%, under the {min_saving:g}% asked")
        return
    st = os.stat(src)
    os.utime(part, (st.st_atime, st.st_mtime))
    res["status"] = "done"


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# =============================================================== worker process

def serve(scratch_parent=None):
    """A worker for parallel batches: one JSON job per stdin line
    ({"id", "src", "part", "opts"}), JSON events on stdout ({"id", "step"} as
    it goes, then {"id", "result"}). Imports and exiftool start once per
    worker, not per photo. Stopping a photo means killing the worker.
    Temporary files go under scratch_parent (default: the system's temp)."""
    out = os.fdopen(os.dup(sys.stdout.fileno()), "w", buffering=1, encoding="utf-8")
    sys.stdout = sys.stderr                  # stray prints must not corrupt the protocol
    exif = ExifTool()
    codecs = {}
    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            job = json.loads(line)
            o = job.get("opts") or {}
            key = (o.get("target", "webp"), o.get("threads", 1))
            if key not in codecs:
                codecs[key] = Codec(*key, scratch_parent=scratch_parent)
            jid = job.get("id")

            def step(what, jid=jid):
                out.write(json.dumps({"id": jid, "step": what}) + "\n")

            res = encode_photo(job["src"], job["part"], o, step, exif, codecs[key])
            out.write(json.dumps({"id": jid, "result": res}) + "\n")
    finally:
        exif.close()
        for c in codecs.values():
            c.close()


class Worker:
    """The parent's side of one `serve` process, in its own process group so a
    pause or stop reaches the cjxl and exiftool it runs as well."""

    def __init__(self, preexec=None, scratch=None):
        kw = {"start_new_session": True} if not IS_WINDOWS else {}
        self.p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "serve"]
                                  + (["--scratch", scratch] if scratch else []),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                  creationflags=NO_WINDOW, preexec_fn=preexec, **kw)

    def run(self, jid, src, part, opts, on_step=None):
        self.p.stdin.write(json.dumps({"id": jid, "src": src, "part": part, "opts": opts}) + "\n")
        self.p.stdin.flush()
        for line in self.p.stdout:
            ev = json.loads(line)
            if "result" in ev:
                return ev["result"]
            if on_step:
                on_step(ev.get("step"))
        raise RuntimeError("photo worker exited")

    def signal(self, sig):
        """A signal to the worker's whole process group (Linux, macOS)."""
        try:
            os.killpg(self.p.pid, sig)
        except (ProcessLookupError, PermissionError, AttributeError):
            pass

    def _tree(self):
        try:
            import psutil
            me = psutil.Process(self.p.pid)
            return [me] + me.children(recursive=True)
        except Exception:              # noqa: BLE001 -- no psutil, or gone
            return []

    def suspend(self):
        if not IS_WINDOWS:
            return self.signal(signal.SIGSTOP)
        for pr in self._tree():
            try:
                pr.suspend()
            except Exception:          # noqa: BLE001
                pass

    def resume(self):
        if not IS_WINDOWS:
            return self.signal(signal.SIGCONT)
        for pr in self._tree():
            try:
                pr.resume()
            except Exception:          # noqa: BLE001
                pass

    def kill(self):
        if not IS_WINDOWS:
            self.signal(signal.SIGCONT)        # a stopped process dies only once resumed
            return self.signal(signal.SIGKILL)
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.p.pid)],
                       capture_output=True, creationflags=NO_WINDOW)

    def alive(self):
        return self.p.poll() is None

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            self.kill()

    def rss(self):
        """Resident memory of the worker and everything it started, in bytes."""
        return _tree_rss(self.p.pid)


def _tree_rss(pid):
    total, todo = 0, [pid]
    while todo:
        p = todo.pop()
        try:
            with open(f"/proc/{p}/statm") as f:
                total += int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
            for t in os.listdir(f"/proc/{p}/task"):
                with open(f"/proc/{p}/task/{t}/children") as f:
                    todo += [int(c) for c in f.read().split()]
        except (OSError, ValueError):
            pass
    return total


# =============================================================== how many at once

# Peak memory of one photo in flight, per source pixel: decoded RGB(A), the
# upright copy, the encoder's buffers, the decoded result, plus the worker's
# interpreter. Measured on 12 MP photos, Balanced, peak over all workers
# (2026-12-15):
#   WebP     4.2 GB for 14 workers: ~300 MB a photo, 25 bytes a pixel;
#   HEIC     1.86 GB for 4, 2.93 GB for 7: up to ~465 MB a photo (x265), 34;
#   JPEG XL  lossy: 2.48 GB for 4, 4.28 GB for 7: ~620 MB a photo (cjxl
#            effort 7), 46; the lossless repack takes less (5.1 GB for 14,
#            ~360 MB) but is sized as lossy: both are "jxl" here.
# A batch whose photos go to several formats is sized for the heaviest.
BYTES_PER_PIXEL = {"webp": 25, "heic": 34, "jxl": 46}
WORKER_BASE = 60 << 20
MEMORY_SHARE = 0.6         # of the free memory photos in flight may take
TYPICAL_MEGAPIXELS = 12.0  # a phone photo: the size assumed when none is known


def mem_available():
    """Bytes the kernel could give without swapping (MemAvailable), or None."""
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None


def photo_memory(megapixels, targets=None):
    """Bytes one photo of this size may take in flight, for the heaviest of
    the formats it may go to (all of them when unknown)."""
    targets = [t for t in (targets or ()) if t in BYTES_PER_PIXEL] or list(BYTES_PER_PIXEL)
    return WORKER_BASE + int(megapixels * 1e6 * max(BYTES_PER_PIXEL[t] for t in targets))


def max_workers_for_memory(megapixels, share=MEMORY_SHARE, targets=None):
    """How many photos of this size fit in `share` of the free memory: the
    desktop keeps the rest. None when the free memory is unknown (Windows)."""
    avail = mem_available()
    if avail is None:
        return None
    return max(1, int(avail * share // photo_memory(megapixels, targets)))


def split_threads(budget, workers):
    """Encoder threads for each of `workers` photos at once: the whole budget,
    the remainder to the first ones. 8 photos on 14 threads: six get 2, two
    get 1. Rounding down instead (1 each) left 6 threads idle: HEIC 6.7
    photos/min at 8x1 against 8.2 at 7x2 (2026-12-15)."""
    budget, workers = max(1, int(budget)), max(1, int(workers))
    return [max(1, budget // workers + (1 if k < budget % workers else 0))
            for k in range(workers)]


def auto_workers(cpu_budget, megapixels=TYPICAL_MEGAPIXELS, targets=None):
    """Photos at once when the setting is Automatic: one per CPU thread of the
    batch's budget, as few as the free memory allows. Measured on 12 MP
    photos, 2026-12-15 (PHOTO_NOTES.md): for every format, more photos with
    fewer threads each beat fewer photos with more threads, up to the budget.
    WebP 90 photos/min at 14 against 39 at 4; JPEG XL lossy 21.7 at 7x2
    threads against 12.3 at 2x7; the JPEG XL repack 340 at 14x1 against 118
    at 2x7; HEIC 8.2 at 7x2 against 6.2 at 4x3."""
    n = max(1, int(cpu_budget or os.cpu_count() or 1))
    room = max_workers_for_memory(megapixels, targets=targets)
    return min(n, room) if room else n


# =============================================================== benchmark

def _megapixels(path):
    try:
        i = inspect(path)
        return i.width * i.height / 1e6
    except (OSError, NotAnImage):
        return TYPICAL_MEGAPIXELS


def list_photos(root):
    out = []
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if not d.startswith("."))
        out += [os.path.join(dp, f) for f in sorted(fns)
                if f.lower().endswith(IMAGE_EXTS) and not f.startswith(".")]
    return out


def bench_once(photos, workers, opts, outdir, cpu_threads=0):
    """All photos through `workers` parallel workers. Returns the figures."""
    try:
        import cpulimit
        budget = cpulimit.resolve(cpu_threads)
        keep, nice = cpulimit.cpus_to_keep(budget), cpulimit.NICE
    except ImportError:
        budget, keep, nice = os.cpu_count(), None, 10
    per = split_threads(budget, workers)
    o = dict(opts)

    def preexec():
        if keep and hasattr(os, "sched_setaffinity"):
            os.sched_setaffinity(0, keep)
        os.nice(nice)

    for p in photos:                         # same start for every run: files in the page cache
        with open(p, "rb") as f:
            while f.read(1 << 22):
                pass
    shutil.rmtree(outdir, ignore_errors=True)
    os.makedirs(outdir)
    pool = [Worker(preexec, scratch=os.path.join(outdir, ".scratch")) for _ in range(workers)]
    slot_opts = {id(w): dict(o, threads=n) for w, n in zip(pool, per)}
    queue = list(enumerate(photos))
    lock = threading.Lock()
    results = [None] * len(photos)
    peak = [0]
    done = threading.Event()

    def watch():
        while not done.wait(0.25):
            peak[0] = max(peak[0], sum(w.rss() for w in pool))

    def drive(w):
        while True:
            with lock:
                if not queue:
                    return
                i, src = queue.pop(0)
            part = os.path.join(outdir, f"{i:05d}{FORMATS[o['target']]['ext']}")
            try:
                results[i] = w.run(i, src, part, slot_opts[id(w)])
            except (OSError, RuntimeError, ValueError) as e:
                results[i] = {"status": "failed", "reason": f"worker: {e}", "secs": 0,
                              "src_size": os.path.getsize(src), "out_size": None}

    t0 = time.time()
    threading.Thread(target=watch, daemon=True).start()
    ths = [threading.Thread(target=drive, args=(w,)) for w in pool]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    wall = time.time() - t0
    done.set()
    for w in pool:
        w.close()
    insize = sum(r["src_size"] for r in results)
    outsize = sum(r["out_size"] or r["src_size"] for r in results if r["status"] == "done") + \
        sum(r["src_size"] for r in results if r["status"] != "done")
    status = {}
    for r in results:
        status[r["status"]] = status.get(r["status"], 0) + 1
    mean = sum(r["secs"] for r in results) / len(results)
    # Steady rate: every worker busy all the time, each photo taking the mean
    # time measured at this count. A long batch runs like this; the run's own
    # rate also pays for its last round, when only a few photos are left and
    # most workers wait, which penalises counts that do not divide the set.
    return {"workers": workers,
            "threads_each": per[0] if min(per) == max(per) else f"{min(per)}-{max(per)}",
            "cpu_budget": budget, "photos": len(photos),
            "steady_per_min": round(workers / mean * 60, 1) if mean else 0,
            "wall_s": round(wall, 2), "photos_per_min": round(len(photos) / wall * 60, 1),
            "mb_in_per_s": round(insize / wall / 1e6, 2),
            "mean_photo_s": round(mean, 2),
            "peak_rss_mb": round(peak[0] / 1e6), "status": status,
            "saved_pct": round((1 - outsize / insize) * 100, 1) if insize else 0,
            "fails": [r["reason"] for r in results if r["status"] == "failed"][:3]}


def bench_search(photos, start, top, opts, outdir, cpu_threads=0, report=print, tie=0.03):
    """Halving search for the number of photos at once (the user's method):
    measure start, then start ± start/2, keep the best, halve the step, and so
    on down to a step of one. Within `tie` (3%) of the best, the smaller count
    wins: the same speed for less memory and a more responsive machine."""
    seen = {}

    mp = max(_megapixels(p) for p in photos)

    def measure(w):
        if w not in seen:
            tg = [opts.get("target", "webp")]
            room = max_workers_for_memory(mp, targets=tg)
            if room is not None and w > room:
                # Not run: it could exhaust the memory, and the kernel would then
                # kill a program (perhaps not this one) to recover.
                seen[w] = {"workers": w, "skipped": f"needs ~{w * photo_memory(mp, tg) >> 20} MB, "
                           f"{mem_available() >> 20} MB free", "steady_per_min": 0,
                           "photos_per_min": 0, "peak_rss_mb": 0}
            else:
                seen[w] = bench_once(photos, w, opts, outdir, cpu_threads)
            report(seen[w])
        return seen[w]["steady_per_min"]

    best, stepw = start, max(1, start // 2)
    while True:
        cands = sorted({c for c in (best - stepw, best, best + stepw) if 1 <= c <= top})
        speeds = {c: measure(c) for c in cands}
        fastest = max(speeds.values())
        best = min(c for c, s in speeds.items() if s >= fastest * (1 - tie))
        if stepw == 1:
            break
        stepw //= 2
    return best, seen


# =============================================================== CLI

def calibrate(photos, targets, checks, threads=4, report=print):
    """For each photo and format: the q today's luma-only search picks per tier
    and every score measured there (texture, colour, ssimulacra2), then the q and
    size the given checks pick. JPEG re-saves at q95/q90/q80 are measured too:
    the reference the tiers are named after. Returns the rows (no file names)."""
    every = tuple(c for c in CHECKS if c != "ssimulacra2" or ssimulacra2_available())
    rows = []
    for k, path in enumerate(photos, 1):
        try:
            info = inspect(path)
            if info.keep_reason():
                continue
            px, icc = decode_source(path, info)
        except (OSError, NotAnImage, ValueError) as e:
            report(f"  photo {k}: skipped ({e})")
            continue
        px = _on_white(px)
        ts = tiles(px.shape[1], px.shape[0])
        if not ts:
            continue
        mos = mosaic(px, ts)
        jq = info.jpeg_quality or None
        for fmt in ["jpeg"] + list(targets):
            codec = Codec(fmt if fmt != "jpeg" else "webp", threads)
            try:
                scorer = Judge(every, "balanced", codec=codec)
                scorer.setup(mos)
                if fmt == "jpeg":
                    for q in sorted(TIER_JPEG_Q.values(), reverse=True):
                        bio = io.BytesIO()
                        Image.fromarray(mos).save(bio, "JPEG", quality=q)
                        dec = np.asarray(Image.open(io.BytesIO(bio.getvalue())).convert("RGB"))
                        rows.append(dict(photo=k, src_q=jq, fmt="jpeg", tier=f"q{q}", q=q,
                                         bytes=len(bio.getvalue()), **scorer.trial(dec)))
                    continue
                cache = {}

                def ev(q):
                    if q not in cache:
                        data = codec.encode(mos, q, icc=icc)
                        dec = codec.decode(data)
                        if dec.shape != mos.shape:
                            dec = _fit(dec, mos.shape)
                        sc = scorer.trial(dec)
                        cache[q] = (q, len(data), sc["ssim"], None, sc)
                    return cache[q]

                lo, hi = FORMATS[fmt]["range"]
                for tier, target in TIERS.items():
                    best, ok, _ = search(lo, hi, target, ev)
                    j = Judge(checks, tier, codec=codec)
                    new, ok2, _ = search(lo, hi, None, ev, ok=lambda t, j=j: j.passes(t[4]) is None)
                    rows.append(dict(photo=k, src_q=jq, fmt=fmt, tier=tier, q=best[0],
                                     bytes=best[1], reached=ok, new_q=new[0], new_bytes=new[1],
                                     new_reached=ok2, **best[4]))
            finally:
                scorer.close()
                codec.close()
        report(f"  photo {k}/{len(photos)} measured")
    return rows


def calibration_table(rows, checks):
    """The rows summed up: median (and 10th percentile) per format and tier."""
    def col(rs, key):
        v = np.array([r[key] for r in rs if r.get(key) is not None], float)
        return v if v.size else None

    def med(v, fmt):
        return "–" if v is None else fmt.format(float(np.median(v)))

    def p10(v, fmt, hi=False):
        return "–" if v is None else fmt.format(float(np.percentile(v, 90 if hi else 10)))

    out = [f"{len({r['photo'] for r in rows})} photos. Medians, and in brackets the worst "
           "tenth (10th percentile; for ΔE the 90th).",
           f"'luma q': what today's brightness-only search picks; 'with {checks_text(checks)}':"
           " the q and size the chosen checks pick, against luma only.", "",
           f"{'format':6} {'tier':8} {'luma q':>6} {'SSIM':>6}  {'texture':>13}  "
           f"{'worst areas':>13}  {'ΔE2000 p99':>11}  {'ssimulacra2':>12}  "
           f"{'new q':>5} {'size':>6} {'fails':>5}"]
    for fmt in ["jpeg"] + sorted({r["fmt"] for r in rows} - {"jpeg"}):
        tiers = (tuple(f"q{q}" for q in sorted(TIER_JPEG_Q.values(), reverse=True))
                 if fmt == "jpeg" else tuple(TIERS))
        for t in tiers:
            rs = [r for r in rows if r["fmt"] == fmt and r["tier"] == t]
            if not rs:
                continue
            tex, low, de, s2 = col(rs, "texture"), col(rs, "texture_low"), col(rs, "de99"), col(rs, "s2")
            line = (f"{fmt:6} {t:8} {med(col(rs, 'q'), '{:.0f}'):>6} "
                    f"{med(col(rs, 'ssim'), '{:.4f}'):>6}  "
                    f"{med(tex, '{:.1%}'):>6} ({p10(tex, '{:.0%}'):>4})  "
                    f"{med(low, '{:.1%}'):>6} ({p10(low, '{:.0%}'):>4})  "
                    f"{med(de, '{:.2f}'):>5} ({p10(de, '{:.1f}', True):>3})  "
                    f"{med(s2, '{:.1f}'):>5} ({p10(s2, '{:.0f}'):>4})")
            if fmt != "jpeg":
                grow = np.array([r["new_bytes"] / r["bytes"] for r in rs])
                line += (f"  {med(col(rs, 'new_q'), '{:.0f}'):>5} "
                         f"{(np.median(grow) - 1):+6.0%} "
                         f"{sum(not r['new_reached'] for r in rs):>5}")
            out.append(line)
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tools", help="what can encode and check photos here")
    s = sub.add_parser("inspect", help="header facts and the JPEG quality estimate")
    s.add_argument("files", nargs="+")
    s = sub.add_parser("serve", help="worker process for batches (JSON lines on stdin/stdout)")
    s.add_argument("--scratch", help="folder for temporary files")

    def photo_opts(s):
        s.add_argument("--target", choices=list(FORMATS), default="webp")
        g = s.add_mutually_exclusive_group()
        g.add_argument("--tier", choices=list(TIERS), default="balanced",
                       help="SSIM the result must keep: "
                            + ", ".join(f"{t} {v:.3f}" for t, v in TIERS.items()))
        g.add_argument("--ssim", type=float, help="an explicit SSIM target instead of a tier")
        g.add_argument("--q", type=int, help="a fixed encoder quality: no search, no SSIM floor")
        g.add_argument("--lossless", action="store_true",
                       help="JPEG -> JXL repack, PNG -> lossless WebP/JXL: identical pixels")
        s.add_argument("--min-saving", type=float, default=MIN_SAVING,
                       help=f"keep a lossy result only if this %% smaller (default {MIN_SAVING})")
        s.add_argument("--check", default=checks_text(DEFAULT_CHECKS),
                       help="how a lossy result is judged, any of " + ", ".join(CHECKS) +
                            " joined by + (a result must pass all; default %(default)s): " +
                            "; ".join(f"{k}: {v}" for k, v in CHECK_HELP.items())
                            .replace("%", "%%"))     # argparse formats help with %

    s = sub.add_parser("one", help="recompress one photo")
    s.add_argument("src")
    s.add_argument("out")
    photo_opts(s)
    s.add_argument("--threads", type=int, default=0, help="encoder threads (default: all)")
    s = sub.add_parser("calibrate", help="where each check's scores land on your photos "
                                         "(prints numbers only)")
    s.add_argument("dir")
    s.add_argument("--targets", default=None,
                   help="formats to measure, comma-separated (default: every available)")
    s.add_argument("--check", default=checks_text(DEFAULT_CHECKS),
                   help="the checks to compare with luma alone (default %(default)s)")
    s.add_argument("--limit", type=int, default=20, help="photos to measure (default 20)")
    s.add_argument("--threads", type=int, default=4)
    s.add_argument("--save", help="also write one JSON line per photo, format and tier here")
    s = sub.add_parser("bench", help="how many photos at once go fastest")
    s.add_argument("dir")
    photo_opts(s)
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--workers", type=int, nargs="+", help="measure these counts")
    g.add_argument("--search", type=int, metavar="START",
                   help="halving search from START (e.g. 8), up to --max")
    s.add_argument("--max", type=int, default=os.cpu_count() or 16,
                   help="highest count the search tries (default: logical CPUs). Counts "
                        "that would not fit in the free memory are skipped, never run")
    s.add_argument("--limit", type=int, default=0, help="only the first N photos")
    s.add_argument("--cpu-threads", type=int, default=0,
                   help="CPU budget for the whole run, as vidshrink's setting (0: all but two)")
    s.add_argument("--outdir", default=None, help="scratch folder for the outputs")
    a = ap.parse_args(argv)

    if a.cmd == "serve":
        return serve(a.scratch)
    if a.cmd == "tools":
        for k, v in tools().items():
            print(f"{k:9} {v or 'MISSING'}")
        print("targets  ", ", ".join(available_targets()) or "none")
        for t in FORMATS:
            if t not in available_targets():
                print("  ", missing_hint(t))
        return 0
    if a.cmd == "inspect":
        for f in a.files:
            try:
                i = inspect(f)
                d = {k: v for k, v in dataclasses.asdict(i).items() if v not in (False, [], 0)}
                print(f"{f}: {json.dumps(d)}" + (f"  KEEP: {i.keep_reason()}" if i.keep_reason() else ""))
            except (OSError, NotAnImage) as e:
                print(f"{f}: {e}")
        return 0
    if a.cmd == "calibrate":
        photos = list_photos(a.dir)
        if not photos:
            print("no JPEG or PNG under", a.dir)
            return 1
        step = max(1, len(photos) // a.limit) if a.limit else 1
        photos = photos[::step][:a.limit or None]     # spread over the folder
        targets = [t for t in (a.targets.split(",") if a.targets else FORMATS)
                   if t in available_targets()]
        print(f"measuring {len(photos)} photos: JPEG re-saves, " + ", ".join(targets), flush=True)
        rows = calibrate(photos, targets, parse_checks(a.check), a.threads,
                         report=lambda m: print(m, flush=True))
        if a.save:
            with open(a.save, "w") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")
        print()
        print(calibration_table(rows, parse_checks(a.check)))
        return 0
    opts = {"target": a.target, "min_saving": a.min_saving}
    if a.lossless:
        opts["mode"] = "lossless"
    elif a.q:
        opts.update(mode="custom", q=a.q)
    else:
        opts.update(mode="tier", tier=a.tier, ssim=a.ssim)
    opts["check"] = checks_text(a.check)
    if a.cmd == "one":
        opts["threads"] = a.threads or os.cpu_count()
        res = encode_photo(a.src, a.out, opts, step=lambda s: print("  ..", s, file=sys.stderr))
        print(json.dumps(res, indent=1))
        return 0 if res["status"] in ("done", "not_worth_it", "skipped") else 1
    if a.cmd == "bench":
        photos = list_photos(a.dir)[:a.limit or None]
        if not photos:
            print("no JPEG or PNG under", a.dir)
            return 1
        outdir = a.outdir or tempfile.mkdtemp(prefix="imgshrink-bench-")
        print(f"{len(photos)} photos, {sum(map(os.path.getsize, photos)) / 1e6:.0f} MB, "
              f"target {a.target} {opts.get('mode')} {opts.get('tier') or opts.get('q') or ''}",
              flush=True)

        def report(r):
            print(json.dumps(r), flush=True)

        if a.workers:
            for w in a.workers:
                report(bench_once(photos, w, opts, outdir, a.cpu_threads))
        else:
            best, seen = bench_search(photos, a.search, a.max, opts, outdir, a.cpu_threads, report)
            print("\nworkers  steady/min  run/min  peak MB")
            for w in sorted(seen):
                r = seen[w]
                print(f"{w:7}  {r['steady_per_min']:10}  {r['photos_per_min']:7}  "
                      f"{r['peak_rss_mb']:7}" + ("   <- best" if w == best else ""))
        shutil.rmtree(outdir, ignore_errors=True)
        return 0


if __name__ == "__main__":
    sys.exit(main())
