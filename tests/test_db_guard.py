"""Tests for the manager's database wipe guard and its reload from disk.

    python tests/test_db_guard.py [manager.py] [unguarded manager.py]

With no arguments it tests ../manager.py. The second, optional file is a
manager.py from before the guard (commit dc80db2 or older): two extra tests then
show that the same scenarios destroyed the disk copy there.

manager.py cannot be imported here (it needs config.py, Flask and /dev/shm), so
the tests run the real source of DatabaseHandler and backup_database(), cut out
of each file, with the few module globals they use supplied by the test. A
temporary folder stands in for /dev/shm.
"""
import contextlib
import io
import os
import platform
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from urllib.parse import quote

_HERE = os.path.dirname(os.path.abspath(__file__))
# Arguments are only taken as paths when they are files, so that
# "python -m unittest discover -s tests" (whose own arguments are in sys.argv)
# tests ../manager.py too.
_paths = [a for a in sys.argv[1:3] if os.path.isfile(a)] if __name__ == '__main__' else []
PATCHED = _paths[0] if _paths else os.path.join(_HERE, os.pardir, 'manager.py')
ORIGINAL = _paths[1] if len(_paths) > 1 else None
if __name__ == '__main__':
    del sys.argv[1:]


def load(path, guard=True):
    with open(path, encoding='utf-8') as fh:
        text = fh.read()
    start = text.index('class DatabaseHandler:')
    if 'DB_SHRINK_GUARD_MIN_JOBS = ' in text:
        start = text.index('DB_SHRINK_GUARD_MIN_JOBS = ')
    names = {
        'os': os, 'sys': sys, 'time': time, 'threading': threading, 'sqlite3': sqlite3,
        'shutil': shutil, 'platform': platform, 'datetime': datetime, 'quote': quote,
        'db_lock': threading.RLock(), 'USE_WAL_MODE': True, 'DB_SHRINK_GUARD': guard,
        'DB_BACKUP_ENABLED': True, 'DB_BACKUP_DIR': 'unset', 'DB_BACKUP_RETENTION': 3,
        'DB_BACKUP_KEEP_HOURLY': 0, 'DB_BACKUP_KEEP_DAILY': 0,
        're': __import__('re'), 'timedelta': __import__('datetime').timedelta,
        'log_event': lambda *a, **k: None,
    }
    exec(compile(text[start:text.index('# Initialize the Handler')], path, 'exec'), names)
    exec(compile(text[text.index('def backup_database():'):text.index('def _backup_loop():')], path, 'exec'), names)
    return names


def make_db(path, jobs):
    """A database like the manager's: WAL mode, a jobs table with `jobs` rows."""
    conn = sqlite3.connect(path)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, status TEXT)')
    conn.execute('CREATE TABLE IF NOT EXISTS earnings (id INTEGER PRIMARY KEY, minutes REAL)')
    conn.executemany('INSERT INTO jobs VALUES (?, ?)', [('Film %05d/film.mkv' % n, 'completed') for n in range(jobs)])
    conn.commit()
    conn.close()


def count(path):
    """Job rows in a database file; None when the file or the table is missing."""
    if not os.path.isfile(path):
        return None
    conn = sqlite3.connect(path)
    try:
        return conn.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]
    except sqlite3.Error:
        return None
    finally:
        conn.close()


