"""`storage backup prune` must age a backup by its name, not its mtime.

mtime is not a backup's age. A bulk copy, an rsync without -t, a restore
from archive or a filesystem migration rewrites it, and then every file
involved looks newly created at once. On 2026-11-23 that had happened to
six backups from Feb-Jul 2026 (2.07 GB): their mtimes read
2026-10-29/11-08, the default 30-day window counted all six as fresh, and
prune reported "delete 0" while `local_backups_within_budget` stayed
green. Three later runs re-measured the same "delete 0" over five days
before anyone looked at why.

The filename carries the real creation time and templedb writes it
itself, so it is the better signal with mtime as the fallback.
"""
import os
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', '..', 'src'))


class Args:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _mk(d: Path, name: str, size: int = 1024, mtime: float = None):
    p = d / name
    p.write_bytes(b"\0" * size)
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


class TestBackupAge(unittest.TestCase):

    def setUp(self):
        from cli.commands.backup import BackupCommands
        self.cmd = BackupCommands()
        self.tmp = TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_the_filename_stamp_beats_a_rewritten_mtime(self):
        # The exact 2026-11-23 shape: created in February, mtime says
        # yesterday because something copied it.
        p = _mk(self.dir, "templedb_backup_20260223_030201.sqlite",
                mtime=time.time() - 86400)
        epoch, source = self.cmd._backup_age(p)

        self.assertEqual(source, 'name')
        self.assertGreater(time.time() - epoch, 200 * 86400,
                           "a February backup must not read as a day old")

    def test_mtime_is_the_fallback_when_the_name_has_no_stamp(self):
        want = time.time() - 5 * 86400
        p = _mk(self.dir, "templedb_premig_verified.sqlite", mtime=want)
        epoch, source = self.cmd._backup_age(p)

        self.assertEqual(source, 'mtime')
        self.assertAlmostEqual(epoch, want, delta=2)

    def test_an_unparseable_stamp_falls_back_rather_than_raising(self):
        # Right shape, impossible date. strptime raises ValueError here,
        # and a health-adjacent helper must not turn that into a crash.
        want = time.time() - 3 * 86400
        p = _mk(self.dir, "templedb_backup_20261345_999999.sqlite",
                mtime=want)
        epoch, source = self.cmd._backup_age(p)

        self.assertEqual(source, 'mtime')
        self.assertAlmostEqual(epoch, want, delta=2)

    def test_old_backups_with_fresh_mtimes_are_now_deletable(self):
        """End to end: the policy that reported 'delete 0' must not."""
        recent = time.time() - 86400
        for stamp in ("20260223_030201", "20260324_030201", "20260425_030201",
                      "20260526_030201", "20260627_030201", "20260728_030201"):
            _mk(self.dir, f"templedb_backup_{stamp}.sqlite", mtime=recent)
        # Six genuinely-current backups, so --keep-last 5 is satisfied
        # without reaching back into the stale ones.
        for i in range(6):
            t = time.time() - i * 3600
            stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(t))
            _mk(self.dir, f"templedb_backup_{stamp}.sqlite", mtime=t)

        res = self.cmd.prune(Args(dir=str(self.dir), keep_last=5,
                                  keep_days=30, apply=False))
        self.assertEqual(res, 0)

        # Dry run: nothing deleted, but the six stale ones are selected.
        self.assertEqual(len(list(self.dir.glob("*.sqlite"))), 12)

        self.cmd.prune(Args(dir=str(self.dir), keep_last=5, keep_days=30,
                            apply=True))
        left = sorted(p.name for p in self.dir.glob("*.sqlite"))
        self.assertTrue(all("_2026022" not in n and "_2026032" not in n
                            for n in left),
                        f"stale backups survived: {left}")
        self.assertGreaterEqual(len(left), 5, "must never drop below the keep")


class TestSidecars(unittest.TestCase):

    def setUp(self):
        from cli.commands.backup import BackupCommands
        self.cmd = BackupCommands()
        self.tmp = TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_pruning_a_backup_takes_its_sidecars(self):
        # Keep one current backup so the policy has a survivor, and one
        # stale backup with the -wal/-shm SQLite leaves beside a copy.
        now = time.strftime("%Y%m%d_%H%M%S")
        _mk(self.dir, f"templedb_backup_{now}.sqlite")
        stale = "templedb_backup_20260223_030201.sqlite"
        _mk(self.dir, stale)
        _mk(self.dir, stale + "-wal", size=0)
        _mk(self.dir, stale + "-shm", size=0)

        self.cmd.prune(Args(dir=str(self.dir), keep_last=1, keep_days=30,
                            apply=True))

        self.assertFalse((self.dir / stale).exists())
        self.assertFalse((self.dir / (stale + "-wal")).exists(),
                         "the -wal outlived its database again")
        self.assertFalse((self.dir / (stale + "-shm")).exists())

    def test_prune_sidecars_removes_only_the_orphans(self):
        live = "templedb_backup_20261101_010101.sqlite"
        _mk(self.dir, live)
        _mk(self.dir, live + "-wal", size=0)
        dead = "templedb_backup_20260930_121146.sqlite"   # the real one
        _mk(self.dir, dead + "-wal", size=0)
        _mk(self.dir, dead + "-shm", size=0)

        self.cmd.prune_orphan_sidecars(Args(dir=str(self.dir), apply=False))
        self.assertTrue((self.dir / (dead + "-wal")).exists(),
                        "dry run must not delete")

        self.cmd.prune_orphan_sidecars(Args(dir=str(self.dir), apply=True))
        self.assertFalse((self.dir / (dead + "-wal")).exists())
        self.assertFalse((self.dir / (dead + "-shm")).exists())
        self.assertTrue((self.dir / (live + "-wal")).exists(),
                        "a sidecar with a live database is not an orphan")
        self.assertTrue((self.dir / live).exists())

    def test_no_orphans_is_not_an_error(self):
        _mk(self.dir, "templedb_backup_20261101_010101.sqlite")
        self.assertEqual(
            self.cmd.prune_orphan_sidecars(Args(dir=str(self.dir),
                                                apply=True)), 0)


if __name__ == '__main__':
    unittest.main()
