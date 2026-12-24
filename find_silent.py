#!/usr/bin/env python3
"""
Find (and optionally re-queue) finished encodes with a defect that the
manager's upload check did not catch at the time:

  - no audio track, or more than one video track (the worker-3.0.26 defect:
    the video was muxed twice instead of video + audio, so it plays silently);
  - a file that runs longer than its source (before worker 3.21.0 a whole-file
    encode that was stopped and resumed could be joined with a frozen picture
    and silence at the join);
  - picture and sound of different length (a video chunk that came out short,
    but also a source whose sound simply outlasts its picture). Listed
    separately as LENGTH MISMATCH, to be checked by hand;
  - no subtitles although the source has text subtitles (lost by a resumed
    encode before 3.21.0, or dropped after a muxer error). Listed separately;
  - subtitle lines at the wrong time: before worker 3.23.0, two lines of one
    track more than about 36 minutes apart (usual in a "forced" track) made
    FFmpeg move every later line of that track to just after the earlier one.
    Listed as SUBTITLE TIMING, with the track and the time it goes wrong.

Run from the same directory as config.py (like the other utility scripts):

    python3 find_silent.py              # detect + report only (safe)
    python3 find_silent.py --requeue    # also re-encode the defective ones

Detection: every .mp4 under COMPLETED_DIRECTORY is read with ffprobe. A file
is DEFECTIVE when it has no picture, more than one video track, no audio
track although the job's stored source information says the source has one,
or when it is more than 3 seconds longer than its source. A file with no audio whose
source is not known to have audio (a silent film, or a job from before that
information was stored) is listed separately as UNKNOWN and is only re-queued
with --include-unknown. Files without subtitles are listed as SUBTITLES MISSING
(--include-subtitles, which also covers SUBTITLE TIMING), files whose picture
and sound differ by more than 3 seconds as LENGTH MISMATCH (--include-mismatch).

Only files that are present are checked. Outputs that were moved off the
server are not looked at.

--requeue asks the RUNNING manager to do it (the admin panel's "retry and
delete the output" action), so it is safe in RAM mode: the defective file is
deleted and the job goes back to the queue. Nothing is changed without it.
"""
import argparse
import base64
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urljoin

sys.path.append(os.getcwd())
try:
    import config
except ImportError:
    print("[!] config.py not found. Run this from the same folder as the manager.")
    sys.exit(1)

DB_FILE             = getattr(config, 'DB_FILE', 'encoding_jobs.db')
DB_MODE             = getattr(config, 'DB_MODE', 'disk')
COMPLETED_DIRECTORY = getattr(config, 'COMPLETED_DIRECTORY', './completed_media')
SERVER_PORT         = getattr(config, 'SERVER_PORT', 5000)
ADMIN_USER          = getattr(config, 'ADMIN_USER', 'admin')
ADMIN_PASS          = getattr(config, 'ADMIN_PASS', '')
SOURCE_DIRECTORY    = getattr(config, 'SOURCE_DIRECTORY', './source_media')
REMOTE_SOURCE_URL   = getattr(config, 'REMOTE_SOURCE_URL', '')
WORKER_SECRET       = getattr(config, 'WORKER_SECRET', '')

TEXT_SUBTITLES = ('subrip', 'ass', 'webvtt', 'mov_text', 'text', 'srt', 'ssa')    # as in the manager


def source_has_text_subtitles(job_id, source_type, source_url):
    """Ask the source itself whether it has text subtitles: True, False, or
    None when it cannot be read. For jobs whose layout the manager never
    stored (it stores one only for sources it probed itself)."""
    cmd = ['ffprobe', '-v', 'error']
    if source_type == 'remote':
        base = source_url or REMOTE_SOURCE_URL
        if not base:
            return None
        src = urljoin(base, quote(job_id))
        if WORKER_SECRET:
            cmd += ['-headers', f'X-Worker-Token: {WORKER_SECRET}\r\n']
    else:
        src = os.path.join(SOURCE_DIRECTORY, job_id.replace('/', os.sep))
        if not os.path.isfile(src):
            return None
    cmd += ['-select_streams', 's', '-show_entries', 'stream=codec_name', '-of', 'json', src]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        streams = json.loads(res.stdout or '{}').get('streams')
        if res.returncode != 0 or streams is None:
            return None
    except Exception:
        return None
    return any(str(st.get('codec_name') or '').lower() in TEXT_SUBTITLES for st in streams)