class Base(unittest.TestCase):
    SOURCE = PATCHED
    GUARD = True

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='syncguard_')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.disk = os.path.join(self.tmp, 'home', 'encoding_jobs.db')
        self.ram = os.path.join(self.tmp, 'shm', 'encoding_jobs.db')
        os.makedirs(os.path.dirname(self.disk))
        os.makedirs(os.path.dirname(self.ram))
        self.names = load(self.SOURCE, self.GUARD)
        self.names['DB_BACKUP_DIR'] = os.path.join(self.tmp, 'home', 'db_backups')

    def start(self):
        """What DatabaseHandler.__init__ does in RAM mode, minus the sync thread
        and the check for /dev/shm."""
        handler = self.names['DatabaseHandler'](self.disk, 'disk')
        handler.mode = 'ram'
        handler.ram_path = self.ram
        handler._load_to_ram()
        handler.active_db_path = handler.ram_path
        self.names['db_handler'] = handler
        return handler

    def wipe_ram(self, handler, touch=True, heal=False):
        """What systemd-logind did: delete the RAM database and its sidecars.
        With touch=True something then re-creates it empty (before the guard,
        the manager's own next request did). heal=False switches the reload
        from disk off, to test the guard on its own."""
        if not heal and hasattr(handler, '_heal_failed_at'):
            handler._heal_failed_at = time.time() + 10 ** 9
        for name in (self.ram, self.ram + '-wal', self.ram + '-shm'):
            if os.path.exists(name):
                os.remove(name)
        if touch:
            conn = sqlite3.connect(self.ram)
            conn.execute('PRAGMA journal_mode=WAL')
            conn.close()
            self.assertIsNone(count(self.ram))

    def age_disk(self, seconds=3600):
        old = time.time() - seconds
        os.utime(self.disk, (old, old))

    def backups(self):
        folder = self.names['DB_BACKUP_DIR']
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


