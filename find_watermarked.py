#!/usr/bin/env python3
"""
Find finished encodes that have the "@FractumSeraph" text burned into the
picture (workers started with --watermark), and optionally re-queue them.

The server never recorded which encodes were made with --watermark, so this
looks at the files. Run from the same directory as config.py:

    python3 find_watermarked.py --match x264-OFT    # report only (safe)
    python3 find_watermarked.py --check FILE.mp4    # score single files, no database
    python3 find_watermarked.py --match x264-OFT --requeue --limit 50

How it works: the worker drew small white text at 20% opacity in the
bottom-left corner (drawtext, 12 px, 10 px from the left and bottom edges,
after scaling to 480 lines; in Arial, or in whatever font an older worker's
machine fell back to: four different ones are known so far). For each file the key frames are decoded
(only those, so a film takes a few seconds), the bottom-left corner of all of
them is averaged, and the result is compared with the known shape of the text.
The moving picture averages out; text that is in every frame does not.

Each file gets a "match" between -1 and 1 (how well the averaged corner fits
the text's shape) and a "strength" (how much brighter the text is than its
surroundings, in 8-bit levels). WATERMARKED needs both to be clearly present,
clean files have neither, anything in between is listed as UNSURE. For every
WATERMARKED and UNSURE file an enlarged picture of the averaged corner is saved
in --previews, so a doubtful one can be judged by eye in a second.

Limits: the heavy compression leaves little of the text over a bright or busy
picture, so a very short file with such a corner throughout can be missed.
Before trusting a full run, try --check on one file you know has the text and
one you know does not.

Jobs that were encoded in chunks are skipped unless --all is given: the worker
never draws the text on a chunk. Results are kept in --cache, so a second run
(for example with --requeue) only looks at files that are new or changed.

--requeue asks the RUNNING manager to delete the output and queue the job again
(the admin panel's re-encode action). Only WATERMARKED files of completed jobs
are re-queued, the oldest worker versions first, at most --limit of them.
Nothing is changed without it.
"""
import argparse
import base64
import collections
import concurrent.futures
import json
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
import zlib
from urllib.parse import quote

CW, CH = 128, 32            # the bottom-left corner that is examined
SEARCH = 4                  # the text may sit this many pixels off (font rendering differs between builds)
# Set from test encodes at the real settings (SVT-AV1 preset 2, CRF 63 and 57):
# 15 files without the text scored match <= 0.10 and strength <= 0.5; files with
# it scored match 0.48-0.88, strength 1.9-22 (CRF 63 leaves very little of it).
MATCH_SURE, STRENGTH_SURE = 0.30, 1.0
MATCH_MAYBE, STRENGTH_MAYBE = 0.18, 0.3