def probe_streams(path):
    """(video tracks, audio tracks, subtitle tracks, video seconds, audio
    seconds) of a file, or None when ffprobe fails. A length is 0.0 when the
    file does not state it. Cover art (an attached picture) is not counted as
    a video track."""
    cmd = ['ffprobe', '-v', 'error', '-show_entries',
           'stream=codec_type,duration:stream_disposition=attached_pic', '-of', 'json', path]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        streams = json.loads(res.stdout or '{}').get('streams')
        if res.returncode != 0 or streams is None:
            return None
    except Exception:
        return None
    def _len(kind):
        best = 0.0
        for s in streams:
            if s.get('codec_type') == kind and not (s.get('disposition') or {}).get('attached_pic'):
                try:
                    best = max(best, float(s.get('duration') or 0))
                except (TypeError, ValueError):
                    pass
        return best
    video = sum(1 for s in streams if s.get('codec_type') == 'video'
                and not (s.get('disposition') or {}).get('attached_pic'))
    audio = sum(1 for s in streams if s.get('codec_type') == 'audio')
    subs = sum(1 for s in streams if s.get('codec_type') == 'subtitle')
    return video, audio, subs, _len('video'), _len('audio')


def subtitle_timing_problems(path):
    """[(subtitle track number from 1, seconds where it goes wrong, lines
    affected)] for tracks whose lines were pushed together by the muxer: a
    line that starts one tick after the sample before it. That is what FFmpeg
    writes when the real gap did not fit ("Packet duration ... out of range").
    Only a line that follows the empty sample ending the line before it counts:
    a line one tick after another line of text is two lines the source shows
    at the same moment (or the same line twice), which is how the source is
    and comes back in every re-encode. Empty when the file is fine or unreadable."""
    cmd = ['ffprobe', '-v', 'error', '-select_streams', 's',
           '-show_entries', 'packet=stream_index,pts_time,size', '-of', 'csv=p=0', path]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except Exception:
        return []
    last, bad, order = {}, {}, []
    for line in res.stdout.splitlines():
        parts = line.split(',')
        if len(parts) < 3:
            continue
        try:
            idx, pts, size = int(parts[0]), float(parts[1]), int(parts[2])
        except ValueError:
            continue
        if idx not in order:
            order.append(idx)
        prev, prev_size = last.get(idx, (None, 0))
        # size > 2: a line of text (a 2-byte sample only ends the line before it).
        if (prev is not None and size > 2 and prev_size <= 2
                and 0 < pts - prev < 0.000015):                     # 1.5 ticks of the coarsest tick used
            first, count = bad.get(idx, (pts, 0))
            bad[idx] = (first, count + 1)
        last[idx] = (pts, size)
    return [(order.index(idx) + 1, first, count) for idx, (first, count) in sorted(bad.items())]


def subtitle_line_counts(path):
    """Lines of text in each subtitle track of a file, in track order."""
    cmd = ['ffprobe', '-v', 'error', '-select_streams', 's',
           '-show_entries', 'packet=stream_index,size', '-of', 'csv=p=0', path]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except Exception:
        return []
    counts = {}
    for line in res.stdout.splitlines():
        parts = line.split(',')
        try:
            idx, size = int(parts[0]), int(parts[1])
        except (ValueError, IndexError):
            continue
        counts[idx] = counts.get(idx, 0) + (1 if size > 2 else 0)
    return [counts[k] for k in sorted(counts)]


def load_jobs():
    """{output path relative to COMPLETED_DIRECTORY: (job id, status, source has
    audio, source has text subtitles, source seconds, source type, source
    URL)}; None where not known.
    Reads the live database read-only (the RAM copy when the manager uses one)."""
    path = os.path.abspath(DB_FILE)
    ram = os.path.join('/dev/shm', os.path.basename(DB_FILE))
    if DB_MODE == 'ram' and os.path.isfile(ram):
        path = ram
    if not os.path.isfile(path):
        print(f"[!] Database '{path}' not found.")
        sys.exit(1)
    conn = sqlite3.connect('file:' + quote(path) + '?mode=ro', uri=True, timeout=60)
    jobs = {}
    try:
        for job_id, status, meta, src_dur, src_type, src_url in conn.execute(
                "SELECT id, status, stream_meta, source_duration_sec, source_type, source_url FROM jobs "
                "WHERE id NOT GLOB 'HISTORY_[0-9]*'"):
            has_audio = has_subs = None
            try:
                if meta:
                    m = json.loads(meta)
                    has_audio = m.get('audio_index') is not None
                    has_subs = bool(m.get('subtitle_indices'))
            except (ValueError, AttributeError):
                pass
            try:
                src_dur = float(src_dur or 0) or None
            except (TypeError, ValueError):
                src_dur = None
            jobs[os.path.splitext(job_id)[0] + '.mp4'] = (job_id, status, has_audio, has_subs, src_dur,
                                                          src_type, src_url)
    finally:
        conn.close()
    return jobs


