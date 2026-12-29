#!/usr/bin/env python3
"""
Compare the encodes that were set aside (admin action "requeue_back", which
moves the old output to replaced_media/) with the new encodes that took their
place: are the new files smaller, and do they look as good?

    python3 compare_replaced.py                 # sizes of all pairs, quality of 12
    python3 compare_replaced.py --quality 0     # sizes only (a minute or two)
    python3 compare_replaced.py --match TEXT    # only films whose path contains TEXT

Report only: nothing is changed, moved or deleted.

Sizes: every file under the replaced folder is paired with the file of the same
name under COMPLETED_DIRECTORY. A pair counts once the new file is there.

Quality: for a sample of the pairs, three six-second pieces of the film (at
20 %, 50 % and 80 %) are compared with the same pieces of the SOURCE: the old
encode and the new encode are each scaled up to the source's size and measured
against it, frame by frame, with SSIM (1.0 = identical to the source). The bottom eighth of the
picture is left out, because the old encodes have text burned in there and
would lose for that alone. The sound is not compared: it is encoded the same
way in both.

The list of pairs is written to replaced_sizes.csv.
"""
import argparse
import csv
import os
import re
import shutil
import statistics
import subprocess
import sys

sys.path.append(os.getcwd())
try:
    import config
except ImportError:
    print("[!] config.py not found. Run this from the same folder as the manager.")
    sys.exit(1)

import find_silent                                                   # job list and source access

COMPLETED_DIRECTORY = getattr(config, 'COMPLETED_DIRECTORY', './completed_media')
REPLACED_DIRECTORY  = getattr(config, 'REPLACED_DIRECTORY', None)
SOURCE_DIRECTORY    = getattr(config, 'SOURCE_DIRECTORY', './source_media')
REMOTE_SOURCE_URL   = getattr(config, 'REMOTE_SOURCE_URL', '')
WORKER_SECRET       = getattr(config, 'WORKER_SECRET', '')

PIECE_SEC = 6
PIECES_AT = (0.2, 0.5, 0.8)
NICE = ['nice', '-n', '10'] if shutil.which('nice') else []


def replaced_dirs(root):
    """The two places the manager moves a replaced output to (see
    _set_aside_output in manager.py)."""
    outside = os.path.abspath(REPLACED_DIRECTORY or os.path.join(os.path.dirname(root), 'replaced_media'))
    return [d for d in (outside, os.path.join(root, '_replaced')) if os.path.isdir(d)]


def seconds(path):
    """Length of a file in seconds (0.0 when it cannot be read)."""
    try:
        res = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                              '-of', 'csv=p=0', path], capture_output=True, text=True, timeout=120)
        return float(res.stdout.strip() or 0)
    except Exception:
        return 0.0


def source_of(job_id, source_type, source_url):
    """(ffmpeg input arguments, path or URL) of a job's source, or None."""
    if source_type == 'remote':
        base = source_url or REMOTE_SOURCE_URL
        if not base:
            return None
        src = find_silent.urljoin(base, find_silent.quote(job_id))
        return (['-headers', f'X-Worker-Token: {WORKER_SECRET}\r\n'] if WORKER_SECRET else []), src
    src = os.path.join(SOURCE_DIRECTORY, job_id.replace('/', os.sep))
    return ([], src) if os.path.isfile(src) else None


def picture_size(in_args, src):
    try:
        res = subprocess.run(['ffprobe', '-v', 'error', *in_args, '-select_streams', 'v:0',
                              '-show_entries', 'stream=width,height', '-of', 'csv=p=0', src],
                             capture_output=True, text=True, timeout=120)
        w, h = res.stdout.strip().split('\n')[0].split(',')[:2]
        return int(w), int(h)
    except Exception:
        return None


SHIFTS = (-2, -1, 0, 1, 2)      # frames; negative = the encode is late