# The text as drawtext renders it (white on black, 128x32, zlib + base64), in
# the fonts found in real encodes: Arial (the font the worker ships), DejaVu
# Sans (what older workers on Linux drew it with) and two more.
_MASKS_B64 = {
    "Arial": (
    "eNrt1X9IE2EYB/DvGjoVnQ6nDm2F4aKyUXkgZpAIQg2KRrkWBEqgkcwwVtRJf4RRmGQEpkhzRAwk02KWh2yGGpElqBHNlJWKOKVu"
    "ik5DN6O87uYPRhZeVARx3z/u4O55n8/73nvcAUKECBHCK0F/tXtK3bBvxLQJEDNcOlcViN5KVo9St3k9luifNiWcfPkTIwalRHXZ"
    "vZv1N/6wQsys9teNFIXH1jX9vr+rX+E/ZwwGLfs285QxyT41cxc4/H6uObqTYeJas4FWLdFu8j5X93y6jlgmHOwhAlmO6YYokA0u"
    "a+gdl++pAlTJ6MR5EINVHifBw7fvATnuvOBAnWbFb5NL7aRk63hG4qxGZjZz61/ymdMRHa5ktS8BHd0Fm9na+BmttKKWbZEoL7ZG"
    "xrRfAjWg2kFnEsy50Bsta/PyVzA6klT0bRiLFvd/C2yF/pdO3Xuk0Lr8/Jf8CaC0BuhLRRjZtTCkg+ExEPo5mHzg75Z47xaoAram"
    "kqCBVB57kGkCnQ405uJqzsr6dcDebl8fnV1S8Z3/DrhSDvSmcdcjDfPJpf45J5FVwPqmWZezEtQ+wFDP7f/OgbV9bbmcESN4VCXp"
    "U6z4rEXnh6A7+9TDZb/lGPBay3Vd9HNfcHd6jhZZ/EPISqDeLEM56+cCZTf5+un3RbQ+xjKvsJII8MW+AyEG5rhyOivyYhMWlKLq"
    "R1E5XwN8mbtYKdV54jd49kvzXEGc/6RMkjlZA8qhTKHT+PqSD2GasaGTY7QRgT7yaLe5uhQH++fsCaid36Z85m2oD/Cx3Tbt62B3"
    "TuPwdhH+9ac5Z+xnXoIyD3/MB18f1yyixYnYzv6Zzxml/7Vva2OnPj44Tv/GhH/iA7pm95dJ+yHhNydEiBAh/3++AXO4HU0="
    ),
    "DejaVu Sans": (
    "eNpjYBgFo2AUjILhDjTekKD4yn8gMMYUV/mKQ0P0lW+XkhgptN912/vv53KZQfbHYFeBy37jb76c2nM0KbO/5XKEFIfxov2cMPtf"
    "llx5w/P//8f1ogwM7B0PX1UzvAEGi3b1TAYG/v/MDC8br32bo3Py+zY+hozjUDNir33aLQ+0q/LRepjOlxXX389kA4qVP35dicf6"
    "EJDFQNDUAbf/mByIEly4gIGh97SmSIsU2P9w+/dJqL65biBwqITB+HuqBEip+3MrnsqTDBr/p/HBdb48ryh/vhoo1stn9l0Ft/0X"
    "5BjaP9ye0MB6GxL/VxheekBkZF8wMHy0hIc/3H4HBoYN9QwMBYsZGDx3fb1bxcSwvhjkbHmNf1wInS+DGBgCrjJo/GJlYDjqj9N6"
    "8UMMjpdkpU42MOySgflfh4GBdcrzf///M/L9F8G0X5uBYUUOA0PGGpAUo+3jAoZz//4CVdtqvGOA62R4CUzHBh8g8b83HKf9ussZ"
    "cpsYGMobGC6zwewHWpB2Qp5VDmjZB7D/lUD2lywEOgTDfgaGKSsYNqYh0hpMJ8z/BOyX2s/gdE5G4mR33UwGJPuLDgqKrQCa0ntS"
    "Q7hFivefMjCSnyqLrkG1P65Rjd3ySQmD5yNrTv21ELtgOl+elZc7W0fQfobLMgzdHy7332lhR7afb9u325VAU9i7H7+sYmBo+/Bf"
    "m2HqhzvZqPZzVV3/ca+ViYEh/PLXcwEQu2A6X1be/DCbnbD9cbvZaVLwgZxJFOg/68Mn6HZEZ6DsZwjY/+nDmUKuAbN/FIyCUTAK"
    "RhAAAPhEGFQ="
    ),
    # A third font, taken from a real encode (its text sits on black there);
    # which font it is is not known.
    "third font": (
    "eNrtletLlEEUxn9/hm0aaWVbFpLWBzONvFFpSHQ3REI/pIWarkoZZBeKSEPNSCWSFNPCNcmKLoim2e6amZekXXdX11001k3zUlKf"
    "avY160Pm+iEQ4n3gDOc8Z2aeM/POzAsyZMiQ8f+iftsCO6boLJZypXDsQzZr7p/5zXMPC+4cNR2fZ9q6mIXJP8jeAHGNAfBp7g5P"
    "5qb1YtjyeeatiV6QfGHqkipDa8y6epiUiO6o91coe9eR5UwO6A/lfbN0kJUkIgMe9YVGbeBpfUsAS60z43dp+ovhSEaRAc8Gk24f"
    "OCL7jSdAna61lrvWr+FWlld6LA3wRSIc1aLxZplGQck1qSCxypx04RjxnQon0X6Y6FfQWeQmOGW3koIckm0hInAjUiQmb4gxEajr"
    "IFflSt67ilZQxTn1p4fNnSoc/jOZ5i3YJUcn7GI2KEz4jMAKB1KpHgX2UkjNh7BnZN75Od93mFgNaddRH4Oj91zpB97k0Q73p/Fr"
    "H86uf1zYylp9nymICYloF3ZJ6LsbWaOBVcPMfqr8JnL1fTazlszLItzaZB6emDlG8bdR74S9la70ldVENLcFPW/0mdV3imrFdvcE"
    "8kEi3op9PnsO/AysfwmeNsFNSRkvKycrJC/jgmiswZL4mC+cL+R+KERVuPz+Lcpf7lepdZavCSXcHEbpVSehOQj7X8BdI/5aEVuE"
    "TaMQVaU04aEXu+2Jyqk/pCBNVD+eB+YQ1FFwwPUB3N4m7oky9Lf+qPNQd9mKCzZC5YhxDwntg1Bm1MX24NcokgPCPrPp9aCpVngR"
    "b4a6kkg7I9xTg4bEDrGAhN7eZHgs3p+IOtcXwL+kz9K0+x8+fB8X+eEdW2R9h/zvkyFDhoy/4QeXL+gC"
    ),
    # A fourth, monospaced font, also taken from a real encode.
    "monospaced font": (
    "eNrtlN1Lk2EYxn9/RNpIWylTw+GBgomQmSCjg8RJAzXKhD61EptppEVYkaGFSvYdppv5ESYpmuRaWx9mM20mbm7TVcM2NfOkPK/3"
    "fTsLpA2CDnqvgwuu+3nu+7qf532fG2TIkCFDxn+OLMesgZTvC1/9B4JLWN+/Ytm1+nJjckj28U4Vffmay6utD0b/HunMh+7VC17L"
    "CMn/qHDq8vK8WklYiz2LuWit80L9iPZPX45RuBxYvgcmyK3c0WseGmuma7e0t+2DMwnen5/yxXLho6sJXpp972K5/nbWuz94/9vq"
    "jrmRM9lLy/NRcHp6jfIwZRu5Uk1FDeF6FM82iLvGoeh44qjCH2Mjun/FupUT7Wzpg5GH4VnJnBI6TMWqR9tBfQ2RC8H7d28bxngx"
    "+64kKg6JnGmfeW5kIFIKvVCKPClcVFncAE6mRblvkZ5U8MLrOFHXuRzjBVjiwUFDHvwI3r897YGn8VJOkyTKC0SeU1LVgilGCk1I"
    "bdihpDquk1EmqBJ0a0q/P+AaE/zXCSphBAw6LEqSJmnUwrfg/YuLRM64Kgn9TpE/R9DRxrlKOAmPdKjSw3yEDd6Juo+NIUyZKKZU"
    "pcI3ThP8xQS1jdjpEsyFlJ6lXgNTIfyAbvG9JDX8akYjcvrEzJ4WuOEOtMJ2+5J9E80+h65rrYE3GDarhxc8B+Gm130EXkl5db7x"
    "vbd4Yls0Qq1Q72koD7DXm/N3JsnjxH87yXoS5GkuQ4YMGX/AT7B6vzw="
    ),
}
MASKS = {name: [float(v) / 255.0 for v in zlib.decompress(base64.b64decode(data))]
         for name, data in _MASKS_B64.items()}