class Guard(Base):
    def test_normal_sync(self):
        make_db(self.disk, 500)
        handler = self.start()
        conn = handler.get_connection()
        conn.execute("INSERT INTO jobs VALUES ('New/new.mkv', 'queued')")
        conn.commit()
        conn.close()
        self.assertTrue(handler.sync_to_disk())
        self.assertEqual(count(self.disk), 501)

    def test_incident_wiped_ram_never_reaches_disk(self):
        make_db(self.disk, 500)
        handler = self.start()
        self.wipe_ram(handler)
        for _ in range(3):
            self.assertFalse(handler.sync_to_disk())
        self.assertEqual(count(self.disk), 500)
        # The owner restarts the manager: the empty RAM copy is newer than disk.
        self.age_disk()
        again = self.start()
        self.assertEqual(count(self.ram), 500)
        self.assertEqual(count(self.disk), 500)
        self.assertTrue(os.path.isfile(self.disk + '.rejected_ram'))
        self.assertTrue(again.sync_to_disk())

    def test_missing_ram_file_is_not_created(self):
        make_db(self.disk, 500)
        handler = self.start()
        self.wipe_ram(handler, touch=False)
        self.assertFalse(handler.sync_to_disk())
        self.assertFalse(os.path.exists(self.ram))
        self.assertEqual(count(self.disk), 500)

    def test_collapsed_table_refused_until_allowed(self):
        make_db(self.disk, 500)
        handler = self.start()
        conn = handler.get_connection()
        conn.execute("DELETE FROM jobs WHERE id >= 'Film 00010'")
        conn.commit()
        conn.close()
        self.assertEqual(count(self.ram), 10)
        self.assertFalse(handler.sync_to_disk())
        self.assertEqual(count(self.disk), 500)
        self.assertTrue(handler.sync_to_disk(allow_shrink=True))      # what purge_queue does
        self.assertEqual(count(self.disk), 10)
        self.assertTrue(handler.sync_to_disk())                        # and the minute sync is happy again

    def test_allow_shrink_still_rejects_a_missing_table(self):
        make_db(self.disk, 500)
        handler = self.start()
        self.wipe_ram(handler)
        self.assertFalse(handler.sync_to_disk(allow_shrink=True))
        self.assertEqual(count(self.disk), 500)

    def test_modest_shrink_and_growth_pass(self):
        make_db(self.disk, 500)
        handler = self.start()
        conn = handler.get_connection()
        conn.execute("DELETE FROM jobs WHERE id >= 'Film 00300'")      # 300 left: 60 %
        conn.commit()
        conn.close()
        self.assertTrue(handler.sync_to_disk())
        self.assertEqual(count(self.disk), 300)
        make_db(self.ram, 0)
        conn = handler.get_connection()
        conn.executemany('INSERT INTO jobs VALUES (?, ?)', [('More %d' % n, 'queued') for n in range(1000)])
        conn.commit()
        conn.close()
        self.assertTrue(handler.sync_to_disk())
        self.assertEqual(count(self.disk), 1300)

    def test_small_database_is_not_guarded(self):
        make_db(self.disk, 20)
        handler = self.start()
        conn = handler.get_connection()
        conn.execute('DELETE FROM jobs')
        conn.commit()
        conn.close()
        self.assertTrue(handler.sync_to_disk())
        self.assertEqual(count(self.disk), 0)

    def test_fresh_install(self):
        handler = self.start()                       # no disk file at all
        self.assertFalse(handler.sync_to_disk())     # nothing initialised yet: nothing worth copying
        make_db(self.ram, 0)                         # init_db()
        self.assertTrue(handler.sync_to_disk())
        self.assertEqual(count(self.disk), 0)

    def test_restart_still_recovers_a_healthy_newer_ram_copy(self):
        make_db(self.disk, 500)
        handler = self.start()
        conn = handler.get_connection()
        conn.execute("INSERT INTO jobs VALUES ('New/new.mkv', 'completed')")
        conn.commit()
        conn.close()
        self.age_disk()                              # the manager died before its next sync
        self.start()
        self.assertEqual(count(self.disk), 501)
        self.assertEqual(count(self.ram), 501)
        self.assertFalse(os.path.exists(self.disk + '.rejected_ram'))

    def test_restart_rejects_a_collapsed_newer_ram_copy(self):
        make_db(self.disk, 500)
        handler = self.start()
        conn = handler.get_connection()
        conn.execute("DELETE FROM jobs WHERE id >= 'Film 00010'")
        conn.commit()
        conn.close()
        self.age_disk()
        self.start()
        self.assertEqual(count(self.disk), 500)
        self.assertEqual(count(self.ram), 500)
        self.assertEqual(count(self.disk + '.rejected_ram'), 10)

    def test_backup_skipped_for_a_wiped_database(self):
        make_db(self.disk, 500)
        handler = self.start()
        folder = self.names['DB_BACKUP_DIR']
        os.makedirs(folder)
        old = ['encoding_jobs.db.2026110%d_000000.bak' % n for n in (1, 2, 3)]
        for name in old:
            make_db(os.path.join(folder, name), 500)
        self.wipe_ram(handler)
        self.names['backup_database']()
        self.assertEqual(self.backups(), old)

    def test_backup_written_and_pruned_when_healthy(self):
        make_db(self.disk, 500)
        self.start()
        folder = self.names['DB_BACKUP_DIR']
        os.makedirs(folder)
        old = ['encoding_jobs.db.2026110%d_000000.bak' % n for n in (1, 2, 3)]
        for name in old:
            make_db(os.path.join(folder, name), 500)
        self.names['backup_database']()
        now = self.backups()
        self.assertEqual(len(now), 3)
        self.assertEqual(now[:2], old[1:])
        self.assertEqual(count(os.path.join(folder, now[2])), 500)

    def test_backup_in_disk_mode(self):
        make_db(self.disk, 500)
        handler = self.names['DatabaseHandler'](self.disk, 'disk')
        self.names['db_handler'] = handler
        self.assertFalse(handler.sync_to_disk())
        self.assertIsNone(handler.live_copy_problem())
        self.names['backup_database']()
        self.assertEqual(len(self.backups()), 1)

    def test_sync_while_requests_write(self):
        make_db(self.disk, 500)
        handler = self.start()
        stop = threading.Event()
        errors = []

        def writer():
            n = 0
            while not stop.is_set():
                try:
                    conn = handler.get_connection()
                    conn.execute('INSERT INTO jobs VALUES (?, ?)', ('Live %d' % n, 'queued'))
                    conn.commit()
                    conn.close()
                    n += 1
                except Exception as exc:              # noqa: BLE001
                    errors.append(exc)
                    return

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            results = [handler.sync_to_disk() for _ in range(25)]
        finally:
            stop.set()
            thread.join()
        self.assertEqual(errors, [])
        self.assertTrue(all(results), results)
        self.assertTrue(handler.sync_to_disk())
        self.assertEqual(count(self.disk), count(self.ram))
        self.assertGreater(count(self.disk), 500)

    def test_refusal_is_reported_once_then_every_tenth_time(self):
        make_db(self.disk, 500)
        handler = self.start()
        self.wipe_ram(handler)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for _ in range(20):
                handler.sync_to_disk()
        lines = [line for line in out.getvalue().splitlines() if 'DB SYNC REFUSED' in line]
        self.assertEqual(len(lines), 3)               # 1st, 10th, 20th
        self.assertIn('NOT overwritten', lines[0])