def ssim_piece(old, new, in_args, src, size, at):
    """(SSIM of the old encode, SSIM of the new encode) against the source for
    one piece starting at `at` seconds, or None. Frames are paired by their
    number, not their time (a Matroska source rounds times to milliseconds,
    which would pair every other frame with its neighbour). Each encode is
    tried in step with the source and up to two frames either side, and its
    best figure is kept: an encode whose first frame sits a frame off would
    otherwise be compared with the wrong pictures throughout."""
    w, h = size
    renum = "setpts=N/(25*TB)"
    prep = f"scale={w}:{h}:flags=bicubic,format=yuv420p,crop=iw:ih*7/8:0:0"
    n = len(SHIFTS)
    graph = [f"[2:v]format=yuv420p,crop=iw:ih*7/8:0:0,split={2 * n}" + ''.join(f"[s{i}]" for i in range(2 * n)),
             f"[0:v]{prep},split={n}" + ''.join(f"[o{i}]" for i in range(n)),
             f"[1:v]{prep},split={n}" + ''.join(f"[n{i}]" for i in range(n))]
    maps = []
    for k, tag in enumerate(('o', 'n')):
        for i, shift in enumerate(SHIFTS):
            enc_cut = f"trim=start_frame={-shift}," if shift < 0 else ""
            ref_cut = f"trim=start_frame={shift}," if shift > 0 else ""
            graph.append(f"[{tag}{i}]{enc_cut}{renum}[e{k}{i}]")
            graph.append(f"[s{k * n + i}]{ref_cut}{renum}[f{k}{i}]")
            graph.append(f"[e{k}{i}][f{k}{i}]ssim=shortest=1[r{k}{i}]")
            maps += ['-map', f"[r{k}{i}]", '-f', 'null', '-']
    cmd = NICE + ['ffmpeg', '-hide_banner', '-nostats', '-loglevel', 'info',
                  '-ss', f"{at:.3f}", '-t', str(PIECE_SEC), '-i', old,
                  '-ss', f"{at:.3f}", '-t', str(PIECE_SEC), '-i', new,
                  *in_args, '-ss', f"{at:.3f}", '-t', str(PIECE_SEC), '-i', src,
                  '-filter_complex', ';'.join(graph), '-an', '-sn', *maps]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    except Exception:
        return None
    got = {}
    for m in re.finditer(r'Parsed_ssim_(\d+)[^\n]*?All:([0-9.]+)', res.stderr):
        got[int(m.group(1))] = float(m.group(2))
    if len(got) != 2 * n:
        return None
    vals = [got[k] for k in sorted(got)]       # filters are numbered in graph order: old first, then new
    return max(vals[:n]), max(vals[n:])