def _highpass(img, radius=3):
    """img minus its local average: keeps thin strokes, drops the picture's
    large-scale brightness."""
    integral = [[0.0] * (CW + 1) for _ in range(CH + 1)]
    for y in range(CH):
        run = 0.0
        row, above = integral[y + 1], integral[y]
        for x in range(CW):
            run += img[y * CW + x]
            row[x + 1] = above[x + 1] + run
    out = [0.0] * (CW * CH)
    for y in range(CH):
        y0, y1 = max(0, y - radius), min(CH, y + radius + 1)
        for x in range(CW):
            x0, x1 = max(0, x - radius), min(CW, x + radius + 1)
            total = integral[y1][x1] - integral[y0][x1] - integral[y1][x0] + integral[y0][x0]
            out[y * CW + x] = img[y * CW + x] - total / ((y1 - y0) * (x1 - x0))
    return out


def _remove_lines(img):
    """Take out what is constant along a row or a column: the edge of a black
    bar running through the corner is far stronger than the text and would
    otherwise drown it. Text is never constant along a line."""
    out = list(img)
    for y in range(CH):
        row = sorted(out[y * CW:(y + 1) * CW])
        mid = row[CW // 2]
        for x in range(CW):
            out[y * CW + x] -= mid
    for x in range(CW):
        col = sorted(out[x::CW])
        mid = col[CH // 2]
        for y in range(CH):
            out[y * CW + x] -= mid
    return out


def _shape(img):
    return _remove_lines(_highpass(img))


def _flip(mask, upside_down):
    """The text mirrored left to right, kept in the same place (and also turned
    upside down when asked)."""
    xs = [i % CW for i, v in enumerate(mask) if v > 0]
    ys = [i // CW for i, v in enumerate(mask) if v > 0]
    x_sum, y_sum = min(xs) + max(xs), min(ys) + max(ys)
    out = [0.0] * (CW * CH)
    for y in range(CH):
        for x in range(CW):
            sx, sy = x_sum - x, (y_sum - y if upside_down else y)
            if 0 <= sx < CW and 0 <= sy < CH:
                out[y * CW + x] = mask[sy * CW + sx]
    return out


def _region(mask):
    """x0, y0, x1, y1 inside the corner: the text's place plus the search margin."""
    xs = [i % CW for i, v in enumerate(mask) if v > 0]
    ys = [i // CW for i, v in enumerate(mask) if v > 0]
    pad = SEARCH + 2
    return (max(0, min(xs) - pad), max(0, min(ys) - pad), min(CW, max(xs) + pad + 1), min(CH, max(ys) + pad + 1))


# Per font: (shape of the text, where to look, mirror images of the text). The
# mirror images show what the match looks like for a shape of the same kind
# that is not there.
_TEMPLATES = {name: (_shape(mask), _region(mask), [_shape(_flip(mask, False)), _shape(_flip(mask, True))])
              for name, mask in MASKS.items()}
# The corner area any of the fonts can occupy: used to judge how flat a frame is.
REGION = (min(t[1][0] for t in _TEMPLATES.values()), min(t[1][1] for t in _TEMPLATES.values()),
          max(t[1][2] for t in _TEMPLATES.values()), max(t[1][3] for t in _TEMPLATES.values()))


def _correlate(image, template, region, dx, dy):
    """(match, strength) of the template moved by (dx, dy) against the image."""
    x0, y0, x1, y1 = region
    a, t = [], []
    for y in range(y0, y1):
        ty = y - dy
        if ty < 0 or ty >= CH:
            continue
        base, tbase = y * CW, ty * CW
        for x in range(x0, x1):
            tx = x - dx
            if 0 <= tx < CW:
                a.append(image[base + x])
                t.append(template[tbase + tx])
    n = len(a)
    if n < 100:
        return 0.0, 0.0
    ma, mt = sum(a) / n, sum(t) / n
    saa = stt = sat = 0.0
    for i in range(n):
        da, dt = a[i] - ma, t[i] - mt
        saa += da * da
        stt += dt * dt
        sat += da * dt
    if saa <= 1e-9 or stt <= 1e-9:
        return 0.0, 0.0
    return sat / (saa * stt) ** 0.5, sat / stt


def score_corner(mean_image):
    """mean_image: CW*CH averaged grey levels (0-255) of the corner.
    Returns dict(match, strength, decoy, font) for the font that fits best:
    match and strength of the best placement of the text, decoy the best match
    of its mirror images."""
    hp = _shape(mean_image)
    result = None
    for font, (template, region, decoys) in _TEMPLATES.items():
        best = (-2.0, 0.0)
        decoy = -2.0
        for dy in range(-SEARCH, SEARCH + 1):
            for dx in range(-SEARCH, SEARCH + 1):
                m, st = _correlate(hp, template, region, dx, dy)
                if m > best[0]:
                    best = (m, st)
                for d in decoys:
                    decoy = max(decoy, _correlate(hp, d, region, dx, dy)[0])
        if result is None or best[0] > result["match"]:
            result = {"match": round(best[0], 3), "strength": round(best[1], 2), "decoy": round(decoy, 3),
                      "font": font}
    return result


def verdict(res):
    if res is None:
        return "unreadable"
    if res["match"] >= MATCH_SURE and res["strength"] >= STRENGTH_SURE and res["match"] >= res["decoy"] + 0.2:
        return "watermarked"
    if res["match"] >= MATCH_MAYBE and res["strength"] >= STRENGTH_MAYBE and res["match"] >= res["decoy"] + 0.06:
        return "unsure"
    return "clean"


_FPS_FLAG = [None]   # which "do not duplicate frames" option this ffmpeg takes


def _run_ffmpeg(args, timeout):
    """ffmpeg's stdout for these arguments, trying -fps_mode (5.1+) then -vsync."""
    flags = [_FPS_FLAG[0]] if _FPS_FLAG[0] else [['-fps_mode', 'passthrough'], ['-vsync', '0']]
    for flag in flags:
        try:
            res = subprocess.run(['ffmpeg', '-v', 'error', '-nostdin'] + args + flag + ['-f', 'rawvideo', '-'],
                                 capture_output=True, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError):
            return b''
        if res.returncode == 0 or len(res.stdout) >= CW * CH:
            _FPS_FLAG[0] = flag
            return res.stdout
    return b''


def corner_mean(path, max_frames=500, timeout=900):
    """(averaged corner as CW*CH floats, number of frames) or (None, 0).
    Decodes key frames only (the demuxer drops the rest)."""
    vf = f"crop={CW}:{CH}:0:ih-{CH},format=gray"
    data = _run_ffmpeg(['-discard', 'nokey', '-i', path, '-map', '0:v:0', '-vf', vf, '-frames:v', str(max_frames)],
                       timeout)
    size = CW * CH
    frames = len(data) // size
    if frames < 12:
        # A file with very few key frames: take single frames spread over its length.
        try:
            dur = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                                        '-of', 'csv=p=0', path], capture_output=True, text=True,
                                       timeout=120).stdout.strip() or 0)
        except (ValueError, subprocess.TimeoutExpired, OSError):
            dur = 0.0
        data = b''
        if dur > 0:
            for i in range(40):
                data += _run_ffmpeg(['-ss', f"{dur * (i + 0.5) / 40:.2f}", '-i', path, '-map', '0:v:0',
                                     '-vf', vf, '-frames:v', '1'], 120)[:size]
        frames = len(data) // size
    if frames < 5:
        return None, 0
    # Weighted average: a frame whose corner is dark and flat (a night scene,
    # a fade, the credits) shows the text far more clearly than a bright one
    # or one full of detail, where the encoder has blurred it away.
    x0, y0, x1, y1 = REGION
    total = [0.0] * size
    weight_sum = 0.0
    for f in range(frames):
        frame = data[f * size:(f + 1) * size]
        detail = 0
        for y in range(y0, y1):
            row = frame[y * CW + x0:y * CW + x1]
            detail += sum(abs(row[i + 1] - row[i]) for i in range(len(row) - 1))
        detail /= float((y1 - y0) * (x1 - x0 - 1))        # average step between neighbouring pixels
        level = sum(frame[y0 * CW:y1 * CW]) / float((y1 - y0) * CW)
        # White text shows less the brighter the picture behind it is.
        w = max(0.0, 255.0 - level) / (detail + 0.5) ** 2
        weight_sum += w
        for i in range(size):
            total[i] += w * frame[i]
    if weight_sum <= 0:
        return None, 0
    return [v / weight_sum for v in total], frames


def scan_file(path):
    mean, frames = corner_mean(path)
    if mean is None:
        return None, None
    res = score_corner(mean)
    res["frames"] = frames
    return res, mean


CACHE_VERSION = 2      # 2: two fonts, and the averaged corner itself is kept


def pack_mean(mean):
    """The averaged corner as text for the cache (16-bit, zlib, base64), so a
    later change to the detection can be judged without decoding the files again."""
    raw = bytearray()
    for v in mean:
        n = max(0, min(65535, int(round(v * 256))))
        raw += bytes((n >> 8, n & 255))
    return base64.b64encode(zlib.compress(bytes(raw), 6)).decode()


def unpack_mean(text):
    raw = zlib.decompress(base64.b64decode(text))
    return [((raw[i] << 8) | raw[i + 1]) / 256.0 for i in range(0, len(raw), 2)]


def save_preview(mean, out_png):
    """The averaged corner, contrast stretched and enlarged 6x, as a PNG."""
    lo, hi = min(mean), max(mean)
    span = (hi - lo) or 1.0
    raw = bytes(int(255 * (v - lo) / span) for v in mean)
    try:
        os.makedirs(os.path.dirname(out_png) or '.', exist_ok=True)
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-f', 'rawvideo', '-pix_fmt', 'gray',
                        '-s', f"{CW}x{CH}", '-i', '-', '-vf', 'scale=iw*6:ih*6:flags=neighbor',
                        '-frames:v', '1', out_png], input=raw, capture_output=True, timeout=60)
    except (subprocess.TimeoutExpired, OSError):
        pass


