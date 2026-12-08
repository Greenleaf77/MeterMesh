"""Private full-database backups, separate from portable host exports."""
from contextlib import closing
import datetime as dt
import os
from pathlib import Path
import re
import sqlite3
import tempfile


def save_database_snapshot(database, day=None):
    """Call under the Unibase maintenance lock. Keep the last two snapshot dates."""
    day = day or dt.datetime.now(dt.timezone.utc).date()
    directory = database.path.parent / "database-snapshots"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise ValueError("Database snapshots require a private directory")
    target = directory / f"unibase-{day.isoformat()}.sqlite3"
    if target.is_file() and not target.is_symlink():
        return target
    descriptor, temporary = tempfile.mkstemp(prefix=".unibase-", dir=directory)
    os.close(descriptor)
    try:
        with database.connect(readonly=True) as source, closing(sqlite3.connect(temporary)) as dest:
            source.backup(dest, pages=512)
            dest.execute("pragma journal_mode=delete")
            if dest.execute("pragma quick_check").fetchone() != ("ok",):
                raise RuntimeError("Database snapshot failed SQLite integrity check")
        with open(temporary, "rb") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        candidates = sorted(p for p in directory.iterdir() if p.is_file() and not p.is_symlink()
                            and re.fullmatch(r"unibase-\d{4}-\d{2}-\d{2}\.sqlite3", p.name))
        for old in candidates[:-2]:
            old.unlink()
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return target
    finally:
        Path(temporary).unlink(missing_ok=True)