def main():
    ap = argparse.ArgumentParser(description="Compare replaced encodes with the new ones (report only).")
    ap.add_argument('--quality', type=int, default=12,
                    help="How many pairs to measure against their sources (default 12, 0 = sizes only).")
    ap.add_argument('--match', default='', help="Only films whose path contains this text (case ignored).")
    ap.add_argument('--csv', default='replaced_sizes.csv', help="Where the list of pairs is written.")
    args = ap.parse_args()

    root = os.path.abspath(COMPLETED_DIRECTORY)
    olds = {}
    for base in replaced_dirs(root):
        for dirpath, _, names in os.walk(base):
            for name in names:
                if name.lower().endswith('.mp4'):
                    full = os.path.join(dirpath, name)
                    olds.setdefault(os.path.relpath(full, base).replace(os.sep, '/'), full)
    if args.match:
        olds = {r: p for r, p in olds.items() if args.match.lower() in r.lower()}
    if not olds:
        print("[*] No replaced encodes found: nothing to compare.")
        return
    pairs, waiting = [], []
    for rel in sorted(olds):
        new = os.path.join(root, rel.replace('/', os.sep))
        (pairs if os.path.isfile(new) and os.path.getsize(new) > 0 else waiting).append(rel)
    print(f"[*] {len(olds)} replaced encode(s): {len(pairs)} have their new encode, {len(waiting)} are still waiting for it.\n")
    if not pairs:
        return

    rows = []
    for n, rel in enumerate(pairs, 1):
        if n % 200 == 0:
            print(f"    ... {n}/{len(pairs)}", flush=True)
        old, new = olds[rel], os.path.join(root, rel.replace('/', os.sep))
        rows.append([rel, os.path.getsize(old), os.path.getsize(new), seconds(old), seconds(new)])
    try:
        with open(args.csv, 'w', newline='') as f:
            w = csv.writer(f)
            w.writerow(['file', 'old_bytes', 'new_bytes', 'old_seconds', 'new_seconds'])
            w.writerows(rows)
    except OSError as e:
        print(f"[!] Could not write {args.csv}: {e}")

    # A pair whose two files differ in length says nothing about the encoder.
    same = [r for r in rows if r[3] > 0 and r[4] > 0 and abs(r[3] - r[4]) <= 5]
    odd = [r for r in rows if r not in same]
    gb = 1024 ** 3
    print("SIZE")
    if same:
        old_b, new_b = sum(r[1] for r in same), sum(r[2] for r in same)
        change = [100.0 * (r[2] - r[1]) / r[1] for r in same if r[1] > 0]
        print(f"  {len(same)} pair(s) of equal length: {old_b / gb:.1f} GB before, {new_b / gb:.1f} GB now "
              f"({100.0 * (new_b - old_b) / old_b:+.1f} %).")
        print(f"  Per film: {statistics.median(change):+.1f} % in the middle; "
              f"{sum(1 for c in change if c < -1)} smaller, {sum(1 for c in change if c > 1)} bigger, "
              f"{sum(1 for c in change if -1 <= c <= 1)} within 1 %.")
        by = sorted(same, key=lambda r: (r[2] - r[1]) / max(r[1], 1))
        for title, part in (("Shrank most", by[:5]), ("Grew most", by[::-1][:5])):
            print(f"  {title}:")
            for r in part:
                print(f"    {100.0 * (r[2] - r[1]) / max(r[1], 1):+6.1f} %  {r[1] / 2**20:7.0f} MB -> {r[2] / 2**20:7.0f} MB  {r[0]}")
    if odd:
        print(f"  {len(odd)} pair(s) are left out of the figures above: the two files differ in length by more than 5 seconds.")
        for r in odd[:20]:
            print(f"    {r[3]:.0f}s -> {r[4]:.0f}s  {r[0]}")
    print(f"  The {len(pairs)} old file(s) that have their new encode take {sum(r[1] for r in rows) / gb:.1f} GB.")

    if args.quality <= 0 or not same:
        return
    jobs = find_silent.load_jobs()
    step = max(1, len(same) // args.quality)
    sample = same[step // 2::step][:args.quality]
    print(f"\nQUALITY (SSIM against the source, 1.0 = identical; {len(sample)} film(s), "
          f"{len(PIECES_AT)} pieces of {PIECE_SEC} s each)", flush=True)
    results = []
    for r in sample:
        rel = r[0]
        job = jobs.get(rel)
        where = source_of(job[0], job[5], job[6]) if job else None
        size = picture_size(*where) if where else None
        if not size:
            print(f"  (source not readable)  {rel}", flush=True)
            continue
        got = [g for g in (ssim_piece(olds[rel], os.path.join(root, rel.replace('/', os.sep)),
                                      where[0], where[1], size, r[4] * at) for at in PIECES_AT) if g]
        if not got:
            print(f"  (could not be measured)  {rel}", flush=True)
            continue
        o, nw = statistics.mean(g[0] for g in got), statistics.mean(g[1] for g in got)
        results.append((o, nw, r))
        print(f"  old {o:.4f}  new {nw:.4f}  ({nw - o:+.4f}; size {100.0 * (r[2] - r[1]) / max(r[1], 1):+.0f} %)  {rel}", flush=True)
    if results:
        o, nw = statistics.mean(x[0] for x in results), statistics.mean(x[1] for x in results)
        better = sum(1 for x in results if x[1] - x[0] > 0.002)
        worse = sum(1 for x in results if x[0] - x[1] > 0.002)
        print(f"\n  Average: old {o:.4f}, new {nw:.4f} ({nw - o:+.4f}). "
              f"New is better in {better}, worse in {worse}, the same (within 0.002) in {len(results) - better - worse}.")


if __name__ == '__main__':
    main()
