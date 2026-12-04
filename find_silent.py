#!/usr/bin/env python3
"""
Find (and optionally re-queue) finished encodes that have no audio track, or
more than one video track (the worker-3.0.26 defect: the video was muxed twice
instead of video + audio, so the file plays silently). Such files were accepted
before the manager's upload check looked for them.

Run from the same directory as config.py (like the other utility scripts):

    python3 find_silent.py              # detect + report only (safe)
    python3 find_silent.py --requeue    # also re-encode the defective ones

Detection: every .mp4 under COMPLETED_DIRECTORY is read with ffprobe. A file
is DEFECTIVE when it has more than one video track, or when it has no audio
track and the job's stored source information says the source has one. A file
with no audio whose source is not known to have audio (a silent film, or a job
from before that information was stored) is listed separately as UNKNOWN and is
only re-queued with --include-unknown.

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
import urllib.error
import urllib.request
from urllib.parse import quote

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


def probe_streams(path):
    """(video_tracks, audio_tracks) of a file, or None when ffprobe fails.
    Cover art (an attached picture) is not counted as a video track."""
    cmd = ['ffprobe', '-v', 'error', '-show_entries',
           'stream=codec_type:stream_disposition=attached_pic', '-of', 'json', path]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        streams = json.loads(res.stdout or '{}').get('streams')
        if res.returncode != 0 or streams is None:
            return None
    except Exception:
        return None
    video = sum(1 for s in streams if s.get('codec_type') == 'video'
                and not (s.get('disposition') or {}).get('attached_pic'))
    audio = sum(1 for s in streams if s.get('codec_type') == 'audio')
    return video, audio


def load_jobs():
    """{output path relative to COMPLETED_DIRECTORY: (job id, status, source has audio)}.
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
        for job_id, status, meta in conn.execute(
                "SELECT id, status, stream_meta FROM jobs WHERE id NOT GLOB 'HISTORY_[0-9]*'"):
            has_audio = None
            try:
                if meta:
                    has_audio = json.loads(meta).get('audio_index') is not None
            except (ValueError, AttributeError):
                pass
            jobs[os.path.splitext(job_id)[0] + '.mp4'] = (job_id, status, has_audio)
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
    ap = argparse.ArgumentParser(description="Find finished encodes with no audio or a doubled video track.")
    ap.add_argument('--requeue', action='store_true',
                    help="Re-encode the DEFECTIVE ones: the running manager deletes the output and queues the job.")
    ap.add_argument('--include-unknown', action='store_true',
                    help="With --requeue: also re-encode silent files whose source is not known to have audio.")
    ap.add_argument('--manager-url', default=f"http://127.0.0.1:{SERVER_PORT}",
                    help="Where the manager listens on this machine (default: http://127.0.0.1:<SERVER_PORT>).")
    args = ap.parse_args()

    root = os.path.abspath(COMPLETED_DIRECTORY)
    if not os.path.isdir(root):
        print(f"[!] COMPLETED_DIRECTORY '{root}' not found.")
        sys.exit(1)
    jobs = load_jobs()

    files = []
    for folder, _dirs, names in os.walk(root):
        files += [os.path.join(folder, n) for n in names if n.lower().endswith('.mp4')]
    files.sort()
    print(f"[*] Checking {len(files)} file(s) under {root} ...\n")

    defective, unknown, unreadable, no_job = [], [], [], 0
    for n, path in enumerate(files, 1):
        if n % 250 == 0:
            print(f"    ... {n}/{len(files)}", flush=True)
        rel = os.path.relpath(path, root).replace(os.sep, '/')
        job_id, status, src_audio = jobs.get(rel, (None, None, None))
        if job_id is None:
            no_job += 1
        res = probe_streams(path)
        if res is None:
            unreadable.append(rel)
            continue
        video, audio = res
        if video > 1:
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
    show("UNKNOWN (silent, source not known to have audio)", unknown)
    if unreadable:
        print(f"UNREADABLE by ffprobe (not judged): {len(unreadable)}")
        for rel in unreadable:
            print(f"  - {rel}")
        print()
    print(f"Checked {len(files)} file(s); {no_job} have no job in the database.")

    if not args.requeue:
        if defective or unknown:
            print("\nNothing was changed. Run again with --requeue to re-encode the DEFECTIVE ones.")
        return

    targets = defective + (unknown if args.include_unknown else [])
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