def requeue(manager_url, job_id):
    """Ask the running manager to delete the output and queue the job again.
    Returns '' on success, otherwise the reason."""
    url = manager_url.rstrip('/') + '/api/admin_action'
    req = urllib.request.Request(url, data=json.dumps({"job_id": job_id, "action": "retry_purge"}).encode(),
                                 method='POST')
    req.add_header('Content-Type', 'application/json')
    req.add_header('Origin', manager_url.rstrip('/'))      # the manager's same-origin check
    req.add_header('Authorization', 'Basic ' + base64.b64encode(f"{ADMIN_USER}:{ADMIN_PASS}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return '' if resp.status == 200 else f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code} {e.read()[:120].decode('utf-8', 'replace')}"
    except Exception as e:
        return str(e)


def main():
    ap = argparse.ArgumentParser(description="Find finished encodes with a defect the upload check did not catch at the time.")
    ap.add_argument('--requeue', action='store_true',
                    help="Re-encode the DEFECTIVE ones: the running manager deletes the output and queues the job.")
    ap.add_argument('--include-subtitles', action='store_true',
                    help="With --requeue: also re-encode files that have no subtitles although the source has, "
                         "and files with subtitle lines at the wrong time.")
    ap.add_argument('--include-mismatch', action='store_true',
                    help="With --requeue: also re-encode files whose picture and sound differ in length.")
    ap.add_argument('--include-unknown', action='store_true',
                    help="With --requeue: also re-encode silent files whose source is not known to have audio.")
    ap.add_argument('--match', default='',
                    help="Only files whose path contains this text (case ignored); several texts "
                         "separated by | check the files that contain any of them. Each checked "
                         "file is then listed with what was found in it, faulty or not.")
    ap.add_argument('--no-source-check', action='store_true',
                    help="Do not read a source to learn whether it has subtitles when the manager "
                         "stored no layout for the job (the check is then quicker and judges fewer files).")
    ap.add_argument('--manager-url', default=f"http://127.0.0.1:{SERVER_PORT}",
                    help="Where the manager listens on this machine (default: http://127.0.0.1:<SERVER_PORT>).")
    args = ap.parse_args()

    root = os.path.abspath(COMPLETED_DIRECTORY)
    if not os.path.isdir(root):
        print(f"[!] COMPLETED_DIRECTORY '{root}' not found.")
        sys.exit(1)
    jobs = load_jobs()

    files = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d != '_replaced']     # old outputs set aside by the manager
        files += [os.path.join(folder, n) for n in names if n.lower().endswith('.mp4')]
    files.sort()
    wanted = [w.strip().lower() for w in args.match.split('|') if w.strip()]
    if wanted:
        files = [f for f in files
                 if any(w in os.path.relpath(f, root).replace(os.sep, '/').lower() for w in wanted)]
    print(f"[*] Checking {len(files)} file(s) under {root} ...\n")

    defective, unknown, nosubs, subtime, mismatch, unreadable, no_job = [], [], [], [], [], [], 0
    asked = unanswered = 0
    for n, path in enumerate(files, 1):
        if n % 250 == 0:
            print(f"    ... {n}/{len(files)}", flush=True)
        rel = os.path.relpath(path, root).replace(os.sep, '/')
        job_id, status, src_audio, src_subs, src_dur, src_type, src_url = jobs.get(rel, (None,) * 7)
        if job_id is None:
            no_job += 1
        res = probe_streams(path)
        if res is None:
            unreadable.append(rel)
            continue
        video, audio, subs, vdur, adur = res
        if wanted:
            lines = subtitle_line_counts(path) if subs else []
            print(f"  = {rel}: picture {vdur:.0f}s, sound {adur:.0f}s, "
                  + (f"{subs} subtitle track(s) with {', '.join(str(c) for c in lines) or '?'} line(s)"
                     if subs else "no subtitles")
                  + f", written {time.strftime('%Y-%m-%d %H:%M', time.localtime(os.path.getmtime(path)))}")
        if subs == 0 and src_subs is None and job_id and not args.no_source_check:
            # The manager stored no layout for this job (a whole-file job a
            # worker probed for itself), so nothing says whether the missing
            # subtitles are a fault. Ask the source.
            asked += 1
            src_subs = source_has_text_subtitles(job_id, src_type, src_url)
            if src_subs is None:
                unanswered += 1
        if subs == 0 and src_subs:
            nosubs.append((rel, job_id, status, "no subtitles (the source has text subtitles)"))
        elif subs:
            for track, at, count in subtitle_timing_problems(path):
                subtime.append((rel, job_id, status,
                                f"subtitle track {track}: {count} line(s) after "
                                f"{int(at // 3600)}:{int(at % 3600 // 60):02d}:{int(at % 60):02d} are at the wrong time"))
        if video == 0 or (video == 1 and vdur <= 0 and adur > 0):
            defective.append((rel, job_id, status, "no picture (no video track, or an empty one)"))
        elif video == 1 and src_dur and max(vdur, adur) > src_dur + 3.0:
            defective.append((rel, job_id, status,
                              f"{max(vdur, adur) - src_dur:.0f}s longer than its source "
                              "(a stretched join in a resumed encode)"))
        elif video == 1 and audio and vdur > 0 and adur > 0 and abs(vdur - adur) > 3.0:
            src = f", source {src_dur:.0f}s" if src_dur else ""
            mismatch.append((rel, job_id, status, f"picture {vdur:.0f}s, sound {adur:.0f}s{src}"))
        elif video > 1:
            defective.append((rel, job_id, status, f"{video} video tracks, {audio} audio"))
        elif audio == 0 and src_audio:
            defective.append((rel, job_id, status, "no audio track (the source has one)"))
        elif audio == 0:
            why = "the source has none" if src_audio is False else "source audio not known"
            unknown.append((rel, job_id, status, f"no audio track ({why})"))

    def show(title, rows):
        print(f"{title}: {len(rows)}")
        for rel, job_id, status, why in rows:
            note = "" if job_id else "  [no job in the database]"
            if job_id and status != 'completed':
                note = f"  [job is '{status}']"
            print(f"  - {rel}: {why}{note}")
        print()

    show("DEFECTIVE", defective)
    show("SUBTITLES MISSING", nosubs)
    show("SUBTITLE TIMING (lines of a track moved to the wrong time)", subtime)
    show("LENGTH MISMATCH (picture and sound differ; check one by hand before re-encoding)", mismatch)
    show("UNKNOWN (silent, source not known to have audio)", unknown)
    if unreadable:
        print(f"UNREADABLE by ffprobe (not judged): {len(unreadable)}")
        for rel in unreadable:
            print(f"  - {rel}")
        print()
    if asked:
        print(f"{asked} file(s) without subtitles had no stored source layout; their sources were "
              f"asked ({unanswered} could not be read, so those are not judged).")
    print(f"Checked {len(files)} file(s); {no_job} have no job in the database.")

    if not args.requeue:
        if defective or unknown or nosubs or subtime or mismatch:
            print("\nNothing was changed. Run again with --requeue to re-encode the DEFECTIVE ones.")
        return

    targets = (defective + (unknown if args.include_unknown else [])
               + (nosubs + subtime if args.include_subtitles else [])
               + (mismatch if args.include_mismatch else []))
    targets = list({t[1]: t for t in targets}.values())      # a file can be in two lists
    targets = [t for t in targets if t[1] and t[2] == 'completed']
    if not targets:
        print("\nNothing to re-queue (only completed jobs with a file are re-queued).")
        return
    print(f"\n[*] Re-queueing {len(targets)} job(s) through the manager at {args.manager_url} ...")
    done = 0
    for rel, job_id, _status, _why in targets:
        err = requeue(args.manager_url, job_id)
        if err:
            print(f"  [!] {job_id}: {err}")
            if 'refused' in err.lower() or '401' in err:
                print("      Stopping: the manager could not be reached or did not accept the admin login.")
                break
        else:
            done += 1
            print(f"  [+] {job_id}")
    print(f"[*] Re-queued {done} of {len(targets)}.")


if __name__ == '__main__':
    main()
