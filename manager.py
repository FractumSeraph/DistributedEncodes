import os
import sys
import math
import time
import collections
import signal
import threading
import contextlib
import sqlite3
import subprocess
import json
import re
import shutil
import traceback
import uuid
import secrets
import platform
import gzip
import hashlib
import html as html_lib
from functools import wraps
from datetime import datetime, timedelta
from urllib.parse import quote, urljoin

# [ADDED] Requests for remote scanning
try:
    import requests
except ImportError:
    print("[!] Error: 'requests' module not found. Please run: pip install requests")
    exit(1)

# Flask & Extensions
from flask import Flask, request, jsonify, render_template, send_from_directory, send_file, Response, abort, after_this_request, redirect
from werkzeug.exceptions import HTTPException
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

# ==============================================================================
# CONFIGURATION
# ==============================================================================

# [SECURITY] Minimum Worker Version to accept. 
# Workers older than this will be denied jobs until they auto-update.
MIN_CLIENT_VERSION = "2.5.0"

try:
    from config import (
        SERVER_HOST, SERVER_PORT, SERVER_URL_DISPLAY,
        SOURCE_DIRECTORY, COMPLETED_DIRECTORY, WORKER_TEMPLATE_FILE,
        DB_FILE, VIDEO_EXTENSIONS, 
        ADMIN_USER, ADMIN_PASS
    )
    
    try:
        from config import REPLACED_DIRECTORY
    except ImportError:
        REPLACED_DIRECTORY = None      # see _set_aside_output

    try:
        from config import WORKER_SECRET
    except ImportError:
        print("[!] WARNING: WORKER_SECRET not found. Using unsafe default.")
        WORKER_SECRET = "DefaultInsecureSecret"

    try:
        from config import SECRET_KEY
    except ImportError:
        SECRET_KEY = secrets.token_hex(32)

    try:
        from config import USE_WAL_MODE
    except ImportError:
        USE_WAL_MODE = True
    
    try:
        from config import REMOTE_SOURCE_URL
    except ImportError:
        REMOTE_SOURCE_URL = None

    try:
        from config import DB_MODE
    except ImportError:
        DB_MODE = 'disk'

    # [ADDED] Chunked encoding: split long videos into time-range chunks so
    # multiple workers can encode a single video in parallel.
    try:
        from config import CHUNKED_ENCODING
    except ImportError:
        CHUNKED_ENCODING = True

    try:
        from config import CHUNK_DURATION_SEC
    except ImportError:
        CHUNK_DURATION_SEC = 300

    # The Android app, offered on the dashboard at /dl/android: served from
    # ANDROID_APK_FILE when that file exists here, otherwise a redirect to
    # ANDROID_APK_URL (the latest GitHub release, which the app's own updater
    # also uses).
    try:
        from config import ANDROID_APK_FILE
    except ImportError:
        ANDROID_APK_FILE = "FractumWorker.apk"
    try:
        from config import ANDROID_APK_URL
    except ImportError:
        ANDROID_APK_URL = "https://github.com/FractumSeraph/DistributedEncodes/releases/latest/download/FractumWorker.apk"

    # [SECURITY] When True, worker endpoints require a valid X-Worker-Token
    # (or ?token=). Requests with NO token are rejected, not waved through.
    # Regular workers already send the token, so they are unaffected.
    try:
        from config import REQUIRE_WORKER_TOKEN
    except ImportError:
        REQUIRE_WORKER_TOKEN = True

    # FractumCoin payouts: shared secret for the payout daemon (X-Payout-Token
    # header). None disables the payout API for the daemon entirely — admin
    # Basic auth still works for testing. Rate/cap are ADMIN UI DISPLAY HINTS
    # only; the daemon's own config is authoritative for money movement.
    try:
        from config import PAYOUT_TOKEN
    except ImportError:
        PAYOUT_TOKEN = None
    try:
        from config import PAYOUT_RATE_FRCT_PER_MIN
    except ImportError:
        PAYOUT_RATE_FRCT_PER_MIN = 1.0
    try:
        from config import PAYOUT_AUTO_CAP_FRCT
    except ImportError:
        PAYOUT_AUTO_CAP_FRCT = 250.0

    # Periodic timestamped backups of the job/earnings database, so a
    # corruption or bad disk write doesn't wipe the whole queue.
    try:
        from config import DB_BACKUP_ENABLED
    except ImportError:
        DB_BACKUP_ENABLED = True
    try:
        from config import DB_BACKUP_DIR
    except ImportError:
        DB_BACKUP_DIR = "db_backups"
    try:
        from config import DB_BACKUP_INTERVAL_HOURS
    except ImportError:
        DB_BACKUP_INTERVAL_HOURS = 12
    try:
        from config import DB_BACKUP_RETENTION
    except ImportError:
        DB_BACKUP_RETENTION = 10
    # Besides the newest DB_BACKUP_RETENTION copies: one per hour for this
    # many hours and one per day for this many days (0 = off). With either
    # set, a backup is taken at least hourly.
    try:
        from config import DB_BACKUP_KEEP_HOURLY
    except ImportError:
        DB_BACKUP_KEEP_HOURLY = 12
    try:
        from config import DB_BACKUP_KEEP_DAILY
    except ImportError:
        DB_BACKUP_KEEP_DAILY = 7
    # Refuse to copy a database that looks wiped over a good one (RAM->disk
    # sync, start-up recovery, timestamped backups). Set False in config.py
    # only while deliberately removing most of the jobs table by hand.
    try:
        from config import DB_SHRINK_GUARD
    except ImportError:
        DB_SHRINK_GUARD = True

    # Self-update from git: pull origin/<branch> on a schedule and restart
    # into the new code, so updates don't need a manual login+pull+restart.
    try:
        from config import MANAGER_AUTO_UPDATE
    except ImportError:
        MANAGER_AUTO_UPDATE = False
    try:
        from config import MANAGER_UPDATE_INTERVAL_HOURS
    except ImportError:
        MANAGER_UPDATE_INTERVAL_HOURS = 6
    try:
        from config import MANAGER_UPDATE_BRANCH
    except ImportError:
        MANAGER_UPDATE_BRANCH = "main"
    try:
        from config import MANAGER_RESTART_CMD
    except ImportError:
        MANAGER_RESTART_CMD = None

except ImportError:
    print("[!] Critical Error: config.py not found.")
    exit(1)

# The admin panel can change REMOTE_SOURCE_URL at runtime. That used to live
# only in memory, so every restart (now automatic) silently reverted it.
_RUNTIME_CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'runtime_config.json')
# AUDIO_FROM_CHUNKS: where a chunked job's audio/subtitle track comes from.
#   'off'    one worker downloads the whole source a second time just for the
#            audio (the original behaviour).
#   'on'     every video-chunk worker also saves the untouched source audio for
#            its slice (it is already downloading those bytes); the manager
#            rejoins the slices and encodes the track itself. Halves the source
#            traffic per film. Any doubt about the slices falls back to 'off'
#            behaviour for that job.
#   'verify' both: the separate audio pass still runs and is what goes into the
#            final file; the slices are rejoined as well and the two results
#            compared, with the outcome logged. For checking 'on' on real
#            sources without relying on it.
try:
    from config import AUDIO_FROM_CHUNKS
except Exception:
    AUDIO_FROM_CHUNKS = 'off'

# Optional: a folder holding the ffmpeg/ffprobe to use for building that track
# (e.g. the same static build the workers download). FFmpeg versions differ
# slightly in how they time audio that carries an encoder delay - older ones
# place it a few milliseconds later - so using the workers' version here makes
# the built track identical to a worker's, not merely equivalent.
try:
    from config import AUDIO_FROM_CHUNKS_FFMPEG_DIR
except Exception:
    AUDIO_FROM_CHUNKS_FFMPEG_DIR = None

def _audio_tool(name):
    """ffmpeg/ffprobe for the audio-from-chunks build."""
    if AUDIO_FROM_CHUNKS_FFMPEG_DIR:
        cand = os.path.join(str(AUDIO_FROM_CHUNKS_FFMPEG_DIR), name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return name

def _norm_audio_mode(v):
    v = str(v or '').strip().lower()
    return v if v in ('on', 'verify') else 'off'
AUDIO_FROM_CHUNKS = _norm_audio_mode(AUDIO_FROM_CHUNKS)

try:
    with open(_RUNTIME_CONFIG_FILE) as _f:
        _rc = json.load(_f)
    if isinstance(_rc, dict) and 'REMOTE_SOURCE_URL' in _rc:
        REMOTE_SOURCE_URL = _rc['REMOTE_SOURCE_URL'] or None
        print(f"[*] REMOTE_SOURCE_URL overridden by runtime_config.json: {REMOTE_SOURCE_URL}")
    if isinstance(_rc, dict) and 'AUDIO_FROM_CHUNKS' in _rc:
        AUDIO_FROM_CHUNKS = _norm_audio_mode(_rc['AUDIO_FROM_CHUNKS'])
        print(f"[*] AUDIO_FROM_CHUNKS set by runtime_config.json: {AUDIO_FROM_CHUNKS}")
except FileNotFoundError:
    pass
except Exception as _e:
    print(f"[!] Could not read runtime_config.json: {_e}")

# Sanity clamp: chunks shorter than 60s waste more overhead than they parallelize
try:
    CHUNK_DURATION_SEC = max(60, int(CHUNK_DURATION_SEC))
except (TypeError, ValueError):
    CHUNK_DURATION_SEC = 300

# Self-test mode (MANAGER_SELFTEST=1): the auto-updater starts a copy of a new
# version this way, in a throw-away folder, before it restarts into it. The
# module is imported in full and answers a few requests against an empty
# database, then exits (see _selftest at the bottom). Everything the settings
# could point at outside that folder is redirected here, and no background
# thread is started, so the real database, media and source are never touched.
MANAGER_SELFTEST = os.environ.get('MANAGER_SELFTEST') == '1'
if MANAGER_SELFTEST:
    import tempfile as _tempfile
    # Inside the current folder: the updater runs this in a temporary copy
    # and deletes that whole folder afterwards, whatever happens here.
    _SELFTEST_DIR = _tempfile.mkdtemp(prefix='selftest_data_', dir=os.getcwd())
    DB_MODE = 'disk'
    DB_FILE = os.path.join(_SELFTEST_DIR, 'selftest.db')
    DB_BACKUP_ENABLED = False
    DB_BACKUP_DIR = os.path.join(_SELFTEST_DIR, 'db_backups')
    MANAGER_AUTO_UPDATE = False
    MANAGER_RESTART_CMD = None
    REMOTE_SOURCE_URL = None
    SOURCE_DIRECTORY = os.path.join(_SELFTEST_DIR, 'source_media')
    COMPLETED_DIRECTORY = os.path.join(_SELFTEST_DIR, 'completed_media')
    os.makedirs(SOURCE_DIRECTORY); os.makedirs(COMPLETED_DIRECTORY)

app = Flask(__name__)
app.secret_key = SECRET_KEY

# Security Config
app.config['SESSION_COOKIE_SECURE'] = True    
app.config['SESSION_COOKIE_HTTPONLY'] = True  
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax' 
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024 * 1024 

limiter = Limiter(
    get_remote_address,
    app=app,
    storage_uri="memory://"
)

db_lock = threading.RLock()

def read_lock():
    """Lock context for READ-ONLY DB access. With WAL enabled, SQLite allows
    concurrent readers alongside a writer, so pure reads don't need the global
    write lock — this keeps dashboard/worker polling from serializing behind
    every writer. Falls back to the real lock when WAL is off (network-share
    setups) where concurrent access would otherwise hit 'database is locked'."""
    return contextlib.nullcontext() if USE_WAL_MODE else db_lock

# --- Chunked encoding state ---
CHUNK_STORE_DIR = os.path.abspath("chunk_store")   # uploaded chunk files live here until assembly
CHUNK_STALE_SECONDS = 1800                          # processing chunk with no heartbeat -> pending
CHUNK_MAX_FAILS = 3                                 # chunk failures before whole-job fallback
ASSEMBLING_JOBS = set()                             # job_ids with an assembly thread running
ASSEMBLY_LOCK = threading.Lock()
SPLIT_LOCK = threading.Lock()                       # at most one probe/split at a time

# Cache for outdated worker logs to prevent spamming DB
OUTDATED_LOG_CACHE = {} 

# In-memory cache for banned_workers.txt (refreshed every 60s)
_BANNED_CACHE: set = set()
_BANNED_CACHE_TIME: float = 0.0
_BANNED_CACHE_LOCK = threading.Lock()

# ==============================================================================
# ADVANCED DATABASE HANDLER (RAM/DISK)
# ==============================================================================

# The wipe guard only speaks up when the copy about to be replaced holds at
# least this many jobs and the copy replacing it holds under this share of them.
DB_SHRINK_GUARD_MIN_JOBS = 100
DB_SHRINK_GUARD_RATIO = 0.5

class DatabaseHandler:
    def __init__(self, disk_path, mode):
        self.disk_path = os.path.abspath(disk_path)
        self.mode = mode
        self.active_db_path = self.disk_path
        self._sync_refusals = 0
        self._heal_lock = threading.Lock()
        self._heal_failed_at = 0.0
        self.heals = 0                 # times the RAM copy was reloaded while running
        self.last_sync_ok = 0.0        # time of the last RAM->disk sync that was written
        
        # Determine RAM path based on OS
        if self.mode == 'ram':
            if platform.system() == 'Linux' and os.path.exists('/dev/shm'):
                self.ram_path = os.path.join('/dev/shm', os.path.basename(self.disk_path))
                print(f"[*] DB Mode: RAM (Shared Memory at {self.ram_path})")
                self._load_to_ram()
                self.active_db_path = self.ram_path
                # Start Sync Thread
                threading.Thread(target=self._background_sync_loop, daemon=True).start()
            else:
                print("[!] DB Mode: RAM requested but not supported on this OS/Config. Falling back to DISK.")
                self.mode = 'disk'

    def _inspect(self, path):
        """(job rows or None, healthy) for a database file. healthy is False
        when the file exists but cannot be read as a database or fails
        SQLite's quick_check. A missing or empty file is (None, True)."""
        try:
            if not os.path.isfile(path) or os.path.getsize(path) == 0:
                return None, True
            conn = self._open_readonly(path)
            try:
                res = conn.execute("PRAGMA quick_check").fetchone()
                if not res or res[0] != 'ok':
                    return self._count_jobs(conn), False
                return self._count_jobs(conn), True
            finally:
                conn.close()
        except Exception:
            return None, False

    def _copy_database(self, src_path, dst_path):
        """Copy a database THROUGH SQLite (the backup API) to a temporary name
        and move it into place. Never a raw file copy: the disk copy is a
        WAL-mode database whose newest pages can still be in its -wal (when
        the manager stopped while a sync was being checkpointed, the main
        file alone is half old, half new), and a raw copy in place also pulled
        the file out from under a manager process that was still serving.
        Returns the number of jobs in the copy (None: no jobs table)."""
        tmp = dst_path + '.load'
        for stale in (tmp, tmp + '-wal', tmp + '-shm'):
            if os.path.exists(stale): os.remove(stale)
        src = self._open_readonly(src_path)
        try:
            dst = sqlite3.connect(tmp)
            try:
                with dst:
                    src.backup(dst)
                res = dst.execute("PRAGMA quick_check").fetchone()
                if not res or res[0] != 'ok':
                    raise RuntimeError(f"the copy fails its integrity check ({res[0] if res else 'no answer'})")
                jobs = self._count_jobs(dst)
            finally:
                dst.close()
        finally:
            src.close()
        for side in (tmp + '-wal', tmp + '-shm'):
            if os.path.exists(side): os.remove(side)
        # Sidecars of the database being replaced belong to it, and must not
        # be replayed against the new file.
        for side in (dst_path + '-wal', dst_path + '-shm'):
            try:
                if os.path.exists(side): os.remove(side)
            except OSError as e:
                print(f"[!] Could not remove stale sidecar {side}: {e}")
        os.replace(tmp, dst_path)
        return jobs

    def _load_to_ram(self):
        """Load the DB into RAM at startup.

        A plain restart (systemd) does NOT clear /dev/shm, so a RAM copy from
        the previous run can survive and be NEWER than the disk file (the disk
        sync only runs every 60s). Blindly copying disk->ram would roll back up
        to a minute of completed jobs and earnings. So: if the surviving RAM
        file is newer, recover it to disk first instead of overwriting it.

        The same care in the other direction: a surviving, healthy RAM copy is
        never replaced by a disk copy that is missing, empty, damaged or holds
        far fewer jobs. (A disk file that is merely newer still wins: that is
        how a restored backup is loaded. To load a disk copy the manager
        refuses here, delete the RAM copy in /dev/shm first.)
        """
        with db_lock:
            # Ensure disk file exists to copy
            if not os.path.exists(self.disk_path):
                open(self.disk_path, 'a').close()

            # In WAL mode the newest commits live in the -wal sidecar, not the
            # main file — after an unclean shutdown the RAM .db's mtime can look
            # stale while its -wal holds minutes of newer work. Consider both.
            ram_wal = self.ram_path + '-wal'
            ram_exists = os.path.exists(self.ram_path)
            ram_mtime = 0.0
            if ram_exists:
                ram_mtime = os.path.getmtime(self.ram_path)
                if os.path.exists(ram_wal):
                    ram_mtime = max(ram_mtime, os.path.getmtime(ram_wal))
            ram_jobs, ram_healthy = self._inspect(self.ram_path) if ram_exists else (None, True)
            disk_jobs, disk_healthy = self._inspect(self.disk_path)
            ram_usable = ram_exists and ram_healthy and ram_jobs is not None

            keep_ram = None        # why the surviving RAM copy is the one to use
            if ram_usable and DB_SHRINK_GUARD:
                if disk_jobs is None:
                    keep_ram = "the disk copy is missing or has no jobs table"
                elif not disk_healthy:
                    keep_ram = "the disk copy is damaged"
                elif self._shrink_problem(disk_jobs, ram_jobs):
                    keep_ram = f"the disk copy holds {disk_jobs} jobs, the RAM copy {ram_jobs}"
            if keep_ram is None and ram_exists and ram_mtime > os.path.getmtime(self.disk_path):
                problem = None
                if not ram_healthy:
                    problem = "it is damaged"
                elif DB_SHRINK_GUARD:
                    problem = self._shrink_problem(ram_jobs, disk_jobs)
                if problem:
                    # Newer, but wiped: recovering it would destroy the disk
                    # copy. Keep it aside for inspection and load from disk.
                    print(f"[!!!] DB Mode: surviving RAM copy is newer than disk but looks wiped — {problem}. "
                          "Ignoring it and loading the disk copy.")
                    self._set_aside(self.ram_path)
                else:
                    keep_ram = "it is newer than the disk copy"

            if keep_ram:
                print(f"[!] DB Mode: keeping the surviving RAM copy ({keep_ram}) and writing it to disk.")
                try:
                    if disk_jobs is None or not disk_healthy:
                        # Nothing usable to write into: replace the file.
                        self._copy_database(self.ram_path, self.disk_path)
                    else:
                        # Opening the RAM DB replays its -wal, so the backup below
                        # captures those newest commits too.
                        src = self._open_readonly(self.ram_path)
                        dst = sqlite3.connect(self.disk_path)
                        try:
                            with dst:
                                src.backup(dst)
                        finally:
                            dst.close(); src.close()
                except Exception as e:
                    print(f"[!] RAM->disk recovery failed ({e}); keeping RAM copy as-is.")
                # RAM copy is already the freshest; leave it in place.
                try:
                    os.chmod(self.ram_path, 0o666)
                except Exception:
                    pass
                return

            # Disk -> RAM.
            try:
                self._copy_database(self.disk_path, self.ram_path)
            except Exception as e:
                if ram_usable:
                    print(f"[!!!] DB Mode: the disk copy could not be loaded ({e}); "
                          "keeping the surviving RAM copy instead.")
                else:
                    # Last resort, as before: the manager then starts and says
                    # loudly what is wrong, instead of not starting at all.
                    print(f"[!!!] DB Mode: the disk copy could not be read as a database ({e}). "
                          f"Copying it as it is; restore a backup from {DB_BACKUP_DIR}/ if requests fail.")
                    for _side in (ram_wal, self.ram_path + '-shm'):
                        try:
                            if os.path.exists(_side): os.remove(_side)
                        except OSError:
                            pass
                    shutil.copy2(self.disk_path, self.ram_path)

            # Set permissions
            try:
                os.chmod(self.ram_path, 0o666)
            except:
                pass

    # --- Wipe guard ----------------------------------------------------------
    # /dev/shm is not durable while the manager runs. On 2026-12-02 systemd-
    # logind (RemoveIPC) deleted the RAM database when the service user's last
    # login session ended. The next request re-created it as an EMPTY file and
    # the minute sync below copied that emptiness over the only good copy on
    # disk. Nothing here may replace a database with one that looks wiped.

    @staticmethod
    def _open_readonly(path):
        """Open an existing database; unlike sqlite3.connect(path) this raises
        instead of creating an empty file when the database is gone."""
        uri = 'file:' + quote(os.path.abspath(path).replace(os.sep, '/')) + '?mode=ro'
        return sqlite3.connect(uri, uri=True, timeout=60)

    @staticmethod
    def _count_jobs(conn):
        """Rows in the jobs table, or None when the database has no such table."""
        try:
            cur = conn.execute("SELECT COUNT(*) FROM jobs")
            try:
                return cur.fetchone()[0]
            finally:
                cur.close()
        except sqlite3.Error:
            return None

    @staticmethod
    def _shrink_problem(src_jobs, dst_jobs, allow_shrink=False):
        """Why a database with src_jobs job rows must not replace one with
        dst_jobs — or None when it may. A source without a jobs table is never
        acceptable; allow_shrink only waives the row-count comparison."""
        if not DB_SHRINK_GUARD:
            return None
        if src_jobs is None:
            return "it has no jobs table"
        if (not allow_shrink and dst_jobs is not None and dst_jobs >= DB_SHRINK_GUARD_MIN_JOBS
                and src_jobs < dst_jobs * DB_SHRINK_GUARD_RATIO):
            return f"it holds {src_jobs} jobs but the copy it would replace holds {dst_jobs}"
        return None

    def _copy_problem(self, src_path, dst_path=None):
        """_shrink_problem for two database files; opens both read-only."""
        counts = []
        for path in (src_path, dst_path):
            count = None
            if path and os.path.isfile(path) and os.path.getsize(path) > 0:
                try:
                    conn = self._open_readonly(path)
                    try:
                        count = self._count_jobs(conn)
                    finally:
                        conn.close()
                except Exception:
                    count = None
            counts.append(count)
        return self._shrink_problem(counts[0], counts[1])

    def live_copy_problem(self):
        """Why the live database must not be copied anywhere durable, or None."""
        if self.mode == 'ram':
            return self._copy_problem(self.active_db_path, self.disk_path)
        return self._copy_problem(self.active_db_path)

    def _set_aside(self, path):
        """Best effort: keep a rejected database beside the disk copy (one file,
        replaced each time) so nothing is destroyed without a trace."""
        aside = self.disk_path + '.rejected_ram'
        try:
            for stale in (aside, aside + '-wal', aside + '-shm'):
                if os.path.exists(stale): os.remove(stale)
            src = self._open_readonly(path)
            dst = sqlite3.connect(aside)
            try:
                with dst:
                    src.backup(dst)
            finally:
                dst.close(); src.close()
            print(f"[*] Rejected RAM copy kept at {aside}")
        except Exception as e:
            print(f"[!] Could not keep the rejected RAM copy ({e}).")

    def _sync_refused(self, problem):
        self._sync_refusals += 1
        # Once, then every 10th time (the sync runs every minute).
        if self._sync_refusals == 1 or self._sync_refusals % 10 == 0:
            print(f"[!!!] DB SYNC REFUSED ({self._sync_refusals}x): the live database {self.active_db_path} "
                  f"looks wiped — {problem}. The disk copy {self.disk_path} was NOT overwritten. "
                  f"Restart the manager to reload the disk copy, or restore a backup from {DB_BACKUP_DIR}/.")

    def sync_to_disk(self, allow_shrink=False):
        """Safely backups RAM DB to Disk using SQLite Backup API.

        Refuses when the RAM copy looks wiped (see _shrink_problem). Pass
        allow_shrink=True right after removing many jobs on purpose.
        Returns True when the disk copy was written."""
        if self.mode != 'ram': return False

        if DB_SHRINK_GUARD and not os.path.isfile(self.active_db_path):
            # Gone while we run: reload it from disk (nothing to sync yet).
            if not self._heal_ram("the RAM database file is missing"):
                self._sync_refused("the file is missing")
            return False

        # Don't grab the main lock; backup API handles concurrency well enough
        source_conn = dest_conn = None
        try:
            if DB_SHRINK_GUARD:
                # Read-only: if the RAM file vanishes right now this raises
                # instead of creating an empty database to copy from.
                source_conn = self._open_readonly(self.active_db_path)
            else:
                source_conn = sqlite3.connect(self.active_db_path)
            dest_conn = sqlite3.connect(self.disk_path)

            src_jobs = self._count_jobs(source_conn)
            dst_jobs = self._count_jobs(dest_conn)
            problem = self._shrink_problem(src_jobs, dst_jobs, allow_shrink)
            if problem:
                if src_jobs is None and dst_jobs is not None:
                    # An empty database where the live one should be (something
                    # re-created the file): the disk copy is the good one.
                    source_conn.close(); source_conn = None
                    dest_conn.close(); dest_conn = None
                    if self._heal_ram("the RAM database has no jobs table"):
                        return False
                self._sync_refused(problem)
                return False

            with source_conn:
                source_conn.backup(dest_conn)
            self._sync_refusals = 0
            self.last_sync_ok = time.time()
            return True
        except Exception as e:
            print(f"[!] DB Sync Failed: {e}")
            return False
        finally:
            for _conn in (dest_conn, source_conn):
                try:
                    if _conn is not None: _conn.close()
                except Exception:
                    pass

    def _background_sync_loop(self):
        while True:
            time.sleep(60) # Sync every 60 seconds
            self.sync_to_disk()

    def _heal_ram(self, why):
        """The RAM database is gone (or empty) while the manager runs: load the
        disk copy again, which is at most a minute old. Returns True when the
        RAM copy was replaced. Never called for a database that merely shrank."""
        if self.mode != 'ram' or not DB_SHRINK_GUARD:
            return False
        with self._heal_lock:
            # Another request may have healed it while we waited.
            if os.path.isfile(self.ram_path) and why.endswith("is missing"):
                return True
            if time.time() - self._heal_failed_at < 10:
                return False
            tmp = self.ram_path + '.heal'
            try:
                src = self._open_readonly(self.disk_path)
                try:
                    disk_jobs = self._count_jobs(src)
                    if disk_jobs is None:
                        raise RuntimeError("the disk copy has no jobs table either")
                    for stale in (tmp, tmp + '-wal', tmp + '-shm'):
                        if os.path.exists(stale): os.remove(stale)
                    # The backup API reads a consistent copy even if a sync is
                    # writing the disk file at this moment.
                    dst = sqlite3.connect(tmp)
                    try:
                        with dst:
                            src.backup(dst)
                    finally:
                        dst.close()
                finally:
                    src.close()
                # Old -wal/-shm files belong to the lost database and must not
                # be replayed against the new one.
                for side in (self.ram_path + '-wal', self.ram_path + '-shm'):
                    try:
                        if os.path.exists(side): os.remove(side)
                    except OSError:
                        pass
                os.replace(tmp, self.ram_path)
                try:
                    os.chmod(self.ram_path, 0o666)
                except Exception:
                    pass
                self.heals += 1
                self._sync_refusals = 0
                msg = (f"DB RELOADED FROM DISK: {why}. Loaded {self.disk_path} ({disk_jobs} jobs); "
                       "changes since its last sync (up to a minute) are lost.")
            except Exception as e:
                self._heal_failed_at = time.time()
                print(f"[!!!] The RAM database could not be reloaded from disk ({why}): {e}")
                try:
                    if os.path.exists(tmp): os.remove(tmp)
                except OSError:
                    pass
                return False
        print(f"[!!!] {msg}")
        _log = globals().get('log_event')
        if _log:
            try:
                _log("ERROR", msg)
            except Exception:
                pass
        return True

    def get_connection(self):
        """Returns a connection to the currently active DB (RAM or Disk)."""
        if self.mode == 'ram' and DB_SHRINK_GUARD:
            # /dev/shm is not durable while we run (see the wipe guard above).
            # A missing file is reloaded from disk, and the connection is
            # opened without "create": sqlite3.connect(path) would quietly
            # make an empty database, which is how a deleted file once became
            # a valid-looking empty one that everything after it trusted.
            if not os.path.isfile(self.active_db_path):
                self._heal_ram("the RAM database file is missing")
            uri = 'file:' + quote(os.path.abspath(self.active_db_path)) + '?mode=rw'
            conn = sqlite3.connect(uri, uri=True, timeout=60)
        else:
            conn = sqlite3.connect(self.active_db_path, timeout=60)
        
        # Enable WAL for concurrency
        if USE_WAL_MODE:
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
            except:
                pass
        else:
            try:
                conn.execute("PRAGMA journal_mode=DELETE;")
            except:
                pass
            
        return conn

# Initialize the Handler
db_handler = DatabaseHandler(DB_FILE, DB_MODE)
_MANAGER_STARTED_AT = time.time()

def _warn_if_shm_can_be_cleared():
    """RAM mode keeps the live database in /dev/shm. systemd-logind (RemoveIPC,
    on by default) deletes a regular account's files there when its last
    login session ends, e.g. an SSH logout, while the manager keeps running.
    The manager now reloads the disk copy when that happens, but up to a
    minute of changes is lost each time, so say how to stop it."""
    if db_handler.mode != 'ram' or platform.system() != 'Linux':
        return
    try:
        import pwd
        uid = os.getuid()
        if uid < 1000:
            return                                   # system accounts are exempt
        user = pwd.getpwuid(uid).pw_name
        out = subprocess.run(['loginctl', 'show-user', user, '-p', 'Linger'],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        if out == 'Linger=no':
            print(f"[!!!] DB Mode RAM: account '{user}' is a login account without lingering, so the system "
                  f"deletes the live database in /dev/shm whenever its last login session ends (SSH logout). "
                  f"Run once:  sudo loginctl enable-linger {user}   (or set DB_MODE = 'disk').")
    except Exception:
        pass

_warn_if_shm_can_be_cleared()

def backup_database():
    """Write a consistent, timestamped copy of the DB to DB_BACKUP_DIR using the
    SQLite backup API (safe while the DB is live), then prune to the newest
    DB_BACKUP_RETENTION copies. The DB is the single source of truth for the
    whole queue + earnings ledger, so this guards against corruption/disk loss."""
    if not DB_BACKUP_ENABLED:
        return
    problem = db_handler.live_copy_problem()
    if problem:
        # A backup of a wiped database is worthless, and writing it would
        # prune a good one out of the retention window.
        print(f"[!!!] DB backup skipped: the live database looks wiped — {problem}. Existing backups were kept.")
        return
    tmp_path = None
    try:
        os.makedirs(DB_BACKUP_DIR, exist_ok=True)
        base = os.path.basename(db_handler.disk_path)
        # Not on a nearly full disk: a half-written backup helps nobody, and
        # the disk copy of the live database needs the room more.
        try:
            need = os.path.getsize(db_handler.active_db_path) * 3
            free = shutil.disk_usage(DB_BACKUP_DIR).free
            if free < need:
                _backup_failed(f"only {free // 2**20} MB free in {DB_BACKUP_DIR}")
                return
        except OSError:
            pass
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest_path = os.path.join(DB_BACKUP_DIR, f"{base}.{stamp}.bak")
        tmp_path = dest_path + ".tmp"
        # Read-only (this must never create the live file), and one read
        # transaction around both the count and the copy: counted separately,
        # a job added or removed in between failed the check of a good backup.
        src = DatabaseHandler._open_readonly(db_handler.active_db_path)
        src.isolation_level = None
        dst = sqlite3.connect(tmp_path)
        try:
            src.execute("BEGIN")
            live_jobs = DatabaseHandler._count_jobs(src)
            with dst:
                src.backup(dst)
            src.execute("COMMIT")
        finally:
            dst.close(); src.close()
        # Check the copy before it counts as a backup (and before anything
        # older is pruned to make room for it).
        bad = _backup_problem(tmp_path, live_jobs)
        if bad:
            os.remove(tmp_path)
            _backup_failed(f"the copy failed its check ({bad}); existing backups were kept")
            return
        os.replace(tmp_path, dest_path)
        tmp_path = None
        _prune_backups(base)
        print(f"[*] DB backup written and verified: {dest_path}")
    except Exception as e:
        _backup_failed(str(e))
    finally:
        try:
            if tmp_path and os.path.exists(tmp_path): os.remove(tmp_path)
        except OSError:
            pass

def _backup_failed(reason):
    print(f"[!] DB backup failed: {reason}")
    try:
        log_event("ERROR", f"DB backup failed: {reason}")
    except Exception:
        pass

def _backup_problem(path, live_jobs):
    """Why a freshly written backup is not usable, or None."""
    try:
        # immutable: nobody else has this file open, and without it SQLite
        # would leave -wal/-shm files beside a copy of a WAL-mode database.
        uri = 'file:' + quote(os.path.abspath(path).replace(os.sep, '/')) + '?mode=ro&immutable=1'
        conn = sqlite3.connect(uri, uri=True, timeout=60)
        try:
            res = conn.execute("PRAGMA integrity_check").fetchone()
            if not res or res[0] != 'ok':
                return f"integrity_check: {res[0] if res else 'no answer'}"
            jobs = DatabaseHandler._count_jobs(conn)
        finally:
            conn.close()
    except Exception as e:
        return f"cannot be opened: {e}"
    if jobs is None:
        return "no jobs table"
    if live_jobs is not None and jobs != live_jobs:
        return f"{jobs} jobs, the live database had {live_jobs}"
    return None

def _backups_to_keep(names, now=None):
    """Which backup files to keep: the newest DB_BACKUP_RETENTION, plus the
    newest of each of the last DB_BACKUP_KEEP_HOURLY hours and of each of the
    last DB_BACKUP_KEEP_DAILY days. Names without a readable time are kept."""
    now = now or datetime.now()
    stamped, keep = [], set()
    for name in names:
        m = re.search(r'\.(\d{8}_\d{6})\.bak$', name)
        try:
            stamped.append((datetime.strptime(m.group(1), "%Y%m%d_%H%M%S"), name))
        except (AttributeError, ValueError):
            keep.add(name)
    stamped.sort(reverse=True)                      # newest first
    keep.update(name for _t, name in stamped[:max(1, int(DB_BACKUP_RETENTION))])
    hours, days = set(), set()
    for t, name in stamped:
        age = now - t
        hour_key, day_key = t.strftime("%Y%m%d%H"), t.strftime("%Y%m%d")
        if age <= timedelta(hours=int(DB_BACKUP_KEEP_HOURLY)) and hour_key not in hours:
            hours.add(hour_key); keep.add(name)
        if age <= timedelta(days=int(DB_BACKUP_KEEP_DAILY)) and day_key not in days:
            days.add(day_key); keep.add(name)
    return keep

def _prune_backups(base):
    names = [f for f in os.listdir(DB_BACKUP_DIR) if f.startswith(base + ".") and f.endswith(".bak")]
    keep = _backups_to_keep(names)
    for old in names:
        if old not in keep:
            try: os.remove(os.path.join(DB_BACKUP_DIR, old))
            except OSError: pass

def _backup_loop():
    interval = max(1, int(DB_BACKUP_INTERVAL_HOURS)) * 3600
    if int(DB_BACKUP_KEEP_HOURLY) > 0 or int(DB_BACKUP_KEEP_DAILY) > 0:
        interval = min(interval, 3600)
    # Take one shortly after startup, then on the configured interval.
    time.sleep(120)
    while True:
        backup_database()
        time.sleep(interval)

# ==============================================================================
# MANAGER SELF-UPDATE (git pull + restart)
# ==============================================================================

_REPO_DIR = os.path.dirname(os.path.abspath(__file__))

def _git(*args, timeout=180):
    return subprocess.run(['git'] + list(args), cwd=_REPO_DIR,
                          capture_output=True, text=True, timeout=timeout)

_STARTUP_GIT_HEAD = None
try:
    _STARTUP_GIT_HEAD = (_git('rev-parse', 'HEAD', timeout=20).stdout or '').strip() or None
except Exception:
    pass
_PROCESS_START_ISO = datetime.now().isoformat(timespec='seconds')

def _code_revision():
    """What code this PROCESS is running vs what is on disk.

    "Did the manager actually load what I pulled?" has been unanswerable
    without reading the logs for a side effect of the new code, and guessing
    wrong wastes hours: a manual `git pull` leaves new files on disk and the
    old code in memory, and until the staleness check below existed nothing
    ever restarted it. `stale: true` means restart me."""
    disk = None
    try:
        disk = (_git('rev-parse', 'HEAD', timeout=20).stdout or '').strip() or None
    except Exception:
        pass
    return {
        "running": (_STARTUP_GIT_HEAD or '')[:7] or None,
        "on_disk": (disk or '')[:7] or None,
        "stale": bool(_STARTUP_GIT_HEAD and disk and _STARTUP_GIT_HEAD != disk),
        "started_at": _PROCESS_START_ISO,
    }

def _restart_self():
    """Restart the manager so the freshly pulled code takes effect.
    Returns True when a restart was initiated. Tried in order:
      1. MANAGER_RESTART_CMD from config (e.g. 'systemctl --user restart ...').
      2. Running under gunicorn: SIGHUP the master — a graceful, zero-downtime
         reload that re-execs the workers with the new code.
      3. Running under systemd (Restart=always in the shipped unit): exit
         cleanly and let systemd bring the new version up.
    A bare `python manager.py` in a terminal has no safe restart path — we
    keep running on the old code and say so rather than kill the service."""
    if MANAGER_RESTART_CMD:
        try:
            subprocess.Popen(MANAGER_RESTART_CMD, shell=True)
            return True
        except Exception as e:
            log_event("ERROR", f"Auto-update: restart command failed: {e}")
            return False
    try:
        ppid = os.getppid()
        with open(f'/proc/{ppid}/cmdline', 'rb') as f:
            if b'gunicorn' in f.read():
                os.kill(ppid, signal.SIGHUP)
                return True
    except Exception:
        pass
    # Under systemd, our DIRECT parent is the systemd instance (system or
    # --user). Checking the parent's process name (not just INVOCATION_ID,
    # which children of a service inherit into shells) avoids killing a
    # manager someone launched by hand in a terminal.
    try:
        if os.environ.get('INVOCATION_ID'):
            with open(f'/proc/{os.getppid()}/comm') as f:
                if f.read().strip() == 'systemd':
                    # Small delay so the HTTP response / log write finishes first.
                    threading.Thread(target=lambda: (time.sleep(2), os._exit(0)), daemon=True).start()
                    return True
    except Exception:
        pass
    return False

_SELFTEST_FILES = ('manager.py', 'worker_template.py', 'worker_template.py.sig',
                   'requirements.txt', 'templates', 'static')

def _check_new_code(ref=None):
    """Would this manager version start? ref is a git commit to check before
    it is pulled; None checks the files on disk (someone pulled by hand).
    The version is copied to a temporary folder with this server's config.py
    and started there with MANAGER_SELFTEST=1 (see _selftest). Returns '' when
    it starts and answers, otherwise the reason. A version from before the
    self-test existed cannot be checked and counts as fine."""
    import tempfile, tarfile, io
    tmp = tempfile.mkdtemp(prefix='fractum_selftest_')
    try:
        if ref:
            have = set((_git('ls-tree', '--name-only', ref, timeout=60).stdout or '').split('\n'))
            paths = [p for p in _SELFTEST_FILES if p in have]
            arc = subprocess.run(['git', 'archive', '--format=tar', ref, '--'] + paths,
                                 cwd=_REPO_DIR, capture_output=True, timeout=120)
            if arc.returncode != 0:
                return f"git archive failed: {arc.stderr.decode('utf-8', 'replace')[-200:]}"
            with tarfile.open(fileobj=io.BytesIO(arc.stdout)) as tf:
                tf.extractall(tmp)
        else:
            for name in _SELFTEST_FILES:
                src = os.path.join(_REPO_DIR, name)
                if os.path.isdir(src): shutil.copytree(src, os.path.join(tmp, name))
                elif os.path.isfile(src): shutil.copy2(src, os.path.join(tmp, name))
        shutil.copy2(os.path.join(_REPO_DIR, 'config.py'), os.path.join(tmp, 'config.py'))
        with open(os.path.join(tmp, 'manager.py'), encoding='utf-8', errors='replace') as f:
            if 'MANAGER_SELFTEST' not in f.read():
                return ''
        env = dict(os.environ, MANAGER_SELFTEST='1', PYTHONDONTWRITEBYTECODE='1')

        def run():
            return subprocess.run([sys.executable, '-c', 'import manager'], cwd=tmp, env=env,
                                  capture_output=True, text=True, timeout=300)
        res = run()
        if res.returncode != 0 and 'ModuleNotFoundError' in (res.stderr or ''):
            # A new dependency: install the new requirements, then try again.
            req = os.path.join(tmp, 'requirements.txt')
            if os.path.exists(req):
                subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-r', req],
                               capture_output=True, timeout=600)
                res = run()
        if res.returncode == 0 and 'SELFTEST OK' in (res.stdout or ''):
            return ''
        tail = [ln for ln in ((res.stdout or '') + (res.stderr or '')).strip().splitlines() if ln.strip()]
        return ' | '.join(tail[-3:])[-400:] or f"exit code {res.returncode}"
    except subprocess.TimeoutExpired:
        return "it did not start within 5 minutes"
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def _auto_update_loop():
    """Periodically fast-forward to origin/<branch> and restart into it.
    Never touches a repo with local (tracked) modifications, and only ever
    fast-forwards — a diverged history is reported, not force-reset."""
    interval = max(1, int(MANAGER_UPDATE_INTERVAL_HOURS)) * 3600
    branch = MANAGER_UPDATE_BRANCH
    stale_check_sec = 300
    last_fetch = time.monotonic()
    warned_no_restart = False
    refused = set()          # commits whose start-up check failed (reported once each)
    while True:
        time.sleep(stale_check_sec)
        try:
            # The working tree can move WITHOUT us pulling it — an operator
            # running `git pull` by hand. The process keeps serving the code it
            # imported at startup, and the scheduled pull below then sees
            # local == remote and does nothing, so nothing ever restarts it:
            # new files on disk, old code in memory, indefinitely. Compare the
            # on-disk HEAD against the commit we actually started from.
            if _STARTUP_GIT_HEAD:
                cur = (_git('rev-parse', 'HEAD').stdout or '').strip()
                # (A version already refused falls through to the fetch below:
                # the fix for it arrives from origin.)
                if cur and cur != _STARTUP_GIT_HEAD and cur not in refused:
                    why = _check_new_code()
                    if why:
                        refused.add(cur)
                        log_event("ERROR", f"On-disk code moved to {cur[:7]}, but that version fails its "
                                           f"start-up check, so the manager keeps running {_STARTUP_GIT_HEAD[:7]} "
                                           f"and will NOT restart into it: {why}")
                        continue
                    log_event("WARN", f"On-disk code moved {_STARTUP_GIT_HEAD[:7]} -> {cur[:7]} since "
                                      "startup (external git pull?) — restarting to load it.")
                    try:
                        db_handler.sync_to_disk()
                    except Exception:
                        pass
                    if _restart_self():
                        continue
                    if not warned_no_restart:
                        warned_no_restart = True
                        log_event("WARN", "No automatic restart path available — restart the manager "
                                          "manually to load the new code.")
                    continue

            if time.monotonic() - last_fetch < interval:
                continue
            last_fetch = time.monotonic()

            if _git('fetch', 'origin', branch).returncode != 0:
                # Network/remote hiccup: try again in about ten minutes, not
                # a whole interval later.
                last_fetch = time.monotonic() - interval + 600
                continue
            local  = _git('rev-parse', 'HEAD').stdout.strip()
            remote = _git('rev-parse', f'origin/{branch}').stdout.strip()
            if not local or not remote or local == remote:
                continue
            if _git('status', '--porcelain', '--untracked-files=no').stdout.strip():
                log_event("WARN", "Auto-update skipped: repo has local modifications.")
                continue
            if remote in refused:
                continue
            # Start the new version in a throw-away folder first. One that
            # cannot start is never pulled, so the running manager stays up.
            why = _check_new_code(remote)
            if why:
                refused.add(remote)
                log_event("ERROR", f"Auto-update refused: version {remote[:7]} from origin/{branch} fails its "
                                   f"start-up check and was not installed: {why}")
                continue
            # Exactly the commit that was just tested (a pull would fetch again
            # and could bring in a newer, untested one).
            pull = _git('merge', '--ff-only', remote)
            if pull.returncode != 0:
                refused.add(remote)      # diverged history: say it once, not every interval
                log_event("ERROR", f"Auto-update could not fast-forward to {remote[:7]}: "
                                   f"{(pull.stderr or pull.stdout or '')[-300:]}")
                continue
            if _git('rev-parse', 'HEAD').stdout.strip() == local:
                # Nothing moved: this clone has commits origin does not have.
                # Restarting for that would repeat every interval for ever.
                refused.add(remote)
                continue
            log_event("WARN", f"Auto-update: {local[:7]} -> {remote[:7]} from origin/{branch}.")
            # Best-effort dependency refresh, mirroring update.sh
            req = os.path.join(_REPO_DIR, 'requirements.txt')
            if os.path.exists(req):
                try:
                    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-r', req],
                                   capture_output=True, timeout=600)
                except Exception:
                    pass
            # Make the DB safe before the process goes away.
            try:
                db_handler.sync_to_disk()
            except Exception:
                pass
            if DB_BACKUP_ENABLED:
                try:
                    backup_database()
                except Exception:
                    pass
            if _restart_self():
                log_event("WARN", "Auto-update: restarting into the new version.")
            else:
                log_event("WARN", "Auto-update: new code pulled, but no automatic restart "
                                  "path is available — restart the manager to apply it.")
        except Exception as e:
            try:
                log_event("ERROR", f"Auto-update error: {e}")
            except Exception:
                pass

# ==============================================================================
# LOGGING
# ==============================================================================

def log_event(level, message, related_id=None):
    try:
        # Stored as plain text; the admin page escapes on display. Escaping
        # here as well showed "-&gt;" in the log, and stripping the job id down
        # to [A-Za-z0-9_.-] removed its "/" so "Folder/File.mkv" read as
        # "FolderFile.mkv" and no longer matched any job.
        clean_msg = re.sub(r'[\x00-\x08\x0b-\x1f]', ' ', str(message))[:4000]
        clean_id = str(related_id) if related_id else None
        if clean_id:
            clean_id = re.sub(r'[\x00-\x1f]', ' ', clean_id)[:512]
        
        # NOTE: never call log_event while another connection in the same
        # thread has an uncommitted write transaction — SQLite allows one
        # writer at a time, so this INSERT would block for the full busy
        # timeout while db_lock is held, freezing every endpoint.
        with db_lock:
            conn = db_handler.get_connection()
            try:
                conn.execute("INSERT INTO system_logs (timestamp, level, message, related_id) VALUES (?, ?, ?, ?)",
                             (datetime.now(), level, clean_msg, clean_id))
                conn.commit()
            finally:
                conn.close()
        print(f"[{level}] {message}")
    except Exception as e:
        print(f"[!] Logging failed: {e}")

# ==============================================================================
# HELPERS
# ==============================================================================

def sanitize_input(val):
    if not val: return None
    return re.sub(r'[^a-zA-Z0-9_.-]', '', str(val))

def sanitize_wallet(val):
    """Normalize a FractumCoin wallet address for storage (charset kept a bit
    wider than sanitize_input since address formats may include ':')."""
    if not val: return None
    cleaned = re.sub(r'[^a-zA-Z0-9:_.-]', '', str(val))[:128]
    return cleaned or None

def sanitize_txid(val):
    """Normalize a payout transaction id for storage. Kept wider than
    sanitize_input because the daemon may send a COMMA-JOINED list of txids
    (one per wallet in per-address sendtoaddress mode) — stripping the commas
    would fuse them into one unusable, unverifiable string."""
    if not val: return None
    cleaned = re.sub(r'[^a-zA-Z0-9,:_.-]', '', str(val))[:2048]
    return cleaned or None

def _record_earning(conn, wallet, worker_id, job_id, kind, chunk_index, minutes, provisional=0):
    """Append one verified upload to the FractumCoin earnings ledger.
    Caller holds db_lock and commits.

    provisional=1 (video chunks): the credit is not payable until the job is
    assembled from its chunks. If the job is finished as a whole file instead,
    the whole-file worker is paid and these rows are voided."""
    conn.execute(
        "INSERT INTO earnings (timestamp, wallet, worker_id, job_id, kind, chunk_index, minutes, provisional) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (datetime.now(), wallet, worker_id, job_id, kind, chunk_index, round(float(minutes), 3),
         1 if provisional else 0))
    _note_machine_success(worker_id)

def _void_provisional_chunk_credit(conn, job_id):
    """Cancel chunk credit that never became part of a finished file.
    Returns (rows, minutes) voided. Caller holds db_lock and commits.

    The rows are kept (zeroed and closed) rather than deleted, so the ledger
    still shows the upload happened. Rows already paid are never touched."""
    cur = conn.execute("SELECT COUNT(*), COALESCE(SUM(minutes), 0) FROM earnings "
                       "WHERE job_id=? AND COALESCE(provisional, 0)=1 AND paid=0", (job_id,))
    n, mins = cur.fetchone()
    if n:
        conn.execute("UPDATE earnings SET minutes=0, kind='video_chunk_void', provisional=0, "
                     "paid=1, paid_txid='VOID', paid_at=? "
                     "WHERE job_id=? AND COALESCE(provisional, 0)=1 AND paid=0",
                     (datetime.now(), job_id))
    return int(n or 0), round(float(mins or 0), 3)

def is_version_sufficient(client_ver, min_ver):
    if not client_ver: return False
    try:
        c_parts = [int(x) for x in client_ver.split('.') if x.isdigit()]
        m_parts = [int(x) for x in min_ver.split('.') if x.isdigit()]
        return c_parts >= m_parts
    except:
        return False

def is_worker_banned(worker_id):
    global _BANNED_CACHE, _BANNED_CACHE_TIME
    if not worker_id: return False
    with _BANNED_CACHE_LOCK:
        now = time.time()
        if now - _BANNED_CACHE_TIME > 60:
            try:
                with open("banned_workers.txt", "r") as f:
                    _BANNED_CACHE = {line.strip().lower() for line in f if line.strip()}
            except FileNotFoundError:
                _BANNED_CACHE = set()
            _BANNED_CACHE_TIME = now
        return worker_id.strip().lower() in _BANNED_CACHE

# ==============================================================================
# REQUEST-PATH WATCHDOG
# ==============================================================================
# The manager runs as ONE gunicorn worker with a small, fixed pool of request
# threads. When every one of those threads is stuck inside a request that never
# finishes, new connections just queue behind them: workers can't fetch or
# report, their heartbeats stop arriving, and the manager looks dead. It isn't —
# the background threads keep running (maintenance happily logs "Reset N stale
# chunk(s)" and "Worker X timed out" the whole time, because from its point of
# view every worker has gone silent). Nothing recovers until someone restarts
# gunicorn by hand. On 2026-11-10 that was ~7.5 hours of serving nothing.
#
# So: track which requests are in flight, notice when the pool has stopped
# completing anything, write down exactly where every thread is stuck (so the
# root cause can be fixed rather than guessed at), and restart — which is the
# same thing that was being done manually, minus the hours of waiting for it.

WEDGE_MIN_INFLIGHT = 4      # at least this many requests in flight...
WEDGE_DUMP_SEC = 600        # ...and none completed for 10 min -> record why
WEDGE_RESTART_SEC = 1200    # ...for 20 min -> restart to recover
WEDGE_DUMP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'wedge_dumps')
WEDGE_DUMP_KEEP = 20

_inflight = {}                  # thread ident -> (route, start time)
_inflight_lock = threading.Lock()
_last_completion = time.time()

REQUEST_IO_TIMEOUT_SEC = 300

def _limit_request_read_time():
    """Give gunicorn's own reading of a request the same idle limit. The hook
    below only runs once a request has been parsed: a connection that sends
    part of a request and then goes quiet (a client or proxy that vanished
    mid-request) is read by gunicorn on a socket with no timeout, holds its
    thread for good, and is never seen by the application. Eight of those and
    the manager answers nothing while looking idle. Every read gunicorn makes
    goes through SocketUnreader.chunk, so the limit is set there."""
    try:
        from gunicorn.http import unreader as _gu
        _orig_chunk = _gu.SocketUnreader.chunk
    except Exception:
        return                                   # not running under gunicorn
    if getattr(_orig_chunk, '_fractum_limited', False):
        return
    def chunk(self, *args, **kwargs):            # the signature differs between gunicorn versions
        try:
            if self.sock.gettimeout() is None:   # blocking with no limit
                self.sock.settimeout(REQUEST_IO_TIMEOUT_SEC)
        except Exception:
            pass
        return _orig_chunk(self, *args, **kwargs)
    chunk._fractum_limited = True
    _gu.SocketUnreader.chunk = chunk

_limit_request_read_time()

def _track_request_start():
    # gunicorn's threaded worker reads and writes each request on a blocking
    # socket with NO timeout, so a peer that vanishes mid-upload or
    # mid-download (no FIN, no RST) pins its request thread forever. Give
    # every request's socket an idle limit: this is per read/write, not a
    # total, so a slow but live transfer is unaffected. gunicorn resets the
    # socket itself between keep-alive requests.
    try:
        sock = request.environ.get('gunicorn.socket')
        if sock is not None:
            sock.settimeout(REQUEST_IO_TIMEOUT_SEC)
    except Exception:
        pass
    try:
        rule = request.url_rule.rule if request.url_rule is not None else request.path
        with _inflight_lock:
            _inflight[threading.get_ident()] = (f"{request.method} {rule}", time.time())
    except Exception:
        pass

# First in line, so a request another before_request hook answers early
# (e.g. the CSRF guard) is still tracked.
app.before_request_funcs.setdefault(None, []).insert(0, _track_request_start)

@app.teardown_request
def _track_request_end(exc):
    # teardown_request runs even when the handler raised, and for streamed
    # responses only once the stream has finished — so a long download counts
    # as in flight for exactly as long as it really holds a thread.
    global _last_completion
    with _inflight_lock:
        _inflight.pop(threading.get_ident(), None)
        _last_completion = time.time()

def _bounded(fn, timeout, *args):
    """Run fn on a side thread and give up waiting after `timeout` seconds.
    The watchdog must never block on the thing it is watching: log_event takes
    db_lock, and the dump and the DB sync both touch the disk."""
    box = {}
    def run():
        try: box['r'] = fn(*args)
        except Exception as e: box['e'] = e
    t = threading.Thread(target=run, daemon=True)
    t.start(); t.join(timeout)
    return box.get('r')

def _watchdog_note(level, message):
    print(f"[{level}] [watchdog] {message}", flush=True)   # never blocks
    _bounded(log_event, 10, level, f"[watchdog] {message}")

def _dump_thread_stacks(inflight, idle):
    """Write every thread's current stack to a file; return its path."""
    os.makedirs(WEDGE_DUMP_DIR, exist_ok=True)
    path = os.path.join(WEDGE_DUMP_DIR, f"wedge-{datetime.now().strftime('%Y%m%d-%H%M%S')}.txt")
    names = {t.ident: t.name for t in threading.enumerate()}
    now = time.time()
    with open(path, 'w', encoding='utf-8') as f:
        f.write(f"Request threads wedged: {len(inflight)} in flight, "
                f"none completed for {idle:.0f}s\n\n")
        for ident, (route, start) in sorted(inflight.items(), key=lambda kv: kv[1][1]):
            f.write(f"  {now - start:8.0f}s  {route}   (thread {names.get(ident, ident)})\n")
        f.write("\n")
        for ident, frame in sys._current_frames().items():
            mark = "  <-- IN A REQUEST" if ident in inflight else ""
            f.write(f"===== {names.get(ident, ident)} ({ident}){mark}\n")
            f.write("".join(traceback.format_stack(frame)))
            f.write("\n")
    old = sorted(x for x in os.listdir(WEDGE_DUMP_DIR) if x.startswith('wedge-'))
    for x in old[:-WEDGE_DUMP_KEEP]:
        try: os.remove(os.path.join(WEDGE_DUMP_DIR, x))
        except OSError: pass
    return path

def _summarise_inflight(inflight):
    now = time.time()
    by_route = collections.defaultdict(list)
    for route, start in inflight.values():
        by_route[route].append(now - start)
    parts = [f"{r} x{len(a)} (oldest {max(a)/60:.0f}m)"
             for r, a in sorted(by_route.items(), key=lambda kv: -len(kv[1]))]
    return "; ".join(parts)

def _self_probe():
    """True when THIS process answered its own /api/ping just now. A 200 alone
    is not enough: the port may belong to something else (another bind address,
    a second manager), so the request must also show up as completed here."""
    started = time.time()
    try:
        r = requests.get(f"http://127.0.0.1:{SERVER_PORT}/api/ping", timeout=20)
    except Exception:
        return False
    return r.status_code == 200 and _last_completion >= started - 1

def _request_watchdog():
    diagnosed = False
    # The in-flight count only sees requests that reached the application. A
    # server that has stopped handing requests over at all (its threads held
    # before a request is parsed, or its accept loop stuck) has none in flight
    # and looked healthy: on 2027-01-01 the manager answered nothing for 3.7
    # hours and did not notice. So the watchdog also asks itself. The probe is
    # armed only once it has worked, i.e. once the address is known to be ours.
    probe_armed = False
    probe_failing_since = None
    while True:
        time.sleep(30)
        try:
            if _self_probe():
                probe_armed = True
                probe_failing_since = None
            elif probe_armed and probe_failing_since is None:
                probe_failing_since = time.time()
            now = time.time()
            with _inflight_lock:
                inflight = dict(_inflight)
                idle = now - _last_completion
            unanswered = (probe_failing_since is not None
                          and now - probe_failing_since >= WEDGE_DUMP_SEC)
            wedged = idle >= WEDGE_DUMP_SEC and (len(inflight) >= WEDGE_MIN_INFLIGHT or unanswered)
            if not wedged:
                if diagnosed:
                    _watchdog_note("INFO", "Request threads are completing again.")
                diagnosed = False
                continue
            if not diagnosed:
                diagnosed = True
                path = _bounded(_dump_thread_stacks, 30, inflight, idle) or "(dump failed)"
                _what = ("Request threads WEDGED" if len(inflight) >= WEDGE_MIN_INFLIGHT
                         else "The manager does not answer its own /api/ping")
                _watchdog_note("ERROR", f"{_what}: {len(inflight)} in flight, none "
                                        f"completed for {idle/60:.0f} min. {_summarise_inflight(inflight)}. "
                                        f"Thread stacks: {path}")
            if idle >= WEDGE_RESTART_SEC:
                _watchdog_note("ERROR", f"Still wedged after {idle/60:.0f} min — restarting to recover.")
                _bounded(db_handler.sync_to_disk, 30)
                if _restart_self():
                    return   # this process is on its way out
                _watchdog_note("ERROR", "No automatic restart path available — restart the manager manually.")
                time.sleep(WEDGE_RESTART_SEC)   # don't repeat that every 30s
        except Exception as e:
            print(f"[!] watchdog error: {e}", flush=True)

@app.after_request
def add_security_headers(response):
    response.headers['Cross-Origin-Opener-Policy'] = 'same-origin'
    response.headers['Cross-Origin-Embedder-Policy'] = 'require-corp'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

@app.before_request
def csrf_protect():
    if request.method == "POST" and request.path.startswith(
            ('/api/admin_action', '/api/payouts/approve', '/api/payouts/unapprove',
             '/api/update_config')):
        origin = request.headers.get('Origin')
        referer = request.headers.get('Referer')
        target = origin or referer or ""
        # Compare the actual host component, not a substring: a naive
        # `request.host not in target` passes for evil-<host>.attacker.com
        # because it merely contains the host as a substring.
        from urllib.parse import urlparse
        target_host = urlparse(target).netloc
        if not target_host or target_host != request.host:
             return jsonify({"status": "error", "message": "CSRF Blocked: Origin Mismatch"}), 403

def check_auth(u, p):
    # Constant-time, like the worker and payout tokens.
    def _same(a, b):
        return secrets.compare_digest(str(a or '').encode('utf-8', 'replace'),
                                      str(b or '').encode('utf-8', 'replace'))
    return _same(u, ADMIN_USER) & _same(p, ADMIN_PASS)

def authenticate():
    return Response(
        'Could not verify your access level for that URL.\n'
        'You have to login with proper credentials', 401,
        {'WWW-Authenticate': 'Basic realm="Login Required"'})

def requires_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.authorization
        if not auth or not check_auth(auth.username, auth.password):
            return authenticate()
        return f(*args, **kwargs)
    return decorated

def requires_worker_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get('X-Worker-Token') or request.args.get('token')
        if token is None:
            # Previously a missing token was waved through entirely, so the
            # shared secret gated nothing. When REQUIRE_WORKER_TOKEN is on we
            # now reject tokenless requests too (regular workers always send
            # one). Left off => the old open behavior for a fully public setup.
            if REQUIRE_WORKER_TOKEN:
                return jsonify({"status": "error", "message": "Worker token required"}), 401
            return f(*args, **kwargs)
        # As bytes: compare_digest raises on a str with non-ASCII characters,
        # which made any such token an unauthenticated 500.
        if not secrets.compare_digest(str(token).encode('utf-8', 'replace'),
                                      str(WORKER_SECRET).encode('utf-8', 'replace')):
            return jsonify({"status": "error", "message": "Unauthorized Worker"}), 401
        return f(*args, **kwargs)
    return decorated

def requires_payout_auth(f):
    """Auth for the FractumCoin payout daemon on the Pi. Accepts either the
    dedicated X-Payout-Token (revocable, scoped — the admin password never
    lives on the Pi) or admin Basic auth as a testing fallback."""
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get('X-Payout-Token')
        # Header values are latin-1 in WSGI; compare as bytes so a stray high
        # byte yields a clean 401 rather than a TypeError 500 from compare_digest.
        if token and PAYOUT_TOKEN and secrets.compare_digest(
                str(token).encode('utf-8', 'ignore'), str(PAYOUT_TOKEN).encode('utf-8', 'ignore')):
            return f(*args, **kwargs)
        auth = request.authorization
        if auth and check_auth(auth.username, auth.password):
            return f(*args, **kwargs)
        # Failed auth on the money API is worth a log line — token brute-force
        # against payouts would otherwise be invisible.
        log_event("WARN", f"Payout API auth failure from {get_remote_address()}")
        return jsonify({"status": "error", "message": "Unauthorized"}), 401
    return decorated

def verify_upload(filepath, source_has_audio=None):
    """Validate a finished encode. Returns (ok, reason, duration_sec) — the
    duration comes from ffprobe, so earnings credit is based on what was
    actually delivered, not on what the worker claims.

    source_has_audio: True when the SOURCE is known to carry an audio track,
    so a silent upload can be rejected. None = unknown (skip that check)."""
    try:
        cmd = ['ffprobe', '-v', 'error', '-print_format', 'json', '-show_streams', '-show_format', filepath]
        # Bounded: this runs inside the /upload_result request handler, and an
        # ffprobe that never returns (a stalled filesystem, a pathological file)
        # used to pin one of gunicorn's few request threads for good.
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            return False, "FFprobe Error", 0.0

        data = json.loads(result.stdout)
        # Robust: a duration the container omits would otherwise read as 0,
        # which zeroes the worker's earned minutes for a perfectly good encode.
        duration = _probe_duration_robust(filepath, data) or 0.0
        video_count = 0
        audio_count = 0
        for stream in data.get('streams', []):
            if stream['codec_type'] == 'video':
                if stream.get('codec_name') != 'av1': return False, "Invalid Codec (Not AV1)", 0.0
                if int(stream.get('height', 0)) != 480: return False, "Invalid Height", 0.0
                video_count += 1
            elif stream['codec_type'] == 'audio':
                if stream.get('codec_name') != 'opus': return False, "Invalid Audio Codec", 0.0
                audio_count += 1

        if not video_count: return False, "No Video Stream", 0.0
        # A file ffprobe can open but that holds no video frames (a bare MP4
        # header) has no readable duration, which used to skip the length
        # check below and let it through as a finished encode.
        # (Counted always, not only when the duration is missing: such a
        # header can still claim a duration.)
        if _video_packet_count(filepath) == 0:
            return False, "Empty video (no frames)", 0.0
        # A second video stream is never a valid target layout, and is the
        # signature of an encode that mapped the video track twice instead of
        # video+audio (a worker whose probe found no audio index). Those files
        # verify as "AV1 at 480p" but play SILENTLY — 54 shipped before this
        # check existed.
        if video_count > 1:
            return False, f"Multiple video streams ({video_count}) — audio track was mis-mapped", 0.0
        if source_has_audio and not audio_count:
            return False, "No Audio Stream (source has audio)", 0.0
        return True, "Verified", duration
    except Exception as e:
        return False, str(e), 0.0

# ==============================================================================
# CHUNKED ENCODING (split one video across many workers)
# ==============================================================================

# Every video is encoded at CRF 57. Newer workers (3.11.0+) always use 57; older
# ones still pick it from the job's content profile (57 for 'live_action', 63
# otherwise), so the manager hands every job and chunk out as 'live_action'.
ENCODE_PROFILE = 'live_action'

def build_download_url(job_id, source_type, source_url):
    """Build the URL a worker should stream the source from."""
    if source_type == 'remote':
        base_url = source_url if source_url else REMOTE_SOURCE_URL
        return urljoin(base_url, quote(job_id)) if base_url else ""
    return f"{SERVER_URL_DISPLAY.rstrip('/')}/download_source/{quote(job_id, safe='/')}"

def _completed_path(job_id):
    """Absolute path of a job's finished encode, or None if the job id would
    escape COMPLETED_DIRECTORY (path-traversal guard, same as the upload path)."""
    p = os.path.abspath(os.path.join(COMPLETED_DIRECTORY, os.path.splitext(job_id)[0] + ".mp4"))
    return p if p.startswith(os.path.abspath(COMPLETED_DIRECTORY) + os.sep) else None

def _chunk_dir(job_id):
    """Directory where uploaded chunks for a job are stored (short + unique)."""
    safe = re.sub(r'[^a-zA-Z0-9_.-]', '_', job_id)[:60]
    tag = hashlib.md5(job_id.encode('utf-8', 'replace')).hexdigest()[:10]
    return os.path.join(CHUNK_STORE_DIR, f"{safe}_{tag}")

def _set_aside_output(job_id):
    """Move a job's finished file out of the way without deleting it.
    Returns (where it went or None, error text or None); (None, None) when
    there is no file. The file is only ever renamed, never copied: first into
    REPLACED_DIRECTORY (config; default 'replaced_media' next to the completed
    folder), and when that is on another disk, into '_replaced' inside the
    completed folder, which is always on the same one."""
    src = _completed_path(job_id)
    if not src or not os.path.isfile(src):
        return None, None
    root = os.path.abspath(COMPLETED_DIRECTORY)
    rel = os.path.relpath(src, root)
    outside = os.path.abspath(REPLACED_DIRECTORY or os.path.join(os.path.dirname(root), 'replaced_media'))
    last_err = None
    for base in (outside, os.path.join(root, '_replaced')):
        dst = os.path.join(base, rel)
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.replace(src, dst)
            return dst, None
        except OSError as e:
            last_err = str(e)
    return None, last_err


def _delete_replaced(dry_run=False):
    """Delete the set-aside outputs (see _set_aside_output) that have been
    replaced: the job is 'completed' again and its new file is in the library,
    is not empty and is newer than the set-aside one. Everything else is left
    alone and counted: 'waiting' (the job is not finished yet) or listed under
    'kept' with the reason. With dry_run nothing is deleted and the counts say
    what would be."""
    root = os.path.abspath(COMPLETED_DIRECTORY)
    outside = os.path.abspath(REPLACED_DIRECTORY or os.path.join(os.path.dirname(root), 'replaced_media'))
    with db_lock:
        conn = db_handler.get_connection()
        try:
            rows = conn.execute("SELECT id, status FROM jobs").fetchall()
        finally:
            conn.close()
    status = {}
    for jid, st in rows:
        p = _completed_path(jid)
        if p:
            status[os.path.relpath(p, root)] = st
    out = {"status": "ok", "dry_run": bool(dry_run), "deleted": 0, "bytes": 0, "waiting": 0, "kept": []}
    def _keep(rel, why):
        if len(out["kept"]) < 50:
            out["kept"].append({"file": rel.replace(os.sep, '/'), "reason": why})
    for base in (outside, os.path.join(root, '_replaced')):
        if not os.path.isdir(base):
            continue
        for dirpath, _dirs, names in os.walk(base, topdown=False):
            for name in names:
                if not name.lower().endswith('.mp4'):
                    continue
                old = os.path.join(dirpath, name)
                rel = os.path.relpath(old, base)
                new = os.path.join(root, rel)
                st = status.get(rel)
                try:
                    if st is None:
                        _keep(rel, "no job for this file")
                    elif st != 'completed':
                        out["waiting"] += 1
                    elif not os.path.isfile(new) or os.path.getsize(new) <= 0:
                        _keep(rel, "the job is completed but its file is not in the library")
                    elif os.path.getmtime(new) <= os.path.getmtime(old):
                        _keep(rel, "the file in the library is not newer than this one")
                    else:
                        size = os.path.getsize(old)
                        if not dry_run:
                            os.remove(old)
                        out["deleted"] += 1
                        out["bytes"] += size
                except OSError as e:
                    _keep(rel, str(e))
            if not dry_run and dirpath != base:
                try:
                    os.rmdir(dirpath)            # only when it is empty now
                except OSError:
                    pass
    return out


def _get_or_probe_source_duration(job_id, source_type, source_url, cached_dur):
    """Return the source video's duration in seconds, using the stored value if
    present, otherwise probing the source once and caching it on the job row.
    Returns 0.0 if it can't be determined (callers then skip the length check)."""
    try:
        if cached_dur and float(cached_dur) > 0:
            return float(cached_dur)
    except (TypeError, ValueError):
        pass
    if source_type == 'remote':
        src = build_download_url(job_id, 'remote', source_url)
    else:
        src = os.path.join(SOURCE_DIRECTORY, job_id.replace('/', os.sep))
        if not os.path.isfile(src):
            return 0.0
    probe = _probe_media(src, timeout=60) if src else None
    dur = probe['duration'] if probe else 0.0
    if dur > 0:
        with db_lock:
            conn = db_handler.get_connection()
            try:
                conn.execute("UPDATE jobs SET source_duration_sec=? WHERE id=? AND source_duration_sec IS NULL",
                             (dur, job_id))
                conn.commit()
            finally:
                conn.close()
    return dur

def _source_track_meta(job_id, source_type, source_url, stream_meta_json):
    """The job's stream layout as a dict, with the lengths of the source's
    picture and sound ('video_dur', 'audio_dur'). Layouts stored before those
    were recorded are completed by probing the source once (and saved)."""
    try:
        meta = json.loads(stream_meta_json) if stream_meta_json else {}
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    if meta.get('len_v') == TRACK_LENGTHS_VERSION:
        return meta
    if source_type == 'remote':
        src = build_download_url(job_id, 'remote', source_url)
    else:
        src = os.path.join(SOURCE_DIRECTORY, job_id.replace('/', os.sep))
        if not os.path.isfile(src):
            return meta
    fresh = _stream_meta_json(_probe_media(src, timeout=60)) if src else None
    if not fresh:
        return meta
    with db_lock:
        conn = db_handler.get_connection()
        try:
            conn.execute("UPDATE jobs SET stream_meta=? WHERE id=?", (fresh, job_id))
            conn.commit()
        finally:
            conn.close()
    return json.loads(fresh)

def _parse_rate(rate_str):
    """Parse an ffprobe frame-rate fraction like '24000/1001' into a float."""
    try:
        num, _, den = str(rate_str).partition('/')
        num = float(num); den = float(den) if den else 1.0
        return num / den if den else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0

def _duration_without_subtitle_overrun(data, fmt_dur):
    """The length of the film itself when a subtitle line outlasts it.

    A container's duration is the end of its last packet, subtitles included.
    One subtitle line with an absurd end time (in "Love Ranch" it ends 17
    minutes after the film does) therefore stretches the duration: the job is
    planned with chunks that do not exist, and a complete encode is rejected
    as truncated. When the container claims more than its longest video or
    audio stream, that stream's length is the real one. Stream lengths come
    from the stream itself or, in Matroska, from its DURATION tag; when
    neither is there, the container's figure is kept."""
    try:
        streams = data.get('streams', [])
        if not any(s.get('codec_type') == 'subtitle' for s in streams):
            return fmt_dur
        best = 0.0
        for s in streams:
            if s.get('codec_type') not in ('video', 'audio'):
                continue
            if (s.get('disposition') or {}).get('attached_pic'):
                continue
            val = 0.0
            try:
                val = float(s.get('duration') or 0)
            except (TypeError, ValueError):
                val = 0.0
            if val <= 0:
                tag = ''
                for k, v in (s.get('tags') or {}).items():
                    if k.upper().startswith('DURATION'):
                        tag = str(v)
                        break
                parts = tag.split(':')
                if len(parts) == 3:
                    try:
                        val = int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
                    except ValueError:
                        val = 0.0
            best = max(best, val)
        if best > 0 and fmt_dur > best + max(5.0, 0.01 * best):
            return best
    except Exception:
        pass
    return fmt_dur

def _stream_seconds(stream, matroska=False):
    """Length of one stream in seconds, 0.0 when not known. In Matroska only
    the stream's DURATION tag counts: the "duration" ffprobe prints there is
    the whole file's (for a sound track that ends 11 s before the picture it
    still reads as the picture's length), and a finished encode checked
    against it would be refused as cut short."""
    for k, v in (stream.get('tags') or {}).items():
        if k.upper().startswith('DURATION'):
            parts = str(v).split(':')
            if len(parts) == 3:
                try:
                    return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
                except ValueError:
                    break
    if matroska:
        return 0.0
    try:
        return max(0.0, float(stream.get('duration') or 0))
    except (TypeError, ValueError):
        return 0.0

TRACK_LENGTHS_VERSION = 2

def _probe_media(src, timeout=60):
    """ffprobe a local path or URL. Returns a dict with duration/stream layout,
    or None on failure."""
    try:
        cmd = ['ffprobe', '-v', 'error', '-print_format', 'json',
               '-show_streams', '-show_format']
        # Remote sources may sit behind an edge/WAF rule that blocks any
        # request without the worker token (bot protection on an otherwise
        # open directory) — authenticate exactly like the workers do.
        if WORKER_SECRET and isinstance(src, str) and src.startswith(('http://', 'https://')):
            cmd += ['-headers', f'X-Worker-Token: {WORKER_SECRET}\r\n']
        cmd.append(src)
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if res.returncode != 0:
            return None
        data = json.loads(res.stdout)
        dur = float(data.get('format', {}).get('duration') or 0)
        if dur <= 0:
            return None
        dur = _duration_without_subtitle_overrun(data, dur)
        try:
            format_start = float(data.get('format', {}).get('start_time') or 0)
        except (TypeError, ValueError):
            format_start = 0.0
        streams = data.get('streams', [])
        has_audio = any(s.get('codec_type') == 'audio' for s in streams)
        sub_codecs = ['subrip', 'ass', 'webvtt', 'mov_text', 'text', 'srt', 'ssa']
        has_subs = any(s.get('codec_type') == 'subtitle'
                       and s.get('codec_name', '').lower() in sub_codecs
                       for s in streams)

        # Pick the exact audio track and subtitle tracks a worker would choose,
        # so the worker can be handed this layout and skip its own (slow, over
        # HTTP) probe. This MUST mirror the worker's selection logic verbatim.
        audio_index = None; audio_channels = 2; subtitle_indices = []
        audio_codec = None; subtitle_codecs = []
        audio_streams = [s for s in streams if s.get('codec_type') == 'audio']
        if audio_streams:
            audio_index = audio_streams[0].get('index')
            for s in audio_streams:
                if s.get('tags', {}).get('language', '').lower() in ('eng', 'en', 'english'):
                    audio_index = s.get('index'); break
            for s in audio_streams:
                if s.get('index') == audio_index:
                    try: audio_channels = int(s.get('channels', 2))
                    except (TypeError, ValueError): audio_channels = 2
                    audio_codec = str(s.get('codec_name') or '').lower() or None
                    break
        for s in streams:
            if (s.get('codec_type') == 'subtitle'
                    and s.get('codec_name', '').lower() in sub_codecs):
                subtitle_indices.append(s.get('index'))
                subtitle_codecs.append(s.get('codec_name', '').lower())
        # How long the picture and the chosen sound track themselves are. The
        # container's duration is that of its longest stream, so it cannot
        # show that one of them was cut short in an encode.
        video_dur = audio_dur = 0.0
        _mkv = any(x in str((data.get('format') or {}).get('format_name') or '') for x in ('matroska', 'webm'))
        for s in streams:
            if s.get('codec_type') == 'video' and not (s.get('disposition') or {}).get('attached_pic'):
                video_dur = _stream_seconds(s, _mkv)
                break
        for s in audio_streams:
            if s.get('index') == audio_index:
                audio_dur = _stream_seconds(s, _mkv)
                break
        audio_start = None
        first_audio = next((s for s in streams if s.get('codec_type') == 'audio'), None)
        if first_audio is not None:
            try: audio_start = float(first_audio.get('start_time') or 0)
            except (TypeError, ValueError): audio_start = None

        # Frame-rate info of the first video stream — chunk boundaries must be
        # snapped to the frame grid, which is only well-defined for CFR sources.
        fps = 0.0; start_time = 0.0; is_cfr = False; fps_rational = None
        video = next((s for s in streams if s.get('codec_type') == 'video'), None)
        if video:
            r_rate = _parse_rate(video.get('r_frame_rate', '0/1'))
            avg_rate = _parse_rate(video.get('avg_frame_rate', '0/1'))
            try: start_time = float(video.get('start_time') or 0)
            except (TypeError, ValueError): start_time = 0.0
            fps = r_rate
            # Exact fraction (e.g. "24000/1001") — handed to chunk workers so
            # they can pin the encoder time base (see stream_meta 'fps').
            _rr = str(video.get('r_frame_rate') or '')
            if re.fullmatch(r'[1-9]\d*/[1-9]\d*', _rr):
                fps_rational = _rr
            # CFR when the container's average rate agrees with the nominal rate
            is_cfr = (r_rate > 0 and avg_rate > 0 and abs(r_rate - avg_rate) / r_rate < 0.005)
        return {
            "duration": dur, "has_audio": has_audio, "has_subs": has_subs,
            "fps": fps, "start_time": start_time, "cfr": is_cfr,
            "fps_rational": fps_rational,
            "format_start": format_start, "audio_start": audio_start,
            "audio_index": audio_index, "audio_channels": audio_channels,
            "subtitle_indices": subtitle_indices,
            "audio_codec": audio_codec, "subtitle_codecs": subtitle_codecs,
            "video_dur": video_dur, "audio_dur": audio_dur,
        }
    except Exception:
        return None


def _stream_meta_json(probe):
    """Build the compact stream-layout blob handed to workers so they can skip
    their own probe. Returns a JSON string, or None if the probe is unusable."""
    if not probe:
        return None
    try:
        return json.dumps({
            "duration": probe.get("duration") or 0,
            "audio_index": probe.get("audio_index"),
            "audio_channels": probe.get("audio_channels") or 2,
            "subtitle_indices": probe.get("subtitle_indices") or [],
            # Exact frame rate fraction ("24000/1001"). Chunk workers pin the
            # encoder time base with it: ffmpeg 7.x doesn't propagate a frame
            # rate through setpts with -fps_mode passthrough, so libsvtav1
            # falls back to 1/time_base (1000 fps on MKV) and refuses to start
            # ("The maximum allowed frame rate is 240 fps").
            "fps": probe.get("fps_rational"),
            # For building the audio track from chunk slices (see
            # AUDIO_FROM_CHUNKS): the container start time anchors the
            # track's timestamps exactly where a worker's own pass puts them.
            "format_start": probe.get("format_start") or 0,
            "audio_codec": probe.get("audio_codec"),
            "subtitle_codecs": probe.get("subtitle_codecs") or [],
            # Lengths of the picture and of the chosen sound track (0 = not
            # known): what a finished encode's tracks are checked against.
            "video_dur": round(float(probe.get("video_dur") or 0), 3),
            "audio_dur": round(float(probe.get("audio_dur") or 0), 3),
            # How the two lengths were measured. Version 1 (a few hours on
            # 2026-12-23) took a Matroska sound track's length from a field
            # that holds the whole file's; such lengths are not used.
            "len_v": TRACK_LENGTHS_VERSION,
        })
    except (TypeError, ValueError):
        return None

def _plan_chunks(duration_sec, fps, start_time=0.0):
    """Return a list of (start, dur) video chunk ranges, or None if not worth splitting.

    Boundaries are snapped to half a frame BEFORE a source frame time, so every
    cut falls cleanly between two frames: chunk N's `-t` window ends exactly
    where chunk N+1's accurate `-ss` seek begins — no duplicated or dropped
    boundary frames, which keeps A/V sync exact after concatenation."""
    if not fps or fps <= 0:
        return None
    if duration_sec < CHUNK_DURATION_SEC * 1.5:
        return None
    # Ceil, not round: no chunk may exceed CHUNK_DURATION_SEC. Browser (wasm)
    # workers advertise a max chunk length and are only handed chunks at or
    # under it — with round(), a 290s video split at target 120 produced two
    # 145s chunks that NO default browser could take, wedging the job.
    n = max(2, math.ceil(duration_sec / CHUNK_DURATION_SEC))
    n = min(n, 400)
    target = duration_sec / n
    bounds = [0.0]
    for i in range(1, n):
        frame_no = round(i * target * fps)
        b = start_time + (frame_no - 0.5) / fps
        bounds.append(round(max(b, 0.0), 5))
    ranges = []
    for i in range(n):
        start = bounds[i]
        end = duration_sec if i == n - 1 else bounds[i + 1]
        if end - start <= 0:
            return None  # degenerate plan (absurd fps/duration metadata)
        ranges.append((start, round(end - start, 5)))
    return ranges

def _pending_chunks_exist(folder_filter):
    """True when any split job still has pending chunks, IGNORING per-worker
    capability filters (video_only / max_chunk_sec). Used to distinguish a
    genuinely empty chunk pool from 'chunks exist but this worker can't take
    them' — the latter must NOT trigger splitting another queued job."""
    with db_lock:
        conn = db_handler.get_connection()
        try:
            q = ("SELECT 1 FROM chunks c JOIN jobs j ON j.id = c.job_id "
                 "WHERE c.status='pending' AND j.status='processing' AND COALESCE(j.chunked,0)=1 "
                 # not a chunk anyone can take: the manager builds that track itself
                 "AND NOT (c.kind='audio' AND COALESCE(j.audio_mode,'')='slices')")
            params = []
            if folder_filter:
                q += " AND j.id LIKE ?"
                params.append(f"{folder_filter}%")
            return conn.execute(q + " LIMIT 1", params).fetchone() is not None
        finally:
            conn.close()

def _resolve_folder_filter(series_id):
    """Map a numeric series_id to its folder prefix, or None."""
    if not _is_int_text(series_id):
        return None
    for s in get_series_list()[0]:
        if s['id'] == int(series_id):
            return s['folder']
    return None

def _remove_chunk_dir_async(job_id):
    """Delete a job's chunk files off-thread — chunk dirs can hold gigabytes
    and callers usually hold db_lock."""
    threading.Thread(target=shutil.rmtree, args=(_chunk_dir(job_id),),
                     kwargs={'ignore_errors': True}, daemon=True).start()

def _chunk_plan_path(job_id):
    return os.path.join(_chunk_dir(job_id), "plan.json")

def _save_chunk_plan(job_id, ranges, has_track):
    """Persist the chunk plan next to the uploaded chunk files. The plan is
    deterministic (same source duration/fps → identical boundaries), so when a
    requeued job is split again, any preserved chunk file that matches this
    manifest is restored as completed instead of being re-encoded."""
    try:
        os.makedirs(_chunk_dir(job_id), exist_ok=True)
        with open(_chunk_plan_path(job_id), 'w') as f:
            json.dump({"ranges": [[s, d] for s, d in ranges], "has_track": bool(has_track)}, f)
    except OSError as e:
        log_event("WARN", f"Could not save chunk plan manifest: {e}", job_id)

def _restore_completed_chunks(c, job_id, ranges, has_track, now):
    """Re-mark chunk rows completed for uploads preserved from a previous
    round of this job. Only applies when the saved manifest matches the NEW
    plan exactly — a mismatch (CHUNK_DURATION_SEC changed, source replaced)
    deletes the stale files so old-plan chunks can never tile into a new-plan
    assembly. Returns the number of restored chunks. No earnings are recorded
    here: the original uploader was credited when the chunk first arrived."""
    cdir = _chunk_dir(job_id)
    plan_path = _chunk_plan_path(job_id)
    if not os.path.isfile(plan_path):
        return 0
    try:
        with open(plan_path) as f:
            old = json.load(f)
        old_ranges = [(float(s), float(d)) for s, d in old.get("ranges", [])]
    except (OSError, ValueError, TypeError):
        old_ranges = None
    same = (old_ranges is not None
            and len(old_ranges) == len(ranges)
            and bool(old.get("has_track")) == bool(has_track)
            and all(abs(a - x) < 0.001 and abs(b - y) < 0.001
                    for (a, b), (x, y) in zip(old_ranges, ranges)))
    if not same:
        # Those uploads will never be part of a finished file, and the new
        # plan's chunks earn their own credit.
        _void_provisional_chunk_credit(c, job_id)
        # Synchronous removal (only of our own files): the async rmtree could
        # race the fresh plan.json written right after this returns.
        try:
            for name in os.listdir(cdir):
                if re.fullmatch(r'(video_\d+|audio_track)\.mp4|plan\.json|aslice_\d+\.mka|aslice_list\.txt', name):
                    try: os.remove(os.path.join(cdir, name))
                    except OSError: pass
        except OSError:
            pass
        return 0
    restored = 0
    for i in range(len(ranges)):
        p = os.path.join(cdir, f"video_{i}.mp4")
        if os.path.isfile(p) and os.path.getsize(p) > 1024:
            c.execute("UPDATE chunks SET status='completed', progress=100, worker_id='(restored)', "
                      "uploaded_path=?, last_updated=? WHERE job_id=? AND kind='video' AND chunk_index=?",
                      (p, now, job_id, i))
            restored += c.rowcount
    if has_track:
        p = os.path.join(cdir, "audio_track.mp4")
        if os.path.isfile(p) and os.path.getsize(p) > 1024:
            c.execute("UPDATE chunks SET status='completed', progress=100, worker_id='(restored)', "
                      "uploaded_path=?, last_updated=? WHERE job_id=? AND kind='audio' AND chunk_index=-1",
                      (p, now, job_id))
            restored += c.rowcount
    return restored

def _requeue_job_whole(conn, job_id, reason, penalize=True, disable_chunking=True, only_if_assembling=False):
    """Chunking gave up on this job: drop chunk state and put it back in the queue.

    penalize:        count this as a failure (encode/verify problems). Off for
                     no-fault paths like 'no workers were online'.
    disable_chunking: set chunkable=0 so the job is encoded whole next time.
                     Off when chunking itself wasn't at fault.
    only_if_assembling: for the assembly's own failure paths. Assembly runs for
                     a long time without the lock; if the job was meanwhile
                     completed (by another assembly of it), reset or re-claimed
                     whole, it is no longer the assembly's to requeue."""
    c = conn.cursor()
    c.execute("SELECT COALESCE(fail_count, 0), status, COALESCE(chunked, 0) FROM jobs WHERE id=?", (job_id,))
    row = c.fetchone()
    if row is None:
        return
    if only_if_assembling and not (row[1] == 'processing' and row[2] == 1):
        return
    new_fc = row[0] + (1 if penalize else 0)
    new_status = 'permanently_failed' if new_fc >= 5 else 'queued'
    if new_status == 'permanently_failed':
        # The chunk uploads are thrown away below, so their credit can never
        # become part of a finished file.
        _void_provisional_chunk_credit(conn, job_id)
    c.execute("DELETE FROM chunks WHERE job_id=?", (job_id,))
    c.execute("UPDATE jobs SET status=?, chunked=0, chunkable=?, progress=0, worker_id=NULL, "
              "started_at=NULL, fail_count=?, last_updated=? WHERE id=?",
              (new_status, 0 if disable_chunking else None, new_fc, datetime.now(), job_id))
    # Commit before log_event opens its own write connection, otherwise the
    # pending transaction on `conn` would block it (SQLite single-writer).
    conn.commit()
    # Completed chunk FILES are preserved (only the rows go): the chunk plan is
    # deterministic, so if this job is ever split again the finished uploads
    # are restored instead of re-encoded. They're cleaned up when the job
    # completes (whole or assembled), is deleted, or dies permanently.
    if new_status == 'permanently_failed':
        _remove_chunk_dir_async(job_id)
        log_event("WARN", f"Chunked encode abandoned ({reason}). Job permanently failed.", job_id)
    else:
        log_event("WARN", f"Chunked encode abandoned ({reason}). Job requeued; "
                          "completed chunk uploads preserved for reuse.", job_id)

def _update_job_chunk_progress(conn, job_id):
    """Recompute aggregate job progress from its chunks (call with db_lock held)."""
    c = conn.cursor()
    c.execute("SELECT COUNT(*), SUM(CASE WHEN status='completed' THEN 100 ELSE COALESCE(progress, 0) END) "
              "FROM chunks WHERE job_id=?", (job_id,))
    total, score = c.fetchone()
    if not total:
        return
    pct = min(99, int((score or 0) / total))  # 100 is reserved for the assembled result
    c.execute("UPDATE jobs SET progress=?, last_updated=? WHERE id=? AND status='processing'",
              (pct, datetime.now(), job_id))

# ==============================================================================
# SOURCE OUTAGE BREAKER
# ==============================================================================
# When the media host goes down, every worker fails instantly on every job it
# is handed, and the failure is counted against the JOB: fail_count climbs to
# permanently_failed and chunking gets disabled. A Cloudflare 526 on the source
# for one morning turned 78 healthy movies into permanently_failed and demoted
# ~1,000 more to whole-file-only. The queue was being eaten at the speed the
# workers could poll.
#
# Nothing is wrong with those jobs, so nothing should be held against them, and
# handing out more work during an outage only widens the damage. Recognise the
# condition, stop counting it, and stop dealing.

SOURCE_OUTAGE_THRESHOLD = 5     # distinct failures before we call it an outage
SOURCE_OUTAGE_WINDOW_SEC = 180  # ...within this window
SOURCE_OUTAGE_COOLDOWN_SEC = 300

# The worker says so itself (worker >= 3.6.0 classifies this before reporting);
# the rest are for older workers and for the manager's own probe failures.
_SOURCE_DOWN_MARKERS = (
    'could not read the source',
    'could not read the local source file',   # worker 3.13.0+, --local-source
    'server returned 5xx',
    'http error 5',
    'error opening input',
    'server returned 429',
)

_source_fail_times = collections.deque(maxlen=64)
_source_outage_until = 0.0
_source_lock = threading.Lock()

def _is_source_failure(reason):
    low = (reason or '').lower()
    return any(m in low for m in _SOURCE_DOWN_MARKERS)

def _is_worker_abort(reason):
    """A worker giving a whole-file job back through no fault of the job's:
    it was stopped, restarted for an update, hit its quota, or could not
    resume a partial encode. These must not count toward permanently_failed."""
    low = (reason or '').strip().lower()
    return low.startswith('aborted') or low.startswith('resume failed')

def _note_source_failure():
    """Record a source-read failure; open the breaker once they cluster."""
    global _source_outage_until
    now = time.time()
    opened = 0
    with _source_lock:
        _source_fail_times.append(now)
        recent = [t for t in _source_fail_times if now - t <= SOURCE_OUTAGE_WINDOW_SEC]
        if len(recent) >= SOURCE_OUTAGE_THRESHOLD and now >= _source_outage_until:
            _source_outage_until = now + SOURCE_OUTAGE_COOLDOWN_SEC
            opened = len(recent)
    # Logged only after _source_lock is released: log_event takes db_lock, and
    # a chunk failure report used to arrive here already holding db_lock. With
    # the two locks taken in opposite orders, two failure reports during a
    # source outage could stop every request for good.
    if opened:
        log_event("ERROR", f"Source appears to be DOWN ({opened} read failures in "
                           f"{SOURCE_OUTAGE_WINDOW_SEC}s). Pausing job hand-out for "
                           f"{SOURCE_OUTAGE_COOLDOWN_SEC}s; jobs are NOT being penalised.")

def _note_source_ok():
    """Something was read successfully — the source is back."""
    global _source_outage_until
    with _source_lock:
        was_down = _source_outage_until > time.time()
        _source_fail_times.clear()
        _source_outage_until = 0.0
    if was_down:
        log_event("INFO", "Source is reachable again; resuming job hand-out.")

def _source_is_down():
    with _source_lock:
        return time.time() < _source_outage_until

def _is_local_source_failure(reason):
    """The worker was reading its OWN copy of the file (--local-source): a
    failure says nothing about the source host, so it must not feed the
    outage breaker."""
    return 'local source file' in (reason or '').lower()

# A machine that fails to read the same job's source twice is not given that
# job again for a while. "Could not read the source" is treated as no fault of
# the job (so an outage cannot push jobs to permanently_failed), which also
# meant nothing ever stopped one machine from failing the same job forever:
# a volunteer's damaged local copy of one film was handed back to the same
# slot 16 times in 28 hours while every other worker could have done it.
WORKER_JOB_EXCLUDE_AFTER = 2           # source-read failures, same machine + job
WORKER_JOB_EXCLUDE_SEC = 12 * 3600
_WJ_FAILS = {}                         # (machine, job_id) -> [failure times]
_WJ_EXCLUDED = {}                      # (machine, job_id) -> excluded until
_WJ_LOCK = threading.Lock()

def _machine_of(worker_id):
    """'name-Box-3' -> 'name-Box': one machine's job slots counted together."""
    w = str(worker_id or '')
    head, _, tail = w.rpartition('-')
    return head if head and tail.isdigit() else w

def _note_worker_job_source_failure(worker_id, job_id):
    """Count a source-read failure against this machine for this job. Not
    while the source is known to be down: then every machine fails alike."""
    if not worker_id or not job_id or _source_is_down():
        return
    key = (_machine_of(worker_id), job_id)
    now = time.time()
    newly = False
    with _WJ_LOCK:
        times = [t for t in _WJ_FAILS.get(key, []) if now - t < WORKER_JOB_EXCLUDE_SEC] + [now]
        _WJ_FAILS[key] = times
        if len(times) >= WORKER_JOB_EXCLUDE_AFTER and _WJ_EXCLUDED.get(key, 0) < now:
            _WJ_EXCLUDED[key] = now + WORKER_JOB_EXCLUDE_SEC
            _WJ_FAILS.pop(key, None)
            newly = True
        if len(_WJ_FAILS) > 5000:      # bound memory: drop the stalest keys
            for k in sorted(_WJ_FAILS, key=lambda k: _WJ_FAILS[k][-1])[:1000]:
                _WJ_FAILS.pop(k, None)
    if newly:
        log_event("WARN", f"{key[0]} could not read this source {WORKER_JOB_EXCLUDE_AFTER} times; "
                          f"not giving it to that machine for {WORKER_JOB_EXCLUDE_SEC // 3600} h "
                          "so another worker can take it.", job_id)

# One machine must not be able to fail a job to death by itself. On
# 2026-11-21 a single browser worker failed 14 jobs five times each in one
# evening and every one of them ended up permanently_failed, although any
# other worker could have encoded them. Two rules, both about failures that
# COUNT against a job (source-read failures and worker aborts never do):
#   1. a machine that fails the same job twice is not given that job again
#      for a week, so reaching the 5 failures that end a job takes at least
#      three different machines;
#   2. a machine that fails four different jobs in a row with no accepted
#      upload in between gets no work for an hour (doubling up to 12 h),
#      because by then the problem is the machine, not the jobs.
# Kept in a small file so a manager restart does not forget it.
WORKER_JOB_FAIL_EXCLUDE_AFTER = 2
WORKER_JOB_FAIL_EXCLUDE_SEC = 7 * 86400
MACHINE_SICK_AFTER_JOBS = 4
MACHINE_SICK_BASE_SEC = 3600
MACHINE_SICK_MAX_SEC = 12 * 3600
_WJ_COUNTED = {}                       # (machine, job_id) -> [counted failure times]
_MACHINE_HEALTH = {}                   # machine -> {"jobs": [...], "level": n, "until": t}
_WJ_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'worker_exclusions.json')

def _save_wj_state():
    """Write the exclusions and machine pauses to disk (best effort)."""
    now = time.time()
    try:
        with _WJ_LOCK:
            state = {
                "excluded": [[m, j, t] for (m, j), t in _WJ_EXCLUDED.items() if t > now],
                "machines": {m: {"level": h.get("level", 0), "until": h.get("until", 0)}
                             for m, h in _MACHINE_HEALTH.items() if h.get("until", 0) > now},
            }
        tmp = _WJ_STATE_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(state, f)
        os.replace(tmp, _WJ_STATE_FILE)
    except Exception:
        pass

def _load_wj_state():
    now = time.time()
    try:
        with open(_WJ_STATE_FILE) as f:
            state = json.load(f)
        with _WJ_LOCK:
            for m, j, t in state.get("excluded", []):
                if isinstance(t, (int, float)) and t > now:
                    _WJ_EXCLUDED[(str(m), str(j))] = float(t)
            for m, h in (state.get("machines") or {}).items():
                if float(h.get("until", 0)) > now:
                    _MACHINE_HEALTH[str(m)] = {"jobs": [], "level": int(h.get("level", 0)),
                                               "until": float(h["until"])}
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[!] Could not read {os.path.basename(_WJ_STATE_FILE)}: {e}")

_load_wj_state()

def _note_worker_job_failure(worker_id, job_id):
    """A failure that counted against job_id was reported by worker_id."""
    if not worker_id or not job_id:
        return
    machine = _machine_of(worker_id)
    key = (machine, job_id)
    now = time.time()
    excluded = paused = 0
    with _WJ_LOCK:
        times = [t for t in _WJ_COUNTED.get(key, []) if now - t < WORKER_JOB_FAIL_EXCLUDE_SEC] + [now]
        _WJ_COUNTED[key] = times
        if len(times) >= WORKER_JOB_FAIL_EXCLUDE_AFTER:
            _WJ_COUNTED.pop(key, None)
            if _WJ_EXCLUDED.get(key, 0) < now + WORKER_JOB_FAIL_EXCLUDE_SEC - 60:
                excluded = len(times)
            _WJ_EXCLUDED[key] = now + WORKER_JOB_FAIL_EXCLUDE_SEC
        for d in (_WJ_COUNTED, _WJ_EXCLUDED):      # bound memory
            if len(d) > 5000:
                for k in sorted(d, key=lambda k: d[k][-1] if isinstance(d[k], list) else d[k])[:1000]:
                    d.pop(k, None)
        h = _MACHINE_HEALTH.setdefault(machine, {"jobs": [], "level": 0, "until": 0})
        if job_id not in h["jobs"]:
            h["jobs"].append(job_id)
        if len(h["jobs"]) >= MACHINE_SICK_AFTER_JOBS and h["until"] <= now:
            h["level"] = min(h.get("level", 0) + 1, 8)
            paused = min(MACHINE_SICK_BASE_SEC * 2 ** (h["level"] - 1), MACHINE_SICK_MAX_SEC)
            h["until"] = now + paused
            h["jobs"] = []
        if len(_MACHINE_HEALTH) > 2000:
            for m in sorted(_MACHINE_HEALTH, key=lambda m: _MACHINE_HEALTH[m].get("until", 0))[:500]:
                _MACHINE_HEALTH.pop(m, None)
    if excluded or paused:
        _save_wj_state()
    if excluded:
        log_event("WARN", f"{machine} failed this job {excluded} times; not giving it to that machine "
                          f"for {WORKER_JOB_FAIL_EXCLUDE_SEC // 86400} days so other workers decide whether "
                          "the job or the machine is the problem.", job_id)
    if paused:
        log_event("WARN", f"{machine} failed {MACHINE_SICK_AFTER_JOBS} different jobs in a row with nothing "
                          f"accepted in between; giving it no work for {paused // 60} minutes.")

def _note_machine_success(worker_id):
    """An upload from this machine was accepted: it is healthy."""
    if not worker_id:
        return
    with _WJ_LOCK:
        h = _MACHINE_HEALTH.get(_machine_of(worker_id))
        if h and h.get("until", 0) <= time.time():
            _MACHINE_HEALTH.pop(_machine_of(worker_id), None)

def _clear_job_exclusions(job_id=None):
    """An admin retried job_id (None: every failed job): every machine may
    take it again."""
    with _WJ_LOCK:
        for d in (_WJ_EXCLUDED, _WJ_COUNTED, _WJ_FAILS):
            for k in [k for k in d if job_id is None or k[1] == job_id]:
                d.pop(k, None)
    _save_wj_state()

def _machine_paused_for(worker_id):
    """Seconds this worker's machine still gets no work (0 = not paused)."""
    if not worker_id:
        return 0
    with _WJ_LOCK:
        h = _MACHINE_HEALTH.get(_machine_of(worker_id))
        return max(0, int(h["until"] - time.time())) if h else 0

# Queued LOCAL jobs whose file is not on disk (e.g. a folder taken down for a
# while). Handing them out only produced 404 loops on workers and pushed the
# jobs to permanently_failed; they are skipped instead and offered again once
# the file is back (re-checked every LOCAL_MISSING_RECHECK_SEC).
LOCAL_MISSING_RECHECK_SEC = 600
_LOCAL_MISSING = {}                    # job_id -> time it may be re-checked
_LOCAL_MISSING_LOG = {"t": 0.0}

def _local_source_present(job_id):
    """True when a local job's file exists on the manager. A missing file is
    remembered for LOCAL_MISSING_RECHECK_SEC so the queue scan skips it."""
    path = os.path.join(SOURCE_DIRECTORY, str(job_id).replace('/', os.sep))
    if os.path.isfile(path):
        _LOCAL_MISSING.pop(job_id, None)
        return True
    _LOCAL_MISSING[job_id] = time.time() + LOCAL_MISSING_RECHECK_SEC
    if time.time() - _LOCAL_MISSING_LOG["t"] > 600:
        _LOCAL_MISSING_LOG["t"] = time.time()
        threading.Thread(target=log_event, daemon=True, args=(
            "WARN", f"Skipping queued local job(s) whose source file is missing on the manager "
                    f"({len(_LOCAL_MISSING)} known so far, e.g. this one). They stay queued and are "
                    "handed out again once the file is back.", job_id)).start()
    return False

def _missing_local_ids(limit=500):
    now = time.time()
    for k in [k for k, t in _LOCAL_MISSING.items() if t <= now]:
        _LOCAL_MISSING.pop(k, None)
    return list(_LOCAL_MISSING)[:limit]

def _jobs_excluded_for(worker_id, limit=300):
    """Job ids this worker's machine should not be given right now."""
    if not worker_id:
        return []
    machine = _machine_of(worker_id)
    now = time.time()
    with _WJ_LOCK:
        for k in [k for k, t in _WJ_EXCLUDED.items() if t <= now]:
            _WJ_EXCLUDED.pop(k, None)
        return [j for (mch, j) in _WJ_EXCLUDED if mch == machine][:limit]

def _register_chunk_failure(job_id, kind, chunk_index, worker_id, reason):
    """A worker reported a chunk failure (or its upload failed verification)."""
    source_failure = False
    with db_lock:
        conn = db_handler.get_connection()
        try:
            c = conn.cursor()
            c.execute("SELECT COALESCE(fail_count, 0), status, worker_id FROM chunks WHERE job_id=? AND kind=? AND chunk_index=?",
                      (job_id, kind, chunk_index))
            row = c.fetchone()
            if row is None:
                conn.commit()
                return
            # Only the worker currently assigned to an in-flight chunk may fail it —
            # ignores stray/duplicate reports that could otherwise kill a healthy job.
            if row[1] != 'processing' or (row[2] and worker_id and row[2] != worker_id):
                conn.commit()
                return
            # A source we cannot read is not this chunk's fault. Hand it back
            # unpenalised so the outage cannot exhaust CHUNK_MAX_FAILS and drag
            # the whole job out of chunked mode.
            if _is_source_failure(reason):
                c.execute("UPDATE chunks SET status='pending', worker_id=NULL, progress=0, "
                          "last_updated=? WHERE job_id=? AND kind=? AND chunk_index=?",
                          (datetime.now(), job_id, kind, chunk_index))
                conn.commit()
                source_failure = True
            else:
                new_fc = row[0] + 1
                if new_fc >= CHUNK_MAX_FAILS:
                    _requeue_job_whole(conn, job_id, f"chunk {kind}#{chunk_index} failed {new_fc}x: {reason}")
                else:
                    c.execute("UPDATE chunks SET status='pending', worker_id=NULL, progress=0, "
                              "fail_count=?, last_updated=? WHERE job_id=? AND kind=? AND chunk_index=?",
                              (new_fc, datetime.now(), job_id, kind, chunk_index))
                conn.commit()
        finally:
            conn.close()
    # Everything below takes other locks, so it runs after db_lock is released
    # (see _note_source_failure).
    if source_failure:
        if not _is_local_source_failure(reason):
            _note_source_failure()
        _note_worker_job_source_failure(worker_id, job_id)
        log_event("WARN", f"Chunk {kind}#{chunk_index} returned unpenalised "
                          f"(source unreadable): {reason}", job_id)
        return
    log_event("WARN", f"Chunk {kind}#{chunk_index} failed on {worker_id}: {reason}", job_id)
    _note_worker_job_failure(worker_id, job_id)

# A source that could not be probed this time is not a property of the file.
# The probe runs over HTTP with a 20s budget (it sits inside a /get_chunk
# request), and a slow origin, a Cloudflare 522 or a big matroska header can
# miss that on a perfectly chunkable file. That miss used to set chunkable=0
# PERMANENTLY and silently — no log line — and since a worker only reaches
# /get_job when /get_chunk is empty, those jobs then sat untouched for months.
PROBE_FAILS_BEFORE_WHOLE = 3
PROBE_RETRY_DELAY_SEC = 600
_PROBE_FAILS = {}
# job_id -> time before which it must not be picked for a split again. Without
# this the same job sits at the head of the queue and is re-probed on every
# poll: its three misses land inside one short blip, and nothing else can be
# split while it hogs the turn.
_PROBE_RETRY_AT = {}

# Whole-file-only jobs (genuinely unchunkable: VFR, >240 fps, A/V start skew)
# get a share of NORMAL workers instead of waiting for a --no-chunks worker.
# Capped so the swarm keeps chunking: at most this many whole-file jobs run at
# once, counting every whole-file job in flight, whoever is encoding it.
WHOLEFILE_SHARE_SLOTS = 2

def _wholefile_share_available(folder_filter, max_size_mb):
    """True when this worker should take a whole-file-only job instead of
    splitting another: one is queued (and fits the worker's filters) and
    fewer than WHOLEFILE_SHARE_SLOTS whole-file jobs are already running."""
    try:
        with read_lock():
            conn = db_handler.get_connection()
            try:
                c = conn.cursor()
                c.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('processing','downloading','uploading') "
                          "AND COALESCE(chunked,0)=0 AND worker_id IS NOT NULL AND worker_id NOT LIKE '(%'")
                if c.fetchone()[0] >= WHOLEFILE_SHARE_SLOTS:
                    return False
                q = ["status='queued'", "COALESCE(chunkable,1)=0", "COALESCE(fail_count,0) < 5"]
                params = []
                if _is_int_text(max_size_mb):
                    q.append("file_size <= ?"); params.append(int(max_size_mb) * 1024 * 1024)
                if folder_filter:
                    q.append("id LIKE ?"); params.append(f"{folder_filter}%")
                c.execute(f"SELECT 1 FROM jobs WHERE {' AND '.join(q)} LIMIT 1", tuple(params))
                return c.fetchone() is not None
            finally:
                conn.close()
    except Exception:
        return False

def _claim_job_for_split(folder_filter, max_size_mb, worker_id=None):
    """Pick the next queued, chunk-eligible job and mark it as being split.
    Returns the job row dict or None. Runs entirely under db_lock."""
    with db_lock:
        conn = db_handler.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            params = []
            query_parts = ["status='queued'", "COALESCE(fail_count,0) < 5", "COALESCE(chunkable,1)=1"]
            _excl = _jobs_excluded_for(worker_id) + _missing_local_ids()
            if _excl:
                query_parts.append(f"id NOT IN ({','.join('?' * len(_excl))})")
                params.extend(_excl)
            if _is_int_text(max_size_mb):
                query_parts.append("file_size > 0 AND file_size <= ?")
                params.append(int(max_size_mb) * 1024 * 1024)
            if folder_filter:
                query_parts.append("id LIKE ?")
                params.append(f"{folder_filter}%")
            # Skip jobs whose last probe missed until their retry time comes up.
            _now = time.time()
            for _jid in [j for j, t in _PROBE_RETRY_AT.items() if t <= _now]:
                _PROBE_RETRY_AT.pop(_jid, None)
            _deferred = list(_PROBE_RETRY_AT)[:500]
            if _deferred:
                query_parts.append(f"id NOT IN ({','.join('?' * len(_deferred))})")
                params.extend(_deferred)
            # Prefer remote sources first, mirroring /get_job's search order
            sql = ("SELECT id, filename, file_size, source_type, source_url, content_profile "
                   f"FROM jobs WHERE {' AND '.join(query_parts)} "
                   "ORDER BY COALESCE(queue_later,0), CASE WHEN source_type='remote' THEN 0 ELSE 1 END, id ASC LIMIT 1")
            c = conn.cursor()
            c.execute(sql, tuple(params))
            row = c.fetchone()
            _skip = []
            while row is not None and row['source_type'] != 'remote' and not _local_source_present(row['id']):
                _skip.append(row['id'])
                if len(_skip) >= 200:
                    return None
                sql2 = sql.replace(" ORDER BY", f" AND id NOT IN ({','.join('?' * len(_skip))}) ORDER BY", 1)
                c.execute(sql2, tuple(params + _skip))
                row = c.fetchone()
            if row is None:
                return None
            job = dict(row)
            # '(chunking)' marks the short-lived probe/split window; the
            # maintenance loop clears it if the split crashes mid-way.
            c.execute("UPDATE jobs SET status='processing', worker_id='(chunking)', "
                      "last_updated=?, started_at=? WHERE id=?",
                      (datetime.now(), datetime.now(), job['id']))
            conn.commit()
            return job
        finally:
            conn.close()

def _split_claimed_job(job):
    """Probe a claimed job and create its chunk rows.
    Returns True when the job was split, False when it was reverted to the queue."""
    job_id = job['id']
    if job['source_type'] == 'remote':
        src = build_download_url(job_id, 'remote', job.get('source_url'))
    else:
        src = os.path.join(SOURCE_DIRECTORY, job_id.replace('/', os.sep))

    # Probe with a short timeout: this runs inside a /get_chunk request and
    # workers give up waiting after ~30s.
    probe = _probe_media(src, timeout=20) if src else None
    if src and probe is None:
        fails = _PROBE_FAILS.get(job_id, 0) + 1
        _PROBE_FAILS[job_id] = fails
        _note_source_failure()   # feeds the outage breaker if the source is really down
        if fails < PROBE_FAILS_BEFORE_WHOLE:
            _PROBE_RETRY_AT[job_id] = time.time() + PROBE_RETRY_DELAY_SEC
            # Hand it back still chunkable; it is probed again after the delay.
            with db_lock:
                conn = db_handler.get_connection()
                try:
                    conn.execute("UPDATE jobs SET status='queued', worker_id=NULL, started_at=NULL, "
                                 "last_updated=? WHERE id=? AND status='processing' AND worker_id='(chunking)'",
                                 (datetime.now(), job_id))
                    conn.commit()
                finally:
                    conn.close()
            log_event("WARN", f"Could not probe the source (attempt {fails}/{PROBE_FAILS_BEFORE_WHOLE}); "
                              "leaving it chunkable and retrying.", job_id)
            return False
        log_event("WARN", f"Could not probe the source {fails} times in a row — encoding whole.", job_id)
    _PROBE_FAILS.pop(job_id, None)
    _PROBE_RETRY_AT.pop(job_id, None)
    ranges = None
    if probe and probe['fps'] > 240:
        # SVT-AV1 caps at 240 fps — a "faster" rate is broken container
        # metadata, and the frame-grid boundary math would be wrong anyway.
        log_event("INFO", f"Frame rate {probe['fps']:.0f} fps out of range — encoding whole.", job_id)
    elif probe and probe['cfr']:
        # Streams that don't share a common start offset (e.g. broadcast
        # captures where audio leads video) can't be sliced on the video
        # frame grid without shifting A/V sync — encode those whole.
        skew = abs(probe['start_time'] - probe['format_start'])
        if probe['audio_start'] is not None:
            skew = max(skew, abs(probe['audio_start'] - probe['start_time']))
        if skew > 0.15:
            log_event("INFO", f"Stream start offsets differ by {skew:.2f}s — encoding whole.", job_id)
        else:
            ranges = _plan_chunks(probe['duration'], probe['fps'], probe['start_time'])
    elif probe:
        log_event("INFO", "Source is VFR / has no reliable frame grid — encoding whole.", job_id)

    with db_lock:
        conn = db_handler.get_connection()
        try:
            c = conn.cursor()
            if not ranges:
                # Too short / VFR / unprobeable: hand it back for whole-file
                # encoding. Guarded so we don't clobber the job if an admin
                # reset it (and a worker re-claimed it) while we were probing.
                # Still record the stream layout when we have it, so the
                # whole-file worker can skip its own probe.
                # stream_meta takes the FRESH probe when we have one (COALESCE
                # only as a fallback): the blob's shape grows over time — the
                # 'fps' field was added later — and keeping a stale blob meant
                # jobs probed before that never got an fps, so their chunks
                # failed forever with "maximum allowed frame rate is 240 fps".
                c.execute("UPDATE jobs SET status='queued', worker_id=NULL, started_at=NULL, "
                          "chunkable=0, source_duration_sec=COALESCE(?, source_duration_sec), "
                          "stream_meta=COALESCE(?, stream_meta), last_updated=? "
                          "WHERE id=? AND status='processing' AND worker_id='(chunking)'",
                          (probe['duration'] if probe else None, _stream_meta_json(probe),
                           datetime.now(), job_id))
                conn.commit()
                return False

            duration, has_audio, has_subs = probe['duration'], probe['has_audio'], probe['has_subs']
            now = datetime.now()
            total = len(ranges) + (1 if (has_audio or has_subs) else 0)
            # Where the audio track will come from (see AUDIO_FROM_CHUNKS).
            audio_mode = None
            if AUDIO_FROM_CHUNKS != 'off':
                _am_ok, _am_why = _audio_slices_eligible(probe)
                if _am_ok:
                    audio_mode = 'slices' if AUDIO_FROM_CHUNKS == 'on' else 'verify'
            # Re-assert our claim before creating chunks: an admin reset (or a
            # whole-file worker via /get_job after such a reset) may have taken
            # the job while the probe ran. If the claim is gone, walk away.
            c.execute("UPDATE jobs SET chunked=1, chunkable=1, source_duration_sec=?, total_chunks=?, "
                      "stream_meta=COALESCE(?, stream_meta), audio_mode=?, "
                      "progress=0, worker_id='(chunked)', last_updated=? "
                      "WHERE id=? AND status='processing' AND worker_id='(chunking)'",
                      (duration, total, _stream_meta_json(probe), audio_mode, now, job_id))
            if c.rowcount != 1:
                conn.commit()
                log_event("WARN", "Split abandoned: job was taken by someone else during the probe.", job_id)
                return False
            # Stale rows can exist if this job was reset earlier — start clean
            c.execute("DELETE FROM chunks WHERE job_id=?", (job_id,))
            for i, (start, dur) in enumerate(ranges):
                c.execute("INSERT INTO chunks (job_id, kind, chunk_index, start_sec, duration_sec, "
                          "status, last_updated) VALUES (?, 'video', ?, ?, ?, 'pending', ?)",
                          (job_id, i, start, dur, now))
            has_track = bool(has_audio or has_subs)
            if has_track:
                c.execute("INSERT INTO chunks (job_id, kind, chunk_index, start_sec, duration_sec, "
                          "status, last_updated) VALUES (?, 'audio', -1, 0, ?, 'pending', ?)",
                          (job_id, duration, now))
            # Bank recovery: chunks uploaded during a previous round of this
            # job (before a requeue) are restored instead of re-encoded.
            restored = _restore_completed_chunks(c, job_id, ranges, has_track, now)
            _restored_without_slices = False
            if audio_mode and restored:
                # Chunks kept from an earlier round only help if their audio
                # slices were kept too.
                c.execute("SELECT chunk_index FROM chunks WHERE job_id=? AND kind='video' AND status='completed'",
                          (job_id,))
                if any(not os.path.isfile(_slice_path(job_id, r[0])) for r in c.fetchall()):
                    audio_mode = None
                    _restored_without_slices = True
                    c.execute("UPDATE jobs SET audio_mode=NULL WHERE id=?", (job_id,))
            all_done = False
            if restored:
                _update_job_chunk_progress(conn, job_id)
                c.execute("SELECT COUNT(*) FROM chunks WHERE job_id=? AND status != 'completed'", (job_id,))
                all_done = (c.fetchone()[0] == 0)
            conn.commit()
            log_event("INFO", f"Split into {total} chunk(s) ({duration/60:.1f} min source).", job_id)
            if restored:
                log_event("INFO", f"Restored {restored} previously-completed chunk(s) — only the rest re-encode.", job_id)
                if _restored_without_slices:
                    log_event("INFO", "Audio from chunk slices not used for this job (restored chunks have no audio "
                                      "slices); a worker will encode the audio track from the source instead.", job_id)
        finally:
            conn.close()
    _save_chunk_plan(job_id, ranges, has_track)
    if all_done:
        # Every chunk came back from the bank — no worker needed at all.
        _maybe_start_assembly(job_id)
    return True

def _assign_pending_chunk(worker_id, folder_filter, max_size_mb, video_only=False, max_chunk_sec=None,
                          worker_version=None):
    """Hand the oldest pending chunk to a worker. Prioritizes the earliest-started
    job so the swarm finishes one video before spilling into the next.
    video_only=True (browser workers) skips the whole-file audio chunk, which
    they can't segment; a native worker encodes the audio track.
    max_chunk_sec caps the chunk LENGTH a worker will accept — browser (wasm)
    workers set this so they are never handed a chunk too long to hold in the
    32-bit heap (which traps as 'unreachable executed'); native workers leave it
    unset and take any length."""
    with db_lock:
        conn = db_handler.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            params = []
            query_parts = ["c.status='pending'", "j.status='processing'", "COALESCE(j.chunked,0)=1",
                           # A 'slices' job's audio track is built by the manager
                           # from the video chunks' audio slices, not handed out.
                           "NOT (c.kind='audio' AND COALESCE(j.audio_mode,'')='slices')"]
            if video_only:
                query_parts.append("c.kind='video'")
            if max_chunk_sec:
                try:
                    _mcs = float(max_chunk_sec)
                except (TypeError, ValueError):
                    pass  # malformed value: ignore the cap entirely — appending
                          # the clause before converting left an unbound '?'
                else:
                    query_parts.append("c.duration_sec <= ?")
                    params.append(_mcs)
            if folder_filter:
                query_parts.append("j.id LIKE ?")
                params.append(f"{folder_filter}%")
            _excl = _jobs_excluded_for(worker_id)
            if _excl:
                query_parts.append(f"j.id NOT IN ({','.join('?' * len(_excl))})")
                params.extend(_excl)
            if _is_int_text(max_size_mb):
                # Estimate the bytes this chunk will stream (audio reads the whole file)
                query_parts.append("COALESCE(j.file_size, 0) > 0")
                query_parts.append("(CASE WHEN c.kind='audio' THEN j.file_size "
                                   "ELSE j.file_size * c.duration_sec / MAX(COALESCE(j.source_duration_sec, 1), 1) END) <= ?")
                params.append(int(max_size_mb) * 1024 * 1024)
            sql = ("SELECT c.rowid AS chunk_rowid, c.job_id, c.kind, c.chunk_index, c.start_sec, c.duration_sec, "
                   "j.filename, j.file_size, j.source_type, j.source_url, j.content_profile, "
                   "j.source_duration_sec, j.total_chunks, j.stream_meta, j.audio_mode "
                   "FROM chunks c JOIN jobs j ON j.id = c.job_id "
                   f"WHERE {' AND '.join(query_parts)} "
                   # A worker that cannot save audio slices (older version,
                   # browser) is steered to jobs that do not need them, and
                   # only takes a chunk of one that does when nothing else is
                   # pending - one such chunk sends that whole job back to
                   # the separate audio pass.
                   "ORDER BY CASE WHEN ? = 0 AND j.audio_mode IS NOT NULL THEN 1 ELSE 0 END, "
                   "j.started_at ASC, CASE WHEN c.kind='audio' THEN 0 ELSE 1 END, c.chunk_index ASC "
                   "LIMIT 1")
            _can_slice = (not video_only) and is_version_sufficient(worker_version, AUDIO_SLICE_MIN_WORKER)
            params.append(1 if _can_slice else 0)
            c = conn.cursor()
            c.execute(sql, tuple(params))
            row = c.fetchone()
            if row is None:
                return None
            chunk = dict(row)
            # Only the audio chunk probes the source; hand it the pre-computed
            # stream layout so it can skip that probe. Video chunks only need
            # the frame rate (they pin the encoder time base with it) — drop
            # the rest to keep the payload small.
            _sm = chunk.pop('stream_meta', None)
            _audio_mode = chunk.pop('audio_mode', None)
            _sm_parsed = None
            if _sm:
                try:
                    _sm_parsed = json.loads(_sm)
                    if chunk['kind'] == 'audio':
                        chunk['stream_meta'] = _sm_parsed
                    elif _sm_parsed.get('fps'):
                        chunk['fps'] = _sm_parsed['fps']
                except (TypeError, ValueError): pass
            _drop_audio_mode = None
            if _audio_mode and chunk['kind'] == 'video':
                # Ask this worker to save the source audio for its slice
                # alongside the chunk. A worker that cannot (older version,
                # browser) means the job's audio has to come from the separate
                # pass after all - decided now, so that pass can start at once.
                if (_can_slice and isinstance(_sm_parsed, dict)
                        and _sm_parsed.get('audio_index') is not None):
                    chunk['audio_slice'] = {
                        "audio_index": _sm_parsed.get('audio_index'),
                        "subtitle_indices": _sm_parsed.get('subtitle_indices') or [],
                        "max_bytes": AUDIO_SLICE_MAX_BYTES,
                    }
                else:
                    _drop_audio_mode = (f"{worker_id} "
                                        + ("is a browser worker" if video_only else
                                           f"runs worker {worker_version or '?'}, needs {AUDIO_SLICE_MIN_WORKER}"))
                    c.execute("UPDATE jobs SET audio_mode=NULL WHERE id=?", (chunk['job_id'],))
            # The final video chunk encodes to EOF instead of using -t.
            # Computed as a separate single-row query so the assignment scan
            # doesn't pay a correlated subquery per candidate row.
            chunk['is_last'] = False
            if chunk['kind'] == 'video':
                c.execute("SELECT COALESCE(MAX(chunk_index), -1) FROM chunks WHERE job_id=? AND kind='video'",
                          (chunk['job_id'],))
                chunk['is_last'] = (chunk['chunk_index'] == c.fetchone()[0])
            now = datetime.now()
            c.execute("UPDATE chunks SET status='processing', worker_id=?, progress=0, last_updated=? "
                      "WHERE rowid=?", (worker_id, now, chunk.pop('chunk_rowid')))
            c.execute("UPDATE jobs SET last_updated=? WHERE id=?", (now, chunk['job_id']))
            conn.commit()
            if _drop_audio_mode:
                threading.Thread(target=log_event, daemon=True, args=(
                    "INFO", f"Audio from chunk slices not used for this job ({_drop_audio_mode}); "
                            "a worker will encode the audio track from the source instead.", chunk['job_id'])).start()
            chunk['content_profile'] = ENCODE_PROFILE   # CRF 57 on every worker version
            chunk['download_url'] = build_download_url(chunk['job_id'], chunk['source_type'], chunk.pop('source_url'))
            # Browser workers can't range-stream a multi-GB source, so they fetch
            # a small pre-cut segment for this chunk instead (see /download_segment).
            if chunk['kind'] == 'video':
                # Relative URL, NOT SERVER_URL_DISPLAY: the /web page may be
                # opened via LAN IP/localhost while the display URL is the
                # public domain — an absolute URL there is cross-origin, which
                # the page's COEP (require-corp) blocks and whose custom
                # X-Worker-Token header would force an unanswered CORS
                # preflight. The whole-file path already uses a relative
                # /download_media for exactly this reason.
                chunk['segment_url'] = (f"/download_segment"
                                        f"?job_id={quote(chunk['job_id'], safe='')}&chunk_index={chunk['chunk_index']}")
            return chunk
        finally:
            conn.close()

def _video_stream_duration(filepath):
    """Length in seconds of a file's video track (not of the whole file), or
    None when it cannot be read."""
    return _track_end(filepath, 'v:0')

# A finished track may end this much before its source track and still pass.
# Real differences are a frame or two; a cut-off encode is short by far more.
TRACK_SHORT_TOLERANCE_SEC = 5.0
# A job whose encode keeps coming out short is accepted, with a warning, on
# its third try: the source itself may be damaged, and the film must not be
# stuck for ever. (In memory only: a restart gives a job its tries back.)
TRACK_SHORT_MAX_REJECTS = 2
_TRACK_SHORT_REJECTS = {}

def _track_length_problem(filepath, meta, tracks=('v:0', 'a:0')):
    """Compare the ends of a finished file's picture and sound with the
    lengths recorded for the source (stream_meta 'video_dur' / 'audio_dur').
    Returns a description of the first track that ends too early, or None
    when both are fine or nothing is known to compare with."""
    if not isinstance(meta, dict) or meta.get('len_v') != TRACK_LENGTHS_VERSION:
        return None
    try:
        whole = float(meta.get('duration') or 0)
    except (TypeError, ValueError):
        whole = 0.0
    for selector, key, name in (('v:0', 'video_dur', 'picture'), ('a:0', 'audio_dur', 'sound')):
        if selector not in tracks:
            continue
        try:
            ref = float(meta.get(key) or 0)
        except (TypeError, ValueError):
            ref = 0.0
        # A length that disagrees wildly with the container's is a bad tag.
        if ref <= 0 or (whole > 0 and not (0.5 * whole <= ref <= whole + 5.0)):
            continue
        end = _track_end(filepath, selector)
        if end is None:
            continue                 # no such track, or unreadable: other checks decide
        if end < ref - TRACK_SHORT_TOLERANCE_SEC:
            return f"the {name} ends {ref - end:.0f}s early ({end:.0f}s of {ref:.0f}s)"
    return None

def _track_end(filepath, selector):
    """Where a track of a file ends, in seconds (the end of its last packet),
    or None when there is no such track or it cannot be read."""
    try:
        res = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', selector,
                              '-show_entries', 'packet=pts_time,duration_time', '-of', 'csv=p=0', filepath],
                             capture_output=True, text=True, timeout=300)
        last = 0.0
        for line in (res.stdout or '').splitlines():
            parts = line.strip().strip(',').split(',')
            try:
                end = float(parts[0]) + (float(parts[1]) if len(parts) > 1 and parts[1] not in ('', 'N/A') else 0.0)
            except (ValueError, IndexError):
                continue
            if end > last:
                last = end
        return last or None
    except Exception:
        return None

def _json_body():
    """The request's JSON object, or {} for anything else (no body, or a JSON
    list/number/string, on which .get() would raise and answer 500)."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}

def _is_int_text(value):
    """True for plain ASCII digits only. str.isdigit() alone also accepts
    characters such as a superscript two, which int() then rejects."""
    value = str(value or '')
    return value.isascii() and value.isdigit()

def _video_packet_count(filepath):
    """Number of video packets in a file; None when ffprobe itself failed
    (so "could not tell" is never mistaken for "empty")."""
    try:
        res = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-count_packets',
                              '-show_entries', 'stream=nb_read_packets', '-of', 'csv=p=0', filepath],
                             capture_output=True, text=True, timeout=300)
        if res.returncode != 0:
            return None
        out = (res.stdout or '').strip().split('\n')[0].strip().strip(',')
        # ffprobe ran: "N/A" (or nothing) is its way of saying it read none.
        return int(out) if out.isdigit() else 0
    except Exception:
        return None

def _probe_duration_robust(filepath, probe_data=None):
    """Duration of a media file in seconds, or None when it CANNOT be read.
    None and 0.0 must stay distinguishable. Chunk/whole-file output is written
    as a fragmented MP4 (empty_moov) whose container duration some ffprobe
    builds report as absent — reading that "unknown" as "zero" made the
    verifier REJECT complete uploads with "Duration mismatch (0.0s vs ...)",
    throwing away finished encodes (one node's whole output, since it depends
    on which ffmpeg wrote the file). Falls back to per-stream duration, then
    to the last packet timestamp."""
    try:
        if probe_data is None:
            res = subprocess.run(['ffprobe', '-v', 'error', '-print_format', 'json',
                                  '-show_format', '-show_streams', filepath],
                                 capture_output=True, text=True, timeout=120)
            probe_data = json.loads(res.stdout) if res.returncode == 0 else {}
        d = probe_data.get('format', {}).get('duration')
        if d and float(d) > 0:
            return float(d)
        best = 0.0
        for st in probe_data.get('streams', []):
            try: best = max(best, float(st.get('duration') or 0))
            except (TypeError, ValueError): pass
        if best > 0:
            return best
    except Exception:
        pass
    try:
        res = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                              '-show_entries', 'packet=pts_time', '-of', 'csv=p=0', filepath],
                             capture_output=True, text=True, timeout=300)
        times = [float(x) for x in (res.stdout or '').split() if x.strip() and x.strip() != 'N/A']
        if times:
            return max(times)
    except Exception:
        pass
    return None

def _verify_chunk(filepath, kind, expected_dur, is_last):
    """Validate an uploaded chunk with ffprobe."""
    try:
        cmd = ['ffprobe', '-v', 'error', '-print_format', 'json', '-show_streams', '-show_format', filepath]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            return False, "FFprobe Error"
        data = json.loads(result.stdout)
        streams = data.get('streams', [])
        # None = unreadable; do NOT conflate that with a zero-length upload.
        dur = _probe_duration_robust(filepath, data)

        if kind == 'video':
            video = [s for s in streams if s.get('codec_type') == 'video']
            if not video:
                return False, "No Video Stream"
            if video[0].get('codec_name') != 'av1':
                return False, "Invalid Codec (Not AV1)"
            if int(video[0].get('height', 0)) != 480:
                return False, "Invalid Height"
            # Every chunk but the last is planned on the frame grid and comes
            # out within a frame of its length. 5% let a five-minute chunk
            # lose 15 seconds unnoticed, and everything after it then played
            # that much early against the sound.
            tolerance = max(10.0, expected_dur * 0.10) if is_last else max(2.0, expected_dur * 0.005)
            if _video_packet_count(filepath) == 0:
                return False, "Empty video chunk (no frames)"
            if dur is None:
                log_event("WARN", f"Could not read the duration of an uploaded {kind} chunk; "
                                  "accepting it on the codec/resolution checks alone.")
            elif expected_dur > 0 and abs(dur - expected_dur) > tolerance:
                return False, f"Duration mismatch ({dur:.1f}s vs expected {expected_dur:.1f}s)"
        else:
            audio = [s for s in streams if s.get('codec_type') == 'audio']
            subs = [s for s in streams if s.get('codec_type') == 'subtitle']
            if not audio and not subs:
                return False, "No Audio/Subtitle Streams"
            for s in audio:
                if s.get('codec_name') != 'opus':
                    return False, "Invalid Audio Codec"
            # A truncated audio track must not slip into the final mux.
            # (Duration is only meaningful when an audio stream exists —
            # subtitle-only files end at the last cue.)
            if audio and expected_dur > 0 and dur is not None:
                tolerance = max(10.0, expected_dur * 0.05)
                if abs(dur - expected_dur) > tolerance:
                    return False, f"Audio duration mismatch ({dur:.1f}s vs expected {expected_dur:.1f}s)"
        return True, "Verified"
    except Exception as e:
        return False, str(e)

# ==============================================================================
# AUDIO TRACK FROM CHUNK SLICES  (AUDIO_FROM_CHUNKS)
# ==============================================================================
# A chunked job used to read its source twice: the video chunks cover the file
# once between them, and a separate audio pass downloads all of it again,
# because audio is interleaved through the whole file. When the source host's
# upload is what limits the farm, half of that traffic bought nothing.
#
# Instead, each video-chunk worker also writes the source's audio and text
# subtitle packets for its time range to a small side file - a stream COPY,
# untouched, of bytes it is already downloading - and sends it along with its
# chunk. Slices overlap by a second. Here they are rejoined into the complete
# original packet stream and encoded once, with the same settings a worker
# uses, so the result is what the separate pass would have produced.
#
# Nothing is taken on trust. At every join the overlap is compared packet by
# packet (content hash and timestamp), the joined stream is read back and
# compared with what the slices say it must contain, and the finished track
# goes through the same verifier as a worker's upload. Any doubt, at any step,
# and the job simply reverts to the separate audio pass.
AUDIO_SLICE_MIN_WORKER = "3.10.0"
AUDIO_SLICE_MAX_BYTES = 96 * 1024 * 1024
# Audio codecs this has been tested with end to end. Anything else keeps the
# separate audio pass; add a codec here only after running it through
# 'verify' mode.
_SLICE_AUDIO_CODECS = {'ac3', 'eac3', 'aac', 'dts', 'opus'}
_SLICE_SUB_CODECS = {'subrip', 'ass', 'ssa'}
# MUST mirror the worker's ENCODING_CONFIG and its choice of audio filter.
_AUDIO_TRACK_ENC = {"codec": "libopus", "bitrate": "24k", "channels": "1", "subtitle_codec": "mov_text"}
AUDIO_BUILD_JOBS = set()

def _audio_filter_for_channels(channels):
    """The worker's downmix filter, verbatim."""
    if channels > 2:
        return "pan=mono|c0=0.5*FC+0.25*FL+0.25*FR+0.1*BL+0.1*BR,aresample=async=1"
    if channels == 2:
        return "pan=mono|c0=0.5*c0+0.5*c1,aresample=async=1"
    return "aresample=async=1"

def _audio_slices_eligible(probe):
    """(ok, reason): can this source's audio track be built from slices?"""
    if not probe or probe.get('audio_index') is None:
        return False, "no audio stream"
    if (probe.get('audio_codec') or '') not in _SLICE_AUDIO_CODECS:
        return False, f"audio codec {probe.get('audio_codec') or 'unknown'}"
    for sc in probe.get('subtitle_codecs') or []:
        if sc not in _SLICE_SUB_CODECS:
            return False, f"subtitle codec {sc}"
    return True, ""

def _slice_path(job_id, chunk_index):
    return os.path.join(_chunk_dir(job_id), f"aslice_{int(chunk_index)}.mka")

def _read_packets(path, concat=False, timeout=600):
    """Packets of a media file (or, concat=True, of a concat list) as
    {stream_index: [(pts_us, dur_us, md5), ...]} in file order, plus the
    streams' codec types. Raises on any ffprobe problem."""
    cmd = [_audio_tool('ffprobe'), '-v', 'error']
    if concat:
        cmd += ['-f', 'concat', '-safe', '0']
    cmd += ['-show_packets', '-show_data_hash', 'md5', '-show_streams',
            '-show_entries', 'packet=stream_index,pts_time,duration_time,data_hash:stream=index,codec_type,codec_name',
            '-of', 'json', path]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {(res.stderr or '')[-200:].strip()}")
    data = json.loads(res.stdout)
    types = {int(st['index']): st.get('codec_type') for st in data.get('streams', [])}
    out = {i: [] for i in types}
    for pk in data.get('packets', []):
        if 'pts_time' not in pk or 'data_hash' not in pk:
            raise RuntimeError("packet without a timestamp or hash")
        out.setdefault(int(pk['stream_index']), []).append(
            (int(round(float(pk['pts_time']) * 1e6)),
             int(round(float(pk.get('duration_time') or 0) * 1e6)),
             pk['data_hash']))
    return types, out

class _SliceProblem(Exception):
    """The slices cannot be trusted; the job falls back to the separate pass."""

_SLICE_TS_TOL_US = 1500     # Matroska stores milliseconds

def _plan_slice_join(slice_files, ranges):
    """Work out where each slice hands over to the next, proving at every
    boundary that nothing is missing or doubled. Returns (cuts_us, expected)
    where expected is {stream: [(pts_us, md5), ...]} for the joined result."""
    n = len(slice_files)
    parsed = []
    for i, path in enumerate(slice_files):
        if not path or not os.path.isfile(path):
            raise _SliceProblem(f"slice {i} is missing")
        try:
            types, pk = _read_packets(path)
        except Exception as e:
            raise _SliceProblem(f"slice {i} unreadable ({e})")
        if types.get(0) != 'audio' or any(t != 'subtitle' for k, t in types.items() if k != 0):
            raise _SliceProblem(f"slice {i} has an unexpected stream layout")
        if i and sorted(types) != sorted(parsed[0][0]):
            raise _SliceProblem(f"slice {i} has a different number of streams")
        if not pk.get(0):
            raise _SliceProblem(f"slice {i} has no audio packets")
        parsed.append((types, pk))
    aud = [pk[0] for _, pk in parsed]
    for i in range(n):
        # Each slice must begin where its chunk does. A slice sent for the
        # wrong chunk, or cut with different timing, fails here.
        start_us = int(round(ranges[i][0] * 1e6))
        first = aud[i][0][0]
        lo = -500000 if i == 0 else start_us - 100000
        if not (lo <= first <= start_us + 500000):
            raise _SliceProblem(f"slice {i} starts at {first/1e6:.3f}s, chunk at {start_us/1e6:.3f}s")
        if any(b[0] <= a[0] for a, b in zip(aud[i], aud[i][1:])):
            raise _SliceProblem(f"slice {i} has out-of-order audio timestamps")
    cuts = []; keep = []
    for i in range(n - 1):
        a, b = aud[i], aud[i + 1]
        f_pts = b[0][0]
        k = None
        for j in range(len(a) - 1, -1, -1):
            if a[j][0] < f_pts - _SLICE_TS_TOL_US:
                break
            if abs(a[j][0] - f_pts) <= _SLICE_TS_TOL_US:
                k = j; break
        if k is None or k == 0:
            raise _SliceProblem(f"slice {i} does not reach the start of slice {i + 1}")
        tail = a[k:]
        if len(tail) < 3 or len(b) < len(tail):
            raise _SliceProblem(f"overlap between slices {i} and {i + 1} is too short to check")
        for x, y in zip(tail, b):
            if x[2] != y[2] or abs(x[0] - y[0]) > _SLICE_TS_TOL_US:
                raise _SliceProblem(f"slices {i} and {i + 1} disagree where they overlap")
        keep.append(k)
        cuts.append((a[k - 1][0] + f_pts) // 2)
    keep.append(len(aud[-1]))
    expected = {0: []}
    for i in range(n):
        expected[0].extend((p[0], p[2]) for p in aud[i][:keep[i]])
    for st in sorted(parsed[0][0]):
        if st == 0:
            continue
        expected[st] = []
        for i in range(n):
            lo = cuts[i - 1] if i > 0 else None
            hi = cuts[i] if i < n - 1 else None
            for p in parsed[i][1].get(st, []):
                if (lo is None or p[0] >= lo) and (hi is None or p[0] < hi):
                    expected[st].append((p[0], p[2]))
    return cuts, expected

def _subtitle_timebase_args(duration_sec):
    """FFmpeg arguments for the subtitle track's tick: the finest of these
    with which a film of this length fits in the 31 bits an mp4 has for the
    time between two lines (0 = length not known, taken as four hours).
    Mirrors subtitle_timebase_args in the worker."""
    try:
        dur = float(duration_sec or 0)
    except (TypeError, ValueError):
        dur = 0.0
    if dur <= 0:
        dur = 4 * 3600.0
    ticks = 100000
    for t in (1000000, 500000, 250000, 125000, 100000):
        if dur * t <= 0.95 * 2 ** 31:
            ticks = t
            break
    return [] if ticks == 1000000 else ['-time_base:s', f'1/{ticks}']

def _build_audio_from_slices(job_id, ranges, stream_meta, src_duration, out_path):
    """Rejoin a job's audio slices and encode the audio/subtitle track.
    Returns (True, summary) or (False, reason). reason 'interrupted' means the
    encoder was killed (manager stopping), not that the slices are bad."""
    cdir = _chunk_dir(job_id)
    files = [_slice_path(job_id, i) for i in range(len(ranges))]
    list_path = os.path.join(cdir, "aslice_list.txt")
    try:
        cuts, expected = _plan_slice_join(files, ranges)
        fmt_start = float(stream_meta.get('format_start') or 0)
        if src_duration and expected[0]:
            # The last slice has no following slice to prove it complete.
            end_s = expected[0][-1][0] / 1e6
            if end_s < fmt_start + float(src_duration) - 3.0:
                raise _SliceProblem(f"audio ends at {end_s:.1f}s of {float(src_duration):.1f}s")
        with open(list_path, 'w', encoding='utf-8') as f:
            for i, path in enumerate(files):
                # Paths are manager-generated (safe charset), no escaping needed
                f.write(f"file '{os.path.abspath(path).replace(os.sep, '/')}'\n")
                if i > 0:
                    f.write(f"inpoint {cuts[i - 1] / 1e6:.6f}\n")
                if i < len(files) - 1:
                    f.write(f"outpoint {cuts[i] / 1e6:.6f}\n")
        # Read the join back: it must be exactly the packets worked out above,
        # in order, all shifted by one constant (ffmpeg versions differ in
        # where they anchor a concat list's clock; a constant is corrected for
        # below, anything else is a broken join).
        try:
            _, joined = _read_packets(list_path, concat=True, timeout=1800)
        except Exception as e:
            raise _SliceProblem(f"joined stream unreadable ({e})")
        shift = None
        for st, exp in expected.items():
            got = joined.get(st, [])
            if len(got) != len(exp):
                raise _SliceProblem(f"join has {len(got)} packets in stream {st}, expected {len(exp)}")
            for g, e in zip(got, exp):
                if g[2] != e[1]:
                    raise _SliceProblem(f"join differs from the slices in stream {st}")
                if shift is None:
                    shift = g[0] - e[0]
                elif abs((g[0] - e[0]) - shift) > 1000:
                    raise _SliceProblem(f"join has inconsistent timing in stream {st}")
        shift = shift or 0
    except _SliceProblem as e:
        return False, str(e)

    # Encode exactly as a worker's audio pass does. -copyts with an explicit
    # offset puts every timestamp where that pass would: source time minus
    # the container's start time.
    channels = int(stream_meta.get('audio_channels') or 2)
    n_subs = len(expected) - 1
    cmd = [_audio_tool('ffmpeg'), '-y', '-copyts', '-itsoffset', f"{-(shift / 1e6) - fmt_start:.6f}",
           '-f', 'concat', '-safe', '0', '-i', list_path, '-vn',
           '-map', '0:0', '-c:a', _AUDIO_TRACK_ENC["codec"], '-b:a', _AUDIO_TRACK_ENC["bitrate"],
           '-ac', _AUDIO_TRACK_ENC["channels"], '-af', _audio_filter_for_channels(channels)]
    for st in sorted(k for k in expected if k != 0):
        cmd += ['-map', f'0:{st}']
    if n_subs:
        # A coarser tick for the subtitle track of a long film. With FFmpeg's
        # default (a microsecond) two lines more than 35 minutes apart do not
        # fit in an mp4, and every later line lands at the wrong time. The
        # worker does the same; subtitle_timebase_args there says why the tick
        # is never coarser than 1/100000 s.
        cmd += ['-c:s', _AUDIO_TRACK_ENC["subtitle_codec"]] + _subtitle_timebase_args(src_duration)
    cmd += ['-movflags', 'frag_keyframe+empty_moov+default_base_moof', out_path]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    except subprocess.TimeoutExpired:
        return False, "audio encode timed out"
    if res.returncode != 0 or not os.path.exists(out_path):
        err_tail = (res.stderr or '')[-300:].strip()
        if res.returncode == 255 or res.returncode < 0 or 'received signal' in err_tail:
            return False, "interrupted"
        return False, f"audio encode failed (rc={res.returncode}): {err_tail}"
    ok, reason = _verify_chunk(out_path, 'audio', float(src_duration or 0), False)
    if not ok:
        return False, f"built track failed verification: {reason}"
    return True, f"{len(files)} slices, {len(expected[0])} audio packets, {sum(len(v) for k, v in expected.items() if k)} subtitle events"

# Two encodes of the same audio by different libopus builds differ by codec
# noise: measured between -11 and -34 dB relative to the signal at 24 kb/s.
# Tracks that are misaligned by even one packet differ by about +1 dB (they
# are effectively unrelated signals). -6 dB separates the two cleanly.
_AUDIO_MATCH_DB = -6.0

def _decode_mono(path, rate, start=None, seconds=None):
    """The audio track as mono 16-bit samples at `rate` Hz. With start/seconds
    only that stretch is returned - cut AFTER decoding from the beginning, so
    it is sample-exact (seeking inside a fragmented MP4 is not)."""
    import array
    cmd = ['ffmpeg', '-v', 'error', '-i', path, '-map', '0:a:0', '-ac', '1', '-ar', str(rate)]
    if start is not None:
        cmd += ['-af', f"atrim=start_sample={int(round(start * rate))}:end_sample={int(round((start + seconds) * rate))}"]
    cmd += ['-f', 's16le', '-']
    res = subprocess.run(cmd, capture_output=True, timeout=1800)
    buf = array.array('h')
    buf.frombytes(res.stdout[:len(res.stdout) // 2 * 2])
    return buf

def _best_lag(ref, test, centre, span):
    """Lag (in samples) within centre +/- span at which `test`, read from
    offset lag, best matches `ref`. Returns (lag, correlation); lag > 0 means
    test is later. `test` must extend far enough either side."""
    w = len(ref)
    e_ref = sum(map(int.__mul__, ref, ref)) or 1
    best = (centre, -2.0)
    for lag in range(centre - span, centre + span + 1):
        if lag < 0 or lag + w > len(test):
            continue
        seg = test[lag: lag + w]
        c = sum(map(int.__mul__, ref, seg)) / (e_ref * (sum(map(int.__mul__, seg, seg)) or 1)) ** 0.5
        if c > best[1]:
            best = (lag, c)
    return best

def _estimate_audio_lag(ref_path, test_path):
    """By how much does test_path's audio trail ref_path's? Seconds, or None
    when the tracks could not be matched up at all. A coarse search at 4 kHz
    over +/-50 ms on the loudest two seconds, then refined to the sample at
    48 kHz."""
    try:
        R = 4000
        ref = _decode_mono(ref_path, R); test = _decode_mono(test_path, R)
        n = min(len(ref), len(test))
        if n < R * 12:
            return None
        W = 2 * R; PAD = R // 4
        loud = None
        for start in range(R * 4, n - W - PAD - 1, R * 20):
            e = sum(map(int.__mul__, ref[start:start + W], ref[start:start + W]))
            if loud is None or e > loud[1]:
                loud = (start, e)
        if loud is None or loud[1] == 0:
            return None
        start = loud[0]
        coarse = _best_lag(ref[start:start + W], test[start - PAD: start + W + PAD], PAD, 200)
        if coarse[1] < 0.5:
            return None
        coarse_lag = coarse[0] - PAD                    # in 4 kHz samples
        t0 = start / R + 0.5
        ref48 = _decode_mono(ref_path, 48000, t0, 0.25)
        pad48 = 4800
        test48 = _decode_mono(test_path, 48000, t0 - pad48 / 48000.0, 0.25 + 2 * pad48 / 48000.0)
        if len(ref48) < 6000 or len(test48) < len(ref48) + pad48:
            return None
        fine = _best_lag(ref48, test48, pad48 + coarse_lag * 12, 16)
        return (fine[0] - pad48) / 48000.0
    except Exception:
        return None

def _compare_audio_tracks(ref_path, test_path):
    """How close are two encodes of the same audio? Returns (match, detail).
    Different libopus builds give different bytes for the same input, so this
    measures the decoded difference: aligned tracks differ only by codec
    noise, tracks even one packet apart differ by about as much as the signal
    itself. A small CONSTANT offset between the two (FFmpeg versions differ by
    a few milliseconds in how they time audio that carries an encoder delay)
    is measured, allowed for, and reported as such - but a track that loses
    its alignment part-way through is a mismatch."""
    details = []
    try:
        d_ref = _probe_duration_robust(ref_path); d_test = _probe_duration_robust(test_path)
        if d_ref is None or d_test is None:
            return False, "could not read the track lengths"
        if abs(d_test - d_ref) > 0.25:
            return False, f"length {d_test:.3f}s vs {d_ref:.3f}s"
        lag = _estimate_audio_lag(ref_path, test_path)
        if lag is None:
            return False, "the two tracks could not be matched up"
        if abs(lag) < 1.5 / 48000:
            lag = 0.0
        fmt = "aresample=48000,aformat=sample_fmts=flt:channel_layouts=mono"

        def _difference(trim_ref, trim_test, head_sec=None):
            # start_sample, not start: a decoded Opus track's first timestamp
            # is not zero, so a time-based trim of a few ms removes nothing.
            pre_r = f"atrim=start_sample={int(round(trim_ref * 48000))},asetpts=PTS-STARTPTS," if trim_ref > 0 else ""
            pre_t = f"atrim=start_sample={int(round(trim_test * 48000))},asetpts=PTS-STARTPTS," if trim_test > 0 else ""
            if head_sec:
                pre_r += f"atrim=end_sample={int(head_sec * 48000)},"
                pre_t += f"atrim=end_sample={int(head_sec * 48000)},"
            graph = (f"[0:a:0]{fmt},{pre_r}asplit[r][r2];[1:a:0]{fmt},{pre_t}volume=-1[n];"
                     "[r][n]amix=inputs=2:normalize=0:duration=shortest,"
                     "astats=measure_perchannel=none:measure_overall=RMS_level[d];"
                     "[r2]astats=measure_perchannel=none:measure_overall=RMS_level[s]")
            res = subprocess.run(['ffmpeg', '-hide_banner', '-nostats', '-i', ref_path, '-i', test_path,
                                  '-filter_complex', graph, '-map', '[d]', '-f', 'null', '-',
                                  '-map', '[s]', '-f', 'null', '-'],
                                 capture_output=True, text=True, timeout=1800)
            levels = {}
            for m in re.finditer(r'Parsed_astats_(\d+).*RMS level dB:\s*(-?inf|-?[0-9.]+)', res.stderr or ''):
                levels[int(m.group(1))] = float('-inf') if 'inf' in m.group(2) else float(m.group(2))
            if res.returncode != 0 or len(levels) != 2:
                return None
            diff_db, sig_db = (levels[k] for k in sorted(levels))
            return float('-inf') if diff_db == float('-inf') else diff_db - sig_db

        # The whole track, and its opening minute on its own: a track that
        # lost a packet part-way through lines up on one side of the loss
        # only, so it cannot pass both.
        rel = _difference(max(0.0, -lag), max(0.0, lag))
        head = _difference(max(0.0, -lag), max(0.0, lag), head_sec=60)
        if rel is None or head is None:
            return False, "could not measure the difference"
        offset_ms = lag * 1000.0
        ok = rel <= _AUDIO_MATCH_DB and head <= _AUDIO_MATCH_DB and abs(lag) <= 0.050
        rel = max(rel, head)
        details.append("audio " + ("identical" if rel == float('-inf') else f"differs by {rel:.1f} dB relative to the signal"))
        if offset_ms:
            details.append(f"with a constant {offset_ms:+.1f} ms offset "
                           "(expected, at about 5 to 45 ms, when this server's FFmpeg is older than "
                           "the worker's: they time audio encoder delay differently; see "
                           "AUDIO_FROM_CHUNKS_FFMPEG_DIR)")

        # Subtitles: same lines, in the same order, with the same timing
        # (give or take that same constant offset).
        def _subs(path):
            tracks = []
            for idx in range(8):
                r = subprocess.run(['ffmpeg', '-v', 'error', '-i', path, '-map', f'0:s:{idx}', '-f', 'srt', '-'],
                                   capture_output=True, text=True, timeout=300)
                if r.returncode != 0:
                    break
                cues = []
                for blk in re.split(r'\n\s*\n', r.stdout.strip()):
                    m = re.search(r'(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)\s*\n?(.*)', blk, re.S)
                    if m:
                        g = [int(x) for x in m.groups()[:8]]
                        cues.append((g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000.0,
                                     g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000.0, m.group(9).strip()))
                tracks.append(cues)
            return tracks
        s_ref, s_test = _subs(ref_path), _subs(test_path)
        tol = abs(offset_ms) / 1000.0 + 0.002
        subs_ok = len(s_ref) == len(s_test) and all(
            len(a) == len(b) and all(x[2] == y[2] and abs(x[0] - y[0]) <= tol and abs(x[1] - y[1]) <= tol
                                     for x, y in zip(a, b))
            for a, b in zip(s_ref, s_test))
        if subs_ok:
            details.append(f"subtitles the same ({len(s_ref)} track(s), {sum(len(t) for t in s_ref)} lines)")
        else:
            ok = False
            details.append("subtitles DIFFER")
    except Exception as e:
        return False, f"comparison error: {e}"
    return ok, "; ".join(details)

def _set_job_audio_classic(job_id, why, level="INFO"):
    """Give the job's audio track back to the separate whole-source pass."""
    changed = False
    with db_lock:
        conn = db_handler.get_connection()
        try:
            c = conn.cursor()
            c.execute("UPDATE jobs SET audio_mode=NULL WHERE id=? AND audio_mode IS NOT NULL", (job_id,))
            changed = (c.rowcount == 1)
            conn.commit()
        finally:
            conn.close()
    if changed:
        log_event(level, f"Audio from chunk slices not used for this job ({why}); "
                         "a worker will encode the audio track from the source instead.", job_id)

def _maybe_start_audio_build(job_id):
    """Spawn the audio-track build once every video chunk (and so every
    slice) of a 'slices' job is in."""
    with ASSEMBLY_LOCK:
        if job_id in AUDIO_BUILD_JOBS:
            return
        AUDIO_BUILD_JOBS.add(job_id)
    threading.Thread(target=_audio_build_job, args=(job_id,), daemon=True).start()

def _audio_build_job(job_id):
    try:
        with db_lock:
            conn = db_handler.get_connection()
            conn.row_factory = sqlite3.Row
            try:
                c = conn.cursor()
                c.execute("SELECT status, source_duration_sec, stream_meta, audio_mode FROM jobs "
                          "WHERE id=? AND COALESCE(chunked,0)=1", (job_id,))
                jrow = c.fetchone()
                c.execute("SELECT kind, chunk_index, start_sec, duration_sec, status FROM chunks "
                          "WHERE job_id=? ORDER BY chunk_index ASC", (job_id,))
                rows = [dict(r) for r in c.fetchall()]
            finally:
                conn.close()
        if jrow is None or jrow['status'] != 'processing' or jrow['audio_mode'] != 'slices':
            return
        video = [r for r in rows if r['kind'] == 'video']
        audio = next((r for r in rows if r['kind'] == 'audio'), None)
        if audio is None or audio['status'] != 'pending' or not video \
                or any(r['status'] != 'completed' for r in video):
            return
        try:
            meta = json.loads(jrow['stream_meta'] or '{}')
        except (TypeError, ValueError):
            meta = {}
        ranges = [(float(r['start_sec'] or 0), float(r['duration_sec'] or 0)) for r in video]
        cdir = _chunk_dir(job_id)
        out_tmp = os.path.join(cdir, "audio_track.building.mp4")
        ok, detail = _build_audio_from_slices(job_id, ranges, meta, jrow['source_duration_sec'], out_tmp)
        if not ok:
            try:
                if os.path.exists(out_tmp): os.remove(out_tmp)
            except OSError: pass
            if detail == 'interrupted':
                return      # the maintenance loop tries again
            _set_job_audio_classic(job_id, detail, level="WARN")
            return
        final_path = os.path.join(cdir, "audio_track.mp4")
        os.replace(out_tmp, final_path)
        all_done = False
        with db_lock:
            conn = db_handler.get_connection()
            try:
                c = conn.cursor()
                c.execute("UPDATE chunks SET status='completed', progress=100, worker_id='(from chunks)', "
                          "uploaded_path=?, last_updated=? WHERE job_id=? AND kind='audio' AND status='pending'",
                          (final_path, datetime.now(), job_id))
                _update_job_chunk_progress(conn, job_id)
                c.execute("SELECT COUNT(*) FROM chunks WHERE job_id=? AND status != 'completed'", (job_id,))
                all_done = (c.fetchone()[0] == 0)
                conn.commit()
            finally:
                conn.close()
        log_event("INFO", f"Audio track built from chunk slices ({detail}); every join verified.", job_id)
        if all_done:
            _maybe_start_assembly(job_id)
    except Exception as e:
        _set_job_audio_classic(job_id, f"build error: {e}", level="WARN")
    finally:
        with ASSEMBLY_LOCK:
            AUDIO_BUILD_JOBS.discard(job_id)

def _audio_verify_mode_check(job_id, ranges, stream_meta, src_duration, worker_audio_path):
    """'verify' mode: build the track from slices too and report how it
    compares with the one a worker encoded from the source. Never affects the
    job."""
    cdir = _chunk_dir(job_id)
    out_tmp = os.path.join(cdir, "audio_track.check.mp4")
    try:
        ok, detail = _build_audio_from_slices(job_id, ranges, stream_meta, src_duration, out_tmp)
        if not ok:
            if detail != 'interrupted':
                log_event("WARN", f"Audio-from-chunks check: could not build the track ({detail}).", job_id)
            return
        match, cmp_detail = _compare_audio_tracks(worker_audio_path, out_tmp)
        log_event("INFO" if match else "WARN",
                  f"Audio-from-chunks check: {'MATCH' if match else 'MISMATCH'} ({cmp_detail}; {detail}).", job_id)
    except Exception as e:
        log_event("WARN", f"Audio-from-chunks check failed to run: {e}", job_id)
    finally:
        try:
            if os.path.exists(out_tmp): os.remove(out_tmp)
        except OSError: pass

def _subtitle_durations_ok(path):
    """True/False: do the text-subtitle lines in this file have a length?
    None when the file has no subtitle lines (or cannot be read)."""
    try:
        res = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 's',
                              '-show_entries', 'packet=duration_time,size', '-of', 'csv=p=0', path],
                             capture_output=True, text=True, timeout=300)
        if res.returncode != 0:
            return None
        lines = 0; timed = 0
        for row in (res.stdout or '').splitlines():
            parts = row.strip().split(',')
            if len(parts) < 2:
                continue
            try:
                size = int(parts[1])
            except ValueError:
                continue
            if size <= 2:
                continue        # mov_text end-of-line marker, not a line
            lines += 1
            try:
                if float(parts[0]) > 0: timed += 1
            except ValueError:
                pass            # "N/A"
        if lines == 0:
            return None
        return timed * 2 >= lines
    except Exception:
        return None

def _maybe_start_assembly(job_id):
    """Spawn an assembly thread if all chunks of the job are completed."""
    with ASSEMBLY_LOCK:
        if job_id in ASSEMBLING_JOBS:
            return
        ASSEMBLING_JOBS.add(job_id)
    threading.Thread(target=_assemble_job, args=(job_id,), daemon=True).start()

class _AssemblyInterrupted(Exception):
    """The concat ffmpeg was KILLED rather than failing — almost always the
    manager itself being stopped (Ctrl+C/SIGTERM reaches child processes).
    The job's completed chunks must be left alone: the maintenance loop
    re-triggers assembly automatically (including after a restart)."""

# In-memory interruption counter per job (resets on restart, which is exactly
# right — a restart is the legitimate interruption case). Bounds the retry
# loop so a repeat killer (e.g. the OOM reaper hitting every concat) can't
# re-trigger assembly forever.
_ASSEMBLY_INTERRUPTS = {}

def _assemble_job(job_id):
    """Concatenate all uploaded video chunks (stream copy — zero quality loss)
    and mux in the audio/subtitle track, then verify and finalize the job."""
    try:
        with db_lock:
            conn = db_handler.get_connection()
            conn.row_factory = sqlite3.Row
            try:
                c = conn.cursor()
                c.execute("SELECT status, source_duration_sec, total_chunks, stream_meta, audio_mode FROM jobs WHERE id=? AND COALESCE(chunked,0)=1", (job_id,))
                jrow = c.fetchone()
                if jrow is None or jrow['status'] != 'processing':
                    return
                c.execute("SELECT kind, chunk_index, start_sec, duration_sec, uploaded_path, worker_id FROM chunks "
                          "WHERE job_id=? ORDER BY chunk_index ASC", (job_id,))
                rows = [dict(r) for r in c.fetchall()]
                c.execute("SELECT COUNT(*) FROM chunks WHERE job_id=? AND status != 'completed'", (job_id,))
                if c.fetchone()[0] != 0:
                    return  # not everything is in yet
            finally:
                conn.close()

        video_chunks = sorted([r for r in rows if r['kind'] == 'video'], key=lambda r: r['chunk_index'])
        audio_chunk = next((r for r in rows if r['kind'] == 'audio'), None)
        if not video_chunks:
            raise RuntimeError("no video chunks recorded")
        for r in video_chunks:
            if not r['uploaded_path'] or not os.path.exists(r['uploaded_path']):
                raise RuntimeError(f"chunk file missing: video#{r['chunk_index']}")
        if audio_chunk and (not audio_chunk['uploaded_path'] or not os.path.exists(audio_chunk['uploaded_path'])):
            raise RuntimeError("chunk file missing: audio")

        if jrow['audio_mode'] == 'verify' and audio_chunk and audio_chunk['worker_id'] != '(from chunks)':
            try:
                _vm_meta = json.loads(jrow['stream_meta'] or '{}')
            except (TypeError, ValueError):
                _vm_meta = {}
            _audio_verify_mode_check(
                job_id, [(float(r['start_sec'] or 0), float(r['duration_sec'] or 0)) for r in video_chunks],
                _vm_meta, jrow['source_duration_sec'], audio_chunk['uploaded_path'])

        cdir = _chunk_dir(job_id)
        # Names of this attempt only. After a reload, the new manager process
        # starts assembling a finished job while the old process may still be
        # at it; with shared names both wrote the same assembled.mp4, and the
        # result passed every check while its video was damaged.
        _attempt = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
        list_path = os.path.join(cdir, f"concat_list.{_attempt}.txt")
        out_tmp = os.path.join(cdir, f"assembled.{_attempt}.mp4")
        try:
            for _old in os.listdir(cdir):         # left by attempts that were killed
                if _old.startswith(("assembled.", "concat_list.")) and \
                        time.time() - os.path.getmtime(os.path.join(cdir, _old)) > 2 * 3600:
                    os.remove(os.path.join(cdir, _old))
        except OSError:
            pass
        with open(list_path, 'w', encoding='utf-8') as f:
            for r in video_chunks:
                # Paths are manager-generated (safe charset), so no quote escaping needed
                f.write(f"file '{os.path.abspath(r['uploaded_path']).replace(os.sep, '/')}'\n")

        log_event("INFO", f"All chunks received. Assembling final file...", job_id)
        cmd = ['ffmpeg', '-y', '-f', 'concat', '-safe', '0', '-i', list_path]
        if audio_chunk:
            cmd += ['-i', audio_chunk['uploaded_path'], '-map', '0:v:0', '-map', '1:a?', '-map', '1:s?']
        else:
            cmd += ['-map', '0:v:0']
        def _run_concat(extra):
            full = cmd + ['-c', 'copy'] + extra + ['-movflags', '+faststart', out_tmp]
            res = subprocess.run(full, capture_output=True, text=True, timeout=3600)
            if res.returncode != 0 or not os.path.exists(out_tmp):
                err_tail = res.stderr[-500:] if res.stderr else ''
                # rc 255 / negative rc / "received signal" = ffmpeg was killed,
                # not a real mux error. Don't tear the job down for that.
                if res.returncode == 255 or res.returncode < 0 or 'received signal' in err_tail:
                    raise _AssemblyInterrupted(f"concat killed (rc={res.returncode})")
                raise RuntimeError(f"concat failed (rc={res.returncode}): {err_tail}")
        _run_concat([])
        # FFmpeg 6.x reads the subtitle packets of the (fragmented) track
        # file without their durations, and its MP4 writer then ends every
        # line the instant it starts: the finished film has subtitles nobody
        # can see. Newer versions copy them correctly. Check the result, and
        # when the durations are gone, redo the join stating each packet's
        # duration explicitly (the gap to the next packet, which is exactly
        # what the track file encodes).
        if audio_chunk and _subtitle_durations_ok(out_tmp) is False:
            _run_concat(['-bsf:s', 'setts=duration=if(eq(NEXT_PTS\\,NOPTS)\\,0\\,NEXT_PTS-PTS)'])
            if _subtitle_durations_ok(out_tmp) is False:
                log_event("WARN", "Subtitle timing could not be preserved during assembly "
                                  "(this server's FFmpeg drops subtitle durations when copying).", job_id)
            else:
                log_event("INFO", "Subtitle durations restored during assembly "
                                  "(this server's FFmpeg drops them when copying).", job_id)

        _src_audio = None
        if jrow['stream_meta']:
            try:
                _src_audio = json.loads(jrow['stream_meta']).get('audio_index') is not None
            except (TypeError, ValueError):
                _src_audio = None
        is_valid, reason, _assembled_dur = verify_upload(out_tmp, source_has_audio=_src_audio)
        if not is_valid:
            raise RuntimeError(f"assembled file failed verification: {reason}")

        # Sanity: assembled duration should match the source (warn-only)
        warn = None
        src_dur = jrow['source_duration_sec'] or 0
        final_probe = _probe_media(out_tmp)
        # The source's duration is that of its longest track, which may be a
        # second soundtrack or a subtitle line that the encode does not keep.
        # When the lengths of its picture and its sound are known, a film as
        # long as the longer of the two is complete.
        _drift_ref = src_dur
        try:
            _dm = json.loads(jrow['stream_meta'] or '{}')
            if _dm.get('len_v') == TRACK_LENGTHS_VERSION:
                _kept = max(float(_dm.get('video_dur') or 0), float(_dm.get('audio_dur') or 0))
                if _kept > 0:
                    _drift_ref = _kept
        except (TypeError, ValueError):
            pass
        if _drift_ref and final_probe and abs(final_probe['duration'] - _drift_ref) > 2.0:
            warn = f"CHUNK ASSEMBLY DRIFT ({final_probe['duration']:.1f}s vs source {_drift_ref:.1f}s)"
        # The file's duration is that of its longest track, normally the audio,
        # which is encoded in one piece. A video chunk that came out short
        # (each may be off by a few seconds and still pass its own check)
        # shows only in the video track: everything after it plays early.
        _vdur = _video_stream_duration(out_tmp)
        # Against the source picture's own length when that is known: the
        # container's duration is often a few seconds longer (its sound or a
        # subtitle line outlasts the picture), which is not a fault.
        _vref = src_dur
        try:
            _vref = float(json.loads(jrow['stream_meta'] or '{}').get('video_dur') or 0) or src_dur
        except (TypeError, ValueError, AttributeError):
            _vref = src_dur
        if _vref and _vdur and _vref - _vdur > 2.0:
            _vw = f"VIDEO SHORTER THAN SOURCE ({_vdur:.1f}s vs {_vref:.1f}s): picture and sound may drift"
            warn = f"{warn} | {_vw}" if warn else _vw

        new_filename = os.path.splitext(job_id)[0] + ".mp4"
        save_path = os.path.abspath(os.path.join(COMPLETED_DIRECTORY, new_filename))
        if not save_path.startswith(os.path.abspath(COMPLETED_DIRECTORY) + os.sep):
            raise RuntimeError("path traversal blocked")
        os.makedirs(os.path.dirname(save_path), exist_ok=True)
        # Next to its final place first, under a name of its own: the final
        # name is only touched once the job is known to still be ours. (It used
        # to be overwritten first and deleted when the job had been taken,
        # which could remove a finished file that someone else had put there.)
        part_path = f"{save_path}.{_attempt}.part"
        shutil.move(out_tmp, part_path)

        workers = sorted({r['worker_id'] for r in rows if r['worker_id'] and r['worker_id'] != '(from chunks)'})
        with db_lock:
            conn = db_handler.get_connection()
            try:
                c = conn.cursor()
                # Guard: assembly can take up to an hour (ffmpeg concat). If an
                # admin reset/deleted the job meanwhile (status left 'processing'
                # + chunked=1), don't resurrect it or move the file over a job
                # someone re-claimed whole.
                c.execute("UPDATE jobs SET status='completed', progress=100, duration=?, worker_id=?, last_updated=? "
                          "WHERE id=? AND status='processing' AND COALESCE(chunked,0)=1",
                          (int(src_dur / 60), f"(chunked x{len(workers)})", datetime.now(), job_id))
                if c.rowcount != 1:
                    conn.commit()
                    log_event("WARN", "Assembled file discarded: job was reset/taken during assembly.", job_id)
                    try:
                        if os.path.exists(part_path): os.remove(part_path)
                    except Exception: pass
                    return
                os.replace(part_path, save_path)
                if warn:
                    conn.execute("UPDATE jobs SET warnings = COALESCE(warnings || ' | ', '') || ? WHERE id=?",
                                 (warn, job_id))
                # Worker credit lives in the earnings ledger (recorded at chunk
                # upload), so the work-queue rows can go — keeps the chunks
                # table holding only active work.
                conn.execute("DELETE FROM chunks WHERE job_id=?", (job_id,))
                # The chunks made it into a finished file: their credit is
                # now final and payable. One credit per chunk: when a chunk was
                # uploaded twice (its first upload was discarded and someone
                # encoded it again), only the upload that is in the file (the
                # latest) is paid, and the earlier one is voided.
                conn.execute(
                    "UPDATE earnings SET minutes=0, kind='video_chunk_void', provisional=0, "
                    "paid=1, paid_txid='VOID', paid_at=? "
                    "WHERE job_id=? AND COALESCE(provisional,0)=1 AND paid=0 AND id NOT IN ("
                    "  SELECT MAX(id) FROM earnings WHERE job_id=? AND COALESCE(provisional,0)=1 AND paid=0 "
                    "  GROUP BY chunk_index)",
                    (datetime.now(), job_id, job_id))
                conn.execute("UPDATE earnings SET provisional=0 WHERE job_id=? AND provisional=1", (job_id,))
                conn.commit()
            finally:
                conn.close()
        db_handler.sync_to_disk()

        try:
            shutil.rmtree(cdir, ignore_errors=True)
        except Exception:
            pass
        if warn:
            log_event("WARN", warn, job_id)
        log_event("INFO", f"Chunked job assembled and completed ({len(video_chunks)} chunks by {len(workers)} worker(s)).", job_id)
        with ASSEMBLY_LOCK:
            _ASSEMBLY_INTERRUPTS.pop(job_id, None)

    except _AssemblyInterrupted as e:
        with ASSEMBLY_LOCK:
            n = _ASSEMBLY_INTERRUPTS.get(job_id, 0) + 1
            _ASSEMBLY_INTERRUPTS[job_id] = n
        if n >= 5:
            # Something keeps killing the concat (OOM?) — stop looping and
            # hand the job to the whole-file path. Chunk files stay banked.
            log_event("ERROR", f"Assembly interrupted {n}x ({e}) — giving up on chunked assembly.", job_id)
            with db_lock:
                conn = db_handler.get_connection()
                try:
                    _requeue_job_whole(conn, job_id, f"assembly interrupted {n}x", only_if_assembling=True)
                    conn.commit()
                finally:
                    conn.close()
        else:
            # Leave the job and its completed chunks EXACTLY as they are: the
            # maintenance loop re-triggers assembly for fully-completed chunked
            # jobs — within a minute if we're still running, or right after
            # startup when the interruption was the manager being stopped.
            log_event("WARN", f"Assembly interrupted ({e}) — chunks kept intact; "
                              f"assembly will retry automatically (attempt {n}/5).", job_id)
    except Exception as e:
        log_event("ERROR", f"Chunk assembly failed: {e}", job_id)
        with db_lock:
            conn = db_handler.get_connection()
            try:
                _requeue_job_whole(conn, job_id, f"assembly failed: {e}", only_if_assembling=True)
                conn.commit()
            finally:
                conn.close()
    finally:
        with ASSEMBLY_LOCK:
            ASSEMBLING_JOBS.discard(job_id)

# ==============================================================================
# HYBRID SCANNER (STREAMING GENERATOR)
# ==============================================================================

# Only one scan may run at a time. Startup, the admin rescan button, and the
# purge/archive actions all spawn scan threads — without this guard they used
# to stack up and crawl the HTTP source several times concurrently.
SCAN_LOCK = threading.Lock()

def _legacy_encoded_id(job_id):
    """The pre-fix scanner left subdirectory components percent-encoded.
    Return that legacy form of a decoded job id (identical when no subdirs)."""
    parts = job_id.split('/')
    if len(parts) <= 1:
        return job_id
    return '/'.join(quote(p, safe='') for p in parts[:-1]) + '/' + parts[-1]

def _broken_id_variants(clean_id):
    """All historical broken forms this file's id may be stored under:
      1. legacy: directory components percent-encoded (pre-double-encoding fix)
      2. mojibake: UTF-8 listing decoded as Latin-1 (e.g. 'BURN·E' → 'BURNÂ·E')
         — happened when the remote server omitted the charset header
      3. legacy encoding of the mojibake form (both eras combined)
    Download URLs built from any of these 404 on the real source, so rows
    stored under them can never encode successfully until migrated."""
    variants = []
    legacy = _legacy_encoded_id(clean_id)
    if legacy != clean_id:
        variants.append(legacy)
    try:
        moji = clean_id.encode('utf-8').decode('latin-1')
        if moji != clean_id:
            variants.append(moji)
            moji_legacy = _legacy_encoded_id(moji)
            if moji_legacy != moji:
                variants.append(moji_legacy)
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return variants

def scan_remote_http(url, prefix="", depth=0, known_ids=None):
    """
    Recursively scans an HTTP directory listing for video files.
    YIELDS results as they are found (Generator) to allow real-time queuing.
    Files whose job id is already in known_ids are skipped entirely, so a
    rescan only fetches directory listings instead of re-HEADing every file.
    """
    if depth > 10: return # Prevent infinite recursion

    headers = {'User-Agent': 'FractumManager/1.0'}
    # Send the worker token like every other consumer of the remote source, so
    # an edge/WAF rule on that host ("no token → block") can shut out scraper
    # bots without breaking the scan.
    if WORKER_SECRET:
        headers['X-Worker-Token'] = WORKER_SECRET
    
    # Retry Loop & Increased Timeout
    r = None
    for attempt in range(3):
        try:
            r = requests.get(url, headers=headers, timeout=30)
            if r.status_code == 200:
                break 
            else:
                return # Stop if 404/403
        except requests.exceptions.RequestException as e:
            if attempt == 2:
                print(f"[!] HTTP Scan Error on {url} after 3 attempts: {e}")
                return
            time.sleep(3)

    if not r or r.status_code != 200: return

    # Directory listings are almost always UTF-8, but when the server omits
    # the charset, `requests` falls back to Latin-1 (an HTTP/1.1 relic).
    # That turns e.g. "BURN·E.2008" into the mojibake "BURNÂ·E.2008", which
    # then percent-encodes to the wrong bytes and 404s on every download.
    if 'charset' not in (r.headers.get('Content-Type') or '').lower():
        r.encoding = 'utf-8'

    try:
        links = re.findall(r'href=["\']([^"\'<>]+)["\']', r.text)

        for link in links:
            # hrefs are HTML-escaped attributes: "&amp;" in a listing means a
            # literal "&" in the real filename.
            link = html_lib.unescape(link)
            if link.startswith('?') or link.startswith('/') or link in ['../', './']: continue
            if "parent directory" in link.lower(): continue

            full_url = urljoin(url, link)

            if link.endswith('/'):
                time.sleep(0.2) # Tiny delay to prevent hammering
                # Recursively yield results from subdirectories.
                # Always unquote the link before appending to prefix so that
                # clean_id is consistently decoded text — quote() in the
                # download URL builder will then encode it exactly once.
                # Without this, a percent-encoded subdir name (e.g. %C2%B7 for ·)
                # gets double-encoded to %25C2%25B7, producing a 404.
                from urllib.parse import unquote as _unquote
                yield from scan_remote_http(full_url, prefix=f"{prefix}{_unquote(link)}", depth=depth+1, known_ids=known_ids)
            elif any(link.lower().endswith(ext) for ext in VIDEO_EXTENSIONS):
                from urllib.parse import unquote
                clean_name = unquote(link)
                clean_id = f"{prefix}{clean_name}"

                # Already tracked under the correct id? Skip the per-file HEAD
                # request — the dominant cost of a rescan. Files tracked only
                # under a BROKEN historical id are deliberately not skipped:
                # process_batch migrates those rows to the working id.
                if known_ids is not None and clean_id in known_ids:
                    continue

                size = 0
                try:
                    h = requests.head(full_url, headers=headers, timeout=15)
                    # An error page (429/503 from the host under the scan's
                    # burst) has a length too: a few hundred bytes, which
                    # would make a multi-GB film look small enough for a
                    # size-limited browser worker.
                    if h.status_code == 200:
                        size = int(h.headers.get('content-length', 0))
                except Exception: pass

                # Yield the found file immediately
                yield (clean_id, clean_name, size)
                
    except Exception as e:
        print(f"[!] HTTP Parsing Error on {url}: {e}")

def scan_and_queue():
    """
    Scans local and remote sources and updates the database/queue in batches.
    Only one scan runs at a time; extra requests are dropped.
    """
    if not SCAN_LOCK.acquire(blocking=False):
        print("[*] Scan already in progress — ignoring duplicate scan request.")
        return
    try:
        _scan_and_queue_inner()
    finally:
        SCAN_LOCK.release()

def _scan_and_queue_inner():
    # --- Helper: Process a batch of files ---
    def process_batch(file_batch):
        if not file_batch: return
        
        count_new = 0
        migrations = []
        # 1. Update Database
        with db_lock:
            conn = db_handler.get_connection()
            try:
                cursor = conn.cursor()
                for item in file_batch:
                    # Unpack
                    if len(item) == 5:
                        job_id, fname, fsize, src_type, src_url = item
                    else:
                        job_id, fname, fsize, src_type = item
                        src_url = None

                    # Every video is encoded at CRF 57. Workers before 3.11.0
                    # only use 57 for the 'live_action' profile, so that is
                    # what every job carries (see ENCODE_PROFILE).
                    profile = ENCODE_PROFILE

                    cursor.execute("SELECT id FROM jobs WHERE id=?", (job_id,))
                    if not cursor.fetchone():
                        # The same file may be tracked under a BROKEN historical
                        # id (percent-encoded directories from the old scanner,
                        # or mojibake from charset-less listings — see
                        # _broken_id_variants). Those ids build download URLs
                        # that 404 forever, so repair the row in place instead
                        # of inserting a duplicate.
                        migrated = False
                        for variant in _broken_id_variants(job_id):
                            cursor.execute("SELECT status FROM jobs WHERE id=?", (variant,))
                            vrow = cursor.fetchone()
                            if vrow is None:
                                continue
                            cursor.execute("UPDATE jobs SET id=?, filename=? WHERE id=?",
                                           (job_id, fname, variant))
                            cursor.execute("UPDATE chunks SET job_id=? WHERE job_id=?", (job_id, variant))
                            cursor.execute("UPDATE earnings SET job_id=? WHERE job_id=?", (job_id, variant))
                            if vrow[0] in ('failed', 'permanently_failed'):
                                # Its failures were caused by the broken id
                                # (unreachable download URL) — give it a clean slate.
                                cursor.execute("UPDATE jobs SET status='queued', fail_count=0, progress=0, "
                                               "worker_id=NULL, started_at=NULL, chunked=0, chunkable=NULL, "
                                               "last_updated=? WHERE id=?", (datetime.now(), job_id))
                            migrations.append((variant, job_id, vrow[0]))
                            migrated = True
                            break
                        if migrated:
                            continue
                        cursor.execute(
                            "INSERT INTO jobs (id, filename, status, last_updated, file_size, source_type, source_url, content_profile, fail_count) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, 0)",
                            (job_id, fname, datetime.now(), fsize, src_type, src_url, profile)
                        )
                        count_new += 1
                conn.commit()
            finally:
                conn.close()

        if count_new > 0:
            print(f"[*] Added {count_new} new files to Database...")
        for old_id, new_id, old_status in migrations:
            log_event("INFO", f"Repaired broken job id: '{old_id}' -> '{new_id}' (was {old_status}).", new_id)

    # --- 1. Scan Local ---
    print(f"[*] Scanning LOCAL Source: {SOURCE_DIRECTORY} ...")
    local_batch = []
    if os.path.exists(SOURCE_DIRECTORY):
        try:
            for root, dirs, files in os.walk(SOURCE_DIRECTORY, topdown=True):
                dirs.sort(); files.sort()
                for file in files:
                    if file.lower().endswith(VIDEO_EXTENSIONS):
                        rel_path = os.path.relpath(os.path.join(root, file), SOURCE_DIRECTORY)
                        fsize = os.path.getsize(os.path.join(root, file))
                        local_batch.append((rel_path, file, fsize, 'local'))
        except Exception as e:
            print(f"[!] Local Scanner error: {e}")
    
    if local_batch:
        process_batch(local_batch)

    # --- 2. Scan Remote (Streaming) ---
    if REMOTE_SOURCE_URL:
        print(f"[*] Scanning REMOTE Source: {REMOTE_SOURCE_URL} ...")
        # Snapshot the ids we already track so the crawl can skip the
        # per-file HEAD request for every known file.
        known_ids = set()
        with db_lock:
            conn = db_handler.get_connection()
            try:
                known_ids = {r[0] for r in conn.execute("SELECT id FROM jobs")}
            finally:
                conn.close()
        remote_batch = []
        # Iterate over the generator
        for r_id, r_name, r_size in scan_remote_http(REMOTE_SOURCE_URL, known_ids=known_ids):
            remote_batch.append((r_id, r_name, r_size, 'remote', REMOTE_SOURCE_URL))
            
            # Commit every 10 files so workers don't wait
            if len(remote_batch) >= 10:
                process_batch(remote_batch)
                remote_batch = []
        
        # Commit any remaining files
        if remote_batch:
            process_batch(remote_batch)

    # Folder set may have changed — refresh the cached series list.
    try:
        get_series_list(force_refresh=True)
    except Exception:
        pass
    print("[*] Scan complete.")

# Cache for get_series_list: it hits the filesystem (a directory listing + a
# stat per entry + a JSON read), and it was being called on every /get_job and
# /get_chunk poll that carried a series_id — dozens of listings per second, and
# painful when SOURCE_DIRECTORY is a network mount. 60s TTL, like _BANNED_CACHE.
_SERIES_CACHE = None
_SERIES_CACHE_TIME = 0.0
_SERIES_CACHE_LOCK = threading.Lock()
_SERIES_IDS_FILE = 'series_ids.json'

def _load_series_ids():
    """folder -> stable integer id, persisted across runs so that adding or
    removing a source folder never renumbers the others."""
    try:
        with open(_SERIES_IDS_FILE, 'r') as f:
            data = json.load(f)
        return {k: int(v) for k, v in data.items() if str(v).isdigit()}
    except Exception:
        return {}

def _save_series_ids(id_map):
    tmp = _SERIES_IDS_FILE + '.tmp'
    try:
        with open(tmp, 'w') as f:
            json.dump(id_map, f, indent=2)
        os.replace(tmp, _SERIES_IDS_FILE)
    except Exception as e:
        print(f"[!] Could not persist {_SERIES_IDS_FILE}: {e}")

def get_series_list(force_refresh=False):
    global _SERIES_CACHE, _SERIES_CACHE_TIME
    # The refresh lists SOURCE_DIRECTORY while holding the lock. If that
    # listing is slow or hangs (a network mount), callers used to pile up
    # behind it, one request thread each. Serve the last known list instead.
    if not _SERIES_CACHE_LOCK.acquire(blocking=False):
        if _SERIES_CACHE is not None:
            return _SERIES_CACHE
        _SERIES_CACHE_LOCK.acquire()
    try:
        now = time.time()
        if not force_refresh and _SERIES_CACHE is not None and now - _SERIES_CACHE_TIME < 60:
            return _SERIES_CACHE
        try:
            # [FIX] Allow series listing even in hybrid mode
            if not os.path.exists(SOURCE_DIRECTORY):
                _SERIES_CACHE = ([], []); _SERIES_CACHE_TIME = now
                return _SERIES_CACHE

            folders = sorted([d for d in os.listdir(SOURCE_DIRECTORY) if os.path.isdir(os.path.join(SOURCE_DIRECTORY, d))])
            folder_set = set(folders)
            mapping = {}
            stale_keys = []

            if os.path.exists('series_names.json'):
                try:
                    mapping = json.load(open('series_names.json', 'r'))
                    stale_keys = [k for k in mapping if k not in folder_set]
                    if stale_keys:
                        print(f"[!] series_names.json has {len(stale_keys)} stale key(s): {', '.join(stale_keys[:5])}")
                except: pass

            # Stable IDs: reuse each folder's persisted id; assign the next free
            # id to any new folder. IDs are never reused or renumbered, so a
            # worker pinned with --series-id keeps pointing at the same show even
            # when other folders are added or removed.
            id_map = _load_series_ids()
            changed = False
            next_id = (max(id_map.values()) + 1) if id_map else 1
            for f in folders:
                if f not in id_map:
                    id_map[f] = next_id
                    next_id += 1
                    changed = True
            if changed:
                _save_series_ids(id_map)

            series = sorted(
                [{"id": id_map[f], "folder": f, "name": mapping.get(f, f)} for f in folders],
                key=lambda s: s["id"])
            result = (series, stale_keys)
            _SERIES_CACHE = result; _SERIES_CACHE_TIME = now
            return result
        except:
            return _SERIES_CACHE if _SERIES_CACHE is not None else ([], [])
    finally:
        _SERIES_CACHE_LOCK.release()

# ==============================================================================
# DATABASE INIT
# ==============================================================================

def init_db():
    with db_lock:
        conn = db_handler.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, filename TEXT, status TEXT, worker_id TEXT,
                progress INTEGER DEFAULT 0, duration INTEGER DEFAULT 0, last_updated TIMESTAMP,
                started_at TIMESTAMP, file_size INTEGER DEFAULT 0, source_type TEXT DEFAULT 'local'
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS system_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TIMESTAMP,
                level TEXT,
                message TEXT,
                related_id TEXT
            )
        ''')
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN file_size INTEGER DEFAULT 0")
        except sqlite3.OperationalError: pass
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN worker_version TEXT")
        except sqlite3.OperationalError: pass
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN source_type TEXT DEFAULT 'local'")
        except sqlite3.OperationalError: pass
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN source_url TEXT")
        except sqlite3.OperationalError: pass
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN warnings TEXT")
        except sqlite3.OperationalError: pass
        # 1 = handed out only after every other queued job (re-encodes of
        # films that already have a usable output must not delay new films).
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN queue_later INTEGER DEFAULT 0")
        except sqlite3.OperationalError: pass
        # [ADDED] Live Action Profile Column
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN content_profile TEXT DEFAULT 'standard'")
        except sqlite3.OperationalError: pass
        # [ADDED] fail_count column for permanent failure tracking
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN fail_count INTEGER DEFAULT 0")
        except sqlite3.OperationalError: pass
        # [ADDED] source_hash: MD5 of first 4 MB of source file for integrity verification
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN source_hash TEXT")
        except sqlite3.OperationalError: pass
        # [ADDED] Chunked encoding columns (all additive — existing queues survive updates)
        # chunked:  1 = this job is currently split into chunks
        # chunkable: NULL = unknown, 1 = allowed, 0 = never chunk (too short / probe failed / chunking failed before)
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN chunked INTEGER DEFAULT 0")
        except sqlite3.OperationalError: pass
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN chunkable INTEGER")
        except sqlite3.OperationalError: pass
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN source_duration_sec REAL")
        except sqlite3.OperationalError: pass
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN total_chunks INTEGER DEFAULT 0")
        except sqlite3.OperationalError: pass
        # [ADDED] stream_meta: JSON blob of the source's stream layout (chosen
        # audio track, channel count, subtitle track indices, duration) captured
        # when the manager probes the source. Handed to workers so they can skip
        # their own probe — the slowest, most fragile step on constrained nodes
        # (e.g. a Raspberry Pi range-streaming a large MKV over HTTP).
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN stream_meta TEXT")
        except sqlite3.OperationalError: pass
        # [ADDED] chunk_stall_count: consecutive 6h-no-chunk-activity strikes.
        # While completed chunks exist, a stalled chunked job is held (in-flight
        # chunks re-pended) rather than wiped; only after repeated stalls does
        # it fall back to the whole-file queue. Resets when a chunk completes.
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN chunk_stall_count INTEGER DEFAULT 0")
        except sqlite3.OperationalError: pass
        # [ADDED] audio_mode: NULL = the audio chunk is encoded by a worker
        # from the whole source (original behaviour); 'slices' = built by the
        # manager from audio slices sent with the video chunks; 'verify' =
        # both, compared. Set per job when it is split.
        try: cursor.execute("ALTER TABLE jobs ADD COLUMN audio_mode TEXT")
        except sqlite3.OperationalError: pass

        # Chunk work-items for split jobs.  kind = 'video' (a time range) or
        # 'audio' (full-length audio + subtitles, encoded once by one worker).
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS chunks (
                job_id TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'video',
                chunk_index INTEGER NOT NULL DEFAULT 0,
                start_sec REAL DEFAULT 0,
                duration_sec REAL DEFAULT 0,
                status TEXT DEFAULT 'pending',
                worker_id TEXT,
                progress INTEGER DEFAULT 0,
                fail_count INTEGER DEFAULT 0,
                last_updated TIMESTAMP,
                uploaded_path TEXT,
                PRIMARY KEY (job_id, kind, chunk_index)
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_chunks_status ON chunks(status)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_chunks_job ON chunks(job_id)")
        # Composite index for the job-pick query (status + source_type filter,
        # ORDER BY id) so /get_job and _claim_job_for_split do an index seek
        # instead of scanning + sorting the whole queued set every poll.
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_jobs_pick ON jobs(status, source_type, id)")
        # last_updated drives the dashboard history + admin job list sort.
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_jobs_last_updated ON jobs(last_updated)")
        # id drives the system_logs prune + the LIMIT view.
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_syslogs_id ON system_logs(id)")

        # FractumCoin earnings ledger: one row per VERIFIED upload (whole file
        # or video chunk). Durable payout record — unlike the jobs/chunks
        # tables, rows here are never rewritten by retries, archives, or
        # chunk cleanup. `paid` is reserved for future payout tooling.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS earnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TIMESTAMP,
                wallet TEXT,
                worker_id TEXT,
                job_id TEXT,
                kind TEXT DEFAULT 'full',
                chunk_index INTEGER,
                minutes REAL DEFAULT 0,
                paid INTEGER DEFAULT 0
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_earnings_wallet ON earnings(wallet)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_earnings_worker ON earnings(worker_id)")
        # timestamp drives the 24h/30d scoreboard filters.
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_earnings_ts ON earnings(timestamp)")

        # One-time backfill so historical scoreboard credit carries over into
        # the ledger (wallet unknown for past work — recorded as NULL).
        cursor.execute("SELECT COUNT(*) FROM earnings")
        if cursor.fetchone()[0] == 0:
            cursor.execute('''
                INSERT INTO earnings (timestamp, wallet, worker_id, job_id, kind, chunk_index, minutes)
                SELECT last_updated, NULL, worker_id, id, 'full', NULL, COALESCE(duration, 0)
                FROM jobs WHERE status='completed' AND worker_id IS NOT NULL AND COALESCE(chunked, 0)=0
            ''')
            backfilled_full = cursor.rowcount
            cursor.execute('''
                INSERT INTO earnings (timestamp, wallet, worker_id, job_id, kind, chunk_index, minutes)
                SELECT c2.last_updated, NULL, c2.worker_id, c2.job_id, 'video_chunk', c2.chunk_index, c2.duration_sec / 60.0
                FROM chunks c2 JOIN jobs j2 ON j2.id = c2.job_id
                WHERE c2.status='completed' AND c2.kind='video' AND c2.worker_id IS NOT NULL AND j2.status='completed'
            ''')
            backfilled_chunks = cursor.rowcount
            if backfilled_full > 0 or backfilled_chunks > 0:
                print(f"[*] Earnings ledger backfilled from history: {backfilled_full} whole file(s), {backfilled_chunks} chunk(s).")

        # Payout tooling (additive, idempotent): `approved` marks unpaid rows an
        # admin has cleared for an over-cap payout; `paid_txid`/`paid_at` record
        # the FractumCoin transaction that settled the row.
        try: cursor.execute("ALTER TABLE earnings ADD COLUMN approved INTEGER DEFAULT 0")
        except sqlite3.OperationalError: pass
        try: cursor.execute("ALTER TABLE earnings ADD COLUMN paid_txid TEXT")
        except sqlite3.OperationalError: pass
        try: cursor.execute("ALTER TABLE earnings ADD COLUMN paid_at TIMESTAMP")
        except sqlite3.OperationalError: pass
        # 1 = chunk credit for a job that has not been assembled yet. Not
        # payable until it is; voided if the job is finished whole instead.
        # Existing rows default to 0 and stay payable exactly as before.
        try: cursor.execute("ALTER TABLE earnings ADD COLUMN provisional INTEGER DEFAULT 0")
        except sqlite3.OperationalError: pass
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_earnings_unpaid ON earnings(paid, wallet)")

        # Payout history: one row per wallet per settled batch, written by
        # /api/payouts/mark_paid. `txid` is shared across wallets when the
        # daemon batches a run into a single sendmany transaction.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS payouts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TIMESTAMP,
                wallet TEXT NOT NULL,
                minutes REAL,
                frct REAL,
                rate REAL,
                txid TEXT,
                earning_count INTEGER,
                mode TEXT
            )
        ''')
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_payouts_wallet ON payouts(wallet)")

        # Daemon-reported wallet problems (e.g. failed validateaddress) so bad
        # addresses surface in the admin UI instead of silently never paying.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS payout_wallet_status (
                wallet TEXT PRIMARY KEY,
                status TEXT,
                detail TEXT,
                updated_at TIMESTAMP
            )
        ''')

        # Daemon heartbeat and other payout key/values.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS payout_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS error_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TIMESTAMP,
                job_id TEXT,
                worker_id TEXT,
                error_type TEXT,
                message TEXT,
                details TEXT,
                diag TEXT
            )
        ''')
        # Source-read diagnostics sent with an error report (worker 3.12.0+),
        # plus the manager's own download test of the same file (JSON).
        # Added after the CREATE so existing databases get the column too.
        try: cursor.execute("ALTER TABLE error_reports ADD COLUMN diag TEXT")
        except sqlite3.OperationalError: pass

        conn.commit()
        conn.close()

# ==============================================================================
# ROUTES
# ==============================================================================

# Number of bytes used for the fast source-file hash (4 MB)
_HASH_BYTES = 4 * 1024 * 1024

def _fast_hash_file(path, nbytes=_HASH_BYTES):
    """Return MD5 hex digest of the first `nbytes` of a local file."""
    h = hashlib.md5()
    try:
        with open(path, 'rb') as f:
            remaining = nbytes
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                h.update(chunk)
                remaining -= len(chunk)
    except Exception:
        return None
    return h.hexdigest()

@app.route('/')
@app.route('/dashboard')
def dashboard(): return render_template('dashboard.html')

@app.route('/web')
@app.route('/node')
def web_worker():
    # In-browser encoder page. The worker token is injected so a volunteer can
    # just open the page and contribute (same exposure as /install, which by
    # policy also embeds the secret). Safely embedded via |tojson in the page.
    return render_template('web_worker.html', worker_token=WORKER_SECRET)

@app.route('/admin')
@limiter.limit("5 per minute") 
@requires_auth
def admin_panel(): return render_template('admin.html')

@app.route('/api/ping')
def api_ping(): return jsonify({"status": "pong"})

@app.route('/api/health')
def api_health():
    """Is the database usable? /api/ping answers even when every database
    request fails; this one reads the jobs table and answers 503 when it cannot,
    or when the RAM->disk sync is being refused or has not been written for
    five minutes. For an uptime monitor."""
    info = {"status": "ok", "db_mode": db_handler.mode, "db_reloads": db_handler.heals}
    problems = []
    try:
        conn = db_handler.get_connection()
        try:
            info["jobs"] = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        finally:
            conn.close()
    except Exception as e:
        problems.append(f"database: {type(e).__name__}")
    if db_handler.mode == 'ram':
        if db_handler._sync_refusals:
            problems.append(f"disk sync refused {db_handler._sync_refusals}x")
        since = time.time() - (db_handler.last_sync_ok or _MANAGER_STARTED_AT)
        info["last_disk_sync_sec"] = int(since)
        if since > 300:
            problems.append("no disk sync for 5 minutes")
    if problems:
        info["status"] = "error"
        info["problems"] = problems
        return jsonify(info), 503
    return jsonify(info)

_WORKER_SCRIPT_CACHE = {"key": None, "body": None}

def _worker_script_bytes():
    """The worker script as served to volunteers. The worker token is filled in
    as the script's default, exactly as /install and /web already hand it out,
    so a manually downloaded worker.py (dashboard 'MANUAL' steps, the Windows
    launcher, the systemd unit) can sign in without WORKER_SECRET being set
    by hand. With the stock token the file is served unchanged."""
    st = os.stat(WORKER_TEMPLATE_FILE)
    key = (st.st_mtime_ns, st.st_size, WORKER_SECRET)
    if _WORKER_SCRIPT_CACHE["key"] != key:
        with open(WORKER_TEMPLATE_FILE, 'rb') as f:
            body = f.read()
        stock = b'WORKER_SECRET = os.environ.get("WORKER_SECRET", "DefaultInsecureSecret")'
        if WORKER_SECRET and WORKER_SECRET != "DefaultInsecureSecret" and body.count(stock) == 1:
            body = body.replace(stock, ('WORKER_SECRET = os.environ.get("WORKER_SECRET", %s)'
                                        % json.dumps(str(WORKER_SECRET))).encode('utf-8'))
        _WORKER_SCRIPT_CACHE["key"], _WORKER_SCRIPT_CACHE["body"] = key, body
    return _WORKER_SCRIPT_CACHE["body"]

@app.route('/dl/worker')
def download_worker_script():
    resp = Response(_worker_script_bytes(), mimetype='text/x-python')
    resp.headers['Content-Disposition'] = 'attachment; filename=worker.py'
    resp.headers['Content-Type'] = 'text/x-python; charset=utf-8'
    return resp

@app.route('/dl/worker.sig')
def download_worker_signature():
    """The project owner's signature of worker_template.py (made with
    ssh-keygen -Y sign, kept next to it as worker_template.py.sig). Workers
    3.17.0+ install an update only when this verifies with a key built into
    them; the signing key never lives on this server."""
    sig = WORKER_TEMPLATE_FILE + '.sig'
    if not os.path.exists(sig):
        return abort(404)
    return send_file(os.path.abspath(sig), mimetype='text/plain')

@app.route('/dl/android', methods=['GET', 'HEAD'])
def download_android_app():
    """The Android worker app: a local copy when there is one, else the latest
    release on GitHub."""
    path = os.path.abspath(ANDROID_APK_FILE)
    if not os.path.isfile(path):
        if ANDROID_APK_URL:
            return redirect(ANDROID_APK_URL, code=302)
        return abort(404)
    return send_file(path, mimetype='application/vnd.android.package-archive',
                     as_attachment=True, download_name='FractumWorker.apk')

# [ADDED] Route to serve the watermark font to workers
@app.route('/dl/font')
def download_font():
    font_path = os.path.abspath('arial.ttf')
    if os.path.exists(font_path):
        return send_file(font_path, as_attachment=True, download_name='arial.ttf')
    return abort(404)

@app.route('/api/series')
def api_series_list():
    series, stale = get_series_list()
    return jsonify({"series": series, "stale_series_keys": stale})

def _jobs_arg(value):
    """?jobs= for the install one-liners: a number of job slots, or 'auto'
    (the default): the worker then adds and retires slots to suit the machine."""
    v = (value or '').strip().lower()
    if v.isdigit() and 1 <= int(v) <= 32:
        return str(int(v))
    return 'auto'

@app.route('/install')
def install_script():
    u = sanitize_input(request.args.get('username')) or 'Anonymous'
    w = sanitize_input(request.args.get('workername')) or 'LinuxNode'
    s_id = request.args.get('series_id', '')
    if s_id and not _is_int_text(s_id): s_id = ''
    j = _jobs_arg(request.args.get('jobs'))
    wallet = sanitize_wallet(request.args.get('wallet'))
    wallet_arg = f' --wallet "{wallet}"' if wallet else ''
    series_arg = f' --series-id "{s_id}"' if s_id else ''
    # Single-quoted for bash: inside double quotes a "$", a backtick or a
    # backslash in the token would be expanded and the worker would get a
    # different token than the one the manager checks.
    import shlex
    secret_q = shlex.quote(WORKER_SECRET)
    script = f"""#!/bin/bash
# Fractum worker bootstrap (served by the manager).
# Root is only used to install packages. The worker itself runs as the user
# who typed the command, in ~/FractumWorker, so re-running this line later
# finds the same folder (saved name, partial encodes) and nothing it writes
# is owned by root. For a different folder set FRACTUM_DIR on the bash side
# of the pipe:  curl ... | FRACTUM_DIR=/path bash   (or: | sudo FRACTUM_DIR=/path bash)
SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"
if [ -x "$(command -v apt-get)" ]; then $SUDO apt-get update -qq && $SUDO apt-get install -y ffmpeg python3 python3-requests python3-venv curl; fi
# dnf installs all or nothing: on distributions without an ffmpeg package (RHEL
# and its rebuilds without RPM Fusion) asking for it left Python uninstalled
# too. The worker downloads its own FFmpeg, so the system one is only a bonus.
if [ -x "$(command -v dnf)" ]; then $SUDO dnf install -y python3 python3-requests; $SUDO dnf install -y ffmpeg >/dev/null 2>&1 || true; fi

RUN_USER="${{SUDO_USER:-$(id -un)}}"
RUN_HOME="$(getent passwd "$RUN_USER" 2>/dev/null | cut -d: -f6)"
[ -n "$RUN_HOME" ] || RUN_HOME="$HOME"
WORKDIR="${{FRACTUM_DIR:-$RUN_HOME/FractumWorker}}"
as_user() {{ if [ "$(id -un)" != "$RUN_USER" ]; then sudo -H -u "$RUN_USER" "$@"; else "$@"; fi; }}

as_user mkdir -p "$WORKDIR" || {{ echo "[!] Could not create $WORKDIR"; exit 1; }}
cd "$WORKDIR" || exit 1
# -f: an error page must not be saved as worker.py. Download to a temporary
# name so a failed download leaves an existing worker.py usable.
if as_user curl -fsS "{SERVER_URL_DISPLAY.rstrip('/')}/dl/worker" -o worker.py.new; then
    as_user mv -f worker.py.new worker.py
elif [ -f worker.py ]; then
    echo "[!] Could not download the latest worker; starting the copy already here."
else
    echo "[!] Could not download the worker from {SERVER_URL_DISPLAY.rstrip('/')}. Check the connection and try again."
    exit 1
fi
echo "[*] Worker folder: $WORKDIR (running as $RUN_USER)"
as_user env WORKER_SECRET={secret_q} python3 worker.py --username "{u}" --workername "{w}" --jobs {j} --manager "{SERVER_URL_DISPLAY}"{series_arg}{wallet_arg}
"""
    return Response(script, mimetype='text/x-shellscript')

# PowerShell twin of /install. Kept as a plain string with __PLACEHOLDER__
# substitution because the script's own braces would collide with an f-string.
WINDOWS_INSTALL_PS = r"""# Fractum Worker - Windows bootstrap (served by the manager)
# Usage:  irm __BASE__/install/windows | iex
#         irm __BASE__/install/windows-service | iex    (background task; run it in an administrator window)
$ErrorActionPreference = "Stop"
$AsService = __SERVICE__
# Windows PowerShell 5.1 draws a progress bar for every download, which makes
# them many times slower; and old Windows 10 builds do not offer TLS 1.2 by default.
$ProgressPreference = "SilentlyContinue"
try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch {}

Write-Host ""
Write-Host "=== Fractum Distributed Encoder :: Worker Setup ===" -ForegroundColor Cyan
Write-Host ""

if ($AsService) {
    # A task that starts with Windows can only be created by an administrator.
    $IsAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $IsAdmin) {
        Write-Host "[!] Setting up the background task needs an administrator window." -ForegroundColor Red
        Write-Host "    Right-click the Start button, choose 'Terminal (Admin)' or 'Windows PowerShell (Admin)', and run the same command there."
        return
    }
}

# Everything lives in ~\FractumWorker so re-running the one-liner resumes this worker.
$WorkDir = Join-Path $env:USERPROFILE "FractumWorker"
New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null
Set-Location $WorkDir

# --- 1. Username + worker name (defaults to this computer's name); skipped when a saved config exists ---
$UserArgs = @()
$Saved = $null
if (Test-Path "worker_config.json") {
    try { $Saved = Get-Content "worker_config.json" -Raw | ConvertFrom-Json } catch {}
}
if ($Saved -and $Saved.username -and $Saved.workername) {
    Write-Host "[*] Welcome back, $($Saved.username) - using the saved name for this computer ($($Saved.workername))." -ForegroundColor Green
} else {
    $FractumUser = ""
    while ([string]::IsNullOrWhiteSpace($FractumUser)) {
        $FractumUser = Read-Host "Enter a username"
    }
    $FractumUser = $FractumUser -replace '[^a-zA-Z0-9_.-]', ''
    if ([string]::IsNullOrWhiteSpace($FractumUser)) { $FractumUser = "Anonymous" }
    $WorkerName = Read-Host "Enter a name for this worker (press Enter to use '$env:COMPUTERNAME')"
    if ([string]::IsNullOrWhiteSpace($WorkerName)) { $WorkerName = "$env:COMPUTERNAME" }
    $WorkerName = $WorkerName -replace '[^a-zA-Z0-9_.-]', ''
    if ([string]::IsNullOrWhiteSpace($WorkerName)) { $WorkerName = "WindowsNode" }
    $UserArgs = @("--username", $FractumUser, "--workername", $WorkerName)
}

# --- 2. Find or install Python 3 ---
function Find-Python {
    foreach ($c in @("python", "python3", "py")) {
        # The Microsoft Store stub prints "Python was not found..." so the
        # match filters it out; 2>&1 under EAP=Stop can throw, hence try/catch.
        try { if ("$(& $c --version 2>&1)" -match "Python 3") { return $c } } catch {}
    }
    $LocalPy = Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\python.exe"
    if (Test-Path $LocalPy) { return $LocalPy }
    return $null
}
$Py = Find-Python
if (-not $Py) {
    Write-Host "[*] Python 3 not found - installing Python 3.11 for the current user (1-2 min)..." -ForegroundColor Yellow
    $Installer = Join-Path $env:TEMP "python_installer.exe"
    Invoke-WebRequest "https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe" -OutFile $Installer -UseBasicParsing
    Start-Process -FilePath $Installer -ArgumentList "/quiet InstallAllUsers=0 PrependPath=1 Include_test=0" -Wait
    Remove-Item $Installer -ErrorAction SilentlyContinue
    $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "User") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $Py = Find-Python
    if (-not $Py) {
        Write-Host "[!] Automatic Python install failed. Install Python 3 from https://www.python.org (check 'Add python.exe to PATH'), then re-run this command." -ForegroundColor Red
        return
    }
}
Write-Host "[*] Using $("$(& $Py --version 2>&1)".Trim())" -ForegroundColor Green

# --- 3. Base dependency (the worker self-installs the TUI and FFmpeg on first run) ---
& $Py -m pip install --disable-pip-version-check --quiet requests | Out-Null

# --- 4. Download the latest worker ---
# To a temporary name first, so a download that fails or is cut off leaves a
# worker.py that is already here usable.
Write-Host "[*] Downloading worker.py..."
try {
    Invoke-WebRequest "__BASE__/dl/worker" -OutFile "worker.py.new" -UseBasicParsing
    Move-Item -Force "worker.py.new" "worker.py"
} catch {
    Remove-Item "worker.py.new" -ErrorAction SilentlyContinue
    if (Test-Path "worker.py") {
        Write-Host "[!] Could not download the latest worker; starting the copy already here." -ForegroundColor Yellow
    } else {
        Write-Host "[!] Could not download the worker from __BASE__. Check the connection and try again." -ForegroundColor Red
        return
    }
}

# --- 5. Run it ---
if ($AsService) {
    # A scheduled task that starts with Windows, before anyone logs in, and has
    # no window. It runs as this user without elevated rights and without a
    # stored password ("S4U"), so it has what this user has: this folder, this
    # Python. Windows restarts it if it ever ends.
    $TaskName = "FractumWorker"
    $PyExe = ""
    try { $PyExe = "$(& $Py -c 'import sys; print(sys.executable)')".Trim() } catch {}
    if (-not $PyExe -or -not (Test-Path -LiteralPath $PyExe)) {
        Write-Host "[!] Could not find out where Python is installed; the background task was not set up." -ForegroundColor Red
        return
    }
    $NameArgs = ""
    if ($UserArgs.Count -gt 0) { $NameArgs = " --username $FractumUser --workername $WorkerName" }
    $CmdFile = Join-Path $WorkDir "run_service.cmd"
    $Lines = @(
        '@echo off',
        'rem Fractum Worker as a background task. Written by the installer: run the installer again to change it.',
        'chcp 65001 >nul',
        'cd /d "%~dp0"',
        'set PYTHONIOENCODING=utf-8:replace',
        'set PYTHONUNBUFFERED=1',
        'if exist service.log for %%F in (service.log) do if %%~zF GTR 5000000 move /y service.log service.old.log >nul',
        'echo ==== started %DATE% %TIME% ====>> service.log',
        ('type NUL | "' + $PyExe + '" worker.py --no-tui --manager "__MANAGER__" --jobs __JOBS____EXTRA_CMD__' + $NameArgs + ' >> service.log 2>&1')
    )
    [IO.File]::WriteAllLines($CmdFile, $Lines, (New-Object Text.UTF8Encoding($false)))
    try {
        $Identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        $Action = New-ScheduledTaskAction -Execute (Join-Path $env:SystemRoot "System32\cmd.exe") -Argument ('/c "' + $CmdFile + '"') -WorkingDirectory $WorkDir
        $Trigger = New-ScheduledTaskTrigger -AtStartup
        $Principal = New-ScheduledTaskPrincipal -UserId $Identity -LogonType S4U -RunLevel Limited
        $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 5) -MultipleInstances IgnoreNew
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings -Description "Fractum distributed encoding worker (background)" -Force | Out-Null
        Start-ScheduledTask -TaskName $TaskName
    } catch {
        Write-Host "[!] Could not create the background task: $($_.Exception.Message)" -ForegroundColor Red
        return
    }
    Start-Sleep -Seconds 10
    $State = "$((Get-ScheduledTask -TaskName $TaskName).State)"
    $LogFile = Join-Path $WorkDir "service.log"
    Write-Host "[+] Background task '$TaskName' is set up (state: $State)." -ForegroundColor Green
    Write-Host "    It starts with Windows, before anyone logs in, shows no window, and runs __JOBS__ job(s) at a time."
    Write-Host ('    Log:     ' + $LogFile)
    Write-Host ('    Stop:    Stop-ScheduledTask -TaskName ' + $TaskName + '      (start again: Start-ScheduledTask -TaskName ' + $TaskName + ')')
    Write-Host ('    Remove:  Unregister-ScheduledTask -TaskName ' + $TaskName + ' -Confirm:$false')
    Write-Host "    Do not also run this worker in a window on this computer: two workers with one name get in each other's way."
    if (Test-Path -LiteralPath $LogFile) {
        Write-Host "    The log so far:"
        Get-Content -LiteralPath $LogFile -Tail 8 | ForEach-Object { Write-Host ('    | ' + $_) }
    }
    if ($State -ne "Running") {
        $Last = ""
        try { $Last = "0x{0:X}" -f (Get-ScheduledTaskInfo -TaskName $TaskName).LastTaskResult } catch {}
        Write-Host "[!] The task is not running (last result: $Last). Look at the log above, or at the task 'FractumWorker' in Task Scheduler." -ForegroundColor Yellow
        Write-Host "    If this Windows account has no password, Windows may refuse to run background tasks for it: give the account a password and run this command again."
    }
    return
}
$env:WORKER_SECRET = '__SECRET__'
Write-Host "[*] Starting worker (press 'q' in the TUI or Ctrl+C to stop)..." -ForegroundColor Cyan
$RunArgs = @("worker.py", "--manager", "__MANAGER__", "--jobs", "__JOBS__"__EXTRA__) + $UserArgs
& $Py @RunArgs
"""

@app.route('/install/windows-service')
def install_script_windows_service():
    """irm https://<manager>/install/windows-service | iex  (administrator window)

    The same set-up as /install/windows, but instead of running the worker in
    the window it registers a scheduled task that starts it with Windows, with
    no window, as the installing user. One job at a time unless ?jobs= says
    otherwise."""
    return install_script_windows(service=True)

@app.route('/install/windows')
@app.route('/install.ps1')
def install_script_windows(service=False):
    """Windows one-liner:  irm https://<manager>/install/windows | iex

    Unlike /install there are no username/workername query params — the script
    prompts for a username interactively, and for a worker name that defaults
    to the machine's $env:COMPUTERNAME (saved to worker_config.json, so re-runs
    skip the prompts). jobs, series_id and wallet behave the same as on
    /install."""
    j = _jobs_arg(request.args.get('jobs'))
    if service and not request.args.get('jobs'):
        j = '1'                     # a background worker should not be noticed
    s_id = request.args.get('series_id', '')
    if s_id and not _is_int_text(s_id): s_id = ''
    wallet = sanitize_wallet(request.args.get('wallet'))
    extra = f', "--series-id", "{s_id}"' if s_id else ''
    if wallet: extra += f', "--wallet", "{wallet}"'
    extra_cmd = (f' --series-id {s_id}' if s_id else '') + (f' --wallet {wallet}' if wallet else '')
    script = (WINDOWS_INSTALL_PS
              .replace('__SERVICE__', '$true' if service else '$false')
              .replace('__EXTRA_CMD__', extra_cmd)
              .replace('__BASE__', SERVER_URL_DISPLAY.rstrip('/'))
              .replace('__MANAGER__', SERVER_URL_DISPLAY)
              .replace('__SECRET__', WORKER_SECRET.replace("'", "''"))
              .replace('__JOBS__', j)
              .replace('__EXTRA__', extra))
    return Response(script, mimetype='text/plain')

@app.route('/download_source/<path:filename>')
@requires_worker_auth
def download_source(filename):
    # Worker-auth gated: previously anyone could download the entire raw source
    # library. Workers stream it via ffmpeg with the X-Worker-Token header; the
    # browser uses the /download_media proxy. (No-op when REQUIRE_WORKER_TOKEN
    # is off, preserving a deliberately open deployment.)
    return send_from_directory(SOURCE_DIRECTORY, filename, as_attachment=True)

@app.route('/download_media')
@requires_worker_auth
def download_media():
    """Same-origin source download for the browser worker. The /web page is
    cross-origin isolated (COEP: require-corp), so it CANNOT fetch a remote
    source directly — the browser blocks it with a NetworkError. This proxies
    the source through the manager (which has no such restriction): local files
    are served from disk, remote files are streamed through. Only used for
    whole-file browser jobs (chunk workers use /download_segment)."""
    job_id = (request.args.get('job_id') or '').strip()
    if not job_id:
        return abort(400)
    with db_lock:
        conn = db_handler.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            c.execute("SELECT source_type, source_url FROM jobs WHERE id=?", (job_id,))
            row = c.fetchone()
        finally:
            conn.close()
    if row is None:
        return abort(404)

    if row['source_type'] != 'remote':
        # Local file: reuse the safe directory sender (blocks path traversal).
        return send_from_directory(SOURCE_DIRECTORY, job_id, as_attachment=True)

    # Remote: stream it through the manager so the browser sees a same-origin
    # response. The manager fetches server-side (no COEP), forwarding the token.
    remote_url = build_download_url(job_id, 'remote', row['source_url'])
    if not remote_url:
        return abort(404)
    try:
        upstream = requests.get(remote_url,
                                headers={'User-Agent': 'FractumManager/1.0',
                                         'X-Worker-Token': WORKER_SECRET},
                                stream=True, timeout=60)
    except requests.exceptions.RequestException as e:
        log_event("WARN", f"download_media proxy failed: {e}", job_id)
        return abort(502)
    if upstream.status_code != 200:
        upstream.close()
        return abort(upstream.status_code if upstream.status_code >= 400 else 502)

    from flask import stream_with_context
    def _gen():
        try:
            for block in upstream.iter_content(chunk_size=1024 * 256):
                yield block
        finally:
            upstream.close()
    headers = {}
    if upstream.headers.get('Content-Length'):
        headers['Content-Length'] = upstream.headers['Content-Length']
    return Response(stream_with_context(_gen()),
                    content_type=upstream.headers.get('Content-Type', 'application/octet-stream'),
                    headers=headers)

@app.route('/get_job', methods=['GET'])
@requires_worker_auth
def get_job():
    # Handing out work while the media host is unreachable just converts the
    # queue into failures at polling speed. Idle instead; the breaker clears
    # itself as soon as anything reads successfully.
    if _source_is_down():
        return jsonify({"status": "empty", "message": "Source unreachable — paused"})

    max_size_mb = request.args.get('max_size_mb')
    series_id = request.args.get('series_id')
    worker_id = sanitize_input(request.args.get('worker_id'))
    worker_version = sanitize_input(request.args.get('version'))
    
    if is_worker_banned(worker_id):
        now = time.time()
        last_log = OUTDATED_LOG_CACHE.get(f"banned_{worker_id}", 0)
        if now - last_log > 300: 
            log_event("WARN", f"Banned worker blocked from getting jobs: {worker_id}")
            OUTDATED_LOG_CACHE[f"banned_{worker_id}"] = now
        
        return jsonify({"status": "empty", "message": "Unauthorized"}), 403
    
    # [ENFORCEMENT] Check Minimum Client Version
    if not is_version_sufficient(worker_version, MIN_CLIENT_VERSION):
        # LOGGING ADDED: Log specific workers (throttled to 5 mins) to prove they are alive
        now = time.time()
        last_log = OUTDATED_LOG_CACHE.get(worker_id, 0)
        if now - last_log > 300: # Log only once every 5 minutes per worker
            log_event("WARN", f"Outdated Worker Denied: {worker_id} (v{worker_version}). Waiting for auto-update.")
            OUTDATED_LOG_CACHE[worker_id] = now
            
        return jsonify({"status": "empty", "message": "Update Required"}), 200

    _paused = _machine_paused_for(worker_id)
    if _paused:
        return jsonify({"status": "empty",
                        "message": f"Paused after repeated failures ({_paused // 60 + 1} min left)"})

    search_phases = []
    # Only offer remote jobs to updated clients (Redundant now due to enforcement above, but kept safe)
    if REMOTE_SOURCE_URL and is_version_sufficient(worker_version, "1.9.0"): 
        search_phases.append('remote')
    
    # Always offer local jobs as fallback
    search_phases.append('local')

    try:
        # Resolve series folders BEFORE taking db_lock: get_series_list reads
        # the filesystem, and a slow/hung source mount must not stall every
        # endpoint behind the lock.
        search_attempts = [series_id] if _is_int_text(series_id) else []
        search_attempts.append(None)
        folder_filters = {sid: _resolve_folder_filter(sid) for sid in search_attempts}

        with db_lock:
            conn = db_handler.get_connection(); conn.row_factory = sqlite3.Row
            try:
                c = conn.cursor()
                job = None

                for source_type in search_phases:
                    if job: break

                    for current_search_id in search_attempts:
                        folder_filter = folder_filters.get(current_search_id)

                        params = [source_type]
                        query_parts = ["status='queued'", "source_type=?", "COALESCE(fail_count,0) < 5"]
                        _excl = _jobs_excluded_for(worker_id)
                        if source_type == 'local':
                            _excl = _excl + _missing_local_ids()
                        if _excl:
                            query_parts.append(f"id NOT IN ({','.join('?' * len(_excl))})")
                            params.extend(_excl)
                        
                        if _is_int_text(max_size_mb):
                            # Size 0 means unknown (the scan could not read it):
                            # never hand that to a size-limited worker (a browser
                            # was given a 5 GB film this way).
                            query_parts.append("file_size > 0 AND file_size <= ?")
                            params.append(int(max_size_mb) * 1024 * 1024)
                        if folder_filter:
                            query_parts.append("id LIKE ?")
                            params.append(f"{folder_filter}%")
                        
                        # Whole-file-only jobs first: they are the ones only /get_job can serve.
                        # A local job whose file is gone is remembered and skipped
                        # (bounded), instead of being handed out as a 404.
                        _skip = []
                        while True:
                            _qp = query_parts + ([f"id NOT IN ({','.join('?' * len(_skip))})"] if _skip else [])
                            sql = (f"SELECT id, filename, file_size, source_type, source_url, content_profile, source_hash, stream_meta "
                                   f"FROM jobs WHERE {' AND '.join(_qp)} "
                                   f"ORDER BY COALESCE(queue_later,0), CASE WHEN COALESCE(chunkable,1)=0 THEN 0 ELSE 1 END, id ASC LIMIT 1")
                            c.execute(sql, tuple(params + _skip)); row = c.fetchone()
                            if row is None or source_type != 'local' or _local_source_present(row['id']):
                                break
                            _skip.append(row['id'])
                            if len(_skip) >= 200:
                                row = None
                                break
                        if row: job = dict(row); break
                
                if job:
                    job['content_profile'] = ENCODE_PROFILE   # CRF 57 on every worker version
                    job['download_url'] = build_download_url(job['id'], job['source_type'], job.get('source_url'))
                    conn.execute("UPDATE jobs SET status='processing', worker_id=?, worker_version=?, last_updated=?, started_at=? WHERE id=?",
                        (worker_id, worker_version, datetime.now(), datetime.now(), job['id']))
                    conn.commit()
            finally:
                conn.close()

        if job is None:
            return jsonify({"status": "empty"})

        # Lazily compute the source hash for local files on first pickup —
        # OUTSIDE db_lock, since it reads 4 MB from the source disk and a slow
        # drive/mount would otherwise stall every endpoint. If the worker's
        # hash check races this, /verify_source_hash just answers "pending".
        needs_hash = (job['source_type'] != 'remote' and not job.get('source_hash'))
        # Never reveal the hash to the worker — workers must submit their own
        # computed hash blind so they cannot cheat by echoing the known value.
        job.pop('source_hash', None)
        # Parse the pre-computed stream layout (if the source was already probed
        # during a chunk-split attempt) so the worker can skip its own probe.
        _sm = job.pop('stream_meta', None)
        if _sm:
            try: job['stream_meta'] = json.loads(_sm)
            except (TypeError, ValueError): pass
        if needs_hash:
            _src_path = os.path.join(SOURCE_DIRECTORY, job['id'].replace('/', os.sep))
            _computed = _fast_hash_file(_src_path)
            if _computed:
                with db_lock:
                    conn = db_handler.get_connection()
                    try:
                        conn.execute("UPDATE jobs SET source_hash=? WHERE id=? AND source_hash IS NULL",
                                     (_computed, job['id']))
                        conn.commit()
                    finally:
                        conn.close()

        return jsonify({"status": "ok", "job": job})
    except Exception as e:
        log_event("ERROR", f"get_job failed: {e}")
        return jsonify({"status": "error"}), 500

@app.route('/get_chunk', methods=['GET'])
@requires_worker_auth
def get_chunk():
    """Assign one chunk of a split video to a worker. Splits the next queued
    job on demand when no pending chunks exist. Workers fall back to /get_job
    when this returns empty."""
    if not CHUNKED_ENCODING:
        return jsonify({"status": "empty", "message": "Chunking disabled"})
    if _source_is_down():
        # "retry" (not "empty") so the worker waits instead of falling through
        # to /get_job, which is paused for the same reason.
        return jsonify({"status": "retry", "wait": 10,
                        "message": "Source unreachable — paused"})

    max_size_mb = request.args.get('max_size_mb')
    series_id = request.args.get('series_id')
    worker_id = sanitize_input(request.args.get('worker_id'))
    worker_version = sanitize_input(request.args.get('version'))
    # Browser workers pass video_only=1: they fetch a pre-cut segment per video
    # chunk and can't handle the whole-file audio chunk. max_chunk_sec caps the
    # chunk length they'll accept so the 32-bit wasm doesn't OOM/trap on a long
    # chunk; native workers omit it.
    video_only = request.args.get('video_only') in ('1', 'true', 'yes')
    max_chunk_sec = request.args.get('max_chunk_sec')

    if is_worker_banned(worker_id):
        return jsonify({"status": "empty", "message": "Unauthorized"}), 403
    if not is_version_sufficient(worker_version, MIN_CLIENT_VERSION):
        return jsonify({"status": "empty", "message": "Update Required"}), 200
    _paused = _machine_paused_for(worker_id)
    if _paused:
        # "retry" so the worker waits here instead of falling through to /get_job.
        return jsonify({"status": "retry", "wait": min(_paused, 60),
                        "message": f"Paused after repeated failures ({_paused // 60 + 1} min left)"})

    try:
        folder_filter = _resolve_folder_filter(series_id)

        chunk = _assign_pending_chunk(worker_id, folder_filter, max_size_mb, video_only=video_only,
                                      max_chunk_sec=max_chunk_sec, worker_version=worker_version)
        if chunk is None and max_chunk_sec and _pending_chunks_exist(folder_filter):
            # Chunks ARE pending — this capped worker just can't take any of
            # them. Splitting another queued job here would convert one more
            # job to 'processing' per poll (its chunks equally untakeable),
            # eventually wedging the whole queue behind the 6-hour backstop.
            # Let the worker fall back to /get_job instead.
            return jsonify({"status": "empty"})
        if chunk is None and not video_only and not max_chunk_sec \
                and _wholefile_share_available(folder_filter, max_size_mb):
            # Before splitting another job, let this worker take a whole-file-
            # only one: "empty" makes it fall through to /get_job, which now
            # hands out those jobs first. Browser/capped workers can't encode a
            # whole file, so they never get diverted.
            return jsonify({"status": "empty", "message": "Whole-file job available"})
        if chunk is None:
            if SPLIT_LOCK.acquire(blocking=False):
                # No pending chunks anywhere — split the next queued job.
                # One candidate per request and one split at a time: this keeps
                # the request latency bounded (workers time out around 30s) and
                # stops a poll storm from splitting many jobs simultaneously.
                # An unsplittable candidate is requeued with chunkable=0 and gets
                # picked up whole via /get_job instead.
                try:
                    # No size limit on WHICH job gets split: this worker only
                    # downloads one chunk, and the per-chunk size estimate in
                    # _assign_pending_chunk enforces its limit. Filtering by
                    # the whole file's size meant a browser (600 MB limit)
                    # could never start splitting a film larger than that.
                    job = _claim_job_for_split(folder_filter, None, worker_id)
                    if job is not None and _split_claimed_job(job):
                        chunk = _assign_pending_chunk(worker_id, folder_filter, max_size_mb, video_only=video_only,
                                                      max_chunk_sec=max_chunk_sec, worker_version=worker_version)
                finally:
                    SPLIT_LOCK.release()
            else:
                # Another request is mid-split: tell the worker to ask again in
                # a moment INSTEAD of falling back to /get_job — otherwise a
                # worker started with --jobs N grabs N different whole videos
                # in the few seconds before the first split lands.
                return jsonify({"status": "retry", "wait": 3})

        if chunk is None:
            return jsonify({"status": "empty"})
        return jsonify({"status": "ok", "chunk": chunk})
    except Exception as e:
        log_event("ERROR", f"get_chunk failed: {e}")
        return jsonify({"status": "error"}), 500

# Small tail past the chunk end so the segment reliably contains the full
# [start, start+dur] window after keyframe/rounding effects. With -copyts + -to
# the end is anchored to an ABSOLUTE timestamp, so this need only cover rounding
# (not the GOP length — unlike a -t-based cut, which measures from the keyframe).
_SEGMENT_GUARD_SEC = 2.0

@app.route('/download_segment', methods=['GET'])
@requires_worker_auth
def download_segment():
    """Stream a small, standalone, keyframe-aligned segment covering one video
    chunk's time range — so a browser worker can encode a chunk of a multi-GB
    source without downloading the whole file.

    The cut is a lossless stream copy with -copyts, so the segment keeps the
    source's absolute timestamps: the worker then does an accurate
    `-ss <start> -t <dur>` seek INSIDE the segment and gets exactly the same
    [start, start+dur] window a native chunk worker produces — so browser and
    desktop chunks tile identically at assembly.
    """
    job_id = (request.args.get('job_id') or '').strip()
    try:
        chunk_index = int(request.args.get('chunk_index'))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "chunk_index required"}), 400
    if not job_id:
        return jsonify({"status": "error", "message": "job_id required"}), 400

    with db_lock:
        conn = db_handler.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            c.execute("SELECT start_sec, duration_sec FROM chunks WHERE job_id=? AND kind='video' AND chunk_index=?",
                      (job_id, chunk_index))
            crow = c.fetchone()
            c.execute("SELECT source_type, source_url FROM jobs WHERE id=?", (job_id,))
            jrow = c.fetchone()
        finally:
            conn.close()
    if crow is None or jrow is None:
        return abort(404)

    start = float(crow['start_sec'] or 0)
    dur = float(crow['duration_sec'] or 0)
    if jrow['source_type'] == 'remote':
        src = build_download_url(job_id, 'remote', jrow['source_url'])
        src_input = src
    else:
        src_input = os.path.join(SOURCE_DIRECTORY, job_id.replace('/', os.sep))
        if not os.path.isfile(src_input):
            return abort(404)

    seg_dir = os.path.join("temp_uploads", "segments")
    os.makedirs(seg_dir, exist_ok=True)
    seg_path = os.path.join(seg_dir, f"{uuid.uuid4().hex}.mkv")

    # -copyts keeps absolute timestamps; -ss before -i seeks to the keyframe at
    # or before `start`; -to anchors the end to an ABSOLUTE time so the window is
    # always covered regardless of GOP length. Matroska handles the copied
    # stream + preserved timestamps cleanly and streams progressively.
    input_flags = ['-ss', f"{start:.3f}"]
    if jrow['source_type'] == 'remote':
        input_flags = ['-headers', f"X-Worker-Token: {WORKER_SECRET}\r\n"] + input_flags
    cmd = (['ffmpeg', '-y', '-copyts'] + input_flags +
           ['-i', src_input, '-to', f"{start + dur + _SEGMENT_GUARD_SEC:.3f}",
            '-map', '0:v:0', '-c', 'copy', '-f', 'matroska', seg_path])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if res.returncode != 0 or not os.path.exists(seg_path) or os.path.getsize(seg_path) == 0:
            try:
                if os.path.exists(seg_path): os.remove(seg_path)
            except OSError: pass
            log_event("WARN", f"Segment extraction failed for chunk {chunk_index} (rc={res.returncode})", job_id)
            return jsonify({"status": "error", "message": "segment extraction failed"}), 500
    except Exception as e:
        try:
            if os.path.exists(seg_path): os.remove(seg_path)
        except OSError: pass
        log_event("WARN", f"Segment extraction error for chunk {chunk_index}: {e}", job_id)
        return jsonify({"status": "error", "message": "segment extraction error"}), 500

    # The copied segment starts at the keyframe at-or-before `start`, and input
    # -ss on it is start_time-relative, so the worker must seek by the LEAD
    # (start - segment_start_time), not by absolute `start`. Probe the header
    # for that start_time and hand the worker the exact lead + duration.
    seg_start = 0.0
    try:
        pr = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=start_time',
                             '-of', 'default=nw=1:nk=1', seg_path],
                            capture_output=True, text=True, timeout=30)
        seg_start = float((pr.stdout or '0').strip() or 0)
    except Exception:
        seg_start = 0.0
    lead = max(0.0, start - seg_start)

    @after_this_request
    def _cleanup(response):
        try: os.remove(seg_path)
        except OSError: pass
        return response

    resp = send_file(seg_path, mimetype='video/x-matroska', as_attachment=True,
                     download_name=f"segment_{chunk_index}.mkv")
    # Worker reads these to run: -ss <lead> -i seg -t <duration>  (accurate seek)
    resp.headers['X-Segment-Lead'] = f"{lead:.3f}"
    resp.headers['X-Segment-Duration'] = f"{dur:.3f}"
    return resp

@app.route('/upload_audio_slice', methods=['POST'])
@requires_worker_auth
def upload_audio_slice():
    """Receive the source audio/subtitle packets a worker saved alongside one
    video chunk (see AUDIO FROM CHUNK SLICES). Sent BEFORE the chunk itself,
    so the slice is in place by the time the chunk is recorded. A slice is
    only checked for basic shape here; the real verification happens when the
    slices are joined."""
    job_id = request.form.get('job_id')
    worker_id = sanitize_input(request.form.get('worker_id'))
    try:
        chunk_index = int(request.form.get('chunk_index'))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "chunk_index required"}), 400
    if 'file' not in request.files or not job_id or chunk_index < 0:
        return jsonify({"status": "error"}), 400
    with db_lock:
        conn = db_handler.get_connection()
        try:
            c = conn.cursor()
            c.execute("SELECT c.status, j.status, j.audio_mode FROM chunks c JOIN jobs j ON j.id=c.job_id "
                      "WHERE c.job_id=? AND c.kind='video' AND c.chunk_index=?", (job_id, chunk_index))
            row = c.fetchone()
        finally:
            conn.close()
    if row is None or row[1] != 'processing' or row[0] == 'completed' or not row[2]:
        return jsonify({"status": "stale", "message": "Slice not wanted"}), 409
    quarantine_dir = os.path.join("temp_uploads", "quarantine")
    os.makedirs(quarantine_dir, exist_ok=True)
    temp_path = os.path.join(quarantine_dir, f"{uuid.uuid4().hex}.mka")
    request.files['file'].save(temp_path)
    try:
        size = os.path.getsize(temp_path)
        res = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type',
                              '-of', 'csv=p=0', temp_path], capture_output=True, text=True, timeout=120)
        kinds = [x.strip() for x in (res.stdout or '').split() if x.strip()]
        good = (res.returncode == 0 and kinds[:1] == ['audio']
                and all(k == 'subtitle' for k in kinds[1:]) and 0 < size <= AUDIO_SLICE_MAX_BYTES)
    except Exception:
        good = False
    if not good:
        try: os.remove(temp_path)
        except OSError: pass
        return jsonify({"status": "error", "message": "not a usable audio slice"}), 400
    cdir = _chunk_dir(job_id)
    os.makedirs(cdir, exist_ok=True)
    shutil.move(temp_path, _slice_path(job_id, chunk_index))
    return jsonify({"status": "success"})

@app.route('/upload_chunk', methods=['POST'])
@requires_worker_auth
def upload_chunk():
    """Receive one encoded chunk, verify it, and store it until assembly."""
    job_id = request.form.get('job_id')
    worker_id = sanitize_input(request.form.get('worker_id'))
    wallet = sanitize_wallet(request.form.get('wallet'))
    kind = request.form.get('kind', 'video')
    if kind not in ('video', 'audio'):
        return jsonify({"status": "error", "message": "invalid kind"}), 400
    try:
        chunk_index = int(request.form.get('chunk_index'))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "chunk_index required"}), 400
    if 'file' not in request.files or not job_id:
        return jsonify({"status": "error"}), 400

    with db_lock:
        conn = db_handler.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            c.execute("SELECT status, duration_sec FROM chunks WHERE job_id=? AND kind=? AND chunk_index=?",
                      (job_id, kind, chunk_index))
            crow = c.fetchone()
            c.execute("SELECT status, audio_mode, stream_meta FROM jobs WHERE id=?", (job_id,))
            jrow = c.fetchone()
            c.execute("SELECT COALESCE(MAX(chunk_index), -1) FROM chunks WHERE job_id=? AND kind='video'", (job_id,))
            max_video_index = c.fetchone()[0]
        finally:
            conn.close()

    if crow is None or jrow is None or jrow['status'] != 'processing':
        return jsonify({"status": "stale", "message": "Chunk no longer expected"}), 409
    if crow['status'] == 'completed':
        return jsonify({"status": "stale", "message": "Chunk already uploaded"}), 409

    quarantine_dir = os.path.join("temp_uploads", "quarantine")
    os.makedirs(quarantine_dir, exist_ok=True)
    temp_path = os.path.join(quarantine_dir, f"{uuid.uuid4().hex}.mp4")
    request.files['file'].save(temp_path)

    # Only the highest-indexed video chunk runs to EOF, so only its duration is fuzzier
    is_last = (kind == 'video' and chunk_index == max_video_index)
    is_valid, reason = _verify_chunk(temp_path, kind, float(crow['duration_sec'] or 0), is_last)
    if is_valid and kind == 'audio':
        # A sound track cut off by an interrupted source read could be up to
        # 5% short and pass the check above. Hold it to the source's own
        # sound track when its length is known.
        try:
            _ameta = json.loads(jrow['stream_meta'] or '{}')
        except (TypeError, ValueError):
            _ameta = {}
        _short = _track_length_problem(temp_path, _ameta, tracks=('a:0',))
        if _short:
            is_valid, reason = False, f"Truncated audio: {_short}"
    if not is_valid:
        try: os.remove(temp_path)
        except OSError: pass
        _register_chunk_failure(job_id, kind, chunk_index, worker_id, f"upload rejected: {reason}")
        return jsonify({"status": "error", "message": reason}), 400

    cdir = _chunk_dir(job_id)
    os.makedirs(cdir, exist_ok=True)
    final_path = os.path.join(cdir, f"{kind}_{chunk_index if chunk_index >= 0 else 'track'}.mp4")
    shutil.move(temp_path, final_path)

    # A video chunk of a job whose audio comes from slices must have brought
    # its slice (uploaded just before). If not, the job goes back to the
    # separate audio pass now rather than discovering the hole at the end.
    if kind == 'video' and jrow['audio_mode'] and not os.path.isfile(_slice_path(job_id, chunk_index)):
        _set_job_audio_classic(job_id, f"{worker_id} sent chunk {chunk_index} without an audio slice")

    all_done = False
    build_audio = False
    with db_lock:
        conn = db_handler.get_connection()
        try:
            c = conn.cursor()
            c.execute("UPDATE chunks SET status='completed', progress=100, worker_id=?, "
                      "uploaded_path=?, last_updated=? WHERE job_id=? AND kind=? AND chunk_index=? "
                      "AND status != 'completed'",
                      (worker_id, final_path, datetime.now(), job_id, kind, chunk_index))
            newly_completed = (c.rowcount == 1)
            # FractumCoin credit: each verified video chunk earns its slice of
            # the source's minutes (the audio helper pass earns 0, so a chunked
            # job totals exactly its real length). rowcount guard = no double
            # credit if two workers race the same chunk.
            if newly_completed and kind == 'video':
                _record_earning(conn, wallet, worker_id, job_id, 'video_chunk', chunk_index,
                                float(crow['duration_sec'] or 0) / 60.0, provisional=1)
            if newly_completed:
                # Real progress: reset the 6h-stall strike counter.
                c.execute("UPDATE jobs SET chunk_stall_count=0 WHERE id=? AND COALESCE(chunk_stall_count,0) != 0",
                          (job_id,))
            _update_job_chunk_progress(conn, job_id)
            c.execute("SELECT COUNT(*) FROM chunks WHERE job_id=? AND status != 'completed'", (job_id,))
            all_done = (c.fetchone()[0] == 0)
            if not all_done:
                c.execute("SELECT COUNT(*) FROM chunks c JOIN jobs j ON j.id=c.job_id "
                          "WHERE c.job_id=? AND c.kind='video' AND c.status != 'completed'", (job_id,))
                _video_left = c.fetchone()[0]
                c.execute("SELECT audio_mode FROM jobs WHERE id=?", (job_id,))
                _am = c.fetchone()
                build_audio = (_video_left == 0 and _am is not None and _am[0] == 'slices')
            conn.commit()
        finally:
            conn.close()

    # A chunk that arrived means the source was readable: clear the breaker.
    _note_source_ok()
    log_event("INFO", f"Chunk {kind}#{chunk_index} received from {worker_id}", job_id)
    if all_done:
        _maybe_start_assembly(job_id)
    elif build_audio:
        _maybe_start_audio_build(job_id)
    return jsonify({"status": "success"})

@app.route('/report_chunk', methods=['POST'])
@requires_worker_auth
def report_chunk():
    """Heartbeat / failure / abandon notifications for an in-flight chunk."""
    d = _json_body()
    job_id = str(d.get('job_id', '') or '').strip()
    worker_id = sanitize_input(d.get('worker_id'))
    kind = d.get('kind', 'video')
    status = d.get('status')
    try:
        chunk_index = int(d.get('chunk_index'))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "chunk_index required"}), 400
    if not job_id or kind not in ('video', 'audio'):
        return jsonify({"status": "error"}), 400

    if status == 'failed':
        err = str(d.get('error', 'Unknown Error'))[:512]
        _register_chunk_failure(job_id, kind, chunk_index, worker_id, err)
        return jsonify({"status": "received"})

    with db_lock:
        conn = db_handler.get_connection()
        try:
            c = conn.cursor()
            if status == 'abandoned':
                # Worker is shutting down mid-chunk: return it to the pool without penalty
                c.execute("UPDATE chunks SET status='pending', worker_id=NULL, progress=0, last_updated=? "
                          "WHERE job_id=? AND kind=? AND chunk_index=? AND status='processing' AND worker_id=?",
                          (datetime.now(), job_id, kind, chunk_index, worker_id))
            else:
                try:
                    progress = max(0, min(100, int(d.get('progress', 0))))
                except (TypeError, ValueError):
                    progress = 0
                # Ownership guard: a worker whose chunk timed out and was
                # reassigned must not steal it back via a late heartbeat.
                c.execute("UPDATE chunks SET progress=?, last_updated=? "
                          "WHERE job_id=? AND kind=? AND chunk_index=? AND status='processing' "
                          "AND (worker_id IS NULL OR worker_id=?)",
                          (progress, datetime.now(), job_id, kind, chunk_index, worker_id))
            _update_job_chunk_progress(conn, job_id)
            conn.commit()
        finally:
            conn.close()
    return jsonify({"status": "received"})

@app.route('/upload_result', methods=['POST'])
@requires_worker_auth
def upload_result():
    job_id = request.form.get('job_id')
    worker_id = sanitize_input(request.form.get('worker_id'))
    wallet = sanitize_wallet(request.form.get('wallet'))
    try:
        duration = int(float(request.form.get('duration', 0)))
        if not (0 <= duration < 10 ** 7):      # also keeps it inside SQLite's integer range
            duration = 0
    except:
        duration = 0
    
    if 'file' in request.files and job_id:
        # Reject stale/misdirected uploads BEFORE touching disk: a job that was
        # since split into chunks (chunked=1) or already completed must not be
        # overwritten by a straggler whole-file worker.
        with db_lock:
            conn = db_handler.get_connection()
            try:
                c = conn.cursor()
                c.execute("SELECT status, COALESCE(chunked, 0), source_type, source_url, source_duration_sec, stream_meta FROM jobs WHERE id=?", (job_id,))
                jrow = c.fetchone()
            finally:
                conn.close()
        if jrow is None:
            return jsonify({"status": "error", "message": "unknown job"}), 404
        if jrow[1] == 1 or jrow[0] == 'completed':
            return jsonify({"status": "stale", "message": "Job no longer accepts a whole-file upload"}), 409
        _src_type, _src_url, _src_dur = jrow[2], jrow[3], jrow[4]

        new_filename = os.path.splitext(job_id)[0] + ".mp4"
        quarantine_dir = os.path.join("temp_uploads", "quarantine")
        os.makedirs(quarantine_dir, exist_ok=True)
        temp_path = os.path.join(quarantine_dir, f"{uuid.uuid4().hex}.mp4")
        request.files['file'].save(temp_path)

        # When the manager's own probe recorded an audio track on the source,
        # a silent upload is a defect — reject it instead of shipping it.
        _src_audio = None
        if len(jrow) > 5 and jrow[5]:
            try:
                _src_audio = json.loads(jrow[5]).get('audio_index') is not None
            except (TypeError, ValueError):
                _src_audio = None
        is_valid, reason, verified_dur = verify_upload(temp_path, source_has_audio=_src_audio)

        # Length check: a valid-but-TRUNCATED encode (ffmpeg died near the end
        # yet exited 0, a resume glitch, etc.) passes the codec/height check but
        # is missing footage. Compare the delivered duration against the source
        # and reject shortfalls. (The chunk path already does this per chunk;
        # this closes the same gap for whole-file uploads.)
        if is_valid and verified_dur > 0:
            src_dur = _get_or_probe_source_duration(job_id, _src_type, _src_url, _src_dur)
            _src_dur = src_dur or _src_dur   # the credit cap below uses it
            if src_dur and src_dur > 0:
                # Generous tolerance (5% + 10s floor) so encoder rounding / a
                # dropped final frame never false-rejects a good encode; it only
                # catches gross truncation (e.g. half the video missing).
                tolerance = max(10.0, src_dur * 0.05)
                if verified_dur < src_dur - tolerance:
                    is_valid = False
                    reason = f"Truncated encode ({verified_dur:.0f}s vs source {src_dur:.0f}s)"

        # The check above sees the file's length, which is that of its longest
        # track: a picture that stops minutes before the sound (or the other
        # way round) passed it. Compare each track with the source's.
        _short_warn = None
        if is_valid:
            _short = _track_length_problem(
                temp_path, _source_track_meta(job_id, _src_type, _src_url, jrow[5] if len(jrow) > 5 else None))
            if not _short:
                _TRACK_SHORT_REJECTS.pop(job_id, None)
            elif _TRACK_SHORT_REJECTS.get(job_id, 0) >= TRACK_SHORT_MAX_REJECTS:
                _TRACK_SHORT_REJECTS.pop(job_id, None)
                _short_warn = f"CUT SHORT: {_short}"
                log_event("WARN", f"Accepted although {_short}: it came out like this "
                                  f"{TRACK_SHORT_MAX_REJECTS + 1} times, so the source may be damaged.", job_id)
            else:
                _TRACK_SHORT_REJECTS[job_id] = _TRACK_SHORT_REJECTS.get(job_id, 0) + 1
                is_valid = False
                reason = f"Truncated encode: {_short}"

        if not is_valid:
            log_event("WARN", f"Security: Upload rejected ({reason})", job_id)
            os.remove(temp_path)
            with db_lock:
                conn = db_handler.get_connection()
                try:
                    # Count the failure so a permanently-broken source doesn't
                    # loop forever through the new auto-requeue path.
                    conn.execute("UPDATE jobs SET status='failed', fail_count=COALESCE(fail_count,0)+1, "
                                 "last_updated=? WHERE id=? AND COALESCE(chunked,0)=0", (datetime.now(), job_id))
                    conn.execute("UPDATE jobs SET status='permanently_failed' WHERE id=? AND COALESCE(fail_count,0) >= 5", (job_id,))
                    conn.commit()
                finally:
                    conn.close()
            _note_worker_job_failure(worker_id, job_id)
            return jsonify({"status": "error", "message": reason}), 400

        save_path = os.path.abspath(os.path.join(COMPLETED_DIRECTORY, new_filename))
        if not save_path.startswith(os.path.abspath(COMPLETED_DIRECTORY) + os.sep):
             os.remove(temp_path); return jsonify({"status": "error"}), 403

        os.makedirs(os.path.dirname(save_path), exist_ok=True)
        shutil.move(temp_path, save_path)
        # A whole-file encode landed, so the source was readable.
        _note_source_ok()

        with db_lock:
            conn = db_handler.get_connection()
            try:
                c = conn.cursor()
                # Guard chunked=0 again (race: split may have happened during
                # the encode verify/move) and skip double-credit on re-uploads.
                c.execute("SELECT status FROM jobs WHERE id=?", (job_id,))
                prev = c.fetchone()
                c.execute("UPDATE jobs SET status='completed', progress=100, worker_id=?, last_updated=?, duration=? WHERE id=? AND COALESCE(chunked,0)=0",
                    (worker_id, datetime.now(), duration, job_id))
                if c.rowcount == 1 and _short_warn:
                    conn.execute("UPDATE jobs SET warnings = COALESCE(warnings || ' | ', '') || ? WHERE id=?",
                                 (_short_warn, job_id))
                # FractumCoin credit: minutes come from ffprobe of the delivered
                # file, not the worker's claim. A re-upload to an already
                # completed job (stale worker) earns nothing twice, and the
                # rowcount guard stops a credit when the UPDATE matched nothing
                # (job was reset+re-split to chunked during the slow verify —
                # the chunk workers earn per chunk; crediting the straggler too
                # would be a double payout).
                _completed_now = (c.rowcount == 1)
                _voided = (0, 0)
                if _completed_now and prev is not None and prev[0] != 'completed':
                    # Never credit more than the source is long: the length
                    # check above only rejects files that are too SHORT, so a
                    # padded upload would otherwise be paid for its padding.
                    _credit_sec = verified_dur
                    if _src_dur and _src_dur > 0:
                        _credit_sec = min(verified_dur, float(_src_dur))
                    _record_earning(conn, wallet, worker_id, job_id, 'full', None, _credit_sec / 60.0)
                    # The film was finished as one whole file, so that worker
                    # is the one paid for it. Chunk credit from an abandoned
                    # split of this job is cancelled, or the same minutes
                    # would be paid twice.
                    _voided = _void_provisional_chunk_credit(conn, job_id)
                conn.commit()
            finally:
                conn.close()
        if _completed_now:
            # The job finished whole — any chunk uploads preserved from an
            # earlier chunked round are no longer needed.
            _remove_chunk_dir_async(job_id)

        # [CRITICAL] Immediate Sync to Disk
        db_handler.sync_to_disk()

        log_event("INFO", f"Job completed by {worker_id}", job_id)
        if _voided[0]:
            log_event("WARN", f"Cancelled {_voided[0]} unpaid chunk credit(s) ({_voided[1]} min): "
                              "the job was finished as a whole file, which is what gets paid.", job_id)
        return jsonify({"status": "success"})
    return jsonify({"status": "error"}), 400

@app.route('/upload_log', methods=['POST'])
@requires_worker_auth
def receive_log():
    MAX_LOG_BYTES = 50 * 1024 * 1024      # 50 MB hard cap (compressed)
    MAX_LOG_TEXT  = 16 * 1024 * 1024      # decompressed text we'll scan — the
                                          # cheat markers all appear early; an
                                          # unbounded read of a gzip bomb (50 MB
                                          # of zeros → multi-GB string) would
                                          # OOM the single gunicorn worker
    if request.content_length and request.content_length > MAX_LOG_BYTES:
        return jsonify({"status": "error", "message": "Log file exceeds 50 MB limit"}), 413

    job_id = request.form.get('job_id')
    worker_id = sanitize_input(request.form.get('worker_id'))

    # Chunk logs arrive as "<job_id>::chunk_<kind>_<index>" — warnings are
    # recorded against the parent job, the log file keeps the full name.
    parent_job_id = job_id.split('::chunk', 1)[0] if job_id else job_id
    is_chunk_log = (parent_job_id != job_id)

    if 'log_file' in request.files and job_id:
        log_dir = os.path.join(os.getcwd(), "encode_logs")
        os.makedirs(log_dir, exist_ok=True)

        # Logs are kept for real work only. Any job id used to be accepted, so
        # a holder of the (public) worker token could fill the disk with 50 MB
        # files under made-up names, and attach a "cheating" warning to any
        # job, including other workers' finished ones.
        if is_chunk_log and not re.fullmatch(r'chunk_(video|audio)_-?\d{1,5}', job_id.split('::', 1)[1]):
            return jsonify({"status": "error", "message": "bad chunk log name"}), 400
        _log_owner = False
        with read_lock():
            conn = db_handler.get_connection()
            try:
                _jrow = conn.execute("SELECT worker_id FROM jobs WHERE id=?", (parent_job_id,)).fetchone()
                if _jrow is not None and not is_chunk_log:
                    _log_owner = bool(worker_id) and _jrow[0] == worker_id
                elif _jrow is not None:
                    _ck, _ci = job_id.split('::chunk_', 1)[1].rsplit('_', 1)
                    _log_owner = bool(worker_id) and (
                        conn.execute("SELECT 1 FROM chunks WHERE job_id=? AND kind=? AND chunk_index=? AND worker_id=?",
                                     (parent_job_id, _ck, int(_ci), worker_id)).fetchone() is not None
                        or conn.execute("SELECT 1 FROM earnings WHERE job_id=? AND chunk_index=? AND worker_id=? LIMIT 1",
                                        (parent_job_id, int(_ci), worker_id)).fetchone() is not None)
            finally:
                conn.close()
        if _jrow is None:
            return jsonify({"status": "error", "message": "unknown job"}), 404
        if _encode_logs_full(log_dir):
            return jsonify({"status": "error", "message": "log storage is full"}), 507

        # Save the compressed file
        log_path = os.path.join(log_dir, _encode_log_name(job_id))
        try:
            request.files['log_file'].save(log_path)
        except OSError as e:
            log_event("WARN", f"Could not save an encode log: {e}", parent_job_id)
            return jsonify({"status": "error", "message": "could not save the log"}), 500

        # Re-check on disk: content_length is absent on chunked transfers, so
        # the header check above can be bypassed.
        try:
            if os.path.getsize(log_path) > MAX_LOG_BYTES:
                os.remove(log_path)
                return jsonify({"status": "error", "message": "Log file exceeds 50 MB limit"}), 413
        except OSError:
            pass

        warnings = []
        # Audio chunks contain no video encoder — the video cheat checks below
        # would false-positive on them.
        is_audio_chunk_log = is_chunk_log and '::chunk_audio' in job_id
        try:
            if not is_audio_chunk_log:
                with gzip.open(log_path, 'rt', encoding='utf-8', errors='ignore') as f:
                    # Bounded read: never inflate more than MAX_LOG_TEXT into RAM.
                    log_content = f.read(MAX_LOG_TEXT).lower()

                    # 1. Check for GPU Encoders (Safely)
                    # Plain searches in a bounded window. A lazy regex over the
                    # whole text took minutes on a small crafted log (it is
                    # quadratic when the end marker never comes) and froze
                    # every other request while it ran.
                    mapping_text = None
                    _mi = log_content.find('stream mapping:')
                    if _mi >= 0:
                        _win = log_content[_mi + 15:_mi + 15 + 20000]
                        _ends = [e for e in (_win.find('press ['), _win.find('output #')) if e >= 0]
                        if _ends:
                            mapping_text = _win[:min(_ends)]

                    if mapping_text is not None:
                        gpu_encoders = ['nvenc', 'qsv', 'amf', 'videotoolbox', 'hevc_amf']
                        for enc in gpu_encoders:
                            if enc in mapping_text:
                                warnings.append(f"GPU USED ({enc.upper()})")
                                break

                    # 2. Check SVT-AV1 preset
                    preset_match = re.search(r'svt\[info\]:\s*preset\s*:\s*(\d+)', log_content)
                    if preset_match:
                        used_preset = preset_match.group(1)
                        if used_preset != "2":
                            warnings.append(f"PRESET MODIFIED (Used {used_preset}, Expected 2)")
                    elif "libsvtav1" not in log_content:
                        if not warnings:
                            warnings.append("NON-STANDARD ENCODER USED")

        except Exception as e:
            log_event("WARN", f"Could not parse log for {job_id}: {e}")
            
        if warnings and not _log_owner:
            # Kept as a file, but not held against a job this worker does not own.
            log_event("WARN", f"Ignored cheat markers in a log from {worker_id}, which does not own that work.",
                      parent_job_id)
            warnings = []
        if warnings:
            warning_str = " | ".join(warnings)
            if is_chunk_log:
                warning_str = f"[{job_id.split('::', 1)[1]}] {warning_str}"
            log_event("WARN", f"CHEATING DETECTED by {worker_id}: {warning_str}", parent_job_id)
            with db_lock:
                conn = db_handler.get_connection()
                if is_chunk_log:
                    # A chunked job produces one log per chunk — append so no
                    # worker's cheat evidence (or the assembly drift warning)
                    # is overwritten by a later log.
                    conn.execute("UPDATE jobs SET warnings = COALESCE(warnings || ' | ', '') || ? WHERE id=?",
                                 (warning_str, parent_job_id))
                else:
                    conn.execute("UPDATE jobs SET warnings=? WHERE id=?", (warning_str, parent_job_id))
                conn.commit()
                conn.close()
                
        return jsonify({"status": "success"})
    return jsonify({"status": "error"}), 400

@app.route('/report_error', methods=['POST'])
@requires_worker_auth
def receive_error_report():
    d = _json_body()
    if not d:
        return jsonify({"status": "error"}), 400

    job_id   = str(d.get('job_id', '') or 'unknown').strip()[:512]
    worker_id = sanitize_input(d.get('worker_id', '')) or 'unknown'
    error_type = sanitize_input(d.get('error_type', 'unknown')) or 'unknown'
    message  = str(d.get('message', ''))[:2048]
    details  = str(d.get('details', ''))[:32768]
    diag = d.get('diag') if isinstance(d.get('diag'), dict) else None
    diag_json = None
    if diag is not None:
        try:
            diag_json = json.dumps(diag)[:16384]
            json.loads(diag_json)          # truncated JSON is worse than none
        except (TypeError, ValueError):
            diag_json = None; diag = None

    with db_lock:
        conn = db_handler.get_connection()
        try:
            cur = conn.execute(
                "INSERT INTO error_reports (timestamp, job_id, worker_id, error_type, message, details, diag) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (datetime.now(), job_id, worker_id, error_type, message, details, diag_json)
            )
            report_id = cur.lastrowid
            conn.commit()
        finally:
            conn.close()

    log_event("ERROR", f"Error report from {worker_id} [{error_type}]: {message}", job_id)
    if diag is not None or _is_source_read_message(message):
        _start_manager_probe(report_id, job_id, diag)
    return jsonify({"status": "received"})


# ------------------------------------------------------------------------------
# SOURCE-READ DIAGNOSIS
# A worker that cannot read the source sends (3.12.0+) where FFmpeg stopped and
# a download test of the same file from its own machine. The manager then
# downloads the same part of the same file itself. Comparing the two says
# whether the source host, the worker's network, or the worker's FFmpeg is at
# fault. Read-only: nothing here changes jobs, chunks or the outage breaker.
# ------------------------------------------------------------------------------
_SOURCE_READ_MARKERS = ("could not read the source", "could not read the local source file",
                        "truncated output", "source stream interrupted")
MANAGER_PROBE_SECONDS = 6.0
MANAGER_PROBE_MAX_BYTES = 8 * 1024 * 1024
_MANAGER_PROBE_SEM = threading.BoundedSemaphore(2)
_MANAGER_PROBE_RECENT = {}        # job_id -> (time, result); reused for 30 s
_MANAGER_PROBE_LOCK = threading.Lock()

def _is_source_read_message(msg):
    low = (msg or '').lower()
    return any(t in low for t in _SOURCE_READ_MARKERS)

def _source_url_for_job(job_id):
    """(source_type, url-or-path) for a job, or (None, None) if unknown."""
    with read_lock():
        conn = db_handler.get_connection()
        try:
            row = conn.execute("SELECT source_type, source_url FROM jobs WHERE id=?", (job_id,)).fetchone()
        finally:
            conn.close()
    if not row:
        return None, None
    if row[0] == 'remote':
        return 'remote', build_download_url(job_id, 'remote', row[1])
    return 'local', os.path.join(SOURCE_DIRECTORY, job_id.replace('/', os.sep))

def _manager_source_probe(job_id, offset=0):
    """Download a little of a job's source from the manager, like a worker would."""
    res = {"at": datetime.now().strftime('%Y-%m-%d %H:%M:%S'), "offset": int(max(0, offset or 0))}
    stype, src = _source_url_for_job(job_id)
    if stype is None:
        res["error"] = "job not found"
        return res
    if stype == 'local':
        res["source"] = "local file"
        if os.path.isfile(src):
            res["status"] = 200; res["bytes"] = 0
            res["note"] = "file present on the manager"
        else:
            res["error"] = "file missing on the manager"
        return res
    res["source"] = "http"
    try:
        from urllib.parse import urlsplit
        res["host"] = urlsplit(src).hostname
        t = time.time()
        r = requests.get(src, headers={'User-Agent': 'FractumManager/1.0', 'X-Worker-Token': WORKER_SECRET,
                                       'Range': f"bytes={res['offset']}-"},
                         stream=True, timeout=(15, 30))
        res["status"] = r.status_code
        res["ttfb_ms"] = int((time.time() - t) * 1000)
        n = 0; t2 = time.time()
        try:
            if r.status_code in (200, 206):
                for blk in r.iter_content(256 * 1024):
                    n += len(blk)
                    if n >= MANAGER_PROBE_MAX_BYTES or time.time() - t2 >= MANAGER_PROBE_SECONDS:
                        break
        finally:
            r.close()
        el = max(time.time() - t2, 0.001)
        res["bytes"] = n; res["secs"] = round(el, 2); res["mb_s"] = round(n / el / 1e6, 2)
        if r.status_code not in (200, 206):
            res["error"] = f"HTTP {r.status_code}"
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {str(e)[:200]}"
    return res

def _start_manager_probe(report_id, job_id, diag):
    offset = 0
    try:
        offset = int(((diag or {}).get('selftest') or {}).get('offset') or 0)
    except (TypeError, ValueError):
        pass

    def _run():
        with _MANAGER_PROBE_LOCK:
            prev = _MANAGER_PROBE_RECENT.get(job_id)
        if prev and time.time() - prev[0] < 30:   # same failure burst only
            result = dict(prev[1], reused=True)
        else:
            if not _MANAGER_PROBE_SEM.acquire(timeout=120):
                return
            try:
                result = _manager_source_probe(job_id, offset)
            finally:
                _MANAGER_PROBE_SEM.release()
            with _MANAGER_PROBE_LOCK:
                _MANAGER_PROBE_RECENT[job_id] = (time.time(), result)
                for k in [k for k, v in _MANAGER_PROBE_RECENT.items() if time.time() - v[0] > 600]:
                    _MANAGER_PROBE_RECENT.pop(k, None)
        merged = dict(diag or {}); merged["manager_probe"] = result
        with db_lock:
            conn = db_handler.get_connection()
            try:
                conn.execute("UPDATE error_reports SET diag=? WHERE id=?", (json.dumps(merged)[:16384], report_id))
                conn.commit()
            finally:
                conn.close()
    threading.Thread(target=_run, daemon=True).start()

def _probe_ok(p):
    return bool(p) and not p.get('error') and p.get('status') in (200, 206)

def _source_verdict(diag):
    """(code, sentence) for one source-read failure report's diagnostics."""
    if not diag:
        return ("no_data", "No diagnostics: the worker is older than 3.12.0.")
    st = diag.get('selftest'); mp = diag.get('manager_probe')
    if not diag.get('diag_version'):
        # An older worker: only the manager's own test is known.
        if mp is None:
            return ("no_data", "No diagnostics: the worker is older than 3.12.0.")
        if _probe_ok(mp):
            return ("no_data", f"The worker is older than 3.12.0 and sent no diagnostics; the manager read the "
                               f"file at {mp.get('mb_s')} MB/s at the time, so the source host was up.")
        return ("host", f"The worker is older than 3.12.0 and sent no diagnostics; the manager could not read the "
                        f"file either ({mp.get('error')}), so the source host was likely down.")
    tls = (diag.get('ffmpeg') or {}).get('tls', '?')
    if diag.get('source') == 'local file':
        where = ""
        if diag.get('phase') == 'encoding' and diag.get('pos_s'):
            p = float(diag.get('pos_s') or 0)
            where = f" (it stopped at {int(p // 3600)}:{int(p % 3600 // 60):02d}:{int(p % 60):02d})"
        return ("local", f"The worker was reading its own copy of the file{where}, so the network is not "
                         "involved: that copy is probably damaged or incomplete. Compare it with the server's "
                         "copy; after two such failures the job goes to other workers.")
    if st is None:
        return ("no_data", "The worker sent no download test.")
    if mp is None:
        mp_txt = "the manager's test is still running"
    elif _probe_ok(mp):
        mp_txt = f"the manager read it at {mp.get('mb_s')} MB/s"
    else:
        mp_txt = f"the manager's test also failed ({mp.get('error')})"
    if not _probe_ok(st):
        if mp is not None and not _probe_ok(mp):
            return ("host", f"Neither the worker ({st.get('error')}) nor the manager could read the file: "
                            "the source host was down or refusing requests at the time.")
        return ("worker_network", f"This worker could not download the file ({st.get('error')}), but {mp_txt}: "
                                  "the problem is on the worker's side (its network, firewall, DNS or ISP route).")
    speed = st.get('mb_s') or 0
    if diag.get('phase') in ('opening', 'probing'):
        tool = "FFprobe" if diag.get('phase') == 'probing' else "FFmpeg"
        ff = diag.get('ffmpeg') or {}
        origin = ff.get('origin')
        if origin == 'managed':
            fix = ("it is already on the worker's own build, so look at the machine itself "
                   "(antivirus or firewall inspecting FFmpeg's connections, a proxy).")
        elif origin == 'override':
            fix = ("the worker was started with --ffmpeg and so uses that build: remove --ffmpeg so it "
                   "installs its own.")
        elif origin == 'verified':
            fix = ("it was an FFmpeg found on the machine that had passed the worker's start-up tests; "
                   "the worker stops trusting it and installs its own build now.")
        elif origin == 'fallback':
            err = ff.get('install_error')
            fix = ("the worker could not install its own build"
                   + (f" ({err})" if err else "")
                   + " and fell back to one found on the machine; it retries the install now. "
                     "If that keeps failing, that error is what to fix.")
        else:
            fix = "letting the worker download its standard FFmpeg build is the first thing to try."
        return ("worker_ffmpeg", f"The worker's own download test worked ({speed} MB/s), yet {tool} never got past "
                                 f"opening the file. That points at this worker's FFmpeg build "
                                 f"({ff.get('version', '?')}, TLS: {tls}); {fix}")
    if speed < 0.5:
        return ("slow", f"The worker can download the file, but only at {speed} MB/s ({mp_txt}); "
                        "the encode ran out of data. A slow or congested link on the worker's side is likely.")
    return ("dropped", f"The download test worked afterwards ({speed} MB/s; {mp_txt}): the connection dropped "
                       "mid-encode and FFmpeg did not recover. Usually a brief network interruption; "
                       "if it repeats on one worker, look at its network or FFmpeg build.")


@app.route('/api/error_reports')
@requires_auth
def api_error_reports():
    try:
        limit = min(int(request.args.get('limit', 200)), 1000)
    except (ValueError, TypeError):
        limit = 200

    with read_lock():
        conn = db_handler.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            c.execute("SELECT id, timestamp, job_id, worker_id, error_type, message, details, diag FROM error_reports ORDER BY timestamp DESC LIMIT ?", (limit,))
            reports = [dict(r) for r in c.fetchall()]
        finally:
            conn.close()
    for r in reports:
        try: r['diag'] = json.loads(r['diag']) if r.get('diag') else None
        except (TypeError, ValueError): r['diag'] = None
        if r['diag'] is not None or _is_source_read_message(r.get('message')):
            r['verdict'] = _source_verdict(r['diag'])[1]
    return jsonify({"reports": reports})


def _worker_base(worker_id):
    """'name-Box-3' -> 'name-Box': one machine's job slots counted together."""
    return _machine_of(worker_id)

@app.route('/api/source_health')
@requires_auth
def api_source_health():
    """Source-read failures per worker machine over the last N hours, next to
    how much that machine finished, with the latest diagnosis for each."""
    try:
        hours = max(1, min(int(request.args.get('hours', 24)), 24 * 14))
    except (ValueError, TypeError):
        hours = 24
    cutoff = datetime.now() - timedelta(hours=hours)
    with read_lock():
        conn = db_handler.get_connection(); conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            c.execute("SELECT timestamp, job_id, worker_id, message, diag FROM error_reports "
                      "WHERE timestamp >= ? ORDER BY timestamp DESC", (cutoff,))
            reports = [dict(r) for r in c.fetchall()]
            # Finished work per slot: the earnings ledger keeps one row per
            # accepted chunk or whole file (chunk rows are deleted once a job
            # is assembled, so the chunks table cannot be counted).
            c.execute("SELECT worker_id, COUNT(*) FROM earnings WHERE timestamp >= ? GROUP BY worker_id", (cutoff,))
            done_rows = c.fetchall()
        finally:
            conn.close()
    machines = {}
    def _m(base):
        return machines.setdefault(base, {"worker": base, "failures": 0, "done": 0, "verdicts": {}, "latest": None})
    for wid, n in done_rows:
        if wid and not str(wid).startswith('('):
            _m(_worker_base(wid))["done"] += n
    for r in reports:
        try: diag = json.loads(r['diag']) if r.get('diag') else None
        except (TypeError, ValueError): diag = None
        if diag is None and not _is_source_read_message(r.get('message')):
            continue
        m = _m(_worker_base(r['worker_id']))
        code, text = _source_verdict(diag)
        m["failures"] += 1
        m["verdicts"][code] = m["verdicts"].get(code, 0) + 1
        if m["latest"] is None:
            m["latest"] = {"time": str(r['timestamp']), "worker_id": r['worker_id'], "job_id": r['job_id'],
                           "message": r['message'], "phase": (diag or {}).get('phase'),
                           "ffmpeg": (diag or {}).get('ffmpeg'), "selftest": (diag or {}).get('selftest'),
                           "manager_probe": (diag or {}).get('manager_probe'), "verdict": text, "code": code}
    rows = sorted((m for m in machines.values() if m["failures"]),
                  key=lambda m: (-m["failures"], m["worker"]))
    for m in rows:
        m["failure_rate"] = round(m["failures"] / (m["failures"] + m["done"]), 3) if (m["failures"] + m["done"]) else None
    quiet = sum(1 for m in machines.values() if not m["failures"] and m["done"])
    return jsonify({"hours": hours, "machines": rows, "machines_without_failures": quiet})

@app.route('/api/source_sample')
@requires_worker_auth
def api_source_sample():
    """One real source file for a worker to test an FFmpeg it found on its
    machine against, before trusting it (worker 3.16.0+). A test encode alone
    passes builds that then hang on every source they stream over HTTPS."""
    with read_lock():
        conn = db_handler.get_connection()
        try:
            row = None
            for where in ("status='queued' AND source_type='remote'",
                          "status='processing' AND source_type='remote'",
                          "status='completed' AND source_type='remote'",
                          "status IN ('queued','processing')"):
                row = conn.execute(f"SELECT id, source_type, source_url, file_size FROM jobs WHERE {where} "
                                   "AND COALESCE(file_size,0) > 0 ORDER BY RANDOM() LIMIT 1").fetchone()
                if row:
                    break
        finally:
            conn.close()
    url = build_download_url(row[0], row[1], row[2]) if row else ""
    if not url:
        return jsonify({"status": "none"})
    return jsonify({"status": "ok", "url": url, "size": row[3]})

@app.route('/api/source_test')
@requires_auth
def api_source_test():
    """Download a little of a source from the manager right now (read-only).
    ?job_id= picks the file; otherwise a remote job being encoded (or queued,
    or failing that any remote job) is used."""
    job_id = (request.args.get('job_id') or '').strip()
    if not job_id:
        with read_lock():
            conn = db_handler.get_connection()
            try:
                row = conn.execute("SELECT id FROM jobs WHERE source_type='remote' "
                                   "ORDER BY CASE status WHEN 'processing' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, "
                                   "last_updated DESC LIMIT 1").fetchone()
            finally:
                conn.close()
        if not row:
            return jsonify({"status": "error", "message": "no remote job to test with"}), 404
        job_id = row[0]
    if not _MANAGER_PROBE_SEM.acquire(timeout=30):
        return jsonify({"status": "error", "message": "another test is running"}), 429
    try:
        result = _manager_source_probe(job_id, 0)
    finally:
        _MANAGER_PROBE_SEM.release()
    return jsonify({"status": "ok", "job_id": job_id, "result": result})


ENCODE_LOGS_MAX_BYTES = 5 * 1024 ** 3
_ENCODE_LOGS_SIZE = {"t": 0.0, "bytes": 0}

def _encode_log_name(job_id):
    """File name of a job's (or chunk's) encode log. Long ids are shortened
    with a hash: a deeply nested path made a name the filesystem refuses
    (over 255 bytes), and that worker could never deliver its log."""
    safe_name = re.sub(r'[^a-zA-Z0-9_.-]', '_', job_id)
    if len(safe_name) > 180:
        safe_name = safe_name[:150] + '_' + hashlib.md5(job_id.encode('utf-8', 'replace')).hexdigest()[:12]
    return f"{safe_name}.log.gz"

def _encode_logs_full(log_dir):
    """True when the log folder holds more than ENCODE_LOGS_MAX_BYTES
    (measured at most once a minute; logs older than 30 days are pruned)."""
    now = time.time()
    if now - _ENCODE_LOGS_SIZE["t"] > 60:
        total = 0
        try:
            with os.scandir(log_dir) as it:
                for e in it:
                    try: total += e.stat().st_size
                    except OSError: pass
        except OSError:
            pass
        _ENCODE_LOGS_SIZE.update(t=now, bytes=total)
    return _ENCODE_LOGS_SIZE["bytes"] > ENCODE_LOGS_MAX_BYTES

@app.route('/api/download_log')
@requires_auth
def download_encode_log():
    job_id = request.args.get('job_id', '')
    if not job_id:
        return abort(400)
    safe_name = _encode_log_name(job_id)[:-len(".log.gz")]
    log_dir = os.path.abspath("encode_logs")
    log_path = os.path.abspath(os.path.join(log_dir, f"{safe_name}.log.gz"))
    # Path traversal guard
    if not log_path.startswith(log_dir + os.sep):
        return abort(403)
    if os.path.exists(log_path):
        return send_file(log_path, as_attachment=True, download_name=f"{safe_name}.log.gz")
    return jsonify({"status": "error", "message": "Log file not found"}), 404


@app.route('/job_status', methods=['GET'])
@requires_worker_auth
def job_status():
    """Worker-facing endpoint: returns the current status and assigned worker for a job.
    Used by recovering workers to detect whether a checkpoint is still viable."""
    job_id = (request.args.get('job_id', '') or '').strip()
    if not job_id:
        return jsonify({"status": "error", "message": "job_id required"}), 400
    with read_lock():
        conn = db_handler.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            c.execute("SELECT status, worker_id FROM jobs WHERE id=?", (job_id,))
            row = c.fetchone()
        finally:
            conn.close()
    if row is None:
        return jsonify({"status": "error", "message": "not_found"}), 404
    return jsonify({"job_status": row["status"], "worker_id": row["worker_id"]})


@app.route('/reclaim_job', methods=['POST'])
@requires_worker_auth
def reclaim_job():
    """Worker-facing endpoint: attempt to reclaim a queued (or timed-out) job by ID.
    Only succeeds if the job is currently in a reclaimable state (queued / failed
    with fail_count < 5).  Returns {"status": "ok"} on success so the worker knows
    it is safe to upload the resumed encode."""
    d = _json_body()
    job_id   = str(d.get('job_id', '') or '').strip()
    worker_id = sanitize_input(d.get('worker_id', ''))
    worker_version = sanitize_input(d.get('version', ''))
    if not job_id or not worker_id:
        return jsonify({"status": "error", "message": "job_id and worker_id required"}), 400
    with db_lock:
        conn = db_handler.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            c.execute("SELECT status, COALESCE(fail_count, 0) as fail_count FROM jobs WHERE id=?", (job_id,))
            row = c.fetchone()
            if row is None:
                return jsonify({"status": "error", "message": "not_found"}), 404
            if row["status"] not in ('queued', 'failed') or row["fail_count"] >= 5:
                return jsonify({"status": "conflict",
                                "message": f"Job is not reclaimable (status={row['status']})"}), 409
            conn.execute(
                "UPDATE jobs SET status='processing', worker_id=?, worker_version=?, "
                "last_updated=?, started_at=COALESCE(started_at, ?) WHERE id=?",
                (worker_id, worker_version, datetime.now(), datetime.now(), job_id))
            conn.commit()
        finally:
            conn.close()
    log_event("INFO", f"Job reclaimed by {worker_id} (resume path)", job_id)
    return jsonify({"status": "ok"})


@app.route('/verify_source_hash', methods=['POST'])
@requires_worker_auth
def verify_source_hash():
    """Worker submits the MD5 hash it computed from the source file before encoding.
    Server compares against the stored hash to detect wrong-file or cheating scenarios.
    Returns {"status": "ok"} on match, {"status": "mismatch"} on mismatch,
    or {"status": "pending"} when the server has not yet computed its hash."""
    d = _json_body()
    job_id    = str(d.get('job_id', '') or '').strip()
    worker_id = sanitize_input(d.get('worker_id', ''))
    worker_hash = str(d.get('source_hash', '')).strip().lower()

    if not job_id or not worker_id or not worker_hash:
        return jsonify({"status": "error", "message": "job_id, worker_id and source_hash required"}), 400

    with db_lock:
        conn = db_handler.get_connection()
        conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            c.execute("SELECT source_hash FROM jobs WHERE id=?", (job_id,))
            row = c.fetchone()
            if row is None:
                return jsonify({"status": "error", "message": "not_found"}), 404
            stored_hash = (row["source_hash"] or "").strip().lower()
            if not stored_hash:
                # Hash not computed yet (remote job or hash still pending)
                return jsonify({"status": "pending"})
            if worker_hash == stored_hash:
                return jsonify({"status": "ok"})
            # Mismatch: flag in warnings, increment fail_count so admin can see it
            warn_msg = f"HASH_MISMATCH (worker={worker_hash[:8]}… expected={stored_hash[:8]}…)"
            conn.execute(
                "UPDATE jobs SET warnings = COALESCE(warnings || ' | ', '') || ?, "
                "fail_count = COALESCE(fail_count, 0) + 1 WHERE id=?",
                (warn_msg, job_id))
            conn.commit()
        finally:
            conn.close()

    log_event("WARN", f"Source hash mismatch from {worker_id}: {warn_msg}", job_id)
    return jsonify({"status": "mismatch"})


@app.route('/report_status', methods=['POST'])
@requires_worker_auth
def report_status():
    d = _json_body(); status = d.get('status')
    worker_id = sanitize_input(d.get('worker_id'))
    worker_version = sanitize_input(d.get('version'))

    if status == 'completed': return jsonify({"status": "ignored"}), 403
    # Only the states a worker really reports. Anything else was written to the
    # job as given, so one request could mark a job permanently failed, or
    # give it a status nothing serves and nothing sweeps.
    if status not in ('processing', 'downloading', 'uploading', 'paused', 'failed'):
        return jsonify({"status": "error", "message": "unknown status"}), 400
    # Numbers only: the progress value is shown on the public dashboard.
    try:
        _progress = max(0, min(100, int(float(d.get('progress') or 0))))
    except (TypeError, ValueError, OverflowError):
        _progress = 0
    try:
        _duration = float(d.get('duration') or 0)
        if not (0 < _duration < 10 ** 7):
            _duration = 0
    except (TypeError, ValueError, OverflowError):
        _duration = 0
    if status == 'failed':
        err_msg = d.get('error', 'Unknown Error')
        log_event("WARN", f"Worker {worker_id} (v{worker_version}) reported failure: {err_msg}", d.get('job_id'))

    _source_unreadable = False
    _src_fail_job = None
    _counted_fail = False
    with db_lock:
        conn = db_handler.get_connection()
        try:
            job_id_val = d.get('job_id')
            # Guards on every update:
            #  - COALESCE(chunked,0)=0: never touch a job that was split into
            #    chunks (that would stall assignment/assembly).
            #  - worker_id=?: only the CURRENT owner may report. A stale worker
            #    whose job was reassigned/completed can't revert it.
            #  - status NOT IN terminal: never resurrect a completed or
            #    permanently_failed job.
            base_where = ("WHERE id=? AND COALESCE(chunked, 0)=0 AND worker_id=? "
                          "AND status NOT IN ('completed', 'permanently_failed')")
            sql = f"UPDATE jobs SET status=?, progress=?, last_updated=? {base_where}"
            params = [status, _progress, datetime.now(), job_id_val, worker_id]
            if _duration > 0:
                sql = f"UPDATE jobs SET status=?, progress=?, last_updated=?, duration=? {base_where}"
                params.insert(3, _duration)
            conn.execute(sql, tuple(params))
            # Workers post the reason as "error" (not "error_msg"); accept
            # both so an older or hand-rolled client is classified too.
            _fail_reason = (d.get('error') or d.get('error_msg')) if status == 'failed' else None
            if status == 'failed' and (_is_source_failure(_fail_reason) or _is_worker_abort(_fail_reason)):
                # No fault of the job's: straight back to the queue, fail_count
                # untouched, so an outage (or a worker that was simply stopped
                # or updated mid-encode) cannot march it to permanently_failed.
                # status='failed' in the guard: only the row this worker just
                # failed above, never a job that is already completed.
                conn.execute("UPDATE jobs SET status='queued', progress=0, worker_id=NULL, "
                             "started_at=NULL, last_updated=? "
                             "WHERE id=? AND COALESCE(chunked, 0)=0 AND worker_id=? AND status='failed'",
                             (datetime.now(), job_id_val, worker_id))
                _source_unreadable = (_is_source_failure(_fail_reason)
                                      and not _is_local_source_failure(_fail_reason))
                if _is_source_failure(_fail_reason):
                    _src_fail_job = (worker_id, job_id_val)
            elif status == 'failed':
                # Only count the failure if this worker actually owned the job
                # (the UPDATE above changed the row). Re-read to confirm.
                _cur = conn.execute("UPDATE jobs SET fail_count = COALESCE(fail_count, 0) + 1 "
                                    "WHERE id=? AND COALESCE(chunked, 0)=0 AND worker_id=? AND status='failed'",
                                    (job_id_val, worker_id))
                _counted_fail = _cur.rowcount > 0
                conn.execute("UPDATE jobs SET status='permanently_failed' WHERE id=? AND COALESCE(fail_count, 0) >= 5 AND status='failed'", (job_id_val,))
            conn.commit()
        finally:
            conn.close()
    if _source_unreadable:
        _note_source_failure()
    if _src_fail_job:
        _note_worker_job_source_failure(*_src_fail_job)
    if _counted_fail:
        _note_worker_job_failure(worker_id, job_id_val)
    return jsonify({"status": "received"})

@app.route('/api/stats')
def api_stats():
    filter_val = request.args.get('filter')

    with read_lock():
        conn = db_handler.get_connection(); conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            # Scoreboard = the earnings ledger: minutes of successful,
            # verified encodes uploaded (whole files + video chunk slices;
            # the audio helper pass earns 0 so chunked jobs count exactly
            # once). The ledger is append-only, so scores survive retries,
            # archives, and chunk cleanup.
            # timestamps are stored with Python datetime.now() (LOCAL time), so
            # the window must also be computed in local time — datetime('now')
            # alone is UTC and would skew the window by the server's offset.
            earn_filter = (" AND timestamp > datetime('now', 'localtime', '-1 day')" if filter_val == '24h'
                           else " AND timestamp > datetime('now', 'localtime', '-30 days')" if filter_val == '30d' else "")
            c.execute(f"""
                SELECT CASE WHEN instr(worker_id, '-') > 0 THEN substr(worker_id, 1, instr(worker_id, '-') - 1) ELSE worker_id END as worker_id,
                       CAST(SUM(minutes) AS INTEGER) as total_minutes,
                       COUNT(DISTINCT job_id) as files_count
                FROM earnings WHERE worker_id IS NOT NULL {earn_filter}
                GROUP BY 1 ORDER BY total_minutes DESC""")
            sb = [dict(r) for r in c.fetchall()]

            # ACTIVE list — worker-centric: one row per worker currently doing
            # something (a whole file OR one chunk), so chunked jobs show every
            # participant with their own file+progress instead of collapsing
            # into an opaque "N worker(s) · d/t chunks" pseudo-row.
            act = []
            c.execute("""SELECT worker_id, filename, progress, status FROM jobs
                         WHERE status IN ('processing', 'downloading', 'uploading', 'paused')
                           AND COALESCE(chunked, 0)=0
                           AND worker_id IS NOT NULL AND worker_id NOT LIKE '(%'""")
            for r in c.fetchall():
                act.append({"worker_id": r['worker_id'], "filename": r['filename'],
                            "progress": r['progress'] or 0,
                            "detail": r['status'] if r['status'] != 'processing' else ''})
            c.execute("""SELECT ch.worker_id, ch.kind, ch.chunk_index, COALESCE(ch.progress, 0) AS progress,
                                j.filename,
                                (SELECT COUNT(*) FROM chunks c2 WHERE c2.job_id = ch.job_id AND c2.kind='video') AS vtotal,
                                (SELECT COUNT(*) FROM chunks c2 WHERE c2.job_id = ch.job_id AND c2.status='completed') AS done,
                                (SELECT COUNT(*) FROM chunks c2 WHERE c2.job_id = ch.job_id) AS total
                         FROM chunks ch JOIN jobs j ON j.id = ch.job_id
                         WHERE ch.status='processing' AND ch.worker_id IS NOT NULL AND j.status='processing'""")
            for r in c.fetchall():
                tag = f"[audio]" if r['kind'] == 'audio' else f"[chunk {r['chunk_index'] + 1}/{r['vtotal']}]"
                act.append({"worker_id": r['worker_id'], "filename": f"{r['filename']} {tag}",
                            "progress": r['progress'],
                            "detail": f"{r['done']}/{r['total']} chunks done"})
            # Chunked jobs nobody is working right now still deserve a line —
            # otherwise they'd vanish from the dashboard entirely (they're
            # 'processing', so they don't appear in the queue either).
            c.execute("""SELECT j.filename, j.progress,
                                (SELECT COUNT(*) FROM chunks c2 WHERE c2.job_id = j.id AND c2.status='completed') AS done,
                                (SELECT COUNT(*) FROM chunks c2 WHERE c2.job_id = j.id) AS total
                         FROM jobs j
                         WHERE j.status='processing' AND COALESCE(j.chunked, 0)=1
                           AND NOT EXISTS (SELECT 1 FROM chunks c2 WHERE c2.job_id = j.id
                                             AND c2.status='processing' AND c2.worker_id IS NOT NULL)""")
            for r in c.fetchall():
                act.append({"worker_id": "-", "filename": r['filename'],
                            "progress": r['progress'] or 0,
                            "detail": f"{r['done']}/{r['total']} chunks done · waiting for workers"})
            # username/workername split for display: ids are
            # "{username}-{workername}[-{runid}]-{thread}".
            for a in act:
                parts = (a['worker_id'] or '').split('-')
                if len(parts) >= 3 and parts[-1].isdigit():
                    a['username'], a['workername'] = parts[0], '-'.join(parts[1:-1])
                elif len(parts) >= 2:
                    a['username'], a['workername'] = parts[0], '-'.join(parts[1:])
                else:
                    a['username'], a['workername'] = a['worker_id'], ''
            act.sort(key=lambda a: (a['username'].lower(), a['workername'].lower(), a['filename']))

            c.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('processing', 'downloading', 'uploading', 'paused')")
            active_jobs = c.fetchone()[0]

            c.execute("SELECT id, status, worker_id FROM jobs ORDER BY last_updated DESC LIMIT 20")
            hist = [dict(r) for r in c.fetchall()]
            
            c.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'")
            queue_depth = c.fetchone()[0]
            
            # "Up Next" has to answer "what gets picked up next", and a bare
            # ORDER BY id over everything queued does not: the chunk assigner
            # skips fail_count>=5 and chunkable=0, and orders remote sources
            # first. Those skipped jobs cluster at the alphabetical front, so
            # the panel was listing rows no chunk worker would ever take while
            # the swarm worked several letters ahead. Mirror the assigner.
            c.execute("SELECT id, filename, file_size FROM jobs "
                      "WHERE status='queued' AND COALESCE(fail_count,0) < 5 "
                      "  AND COALESCE(chunkable,1)=1 "
                      "ORDER BY COALESCE(queue_later,0), CASE WHEN source_type='remote' THEN 0 ELSE 1 END, id ASC LIMIT 50")
            queue_items = [dict(r) for r in c.fetchall()]

            # Queued, but invisible to the chunk assigner: only a whole-file
            # worker can take these, and while any chunkable job remains every
            # worker takes chunks instead, so they can sit for months. Counting
            # them is the difference between "3287 queued" and knowing that N
            # of them are going nowhere.
            c.execute("SELECT id, COALESCE(fail_count,0) AS fc, COALESCE(chunkable,1) AS ck "
                      "FROM jobs WHERE status='queued' "
                      "AND (COALESCE(fail_count,0) >= 5 OR COALESCE(chunkable,1)=0) "
                      "ORDER BY id ASC")
            _stalled_rows = c.fetchall()
            queue_stalled = len(_stalled_rows)
            queue_stalled_items = [
                {"id": r["id"],
                 # Say WHY, so the panel is a diagnosis and not just a number.
                 "why": ("failed 5+ times" if r["fc"] >= 5 else "whole-file only")}
                for r in _stalled_rows[:25]
            ]

            c.execute("SELECT COUNT(*) FROM jobs")
            total_count = c.fetchone()[0]

            c.execute("SELECT COUNT(*) FROM jobs WHERE status='completed'")
            total_completed = c.fetchone()[0]

            # Recent throughput, for the dashboard's time-remaining estimate.
            # last_updated is stamped when a job completes (local time, as a
            # Python datetime, so the cut-offs are passed the same way).
            _now = datetime.now()
            c.execute("SELECT COUNT(*) FROM jobs WHERE status='completed' AND last_updated > ?",
                      (_now - timedelta(days=1),))
            completed_24h = c.fetchone()[0]
            c.execute("SELECT COUNT(*) FROM jobs WHERE status='completed' AND last_updated > ?",
                      (_now - timedelta(days=7),))
            completed_7d = c.fetchone()[0]
        finally:
            conn.close()
    return jsonify({"scoreboard": sb, "active": act, "active_jobs": active_jobs, "history": hist, "queue_depth": queue_depth, "queue_items": queue_items, "total_jobs": total_count, "total_completed": total_completed,
                    "queue_stalled": queue_stalled, "queue_stalled_items": queue_stalled_items,
                    "throughput": {"completed_24h": completed_24h, "completed_7d": completed_7d},
                    "code": _code_revision()})

@app.route('/api/all_jobs')
@requires_auth
def api_all_jobs():
    # Bounded + optionally status-filtered: returning every one of thousands of
    # rows as JSON on each admin refresh serialized megabytes under db_lock.
    try:
        limit = min(int(request.args.get('limit', 2000)), 10000)
    except (ValueError, TypeError):
        limit = 2000
    # Paging and search, so every job can be reached however many there are
    # (the cap alone hid the least recently updated ones past 10,000):
    #   offset=N   skip the first N rows (use with limit; "total" says how many match)
    #   q=text     only jobs whose id contains text
    #   id=...     exactly this job
    try:
        offset = max(0, int(request.args.get('offset', 0)))
    except (ValueError, TypeError):
        offset = 0
    status_filter = request.args.get('status')
    where, params = [], []
    if status_filter:
        where.append("status=?"); params.append(status_filter)
    if request.args.get('id'):
        where.append("id=?"); params.append(request.args.get('id'))
    if request.args.get('q'):
        where.append("instr(lower(id), lower(?)) > 0"); params.append(request.args.get('q'))
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    with read_lock():
        conn = db_handler.get_connection(); conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            total = c.execute("SELECT COUNT(*) FROM jobs" + where_sql, params).fetchone()[0]
            # id breaks ties, so pages do not overlap when times are equal.
            c.execute("SELECT id, status, worker_id, worker_version, last_updated, warnings FROM jobs"
                      + where_sql + " ORDER BY last_updated DESC, id LIMIT ? OFFSET ?",
                      params + [limit, offset])
            jobs = [dict(r) for r in c.fetchall()]
        finally:
            conn.close()
        return jsonify({"jobs": jobs, "total": total, "offset": offset, "limit": limit})

@app.route('/api/earnings')
@requires_auth
def api_earnings():
    """FractumCoin payout view: per-wallet totals plus the most recent ledger
    rows. Work uploaded without --wallet is grouped under '(no wallet)'."""
    try:
        limit = min(int(request.args.get('limit', 100)), 1000)
    except (ValueError, TypeError):
        limit = 100
    with read_lock():
        conn = db_handler.get_connection(); conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            c.execute("""
                SELECT COALESCE(NULLIF(wallet, ''), '(no wallet)') as wallet,
                       ROUND(SUM(minutes), 2) as total_minutes,
                       ROUND(SUM(CASE WHEN paid=0 THEN minutes ELSE 0 END), 2) as unpaid_minutes,
                       COUNT(*) as uploads,
                       COUNT(DISTINCT job_id) as jobs,
                       COUNT(DISTINCT worker_id) as workers,
                       MIN(timestamp) as first_upload,
                       MAX(timestamp) as last_upload
                FROM earnings GROUP BY 1 ORDER BY total_minutes DESC""")
            wallets = [dict(r) for r in c.fetchall()]
            c.execute("SELECT id, timestamp, wallet, worker_id, job_id, kind, chunk_index, minutes, paid "
                      "FROM earnings ORDER BY id DESC LIMIT ?", (limit,))
            recent = [dict(r) for r in c.fetchall()]
            # ?by=machine: totals per machine over the whole ledger (a
            # machine's job slots, 'name-Box-1' .. 'name-Box-4', counted
            # together), optionally only those whose name contains ?q=text.
            machines = None
            if request.args.get('by') == 'machine':
                q = (request.args.get('q') or '').lower()
                agg = {}
                for wid, minutes, uploads, jobs, first, last in c.execute(
                        "SELECT worker_id, SUM(minutes), COUNT(*), COUNT(DISTINCT job_id), "
                        "MIN(timestamp), MAX(timestamp) FROM earnings WHERE worker_id IS NOT NULL GROUP BY worker_id"):
                    name = _machine_of(wid)
                    if q and q not in name.lower():
                        continue
                    m = agg.setdefault(name, {"machine": name, "total_minutes": 0.0, "uploads": 0, "slots": 0,
                                              "first_upload": str(first), "last_upload": str(last)})
                    m["total_minutes"] += minutes or 0
                    m["uploads"] += uploads
                    m["slots"] += 1
                    m["first_upload"] = min(m["first_upload"], str(first))
                    m["last_upload"] = max(m["last_upload"], str(last))
                machines = sorted(agg.values(), key=lambda m: -m["total_minutes"])
                for m in machines:
                    m["total_minutes"] = round(m["total_minutes"], 2)
        finally:
            conn.close()
    out = {"wallets": wallets, "recent": recent}
    if machines is not None:
        out["machines"] = machines
    return jsonify(out)

# ==============================================================================
# FRACTUMCOIN PAYOUTS
# ==============================================================================
# The payout daemon on the Pi (FractumCoin repo, encode-rewards/) polls
# /api/payouts/pending, sends FRCT over localhost RPC, then settles rows via
# /api/payouts/mark_paid. The manager never talks to the coin daemon itself —
# wallet RPC stays localhost-only on the Pi.

PAYOUT_IDS_PER_WALLET = 5000   # oldest-first cap per run; remainder next cycle
SQLITE_IN_CHUNK = 500          # stay well under SQLite's parameter limit
PAYOUT_MAX_ENTRIES = 1000      # reject oversized mark_paid batches before the
PAYOUT_MAX_IDS = 100000        # global write lock (authenticated-DoS guard)

@app.route('/api/payouts/pending')
@requires_payout_auth
def api_payouts_pending():
    """Work order for the payout daemon: unpaid ledger rows grouped by wallet.
    Rows without a wallet (historical backfill, workers without --wallet) are
    excluded here — '(no wallet)' in /api/earnings is a display artifact and
    must never reach validateaddress or sendmany."""
    with read_lock():
        conn = db_handler.get_connection(); conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            c.execute("""
                SELECT wallet,
                       ROUND(SUM(minutes), 3) as total_unpaid_minutes,
                       MIN(timestamp) as first_upload
                FROM earnings
                WHERE paid=0 AND COALESCE(provisional, 0)=0 AND wallet IS NOT NULL AND wallet != ''
                GROUP BY wallet ORDER BY first_upload ASC""")
            groups = [dict(r) for r in c.fetchall()]
            wallets = []
            for g in groups:
                # Sum minutes over EXACTLY the rows we hand out — never the
                # full-wallet aggregate. If a wallet has more than the cap of
                # unpaid rows, the daemon pays only what it can settle this
                # run (`served_minutes`/ids stay in lockstep) and the rest
                # comes next cycle. Paying the uncapped total against a capped
                # id set silently overpays the remainder every cycle.
                c.execute("SELECT id, approved, minutes FROM earnings "
                          "WHERE paid=0 AND COALESCE(provisional, 0)=0 AND wallet=? ORDER BY id ASC LIMIT ?",
                          (g['wallet'], PAYOUT_IDS_PER_WALLET))
                rows = c.fetchall()
                served_minutes = round(sum(r['minutes'] or 0 for r in rows), 3)
                served_approved_minutes = round(
                    sum(r['minutes'] or 0 for r in rows if r['approved']), 3)
                c.execute("SELECT status FROM payout_wallet_status WHERE wallet=?", (g['wallet'],))
                srow = c.fetchone()
                wallets.append({
                    "wallet": g['wallet'],
                    # served_* are authoritative for payment; total_* is for
                    # UI/context only. truncated flags the cap being hit.
                    "served_minutes": served_minutes,
                    "served_approved_minutes": served_approved_minutes,
                    "total_unpaid_minutes": g['total_unpaid_minutes'],
                    "truncated": len(rows) >= PAYOUT_IDS_PER_WALLET,
                    "first_upload": g['first_upload'],
                    "earning_ids": [r['id'] for r in rows],
                    "approved_earning_ids": [r['id'] for r in rows if r['approved']],
                    "status": srow['status'] if srow else 'ok',
                })
        finally:
            conn.close()
    return jsonify({
        "rate_hint_frct_per_min": PAYOUT_RATE_FRCT_PER_MIN,
        "auto_cap_hint_frct": PAYOUT_AUTO_CAP_FRCT,
        "wallets": wallets,
    })

@app.route('/api/payouts/mark_paid', methods=['POST'])
@requires_payout_auth
def api_payouts_mark_paid():
    """Settle ledger rows after the daemon has broadcast a transaction.
    Idempotent: rows already paid update nothing, and a pure retry (updated=0)
    writes no history row, so daemon retries after a lost response converge."""
    data = _json_body()
    if not isinstance(data, dict):
        return jsonify({"status": "error", "message": "JSON object required"}), 400
    txid = sanitize_txid(data.get('txid'))
    try:
        rate = float(data.get('rate_frct_per_min') or 0)
    except (TypeError, ValueError):
        rate = 0
    if not math.isfinite(rate):
        rate = 0
    entries = data.get('payouts')
    if not isinstance(entries, list) or not entries:
        return jsonify({"status": "error", "message": "payouts list required"}), 400
    if len(entries) > PAYOUT_MAX_ENTRIES:
        return jsonify({"status": "error", "message": "too many payout entries"}), 400

    # Validate and normalize EVERY entry before taking db_lock. A 400 raised
    # mid-transaction would roll back rows for entries the daemon already
    # broadcast, and it would re-send them next cycle (double-spend). All-or-
    # nothing: reject the whole batch up front or settle it atomically.
    clean = []
    total_ids = 0
    for entry in entries:
        if not isinstance(entry, dict):
            return jsonify({"status": "error", "message": "each payout must be an object"}), 400
        wallet = sanitize_wallet(entry.get('wallet'))
        ids = entry.get('earning_ids')
        if not wallet or not isinstance(ids, list) or not ids:
            return jsonify({"status": "error", "message": "each payout needs wallet and earning_ids"}), 400
        norm_ids = []
        for i in ids:
            # bool is an int subclass — reject it explicitly, and reject floats
            # so a daemon bug can't settle the wrong rows via silent int().
            # Range: SQLite integers are 64-bit; a larger id raised inside
            # the transaction and rolled back a batch already broadcast.
            if isinstance(i, bool) or not isinstance(i, int) or not (0 < i < 2**63):
                return jsonify({"status": "error", "message": "earning_ids must be integers"}), 400
            norm_ids.append(i)
        total_ids += len(norm_ids)
        if total_ids > PAYOUT_MAX_IDS:
            return jsonify({"status": "error", "message": "too many earning_ids in batch"}), 400
        try:
            minutes = round(float(entry.get('minutes') or 0), 3)
            frct = round(float(entry.get('frct') or 0), 8)
            if not (math.isfinite(minutes) and math.isfinite(frct)):
                minutes, frct = 0, 0
        except (TypeError, ValueError, OverflowError):
            minutes, frct = 0, 0
        clean.append({"wallet": wallet, "ids": norm_ids, "minutes": minutes,
                      "frct": frct, "mode": sanitize_input(entry.get('mode')) or 'auto'})

    results = []
    now = datetime.now()
    with db_lock:
        conn = db_handler.get_connection(); c = conn.cursor()
        try:
            for entry in clean:
                wallet, ids = entry["wallet"], entry["ids"]
                updated = 0
                for i in range(0, len(ids), SQLITE_IN_CHUNK):
                    chunk = ids[i:i + SQLITE_IN_CHUNK]
                    ph = ",".join("?" * len(chunk))
                    # wallet=? guard: a confused daemon can only settle rows
                    # belonging to the wallet it actually paid.
                    c.execute(f"UPDATE earnings SET paid=1, paid_txid=?, paid_at=? "
                              f"WHERE id IN ({ph}) AND paid=0 AND wallet=?",
                              [txid, now] + chunk + [wallet])
                    updated += c.rowcount
                if updated > 0:
                    # No duplicate history when the daemon re-pushes a
                    # settlement this DB lost (RAM-mode flush window) — the
                    # same wallet+txid pair is the same real-world payment.
                    # Only dedupe on a real txid: a NULL txid ("wallet + NULL")
                    # would match ANY prior no-txid payout for that wallet and
                    # silently drop every later history row.
                    dup = None
                    if txid is not None:
                        c.execute("SELECT 1 FROM payouts WHERE wallet=? AND txid=? LIMIT 1", (wallet, txid))
                        dup = c.fetchone()
                    if dup is None:
                        c.execute("INSERT INTO payouts (created_at, wallet, minutes, frct, rate, txid, earning_count, mode) "
                                  "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                  (now, wallet, entry["minutes"], entry["frct"], rate, txid, updated, entry["mode"]))
                results.append({"wallet": wallet, "updated": updated,
                                "already_paid": len(ids) - updated})
            conn.commit()
        finally:
            conn.close()

    # Paid flags are money-critical: flush the RAM DB immediately so a crash
    # can't revert a settlement the daemon has already journaled.
    db_handler.sync_to_disk()
    for r in results:
        if r["updated"] > 0:
            log_event("INFO", f"Payout recorded: wallet {r['wallet']} settled {r['updated']} earning row(s), txid {str(txid)[:16]}")
    return jsonify({"status": "ok", "results": results})

@app.route('/api/payouts/approve', methods=['POST'])
@app.route('/api/payouts/unapprove', methods=['POST'])
@requires_auth
def api_payouts_approve():
    """Admin approval for over-cap wallets (hybrid payouts). Approval is a
    snapshot of the wallet's CURRENT unpaid rows — work uploaded after the
    click accumulates unapproved, so there is no open-ended standing approval.
    Covered by the csrf_protect origin check (Basic-auth browsers auto-send
    credentials)."""
    data = _json_body()
    if not isinstance(data, dict):
        return jsonify({"status": "error", "message": "JSON object required"}), 400
    wallet = sanitize_wallet(data.get('wallet'))
    if not wallet:
        return jsonify({"status": "error", "message": "wallet required"}), 400
    approving = request.path.endswith('/approve')
    with db_lock:
        conn = db_handler.get_connection(); c = conn.cursor()
        try:
            c.execute("UPDATE earnings SET approved=? WHERE wallet=? AND paid=0 AND COALESCE(provisional, 0)=0",
                      (1 if approving else 0, wallet))
            count = c.rowcount
            c.execute("SELECT ROUND(SUM(minutes), 3) FROM earnings WHERE wallet=? AND paid=0 AND approved=1", (wallet,))
            approved_minutes = c.fetchone()[0] or 0
            conn.commit()
        finally:
            conn.close()
    log_event("WARN", f"Admin {'approved' if approving else 'revoked approval for'} payout of wallet {wallet} ({count} row(s))")
    return jsonify({"status": "ok", "rows": count, "approved_minutes": approved_minutes})

@app.route('/api/payouts/report', methods=['POST'])
@requires_payout_auth
def api_payouts_report():
    """Daemon telemetry: heartbeat JSON plus per-wallet address problems, so
    dry-run state, treasury balance, and invalid addresses show in the UI."""
    data = _json_body()
    if not isinstance(data, dict):
        return jsonify({"status": "error", "message": "JSON object required"}), 400
    heartbeat = data.get('heartbeat')
    statuses = data.get('wallet_status')
    if not isinstance(statuses, list):
        statuses = []
    statuses = statuses[:PAYOUT_MAX_ENTRIES]   # bound the write under db_lock
    now = datetime.now()
    with db_lock:
        conn = db_handler.get_connection(); c = conn.cursor()
        try:
            if isinstance(heartbeat, dict):
                # astimezone() stamps the server's UTC offset so the admin
                # browser computes heartbeat age correctly regardless of its
                # own timezone (a tz-less string is parsed as browser-local).
                heartbeat['received_at'] = now.astimezone().isoformat()
                c.execute("INSERT OR REPLACE INTO payout_meta (key, value) VALUES ('daemon_heartbeat', ?)",
                          (json.dumps(heartbeat),))
            for s in statuses:
                if not isinstance(s, dict):
                    continue
                wallet = sanitize_wallet(s.get('wallet'))
                if not wallet:
                    continue
                status = sanitize_input(s.get('status')) or 'ok'
                detail = str(s.get('detail') or '')[:300]
                c.execute("INSERT OR REPLACE INTO payout_wallet_status (wallet, status, detail, updated_at) "
                          "VALUES (?, ?, ?, ?)", (wallet, status, detail, now))
            conn.commit()
        finally:
            conn.close()
    return jsonify({"status": "ok"})

@app.route('/api/payouts/status')
@requires_auth
def api_payouts_status():
    """Feeds the admin UI payouts panel."""
    with read_lock():
        conn = db_handler.get_connection(); conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            c.execute("SELECT * FROM payouts ORDER BY id DESC LIMIT 100")
            history = [dict(r) for r in c.fetchall()]
            c.execute("SELECT * FROM payout_wallet_status ORDER BY updated_at DESC")
            wallet_status = [dict(r) for r in c.fetchall()]
            c.execute("SELECT value FROM payout_meta WHERE key='daemon_heartbeat'")
            row = c.fetchone()
        finally:
            conn.close()
    daemon = None
    if row:
        try:
            daemon = json.loads(row['value'])
        except (ValueError, TypeError):
            daemon = None
    return jsonify({"history": history, "wallet_status": wallet_status, "daemon": daemon,
                    "rate_hint_frct_per_min": PAYOUT_RATE_FRCT_PER_MIN,
                    "auto_cap_hint_frct": PAYOUT_AUTO_CAP_FRCT})

@app.route('/api/logs')
@requires_auth
def get_logs():
    try:
        limit = min(int(request.args.get('limit', 100)), 1000)
    except (ValueError, TypeError):
        limit = 100
    with read_lock():
        conn = db_handler.get_connection(); conn.row_factory = sqlite3.Row
        try:
            c = conn.cursor()
            # Optional filters, so one job's or one worker's history can be
            # pulled without paging through everything else:
            #   level=WARN,ERROR   q=text in the message   job=text in the job id
            #   since=2026-11-10 22:00   before_id=N (page backwards)
            where, params = [], []
            levels = [l.strip().upper() for l in (request.args.get('level') or '').split(',') if l.strip()]
            if levels:
                where.append("level IN (%s)" % ",".join("?" * len(levels))); params += levels
            for arg, col in (('q', 'message'), ('job', 'related_id')):
                val = (request.args.get(arg) or '').strip()
                if val:
                    where.append(f"instr(lower(COALESCE({col}, '')), ?) > 0"); params.append(val.lower()[:200])
            since = (request.args.get('since') or '').strip()
            if since:
                where.append("timestamp >= ?"); params.append(since[:32])
            try:
                before_id = int(request.args.get('before_id') or 0)
            except (ValueError, TypeError):
                before_id = 0
            if before_id > 0:
                where.append("id < ?"); params.append(before_id)
            sql = "SELECT * FROM system_logs"
            if where:
                sql += " WHERE " + " AND ".join(where)
            c.execute(sql + " ORDER BY timestamp DESC LIMIT ?", (*params, limit))
            logs = [dict(r) for r in c.fetchall()]
        finally:
            conn.close()
    return jsonify({"logs": logs})

@app.route('/api/admin_action', methods=['POST'])
@requires_auth
def admin_action():
    data = _json_body(); job_id = data.get('job_id'); action = data.get('action')
    log_event("WARN", f"Admin performed '{action}' on job", job_id)
    post_commit_logs = []
    purged = None
    moved_to = _move_err = None

    if action == 'delete_replaced':
        # The old outputs that requeue_back moved aside, once their job has
        # been encoded again. Not under db_lock: it only reads the job list.
        res = _delete_replaced(dry_run=bool(data.get('dry_run')))
        if not res["dry_run"]:
            log_event("WARN", f"Deleted {res['deleted']} replaced output(s), {res['bytes'] / 2**30:.1f} GB "
                              f"({res['waiting']} still wait for their new encode, {len(res['kept'])} kept).")
        return jsonify(res)

    with db_lock:
        conn = db_handler.get_connection(); c = conn.cursor()
        try:
            if action == 'delete':
                c.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
                c.execute("DELETE FROM chunks WHERE job_id = ?", (job_id,))
                # The chunk uploads are deleted: credit for them must not be
                # paid when the same file is added and encoded again.
                _void_provisional_chunk_credit(c, job_id)
                _remove_chunk_dir_async(job_id)
            elif action == 'retry':
                # Chunk FILES stay on disk: a retry that gets chunked again
                # restores previously-completed uploads instead of re-encoding.
                c.execute("DELETE FROM chunks WHERE job_id = ?", (job_id,))
                # warnings=NULL: the warnings describe the encode that is being
                # replaced ("GPU USED", an assembly drift). Left in place they
                # stayed on the job after a clean re-encode.
                c.execute("UPDATE jobs SET status='queued', progress=0, worker_id=NULL, fail_count=0, chunked=0, chunkable=NULL, started_at=NULL, warnings=NULL, queue_later=0, last_updated=? WHERE id=?", (datetime.now(), job_id))
            elif action == 'retry_purge':
                # Retry, but DELETE the finished encode first. For outputs that
                # passed verification yet are defective (e.g. the worker-3.0.26
                # batch that muxed the video twice instead of video+audio, so
                # the file plays silently): the broken file must not survive if
                # the re-encode never lands, and its banked chunks must not be
                # restored into the new attempt.
                _cp = _completed_path(job_id)
                if _cp and os.path.isfile(_cp):
                    try:
                        os.remove(_cp)
                        post_commit_logs.append(f"Deleted defective output for re-encode: {job_id}")
                    except OSError as _e:
                        post_commit_logs.append(f"Could not delete output for {job_id}: {_e}")
                c.execute("DELETE FROM chunks WHERE job_id = ?", (job_id,))
                _void_provisional_chunk_credit(c, job_id)
                _remove_chunk_dir_async(job_id)
                c.execute("UPDATE jobs SET status='queued', progress=0, worker_id=NULL, fail_count=0, "
                          "chunked=0, chunkable=NULL, started_at=NULL, chunk_stall_count=0, "
                          "warnings=NULL, queue_later=0, last_updated=? WHERE id=?", (datetime.now(), job_id))
                purged = (c.rowcount == 1)
            elif action == 'requeue_back':
                # Encode again, but only after everything else in the queue,
                # and keep the current output: it is moved to the holding
                # folder (see _set_aside_output), not deleted, so the film
                # stays available and the old and new files cannot be mixed up.
                moved_to, _move_err = _set_aside_output(job_id)
                if _move_err:
                    post_commit_logs.append(f"Could not move the old output of {job_id} aside: {_move_err}")
                c.execute("DELETE FROM chunks WHERE job_id = ?", (job_id,))
                _void_provisional_chunk_credit(c, job_id)
                _remove_chunk_dir_async(job_id)
                c.execute("UPDATE jobs SET status='queued', progress=0, worker_id=NULL, fail_count=0, "
                          "chunked=0, chunkable=NULL, started_at=NULL, chunk_stall_count=0, "
                          "warnings=NULL, queue_later=1, last_updated=? WHERE id=?", (datetime.now(), job_id))
                purged = (c.rowcount == 1)
            elif action == 'retry_all_failed':
                c.execute("DELETE FROM chunks WHERE job_id IN (SELECT id FROM jobs WHERE status IN ('failed', 'permanently_failed'))")
                c.execute("UPDATE jobs SET status='queued', progress=0, worker_id=NULL, fail_count=0, chunked=0, chunkable=NULL, started_at=NULL, warnings=NULL, last_updated=? WHERE status IN ('failed', 'permanently_failed')", (datetime.now(),))
            elif action == 'recheck_stalled':
                # Give every whole-file-only job another chance to be split.
                # Most were demoted by a probe that merely timed out; the truly
                # unchunkable ones are re-demoted on their next split attempt,
                # this time with the reason logged.
                c.execute("UPDATE jobs SET chunkable=NULL, last_updated=? "
                          "WHERE status='queued' AND COALESCE(chunkable,1)=0", (datetime.now(),))
                purged = c.rowcount
                post_commit_logs.append(f"Admin re-checked {purged} whole-file-only job(s) for chunking.")
            elif action == 'clear_stale':
                cutoff = datetime.now() - timedelta(minutes=10)
                c.execute("UPDATE jobs SET status='queued', progress=0, worker_id=NULL, last_updated=?, started_at=NULL WHERE status IN ('processing', 'downloading', 'uploading', 'paused') AND COALESCE(chunked, 0)=0 AND last_updated < ?", (datetime.now(), cutoff))
                c.execute("UPDATE chunks SET status='pending', worker_id=NULL, progress=0, last_updated=? WHERE status='processing' AND last_updated < ?", (datetime.now(), cutoff))
                # A chunked job whose chunks have ALL gone silent is wedged
                # (e.g. no chunk-capable workers left) — give the admin the
                # same recovery lever whole-file jobs have. No fail penalty.
                c.execute("SELECT id FROM jobs WHERE status='processing' AND COALESCE(chunked, 0)=1 AND last_updated < ?", (cutoff,))
                for (wjid,) in c.fetchall():
                    _requeue_job_whole(conn, wjid, "admin clear_stale",
                                       penalize=False, disable_chunking=False)
            elif action == 'archive_history':
                ts = int(time.time())
                c.execute("SELECT id FROM jobs WHERE status='completed' AND id NOT GLOB 'HISTORY_[0-9]*'")
                rows = c.fetchall()
                for (jid,) in rows:
                    new_id = f"HISTORY_{ts}_{jid}"
                    c.execute("UPDATE jobs SET id = ? WHERE id = ?", (new_id, jid))
                    # Keep chunk rows pointing at the archived job so scoreboard credit survives
                    c.execute("UPDATE chunks SET job_id = ? WHERE job_id = ?", (new_id, jid))
                post_commit_logs.append(f"Admin archived {len(rows)} jobs.")
            elif action == 'purge_queue':
                c.execute("DELETE FROM jobs WHERE status='queued'")
                post_commit_logs.append("Admin PURGED the queue. Rescan triggered (background).")
            elif action == 'clear_error_reports':
                c.execute("DELETE FROM error_reports")
                post_commit_logs.append("Admin cleared all error reports.")

            conn.commit()
        finally:
            conn.close()

    # log_event opens its own write connection — calling it while the
    # transaction above was still open used to block it for the full SQLite
    # busy timeout (60s) WITH db_lock held, freezing every worker endpoint.
    for _msg in post_commit_logs:
        log_event("WARN", _msg)

    # A retry by the admin gives every machine a fresh start on that job.
    if action in ('retry', 'retry_purge', 'requeue_back') and job_id:
        _clear_job_exclusions(job_id)
    elif action == 'retry_all_failed':
        _clear_job_exclusions(None)

    if action == 'purge_queue':
        # A deliberate shrink of the jobs table: write it to disk now and tell
        # the wipe guard it is intended, before the rescan refills the queue.
        db_handler.sync_to_disk(allow_shrink=True)

    if action == 'purge_queue' or action == 'archive_history':
        # FIXED: Run scan in a background thread to prevent client timeout
        threading.Thread(target=scan_and_queue, daemon=True).start()

    if purged is not None:
        # Report whether the job row actually changed, so bulk callers can
        # tell a real requeue from a no-op on an unknown/stale job id.
        out = {"status": "ok", "requeued": purged}
        if action == 'requeue_back':
            out["moved_to"] = moved_to
            if _move_err:
                out["move_error"] = _move_err
        return jsonify(out)
    return jsonify({"status": "ok"})

# --- Maintenance checks started from the admin API --------------------------------
# The report-only utility scripts next to the manager (they read the finished
# files and the database, and change nothing) can be started and read through
# the admin API, for an admin who has no shell on the server. Only the scripts
# and options listed here can be run; re-queueing stays a separate admin action.
_MAINT_TASKS = {
    'watermarks': {'script': 'find_watermarked.py', 'match': True},
    'defects':    {'script': 'find_silent.py',      'match': True},
    'replaced':   {'script': 'compare_replaced.py', 'match': True},
}
_MAINT_FILES = ('watermarked.csv', 'watermark_scan.json', 'replaced_sizes.csv',
                'maintenance_watermarks.log', 'maintenance_defects.log',    # the logs in full
                'maintenance_replaced.log')
_MAINT_PREVIEWS = 'watermark_previews'
_maint_lock = threading.Lock()
_maint_procs = {}        # task -> Popen started by this process


def _maint_paths(task):
    return f"maintenance_{task}.log", f"maintenance_{task}.pid"


def _maint_running(task):
    """Is the task's script running (also one started before a manager restart)?"""
    proc = _maint_procs.get(task)
    if proc is not None and proc.poll() is None:
        return True
    try:
        with open(_maint_paths(task)[1]) as f:
            pid = int(f.read().strip())
        with open(f"/proc/{pid}/cmdline", 'rb') as f:
            return _MAINT_TASKS[task]['script'].encode() in f.read()
    except (OSError, ValueError):
        return False


@app.route('/api/maintenance', methods=['GET', 'POST'])
@requires_auth
def api_maintenance():
    """GET ?task=name: is it running, and the end of its output.
    POST {"task": name, "match": text}: start it (report only)."""
    data = _json_body() if request.method == 'POST' else {}
    task = str((data.get('task') if request.method == 'POST' else request.args.get('task')) or '')
    if task not in _MAINT_TASKS:
        return jsonify({"status": "error", "message": "unknown task", "tasks": sorted(_MAINT_TASKS)}), 400
    spec = _MAINT_TASKS[task]
    log_path, pid_path = _maint_paths(task)
    if request.method == 'POST':
        if MANAGER_SELFTEST:
            return jsonify({"status": "error", "message": "not in self-test mode"}), 400
        if not os.path.isfile(spec['script']):
            return jsonify({"status": "error", "message": f"{spec['script']} is not next to the manager"}), 400
        cmd = [sys.executable, spec['script']]
        match = str(data.get('match') or '')[:4000]
        if spec['match'] and match:
            cmd += ['--match', match]
        with _maint_lock:
            if _maint_running(task):
                return jsonify({"status": "error", "message": "already running"}), 409
            try:
                with open(log_path, 'wb') as log:
                    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                            stdin=subprocess.DEVNULL, start_new_session=True)
                with open(pid_path, 'w') as f:
                    f.write(str(proc.pid))
            except OSError as e:
                return jsonify({"status": "error", "message": str(e)}), 500
            _maint_procs[task] = proc
        log_event("WARN", f"Admin started the maintenance check '{task}'" + (f" (match '{match}')" if match else ""))
        return jsonify({"status": "ok", "started": True})
    tail = ''
    try:
        with open(log_path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 20000))
            tail = f.read().decode('utf-8', 'replace')
    except OSError:
        size = None
    proc = _maint_procs.get(task)
    return jsonify({"status": "ok", "task": task, "running": _maint_running(task),
                    "exit_code": (proc.poll() if proc is not None else None),
                    "log_bytes": size, "log_tail": tail,
                    "log_modified": (datetime.fromtimestamp(os.path.getmtime(log_path)).isoformat(sep=' ', timespec='seconds')
                                     if size is not None else None)})


@app.route('/api/maintenance/file')
@requires_auth
def api_maintenance_file():
    """A result file of a maintenance check: one of _MAINT_FILES, or a picture
    under the previews folder."""
    name = request.args.get('name') or ''
    if name in _MAINT_FILES:
        path = os.path.abspath(name)
    else:
        base = os.path.abspath(_MAINT_PREVIEWS)
        path = os.path.abspath(os.path.join(base, name))
        if not name.lower().endswith('.png') or not path.startswith(base + os.sep):
            abort(404)
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, as_attachment=False)


@app.route('/api/wedge_dumps')
@requires_auth
def api_wedge_dumps():
    """List the watchdog's thread dumps, or return one with ?name=."""
    name = request.args.get('name')
    if name:
        if not re.fullmatch(r'wedge-\d{8}-\d{6}\.txt', name):
            return abort(400)
        path = os.path.join(WEDGE_DUMP_DIR, name)
        if not os.path.isfile(path):
            return abort(404)
        return send_file(path, mimetype='text/plain')
    try:
        names = sorted((n for n in os.listdir(WEDGE_DUMP_DIR) if n.startswith('wedge-')), reverse=True)
    except OSError:
        names = []
    return jsonify({"dumps": [{"name": n, "size": os.path.getsize(os.path.join(WEDGE_DUMP_DIR, n))} for n in names]})

@app.route('/api/get_config')
@requires_auth
def get_config():
    return jsonify({"REMOTE_SOURCE_URL": REMOTE_SOURCE_URL, "AUDIO_FROM_CHUNKS": AUDIO_FROM_CHUNKS})

@app.route('/api/update_config', methods=['POST'])
@requires_auth
def update_config():
    global REMOTE_SOURCE_URL, AUDIO_FROM_CHUNKS
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"status": "error", "message": "JSON body required"}), 400
    changed = []
    if 'REMOTE_SOURCE_URL' in data:
        new_url = str(data['REMOTE_SOURCE_URL'] or '').strip()
        if not new_url: new_url = None
        REMOTE_SOURCE_URL = new_url
        changed.append(f"Remote Source URL to: {REMOTE_SOURCE_URL}")
    if 'AUDIO_FROM_CHUNKS' in data:
        if str(data['AUDIO_FROM_CHUNKS'] or '').strip().lower() not in ('off', 'verify', 'on'):
            return jsonify({"status": "error", "message": "AUDIO_FROM_CHUNKS must be off, verify or on"}), 400
        AUDIO_FROM_CHUNKS = _norm_audio_mode(data['AUDIO_FROM_CHUNKS'])
        # Applies to jobs split from now on; jobs already split keep the
        # mode they were given.
        changed.append(f"Audio from chunk slices to: {AUDIO_FROM_CHUNKS}")
    if changed:
        try:
            _tmp = _RUNTIME_CONFIG_FILE + '.tmp'
            with open(_tmp, 'w') as f:
                json.dump({"REMOTE_SOURCE_URL": REMOTE_SOURCE_URL, "AUDIO_FROM_CHUNKS": AUDIO_FROM_CHUNKS}, f)
            os.replace(_tmp, _RUNTIME_CONFIG_FILE)
        except OSError as e:
            log_event("WARN", f"Could not persist the runtime settings: {e}")
        for ch in changed:
            log_event("WARN", f"Admin updated {ch}")
    return jsonify({"status": "ok", "new_value": REMOTE_SOURCE_URL, "AUDIO_FROM_CHUNKS": AUDIO_FROM_CHUNKS})

@app.route('/api/rescan_db')
@requires_auth
def api_rescan():
    try:
        # Background thread for manual rescans too
        threading.Thread(target=scan_and_queue, daemon=True).start()
        return jsonify({"status": "ok", "message": "Rescan started in background."})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.errorhandler(Exception)
def handle_exception(e):
    if isinstance(e, (Response, HTTPException)): return e
    log_event("CRITICAL", f"Unhandled Exception: {str(e)}\n{traceback.format_exc()}")
    return "Internal Server Error", 500

def sweep_quarantine():
    """Remove stale files from the quarantine + segment temp directories."""
    cutoff = time.time() - 3600  # 1 hour
    count = 0
    # segment temp files are normally deleted right after send; sweep covers
    # aborted downloads where after_this_request didn't fire.
    for sub in ("quarantine", "segments"):
        d = os.path.join("temp_uploads", sub)
        if not os.path.exists(d): continue
        for fname in os.listdir(d):
            fpath = os.path.join(d, fname)
            try:
                if os.path.isfile(fpath) and os.path.getmtime(fpath) < cutoff:
                    os.remove(fpath)
                    count += 1
            except Exception: pass
    if count > 0:
        print(f"[*] Temp sweep: removed {count} stale file(s).")

# A worker can keep heartbeating a job it is no longer advancing (ffmpeg stuck
# in a reconnect loop near end-of-file, a hung thread). The stale sweeps only
# look at last contact, so such a job was held indefinitely: in September one
# chunk sat at 98% for 28 hours and a whole file at 0% for 51. Track when each
# in-flight item's percentage last CHANGED and reclaim it when that is too old.
# Kept in memory: a manager restart just restarts the clocks.
CHUNK_NO_PROGRESS_SEC = 90 * 60        # a 5-minute chunk moves 1% every few minutes even on a Pi
WHOLEFILE_NO_PROGRESS_SEC = 6 * 3600   # 1% of a long film can take hours on a slow node
_PROGRESS_SEEN = {}                    # key -> (progress, worker_id, since)

def _no_progress_keys(rows, limit_sec, now_ts):
    """rows: (key, progress, worker_id). Returns the keys stuck past limit_sec
    and refreshes the tracker for the rest."""
    stuck = []
    for key, progress, worker in rows:
        seen = _PROGRESS_SEEN.get(key)
        if seen is None or seen[0] != progress or seen[1] != worker:
            _PROGRESS_SEEN[key] = (progress, worker, now_ts)
        elif now_ts - seen[2] > limit_sec:
            stuck.append(key)
    return stuck

def _reclaim_stuck_work(cursor, now, logs):
    now_ts = time.time()
    live = set()
    cursor.execute("SELECT job_id, kind, chunk_index, COALESCE(progress,0), worker_id FROM chunks WHERE status='processing'")
    rows = [(('c', r[0], r[1], r[2]), r[3], r[4]) for r in cursor.fetchall()]
    live.update(k for k, _, _ in rows)
    for key in _no_progress_keys(rows, CHUNK_NO_PROGRESS_SEC, now_ts):
        _, job_id, kind, idx = key
        seen = _PROGRESS_SEEN.pop(key)
        cursor.execute("UPDATE chunks SET status='pending', worker_id=NULL, progress=0, last_updated=? "
                       "WHERE job_id=? AND kind=? AND chunk_index=? AND status='processing'", (now, job_id, kind, idx))
        logs.append(("WARN", f"Chunk {kind}#{idx} made no progress for {CHUNK_NO_PROGRESS_SEC // 60} min "
                             f"(stuck at {seen[0]}% on {seen[1]}) — returned to the pool.", job_id))
    # Whole files: only 'processing' (a paused worker is idle on purpose), and
    # not at 100% (encode finished; the upload has its own timeout).
    cursor.execute("SELECT id, COALESCE(progress,0), worker_id FROM jobs WHERE status='processing' "
                   "AND COALESCE(chunked,0)=0 AND worker_id IS NOT NULL AND worker_id NOT LIKE '(%' "
                   "AND COALESCE(progress,0) < 100")
    rows = [(('j', r[0]), r[1], r[2]) for r in cursor.fetchall()]
    live.update(k for k, _, _ in rows)
    for key in _no_progress_keys(rows, WHOLEFILE_NO_PROGRESS_SEC, now_ts):
        seen = _PROGRESS_SEEN.pop(key)
        cursor.execute("UPDATE jobs SET status='queued', progress=0, worker_id=NULL, started_at=NULL, last_updated=? "
                       "WHERE id=? AND status='processing' AND COALESCE(chunked,0)=0", (now, key[1]))
        logs.append(("WARN", f"No progress for {WHOLEFILE_NO_PROGRESS_SEC // 3600}h (stuck at {seen[0]}% on "
                             f"{seen[1]}) — returned to the queue.", key[1]))
    for key in [k for k in _PROGRESS_SEEN if k not in live]:
        _PROGRESS_SEEN.pop(key, None)

_SIZE_FILL = {"next": 0.0}

def _fill_unknown_sizes(batch=40):
    """Queued remote jobs whose size the scan could not read have file_size 0,
    which used to slip past every worker size limit. Look a few up per run
    (HEAD requests, outside db_lock)."""
    if time.time() < _SIZE_FILL["next"]:
        return
    _SIZE_FILL["next"] = time.time() + 600
    with read_lock():
        conn = db_handler.get_connection()
        try:
            rows = conn.execute("SELECT id, source_url FROM jobs WHERE status='queued' AND source_type='remote' "
                                "AND COALESCE(file_size, 0) <= 0 LIMIT ?", (batch,)).fetchall()
        finally:
            conn.close()
    found = []
    for jid, surl in rows:
        url = build_download_url(jid, 'remote', surl)
        if not url:
            continue
        try:
            h = requests.head(url, headers={'User-Agent': 'FractumManager/1.0', 'X-Worker-Token': WORKER_SECRET},
                              timeout=15, allow_redirects=True)
            size = int(h.headers.get('content-length', 0) or 0) if h.status_code == 200 else 0
        except Exception:
            size = 0
        if size > 0:
            found.append((size, jid))
    if found:
        with db_lock:
            conn = db_handler.get_connection()
            try:
                conn.executemany("UPDATE jobs SET file_size=? WHERE id=? AND COALESCE(file_size, 0) <= 0", found)
                conn.commit()
            finally:
                conn.close()
        log_event("INFO", f"Filled in the file size of {len(found)} queued job(s) the scan could not size.")

def maintenance_loop():
    while True:
        try:
            logs_to_write = []
            assembly_candidates = []
            audio_build_candidates = []
            with db_lock:
                conn = db_handler.get_connection(); cursor = conn.cursor()
                try:
                    now = datetime.now()
                    # Whole-file jobs: 4h heartbeat timeout (chunked jobs are handled
                    # below). 'paused' is included: a genuinely paused worker still
                    # heartbeats every 30s, so a paused row with a stale timestamp is
                    # a dead worker — previously nothing ever swept those, and jobs
                    # sat 'paused' forever once the worker vanished.
                    cursor.execute("SELECT id, filename, last_updated, worker_id FROM jobs WHERE status IN ('processing', 'downloading', 'uploading', 'paused') AND COALESCE(chunked, 0)=0")
                    for row in cursor.fetchall():
                        jid, fname, last_up, worker_id = row
                        if last_up:
                            try:
                                l_time = datetime.strptime(str(last_up).split('.')[0], "%Y-%m-%d %H:%M:%S")
                                stale_sec = (now - l_time).total_seconds()
                                # '(chunking)' = a split probe that crashed mid-way; recover quickly
                                if worker_id == '(chunking)' and stale_sec > 600:
                                    logs_to_write.append(("WARN", "Chunk split never finished. Returning job to queue.", jid))
                                    cursor.execute("UPDATE jobs SET status='queued', progress=0, worker_id=NULL, last_updated=?, started_at=NULL WHERE id=?", (now, jid))
                                elif stale_sec > 14400: # 4 Hours Timeout
                                    logs_to_write.append(("WARN", f"Worker {worker_id} timed out. Resetting.", jid))
                                    cursor.execute("UPDATE jobs SET status='queued', progress=0, worker_id=NULL, last_updated=?, started_at=NULL WHERE id=?", (now, jid))
                            except: pass

                    # Chunks: return silent ones to the pool so another worker picks them up
                    chunk_cutoff = now - timedelta(seconds=CHUNK_STALE_SECONDS)
                    cursor.execute("UPDATE chunks SET status='pending', worker_id=NULL, progress=0, last_updated=? WHERE status='processing' AND last_updated < ?", (now, chunk_cutoff))
                    if cursor.rowcount > 0:
                        logs_to_write.append(("WARN", f"Reset {cursor.rowcount} stale chunk(s) to pending.", None))

                    _reclaim_stuck_work(cursor, now, logs_to_write)

                    # Chunked jobs with every chunk completed but no final file yet
                    # (e.g. the manager restarted mid-assembly) — re-trigger assembly
                    cursor.execute("""SELECT j.id FROM jobs j
                                      WHERE COALESCE(j.chunked, 0)=1 AND j.status='processing'
                                        AND EXISTS (SELECT 1 FROM chunks c WHERE c.job_id = j.id)
                                        AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.job_id = j.id AND c.status != 'completed')""")
                    assembly_candidates = [r[0] for r in cursor.fetchall()]
                    # 'slices' jobs whose video chunks are all in but whose
                    # audio track has not been built yet (manager restarted
                    # mid-build, or the last chunk was a restored one).
                    cursor.execute("""SELECT j.id FROM jobs j
                                      WHERE COALESCE(j.chunked, 0)=1 AND j.status='processing' AND j.audio_mode='slices'
                                        AND EXISTS (SELECT 1 FROM chunks c WHERE c.job_id = j.id AND c.kind='audio' AND c.status='pending')
                                        AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.job_id = j.id AND c.kind='video' AND c.status != 'completed')""")
                    audio_build_candidates = [r[0] for r in cursor.fetchall()]

                    # Backstop: a chunked job with zero chunk activity for 6h.
                    # If it already has completed chunks, that's banked work —
                    # hold the job (re-pend in-flight chunks, keep waiting for
                    # chunk workers) for up to 3 stall cycles before giving it
                    # to the whole-file queue. With no completed chunks there's
                    # nothing to protect: requeue immediately as before. Either
                    # way completed uploads survive on disk for a later re-split.
                    dead_cutoff = now - timedelta(hours=6)
                    # 'paused' included: a chunked job should never be paused (the
                    # report_status guards forbid it now), but rows written before
                    # those guards existed can carry the state forever otherwise.
                    cursor.execute("SELECT id, COALESCE(chunk_stall_count, 0) FROM jobs "
                                   "WHERE COALESCE(chunked, 0)=1 AND status IN ('processing', 'paused') AND last_updated < ?",
                                   (dead_cutoff,))
                    for jid, stalls in cursor.fetchall():
                        cursor.execute("SELECT COUNT(*) FROM chunks WHERE job_id=? AND status='completed'", (jid,))
                        completed = cursor.fetchone()[0]
                        if completed > 0 and stalls < 3:
                            cursor.execute("UPDATE chunks SET status='pending', worker_id=NULL, progress=0, "
                                           "last_updated=? WHERE job_id=? AND status='processing'", (now, jid))
                            cursor.execute("UPDATE jobs SET status='processing', chunk_stall_count=?, last_updated=? WHERE id=?",
                                           (stalls + 1, now, jid))
                            conn.commit()
                            log_event("WARN", f"No chunk activity for 6h — holding job with {completed} "
                                              f"completed chunk(s) banked (stall {stalls + 1}/3).", jid)
                        else:
                            _requeue_job_whole(conn, jid, f"no chunk activity for 6h (stall {stalls + 1})",
                                               penalize=False, disable_chunking=False)

                    # Auto-requeue transiently-failed jobs (fail_count < 5) after
                    # a short cooldown. Previously a worker-reported 'failed' left
                    # the job dead until an admin manually clicked Reset Failed;
                    # /get_job only serves 'queued'. The fail_count<5 retry design
                    # was never actually wired up for this path.
                    failed_cutoff = now - timedelta(minutes=10)
                    cursor.execute(
                        "UPDATE jobs SET status='queued', progress=0, worker_id=NULL, started_at=NULL, last_updated=? "
                        "WHERE status='failed' AND COALESCE(fail_count, 0) < 5 AND COALESCE(chunked, 0)=0 AND last_updated < ?",
                        (now, failed_cutoff))
                    if cursor.rowcount > 0:
                        logs_to_write.append(("INFO", f"Auto-requeued {cursor.rowcount} transiently-failed job(s).", None))

                    # Prune the ever-growing system_logs table (nothing else does).
                    # Keep the most recent ~50k rows; the id index makes this cheap.
                    # Done quietly: once the table is full this trims a few rows
                    # every pass, and logging each trim filled the system log
                    # with "Pruned N old system_logs row(s)" about once a minute.
                    cursor.execute("SELECT MAX(id) FROM system_logs")
                    _max_log_id = cursor.fetchone()[0]
                    if _max_log_id and _max_log_id > 50000:
                        cursor.execute("DELETE FROM system_logs WHERE id < ?", (_max_log_id - 50000,))

                    # Prune error_reports the same way. Unlike system_logs and
                    # encode_logs this table had no pruning at all, so the admin
                    # panel accumulated every failure ever seen — weeks-old,
                    # already-recovered ones included — which reads as "lots of
                    # ffmpeg errors" even when the queue is healthy. Keep 14 days.
                    cursor.execute("DELETE FROM error_reports WHERE timestamp < ?",
                                   (now - timedelta(days=14),))
                    if cursor.rowcount > 0:
                        logs_to_write.append(("INFO", f"Pruned {cursor.rowcount} error report(s) older than 14 days.", None))

                    conn.commit()
                finally:
                    conn.close()
            for level, msg, jid in logs_to_write: log_event(level, msg, jid)
            for jid in assembly_candidates:
                _maybe_start_assembly(jid)
            for jid in audio_build_candidates:
                _maybe_start_audio_build(jid)

            # Prune quarantine (files older than 1 hour)
            sweep_quarantine()

            try:
                _fill_unknown_sizes()
            except Exception as e:
                print(f"[!] Size fill-in failed: {e}")

            # Prune encode_logs (files older than 30 days)
            log_dir = os.path.join(os.getcwd(), "encode_logs")
            if os.path.exists(log_dir):
                cutoff_30d = time.time() - 30 * 86400
                for fname in os.listdir(log_dir):
                    fpath = os.path.join(log_dir, fname)
                    try:
                        if os.path.isfile(fpath) and os.path.getmtime(fpath) < cutoff_30d:
                            os.remove(fpath)
                    except Exception: pass

        except Exception as e:
            print(f"[!] Maintenance error: {e}")
        time.sleep(60)

def _selftest():
    """MANAGER_SELFTEST=1: prove this version starts and answers, then exit.
    Prints SELFTEST OK and exits 0, or the reason and exits 1."""
    code = 1
    try:
        init_db()
        scan_and_queue()                     # an empty folder: exercises the scan
        client = app.test_client()
        import base64 as _b64
        auth = {"Authorization": "Basic " + _b64.b64encode(f"{ADMIN_USER}:{ADMIN_PASS}".encode()).decode()}
        for path, headers in (('/api/ping', {}), ('/api/health', {}), ('/', {}), ('/api/stats', {}),
                              ('/api/series', {}), ('/dl/worker', {}),
                              ('/admin', auth), ('/api/all_jobs?limit=5', auth), ('/api/logs', auth)):
            status = client.get(path, headers=headers).status_code
            if status >= 500 or (headers and status != 200):
                raise RuntimeError(f"GET {path} answered {status}")
        print("SELFTEST OK")
        code = 0
    except BaseException as e:
        traceback.print_exc()
        print(f"SELFTEST FAILED: {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(_SELFTEST_DIR, ignore_errors=True)
    sys.stdout.flush(); sys.stderr.flush()
    os._exit(code)

if MANAGER_SELFTEST:
    _selftest()

print("[*] Initializing Database...")
init_db()
# Sweep stale quarantine files from any previous crash
sweep_quarantine()
# FIXED: Run startup scan in thread to allow Gunicorn to bind immediately
threading.Thread(target=scan_and_queue, daemon=True).start()
threading.Thread(target=maintenance_loop, daemon=True).start()
threading.Thread(target=_request_watchdog, daemon=True, name="request-watchdog").start()
if DB_BACKUP_ENABLED:
    threading.Thread(target=_backup_loop, daemon=True).start()
if MANAGER_AUTO_UPDATE:
    threading.Thread(target=_auto_update_loop, daemon=True).start()
    print(f"[*] Auto-update enabled: checking origin/{MANAGER_UPDATE_BRANCH} every {MANAGER_UPDATE_INTERVAL_HOURS}h.")
print(f"[*] Manager initialized and ready. (Service URL: {SERVER_URL_DISPLAY})")

if __name__ == '__main__':
    print(f"[*] Manager running at {SERVER_URL_DISPLAY}")
    print("[!] WARNING: Running in dev mode. Use 'gunicorn manager:app' for production.")
    app.run(host=SERVER_HOST, port=SERVER_PORT, threaded=True)