class Startup(Base):
    """Loading at start-up: a good RAM copy is never replaced by a disk copy
    that is missing, empty, damaged or half-written, and the disk copy is read
    through SQLite, not copied as a raw file."""

    def newer_disk(self):
        t = time.time() + 5
        os.utime(self.disk, (t, t))

    def test_missing_disk_file_does_not_wipe_the_ram_copy(self):
        make_db(self.disk, 500)
        self.start()
        os.remove(self.disk)
        for side in (self.disk + '-wal', self.disk + '-shm'):
            if os.path.exists(side): os.remove(side)
        self.start()
        self.assertEqual(count(self.ram), 500)
        self.assertEqual(count(self.disk), 500)

    def test_empty_newer_disk_file_does_not_wipe_the_ram_copy(self):
        make_db(self.disk, 500)
        self.start()
        open(self.disk, 'w').close()
        self.newer_disk()
        self.start()
        self.assertEqual(count(self.ram), 500)
        self.assertEqual(count(self.disk), 500)

    def test_disk_copy_with_far_fewer_jobs_does_not_replace_the_ram_copy(self):
        make_db(self.disk, 500)
        self.start()
        os.remove(self.disk)
        make_db(self.disk, 10)
        self.newer_disk()
        self.start()
        self.assertEqual(count(self.ram), 500)

    def test_damaged_disk_copy_does_not_replace_the_ram_copy(self):
        make_db(self.disk, 500)
        self.start()
        with open(self.disk, 'r+b') as fh:
            fh.seek(4096)
            fh.write(b'\xff' * 8192)
        self.newer_disk()
        self.start()
        self.assertEqual(count(self.ram), 500)
        self.assertEqual(count(self.disk), 500)       # and the disk copy was repaired from it

    def test_commit_right_after_a_sync_survives_a_restart(self):
        make_db(self.disk, 500)
        handler = self.start()
        self.assertTrue(handler.sync_to_disk())
        time.sleep(0.05)
        conn = handler.get_connection()
        conn.execute("INSERT INTO jobs VALUES ('Late/late.mkv', 'completed')")
        conn.commit()
        conn.close()
        self.start()                                   # the restart that follows a sync at once
        self.assertEqual(count(self.ram), 501)
        self.assertEqual(count(self.disk), 501)

    def test_a_restored_backup_is_loaded(self):
        make_db(self.disk, 500)
        self.start()
        os.remove(self.disk)
        make_db(self.disk, 480)                        # an older backup put in place by hand
        conn = sqlite3.connect(self.disk)
        conn.execute("INSERT INTO jobs VALUES ('Restored/marker.mkv', 'queued')")
        conn.commit(); conn.close()
        self.newer_disk()
        self.start()
        self.assertEqual(count(self.ram), 481)

    def test_damaged_newer_ram_copy_is_set_aside(self):
        make_db(self.disk, 500)
        self.start()
        with open(self.ram, 'r+b') as fh:
            fh.seek(4096)
            fh.write(b'\xff' * 8192)
        self.age_disk()
        self.start()
        self.assertEqual(count(self.ram), 500)
        self.assertEqual(count(self.disk), 500)

    def test_pages_still_in_the_disk_wal_are_loaded(self):
        # The state a manager leaves when it stops while a sync is being
        # checkpointed: the newest pages are in the -wal, not in the main file.
        work = os.path.join(self.tmp, 'work.db')
        make_db(work, 500)
        conn = sqlite3.connect(work)
        conn.execute('PRAGMA wal_autocheckpoint=0')
        conn.executemany('INSERT INTO jobs VALUES (?, ?)', [('Wal %d' % n, 'queued') for n in range(300)])
        conn.commit()
        shutil.copy(work, self.disk)                   # taken while the connection is open:
        shutil.copy(work + '-wal', self.disk + '-wal')  # nothing has been checkpointed
        conn.close()
        self.assertGreater(os.path.getsize(self.disk + '-wal'), 0)
        self.start()
        self.assertEqual(count(self.ram), 800)

    def test_loading_does_not_break_a_connection_that_is_open(self):
        make_db(self.disk, 500)
        handler = self.start()
        old = handler.get_connection()                 # a manager process that is still serving
        self.assertEqual(old.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 500)
        self.newer_disk()
        self.start()                                   # the reloaded process loads the disk copy
        self.assertEqual(old.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 500)
        old.close()
        fresh = handler.get_connection()
        self.assertEqual(fresh.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 500)
        fresh.close()


