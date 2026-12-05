#!/usr/bin/env python3
"""
Put every job of one series (or folder) back in the queue so it is encoded
again.

Run from the same directory as config.py:

    python3 reset_series.py "Breaking Bad"        # shows the matches, asks, resets
    python3 reset_series.py "Breaking Bad" --yes  # no question
    python3 reset_series.py "Breaking Bad" --list # only show the matches

The name is matched as plain text anywhere in the job's path, ignoring case
(no wildcards: "_" and "%" mean themselves). Archived history rows are never
touched.

The reset goes through the RUNNING manager (the admin panel's "retry" action),
so it is safe in RAM mode, where the live database is not the file on disk and
a direct edit of that file would be overwritten within a minute. Only when the
manager is not running, and only in disk mode, is the database file edited
directly.
"""
import argparse
import base64
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime
from urllib.parse import quote

# Ensure we can find config.py in the current directory
sys.path.append(os.getcwd())

try:
    import config
except ImportError:
    print("[!] Error: 'config.py' not found.")
    print("    Please run this script from the same folder as your manager and config.py.")
    sys.exit(1)

DB_FILE     = getattr(config, 'DB_FILE', 'encoding_jobs.db')
DB_MODE     = getattr(config, 'DB_MODE', 'disk')
SERVER_PORT = getattr(config, 'SERVER_PORT', 5000)
ADMIN_USER  = getattr(config, 'ADMIN_USER', 'admin')
ADMIN_PASS  = getattr(config, 'ADMIN_PASS', '')


def live_db_path():
    """The database the manager is using: the RAM copy in RAM mode."""
    ram = os.path.join('/dev/shm', os.path.basename(DB_FILE))
    if DB_MODE == 'ram' and os.path.isfile(ram):
        return ram
    return os.path.abspath(DB_FILE)


def find_jobs(term):
    """Jobs whose id contains term (plain text, any case), without history rows."""
    path = live_db_path()
    if not os.path.isfile(path):
        print(f"[!] Error: Database file '{path}' not found.")
        sys.exit(1)
    conn = sqlite3.connect('file:' + quote(path) + '?mode=ro', uri=True, timeout=60)
    try:
        rows = conn.execute("SELECT id, status FROM jobs ORDER BY id").fetchall()
    finally:
        conn.close()
    needle = term.lower()
    return [(job_id, status) for job_id, status in rows
            if needle in job_id.lower() and not _is_history(job_id)]


def _is_history(job_id):
    """Archived rows are named HISTORY_<unix time>_<old id>."""
    if not job_id.startswith('HISTORY_'):
        return False
    return job_id[8:9].isdigit()


def manager_retry(manager_url, job_id):
    """Ask the running manager to queue the job again. '' on success, else the reason."""
    url = manager_url.rstrip('/') + '/api/admin_action'
    req = urllib.request.Request(url, data=json.dumps({"job_id": job_id, "action": "retry"}).encode(),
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
        return f"unreachable ({e})"


def manager_running(manager_url):
    try:
        with urllib.request.urlopen(manager_url.rstrip('/') + '/api/ping', timeout=10) as resp:
            return resp.status == 200
    except Exception:
        return False


def reset_in_file(job_ids):
    """Disk mode with the manager stopped: edit the database file directly,
    the same way the admin 'retry' action does."""
    conn = sqlite3.connect(os.path.abspath(DB_FILE), timeout=60)
    try:
        for job_id in job_ids:
            try:
                conn.execute("DELETE FROM chunks WHERE job_id = ?", (job_id,))
            except sqlite3.OperationalError:
                pass  # pre-chunking database: no chunks table yet
            try:
                conn.execute("UPDATE jobs SET status='queued', progress=0, worker_id=NULL, fail_count=0, "
                             "chunked=0, chunkable=NULL, started_at=NULL, warnings=NULL, last_updated=? WHERE id=?",
                             (datetime.now(), job_id))
            except sqlite3.OperationalError:
                conn.execute("UPDATE jobs SET status='queued', progress=0, worker_id=NULL, "
                             "started_at=NULL, last_updated=? WHERE id=?", (datetime.now(), job_id))
        conn.commit()
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser(description="Queue every job of one series or folder again.")
    ap.add_argument('name', help="Text contained in the series or folder name (at least 3 characters).")
    ap.add_argument('--yes', action='store_true', help="Do not ask before resetting.")
    ap.add_argument('--list', action='store_true', help="Only show the matching jobs.")
    ap.add_argument('--manager-url', default=f"http://127.0.0.1:{SERVER_PORT}",
                    help="Where the manager listens on this machine (default: http://127.0.0.1:<SERVER_PORT>).")
    args = ap.parse_args()

    print("==================================================")
    print(" FRACTUM SERIES RESET TOOL")
    print("==================================================")
    term = args.name.strip()
    if len(term) < 3:
        print("[!] Give at least 3 characters of the series or folder name. An empty or very short "
              "name would match (and reset) almost every job.")
        sys.exit(1)

    matches = find_jobs(term)
    if not matches:
        print(f"[-] No jobs found containing '{term}'.")
        return
    by_status = {}
    for _job_id, status in matches:
        by_status[status] = by_status.get(status, 0) + 1
    print(f"[*] {len(matches)} job(s) contain '{term}': "
          + ", ".join(f"{n} {s}" for s, n in sorted(by_status.items())))
    for job_id, status in matches[:15]:
        print(f"    {status:<12} {job_id}")
    if len(matches) > 15:
        print(f"    ... and {len(matches) - 15} more")
    if args.list:
        return

    if not args.yes:
        answer = input(f"Queue these {len(matches)} job(s) again? [y/N] ").strip().lower()
        if answer not in ('y', 'yes'):
            print("[-] Nothing was changed.")
            return

    if manager_running(args.manager_url):
        done = 0
        for job_id, _status in matches:
            err = manager_retry(args.manager_url, job_id)
            if err:
                print(f"  [!] {job_id}: {err}")
                if '401' in err or 'unreachable' in err:
                    print("      Stopping: the manager did not accept the admin login or went away.")
                    break
            else:
                done += 1
        print(f"[+] {done} of {len(matches)} job(s) were put back in the queue by the manager.")
        return

    if DB_MODE == 'ram':
        print(f"[!] The manager does not answer at {args.manager_url}, and this server uses RAM mode, "
              "where editing the database file directly does not work (the manager loads or overwrites "
              "it). Start the manager and run this again, or pass --manager-url.")
        sys.exit(1)
    reset_in_file([job_id for job_id, _status in matches])
    print(f"[+] The manager is not running; {len(matches)} job(s) were reset in {DB_FILE}.")


if __name__ == "__main__":
    main()