def load_jobs(config):
    """{output path relative to COMPLETED_DIRECTORY: (job id, status, worker id,
    worker version, source seconds)} from the live database, read-only."""
    db_file = getattr(config, 'DB_FILE', 'encoding_jobs.db')
    path = os.path.abspath(db_file)
    ram = os.path.join('/dev/shm', os.path.basename(db_file))
    if getattr(config, 'DB_MODE', 'disk') == 'ram' and os.path.isfile(ram):
        path = ram
    if not os.path.isfile(path):
        print(f"[!] Database '{path}' not found.")
        sys.exit(1)
    conn = sqlite3.connect('file:' + quote(path) + '?mode=ro', uri=True, timeout=60)
    jobs = {}
    try:
        for job_id, status, worker_id, version, src_dur in conn.execute(
                "SELECT id, status, worker_id, worker_version, source_duration_sec FROM jobs "
                "WHERE id NOT GLOB 'HISTORY_[0-9]*'"):
            try:
                src_dur = float(src_dur or 0)
            except (TypeError, ValueError):
                src_dur = 0.0
            jobs[os.path.splitext(job_id)[0] + '.mp4'] = (job_id, status, worker_id or '', version or '', src_dur)
    finally:
        conn.close()
    return jobs


def requeue(manager_url, user, password, job_id):
    """Ask the running manager to delete the output and queue the job again.
    Returns '' on success, otherwise the reason."""
    url = manager_url.rstrip('/') + '/api/admin_action'
    req = urllib.request.Request(url, data=json.dumps({"job_id": job_id, "action": "retry_purge"}).encode(),
                                 method='POST')
    req.add_header('Content-Type', 'application/json')
    req.add_header('Origin', manager_url.rstrip('/'))      # the manager's same-origin check
    req.add_header('Authorization', 'Basic ' + base64.b64encode(f"{user}:{password}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return '' if resp.status == 200 else f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code} {e.read()[:120].decode('utf-8', 'replace')}"
    except Exception as e:
        return str(e)


def _version_key(v):
    return tuple(int(p) if p.isdigit() else 0 for p in str(v or '0').split('.'))


def _machine(worker_id):
    """'name-Box-3' -> 'name-Box' (a machine's job slots counted together)."""
    head, _, tail = str(worker_id).rpartition('-')
    return head if head and tail.isdigit() else str(worker_id)


def check_files(paths, previews):
    for path in paths:
        res, mean = scan_file(path)
        if res is None:
            print(f"{path}: could not be read by ffmpeg")
            continue
        v = verdict(res)
        print(f"{path}: {v.upper()}  match {res['match']:.2f} (mirror image {res['decoy']:.2f}), "
              f"strength {res['strength']:.1f}, font {res['font']}, {res['frames']} key frames")
        if previews:
            out = os.path.join(previews, os.path.splitext(os.path.basename(path))[0] + '.png')
            save_preview(mean, out)
            print(f"    preview: {out}")


def main():
    ap = argparse.ArgumentParser(description="Find finished encodes with the @FractumSeraph text burned in.")
    ap.add_argument('--check', nargs='+', metavar='FILE',
                    help="Score these files and stop (no config.py or database needed).")
    ap.add_argument('--match', default='', help="Only files whose path contains this text, e.g. x264-OFT.")
    ap.add_argument('--all', action='store_true',
                    help="Also look at jobs that were encoded in chunks (they cannot have the text).")
    ap.add_argument('--previews', default='watermark_previews',
                    help="Folder for pictures of the averaged corner of WATERMARKED and UNSURE files "
                         "(default: watermark_previews; '' for none).")
    ap.add_argument('--cache', default='watermark_scan.json',
                    help="Where results are kept between runs (default: watermark_scan.json).")
    ap.add_argument('--csv', default='watermarked.csv', help="List of WATERMARKED and UNSURE files.")
    ap.add_argument('--jobs', type=int, default=2, help="Files examined at once (default 2).")
    ap.add_argument('--requeue', action='store_true',
                    help="Re-encode the WATERMARKED ones: the running manager deletes the output and queues the job.")
    ap.add_argument('--limit', type=int, default=0, help="With --requeue: at most this many (0 = all).")
    ap.add_argument('--manager-url', default='', help="Where the manager listens (default: http://127.0.0.1:<SERVER_PORT>).")
    args = ap.parse_args()

    try:
        os.nice(10)            # do not slow the manager down
    except (AttributeError, OSError):
        pass

    if args.check:
        check_files(args.check, args.previews)
        return

    sys.path.append(os.getcwd())
    try:
        import config
    except ImportError:
        print("[!] config.py not found. Run this from the same folder as the manager (or use --check FILE).")
        sys.exit(1)
    root = os.path.abspath(getattr(config, 'COMPLETED_DIRECTORY', './completed_media'))
    if not os.path.isdir(root):
        print(f"[!] COMPLETED_DIRECTORY '{root}' not found.")
        sys.exit(1)
    jobs = load_jobs(config)

    files, chunked, no_job = [], 0, 0
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d != '_replaced']     # old outputs set aside by the manager
        for name in names:
            if not name.lower().endswith('.mp4'):
                continue
            path = os.path.join(folder, name)
            rel = os.path.relpath(path, root).replace(os.sep, '/')
            if args.match and args.match.lower() not in rel.lower():
                continue
            job = jobs.get(rel)
            if job is None:
                no_job += 1
            elif job[2].startswith('(chunked') and not args.all:
                chunked += 1
                continue
            files.append((rel, path))
    files.sort()

    try:
        with open(args.cache) as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}

    def stamp(path):
        st = os.stat(path)
        return [st.st_size, int(st.st_mtime)]

    todo = [(rel, path) for rel, path in files
            if (cache.get(rel) or {}).get('stamp') != stamp(path) or (cache.get(rel) or {}).get('v') != CACHE_VERSION]
    print(f"[*] {len(files)} file(s) to judge under {root} ({chunked} chunked job(s) skipped, "
          f"{len(files) - len(todo)} already examined in {args.cache}).")

    def work(item):
        rel, path = item
        try:
            st = stamp(path)
            res, mean = scan_file(path)
        except Exception as e:                      # one odd file must not end the run
            return rel, None, None, None, str(e)
        return rel, st, res, mean, ''

    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        for rel, st, res, mean, err in pool.map(work, todo):
            done += 1
            if st is not None:
                cache[rel] = {'stamp': st, 'result': res, 'v': CACHE_VERSION,
                              'mean': pack_mean(mean) if mean is not None else None}
                v = verdict(res)
                if args.previews and mean is not None and v in ('watermarked', 'unsure'):
                    save_preview(mean, os.path.join(args.previews, v, rel.replace('/', '__')[:-4] + '.png'))
            if done % 25 == 0 or done == len(todo):
                print(f"    ... {done}/{len(todo)}", flush=True)
                with open(args.cache + '.tmp', 'w') as f:
                    json.dump(cache, f)
                os.replace(args.cache + '.tmp', args.cache)

    rows = []
    for rel, _path in files:
        entry = cache.get(rel)
        if not entry:
            continue
        job = jobs.get(rel) or ('', '', '', '', 0.0)
        rows.append((verdict(entry['result']), rel, job, entry['result']))
    counts = collections.Counter(r[0] for r in rows)
    marked = [r for r in rows if r[0] == 'watermarked']
    unsure = [r for r in rows if r[0] == 'unsure']

    print(f"\nWATERMARKED: {counts['watermarked']}   UNSURE: {counts['unsure']}   "
          f"clean: {counts['clean']}   unreadable: {counts['unreadable']}")
    hours = sum(r[2][4] for r in marked) / 3600.0
    if marked:
        print(f"The WATERMARKED files are {hours:.0f} hours of video to encode again.\n")
        by = collections.Counter((_machine(r[2][2]) or '(no job)', r[2][3] or '?', r[3].get('font', '?'))
                                 for r in marked)
        print("  By machine, worker version and font of the text:")
        for (machine, version, font), n in sorted(by.items(), key=lambda kv: -kv[1]):
            print(f"    {n:5d}  {machine}  (worker {version}, {font})")
    for title, group in (("WATERMARKED", marked), ("UNSURE (look at the preview picture)", unsure)):
        if group:
            print(f"\n{title}:")
            for _v, rel, job, res in group[:40]:
                print(f"  - {rel}  [match {res['match']:.2f}, strength {res['strength']:.1f}]")
            if len(group) > 40:
                print(f"  ... and {len(group) - 40} more (all of them are in {args.csv})")
    if args.csv and (marked or unsure):
        with open(args.csv, 'w') as f:
            f.write("verdict,match,strength,mirror,frames,font,worker,worker_version,job_status,minutes,file\n")
            for v, rel, job, res in marked + unsure:
                f.write(f"{v},{res['match']},{res['strength']},{res['decoy']},{res.get('frames', 0)},"
                        f"{res.get('font', '')},\"{job[2]}\",{job[3]},{job[1]},{job[4] / 60:.0f},\"{rel}\"\n")
        print(f"\n[*] List written to {args.csv}" + (f", pictures to {args.previews}/" if args.previews else "") + ".")

    if not args.requeue:
        if marked:
            print("\nNothing was changed. Run again with --requeue (and --limit N) to re-encode the WATERMARKED ones.")
        return

    targets = [r for r in marked if r[2][0] and r[2][1] == 'completed']
    targets.sort(key=lambda r: (_version_key(r[2][3]), r[1]))     # the oldest worker versions first
    if args.limit > 0:
        targets = targets[:args.limit]
    if not targets:
        print("\nNothing to re-queue (only completed jobs with a file are re-queued).")
        return
    url = args.manager_url or f"http://127.0.0.1:{getattr(config, 'SERVER_PORT', 5000)}"
    user, password = getattr(config, 'ADMIN_USER', 'admin'), getattr(config, 'ADMIN_PASS', '')
    print(f"\n[*] Re-queueing {len(targets)} job(s) through the manager at {url} ...")
    ok = 0
    for _v, rel, job, _res in targets:
        err = requeue(url, user, password, job[0])
        if err:
            print(f"  [!] {job[0]}: {err}")
            if 'refused' in err.lower() or '401' in err:
                print("      Stopping: the manager could not be reached or did not accept the admin login.")
                break
        else:
            ok += 1
            print(f"  [+] {job[0]}")
    print(f"[*] Re-queued {ok} of {len(targets)}.")


if __name__ == '__main__':
    main()