class Backups(Base):
    """Backups are checked before they count, and kept in tiers."""

    def test_a_backup_that_fails_its_check_is_discarded(self):
        make_db(self.disk, 500)
        self.start()
        real = self.names['_backup_problem']
        self.names['_backup_problem'] = lambda path, live: "integrity_check: broken"
        self.names['backup_database']()
        self.assertEqual(self.backups(), [])          # nothing kept, no .tmp left behind
        self.names['_backup_problem'] = real
        self.names['backup_database']()
        self.assertEqual(len(self.backups()), 1)

    def test_backup_check_finds_a_damaged_or_short_copy(self):
        check = self.names['_backup_problem']
        good = os.path.join(self.tmp, 'good.bak')
        make_db(good, 500)
        self.assertIsNone(check(good, 500))
        self.assertIn('500 jobs', check(good, 800))
        empty = os.path.join(self.tmp, 'empty.bak')
        sqlite3.connect(empty).close()
        self.assertIsNotNone(check(empty, None))
        damaged = os.path.join(self.tmp, 'damaged.bak')
        shutil.copy(good, damaged)
        with open(damaged, 'r+b') as fh:
            fh.seek(8192)
            fh.write(b'\xff' * 8192)
        self.assertIsNotNone(check(damaged, 500))

    def test_tiers(self):
        self.names.update(DB_BACKUP_RETENTION=2, DB_BACKUP_KEEP_HOURLY=3, DB_BACKUP_KEEP_DAILY=4)
        now = datetime(2026, 12, 10, 12, 30)
        def name(t): return 'encoding_jobs.db.%s.bak' % t.strftime('%Y%m%d_%H%M%S')
        times = [now - timedelta(minutes=m) for m in (5, 20, 65, 80, 125, 200, 400)]      # today
        times += [now - timedelta(days=d, hours=h) for d in (1, 2, 3, 5, 9) for h in (0, 6)]
        names = [name(t) for t in times] + ['encoding_jobs.db.by_hand.bak']
        keep = self.names['_backups_to_keep'](names, now)
        kept = sorted(n for n in names if n in keep)
        expect = [name(now - timedelta(minutes=m)) for m in (5, 20, 65, 125)]              # newest 2 + 1 per hour for 3 h
        expect += [name(now - timedelta(days=d)) for d in (1, 2, 3)]                       # newest of each day, 4 days
        expect += ['encoding_jobs.db.by_hand.bak']                                         # no time in the name: kept
        self.assertEqual(kept, sorted(expect))


