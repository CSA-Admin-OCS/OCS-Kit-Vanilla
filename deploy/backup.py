#!/usr/bin/env python3
"""Back up this stack while it runs: every SQLite database (an online snapshot, safe with WAL),
the rest of ./data (uploads), and the generated env files and credentials.

    ./backup.py                                   write backups/<project>-<time>.tgz, keep the newest 14
    ./backup.py --keep 30                         keep 30 instead
    ./backup.py --s3 s3://my-bucket/ocs-kit       also copy the archive off the server (needs the aws CLI)
    ./backup.py --verify backups/<archive>.tgz    restore drill: unpack to a temp folder and check it

Nightly at 03:17 (crontab -e, as the deploy user):
    17 3 * * * cd ~/ocs-kit-deploy && ./backup.py --s3 s3://my-bucket/ocs-kit >> backups/backup.log 2>&1

Archives hold passwords and password hashes: they are written mode 600 in a mode 700 folder.
A database outside ./data, such as MySQL on RDS, is not in the archive: use its own snapshots.
A file that looks like a database but cannot be snapshotted is archived as-is, with a warning and exit 2.
Standard library only.
"""
import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SECRET_FILES = (".env", "flask.env", "spring.env", "CREDENTIALS.txt")
SQLITE_MAGIC = b"SQLite format 3\x00"
SIDECARS = ("-wal", "-shm", "-journal")


def fail(msg):
    sys.exit("backup: " + msg)


def read_env(path):
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                out[k.strip()] = v.strip().strip("'\"")
    return out


def is_sqlite(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def sidecar_of(path):
    """The database a -wal, -shm or -journal file belongs to, or None."""
    for suffix in SIDECARS:
        if path.name.endswith(suffix):
            return path.with_name(path.name[: -len(suffix)])
    return None


def snapshot(src, dst):
    """Copy a live SQLite database with the online backup API and check the copy.
    Returns None, or why it could not, so one bad file never stops the whole backup."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        source = sqlite3.connect(src, timeout=30)
        target = sqlite3.connect(dst)
        try:
            source.backup(target)
            result = target.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            target.close()
            source.close()
    except sqlite3.Error as e:
        return str(e)
    return None if result == "ok" else "integrity_check: " + result


def create(here, keep, s3):
    data = here / "data"
    if not data.is_dir():
        fail("no ./data folder in %s: run this from the deploy folder" % here)
    project = read_env(here / ".env").get("COMPOSE_PROJECT_NAME") or "ocs-kit"
    out = here / "backups"
    out.mkdir(mode=0o700, exist_ok=True)
    os.chmod(out, 0o700)

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    archive = out / ("%s-%s.tgz" % (project, stamp))
    n = 1
    while archive.exists():
        archive = out / ("%s-%s-%d.tgz" % (project, stamp, n))
        n += 1

    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=out))
    partial = archive.with_name(archive.name + ".partial")
    databases, snapshotted, warnings = [], set(), []
    try:
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
            for path in sorted(p for p in data.rglob("*") if p.is_file() and not p.is_symlink()):
                rel = path.relative_to(here)
                if sidecar_of(path) in snapshotted:
                    continue  # folded into that database's snapshot
                if is_sqlite(path):
                    copy = staging / rel
                    problem = snapshot(path, copy)
                    if problem is None:
                        tar.add(copy, arcname=str(rel))
                        databases.append(str(rel))
                        snapshotted.add(path)
                        continue
                    # Keep the raw file (and its -wal, which follows) rather than lose the whole backup
                    warnings.append("%s: no snapshot (%s); archived the raw file" % (rel, problem))
                tar.add(path, arcname=str(rel))
            for name in SECRET_FILES:
                if (here / name).is_file():
                    tar.add(here / name, arcname=name)
        os.replace(partial, archive)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if partial.exists():
            partial.unlink()

    size = archive.stat().st_size
    print("backup: %s (%.1f MB, %d database%s: %s)" % (
        archive, size / 1e6, len(databases), "" if len(databases) == 1 else "s", ", ".join(databases) or "none"))
    for warning in warnings:
        print("backup: WARNING " + warning, file=sys.stderr)

    if s3:
        if not shutil.which("aws"):
            fail("--s3 needs the aws CLI; the archive is kept at %s" % archive)
        dest = s3.rstrip("/") + "/" + archive.name
        subprocess.run(["aws", "s3", "cp", str(archive), dest, "--only-show-errors"], check=True)
        print("backup: copied to %s" % dest)

    prune(out, project, keep)
    return archive, warnings


def prune(out, project, keep):
    archives = sorted(out.glob("%s-*.tgz" % project), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in archives[keep:]:
        old.unlink()
        print("backup: removed old %s" % old.name)


def verify(archive):
    """Unpack into a temp folder and check every database and the secret files: a restore drill."""
    archive = Path(archive)
    if not archive.is_file():
        fail("no such archive: %s" % archive)
    problems, databases = [], 0
    with tempfile.TemporaryDirectory(prefix="ocs-kit-verify-") as tmp:
        with tarfile.open(archive, "r:gz") as tar:
            kwargs = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
            tar.extractall(tmp, **kwargs)
        root = Path(tmp)
        for path in root.rglob("*"):
            if path.is_file() and is_sqlite(path):
                databases += 1
                con = sqlite3.connect(path)
                try:
                    result = con.execute("PRAGMA integrity_check").fetchone()[0]
                    tables = con.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
                finally:
                    con.close()
                if result != "ok":
                    problems.append("%s: integrity_check %s" % (path.relative_to(root), result))
                elif tables == 0:
                    problems.append("%s: no tables" % path.relative_to(root))
        for name in (".env", "flask.env", "spring.env"):
            if not (root / name).is_file():
                problems.append("missing %s" % name)
        if not (root / "data").is_dir():
            problems.append("missing data/")
    if problems:
        print("verify: %s FAILED\n  %s" % (archive, "\n  ".join(problems)))
        return 1
    print("verify: %s ok (%d database%s pass integrity_check)" % (archive, databases, "" if databases == 1 else "s"))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--keep", type=int, default=14, help="archives to keep (default 14)")
    ap.add_argument("--s3", metavar="S3_URL", help="also copy the archive here, e.g. s3://bucket/prefix")
    ap.add_argument("--verify", metavar="ARCHIVE", help="check an archive instead of making one")
    args = ap.parse_args(argv)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        fail("run as the deploy user, not root")
    if args.verify:
        return verify(args.verify)
    if args.keep < 1:
        fail("--keep must be at least 1")
    _archive, warnings = create(HERE, args.keep, args.s3)
    return 2 if warnings else 0


if __name__ == "__main__":
    sys.exit(main())