class Heal(Base):
    """The RAM database disappears while the manager runs: it is reloaded from
    the disk copy instead of staying broken until a restart."""

    def test_deleted_file_is_reloaded_by_the_next_request(self):
        make_db(self.disk, 500)
        handler = self.start()
        self.wipe_ram(handler, touch=False, heal=True)
        conn = handler.get_connection()
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 500)
        conn.execute("INSERT INTO jobs VALUES ('After/after.mkv', 'queued')")
        conn.commit()
        conn.close()
        self.assertEqual(handler.heals, 1)
        self.assertTrue(handler.sync_to_disk())
        self.assertEqual(count(self.disk), 501)

    def test_deleted_file_is_reloaded_by_the_sync_without_requests(self):
        make_db(self.disk, 500)
        handler = self.start()
        self.wipe_ram(handler, touch=False, heal=True)
        self.assertFalse(handler.sync_to_disk())      # reloaded: nothing to write this time
        self.assertEqual(count(self.ram), 500)
        self.assertTrue(handler.sync_to_disk())
        self.assertEqual(count(self.disk), 500)

    def test_empty_database_in_its_place_is_reloaded(self):
        make_db(self.disk, 500)
        handler = self.start()
        self.wipe_ram(handler, touch=True, heal=True)
        self.assertFalse(handler.sync_to_disk())
        self.assertEqual(count(self.ram), 500)
        self.assertEqual(count(self.disk), 500)
        self.assertEqual(handler.heals, 1)

    def test_only_changes_since_the_last_sync_are_lost(self):
        make_db(self.disk, 500)
        handler = self.start()
        for name in ('Synced', 'Unsynced'):
            conn = handler.get_connection()
            conn.execute('INSERT INTO jobs VALUES (?, ?)', (name, 'completed'))
            conn.commit()
            conn.close()
            if name == 'Synced':
                self.assertTrue(handler.sync_to_disk())
        self.wipe_ram(handler, touch=False, heal=True)
        conn = handler.get_connection()
        ids = {row[0] for row in conn.execute("SELECT id FROM jobs WHERE id IN ('Synced', 'Unsynced')")}
        conn.close()
        self.assertEqual(ids, {'Synced'})

    def test_many_requests_at_once_reload_it_once(self):
        make_db(self.disk, 500)
        handler = self.start()
        self.wipe_ram(handler, touch=False, heal=True)
        results, errors = [], []

        def request():
            try:
                conn = handler.get_connection()
                results.append(conn.execute('SELECT COUNT(*) FROM jobs').fetchone()[0])
                conn.close()
            except Exception as exc:                  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=request) for _ in range(16)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(errors, [])
        self.assertEqual(results, [500] * 16)
        self.assertEqual(handler.heals, 1)

    def test_no_good_disk_copy_means_an_error_not_an_empty_database(self):
        handler = self.start()                        # fresh: the disk copy has no tables
        make_db(self.ram, 5)
        self.wipe_ram(handler, touch=False, heal=True)
        with self.assertRaises(sqlite3.OperationalError):
            handler.get_connection()
        self.assertFalse(os.path.exists(self.ram))    # and nothing was created in its place

    def test_a_shrunk_database_is_not_reloaded(self):
        make_db(self.disk, 500)
        handler = self.start()
        conn = handler.get_connection()
        conn.execute("DELETE FROM jobs WHERE id >= 'Film 00010'")
        conn.commit()
        conn.close()
        self.assertFalse(handler.sync_to_disk())      # refused, but left as it is
        self.assertEqual(count(self.ram), 10)
        self.assertEqual(handler.heals, 0)

    def test_requests_keep_working_through_repeated_wipes(self):
        make_db(self.disk, 500)
        handler = self.start()
        for n in range(5):
            self.wipe_ram(handler, touch=False, heal=True)
            conn = handler.get_connection()
            conn.execute('INSERT INTO jobs VALUES (?, ?)', ('Round %d' % n, 'queued'))
            conn.commit()
            conn.close()
            self.assertTrue(handler.sync_to_disk())
        self.assertEqual(count(self.disk), 505)
        self.assertEqual(handler.heals, 5)


class GuardOff(Base):
    """DB_SHRINK_GUARD = False gives the old behaviour back."""
    GUARD = False

    def test_wiped_ram_is_synced(self):
        make_db(self.disk, 500)
        handler = self.start()
        self.wipe_ram(handler)
        self.assertTrue(handler.sync_to_disk())
        self.assertIsNone(count(self.disk))


@unittest.skipUnless(ORIGINAL, "no unguarded manager.py given")
class Original(Base):
    """The unguarded manager: these two tests reproduce the incident, which
    shows the scenarios above really are the ones that lost the database."""
    SOURCE = ORIGINAL or PATCHED

    def test_incident_wipes_the_disk_copy(self):
        make_db(self.disk, 500)
        handler = self.start()
        self.wipe_ram(handler)
        handler.sync_to_disk()
        self.assertIsNone(count(self.disk))

    def test_restart_wipes_the_disk_copy(self):
        make_db(self.disk, 500)
        handler = self.start()
        self.wipe_ram(handler)
        self.age_disk()
        self.start()
        self.assertIsNone(count(self.disk))


if __name__ == '__main__':
    unittest.main(buffer=True, verbosity=2)
