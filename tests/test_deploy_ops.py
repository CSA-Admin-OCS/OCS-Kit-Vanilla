"""deploy/backup.py and deploy/health.py: live SQLite snapshots, retention, the restore drill, health alerts."""
import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"


def load(name):
    spec = importlib.util.spec_from_file_location("deploy_" + name, DEPLOY / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backup = load("backup")
health = load("health")


def make_stack(root):
    """A deploy folder as setup.py leaves it, with a live WAL database and an upload."""
    (root / ".env").write_text("COMPOSE_PROJECT_NAME=testkit\nFLASK_HOST_PORT=1\nSPRING_HOST_PORT=1\n")
    for name in ("flask.env", "spring.env", "CREDENTIALS.txt"):
        (root / name).write_text("SECRET=x\n")
    db = root / "data/spring/volumes/sqlite.db"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE person (uid TEXT)")
    con.executemany("INSERT INTO person VALUES (?)", [("admin",), ("teacher",)])
    con.commit()
    upload = root / "data/flask/instance/uploads/admin/pic.png"
    upload.parent.mkdir(parents=True)
    upload.write_bytes(b"png")
    return con  # left open, so the -wal file exists like on a running server


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.con = make_stack(self.root)
        self.addCleanup(self.con.close)
        patcher = mock.patch.object(backup, "HERE", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_backup(self, *argv):
        with mock.patch("builtins.print"):
            self.assertEqual(backup.main(list(argv)), 0)
        return sorted((self.root / "backups").glob("testkit-*.tgz"), key=lambda p: p.stat().st_mtime)

    def test_archive_holds_a_consistent_snapshot_and_the_secrets(self):
        self.con.execute("INSERT INTO person VALUES ('student')")
        self.con.commit()  # still only in the WAL, not the main file
        archive = self.run_backup()[-1]
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.root / "backups").stat().st_mode), 0o700)
        with tarfile.open(archive) as tar:
            names = tar.getnames()
            self.assertIn("data/flask/instance/uploads/admin/pic.png", names)
            for name in (".env", "flask.env", "spring.env", "CREDENTIALS.txt"):
                self.assertIn(name, names)
            self.assertFalse([n for n in names if n.endswith(("-wal", "-shm"))])
            out = self.root / "x"
            tar.extract("data/spring/volumes/sqlite.db", out, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
        rows = sqlite3.connect(out / "data/spring/volumes/sqlite.db").execute("SELECT count(*) FROM person").fetchone()[0]
        self.assertEqual(rows, 3)

    def test_a_bad_database_file_does_not_stop_the_backup(self):
        bad = self.root / "data/flask/instance/uploads/admin/evil.db"
        bad.write_bytes(backup.SQLITE_MAGIC + b"\x00" * 200)
        with mock.patch("builtins.print"):
            self.assertEqual(backup.main([]), 2)
        archive = next((self.root / "backups").glob("testkit-*.tgz"))
        with tarfile.open(archive) as tar:
            names = tar.getnames()
        self.assertIn("data/flask/instance/uploads/admin/evil.db", names)
        self.assertIn("data/spring/volumes/sqlite.db", names)

    def test_keeps_only_the_newest(self):
        for _ in range(4):
            archives = self.run_backup("--keep", "2")
        self.assertEqual(len(archives), 2)

    def test_verify_passes_a_good_archive_and_fails_a_broken_one(self):
        archive = self.run_backup()[-1]
        with mock.patch("builtins.print"):
            self.assertEqual(backup.main(["--verify", str(archive)]), 0)
        broken = self.root / "broken.tgz"
        with tarfile.open(broken, "w:gz") as tar:
            tar.add(self.root / ".env", arcname=".env")
        with mock.patch("builtins.print"):
            self.assertEqual(backup.main(["--verify", str(broken)]), 1)

    def test_s3_copy_uses_the_aws_cli(self):
        with mock.patch.object(backup.shutil, "which", return_value="/usr/bin/aws"), \
                mock.patch.object(backup.subprocess, "run") as run:
            archive = self.run_backup("--s3", "s3://bucket/kit/")[-1]
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[:3], ["aws", "s3", "cp"])
        self.assertEqual(cmd[4], "s3://bucket/kit/" + archive.name)


class KitHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"kit": "education"}).encode()
        self.send_response(200 if self.path == "/api/kit" else 404)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.server = HTTPServer(("127.0.0.1", 0), KitHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        port = self.server.server_address[1]
        (self.root / ".env").write_text("COMPOSE_PROJECT_NAME=testkit\nFLASK_HOST_PORT=%d\nSPRING_HOST_PORT=%d\n" % (port, port))
        (self.root / "backups").mkdir()
        (self.root / "backups/testkit-20261214T031700Z.tgz").write_bytes(b"x")
        healthy = {name: ("running", "healthy") for name in health.SERVICES}
        p = mock.patch.object(health, "compose_ps", return_value=healthy)
        self.ps = p.start()
        self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"OCS_ALERT_WEBHOOK": "https://hooks.example/abc"})
        env.start()
        self.addCleanup(env.stop)

    def run_health(self, *argv):
        with mock.patch("builtins.print"), mock.patch.object(health, "notify") as notify:
            code = health.main(["--min-free-gb", "0"] + list(argv), here=self.root)
        return code, notify

    def test_healthy_stack_passes_without_alerting(self):
        code, notify = self.run_health()
        self.assertEqual(code, 0)
        notify.assert_not_called()

    def test_alerts_once_when_it_breaks_and_once_when_it_recovers(self):
        self.ps.return_value = dict(self.ps.return_value, spring=("running", "unhealthy"))
        code, notify = self.run_health()
        self.assertEqual(code, 1)
        self.assertIn("container spring", notify.call_args[0][1])
        code, notify = self.run_health()
        self.assertEqual(code, 1)
        notify.assert_not_called()
        self.ps.return_value = dict(self.ps.return_value, spring=("running", "healthy"))
        code, notify = self.run_health()
        self.assertEqual(code, 0)
        self.assertIn("all checks pass again", notify.call_args[0][1])

    def test_backend_down_fails(self):
        self.server.shutdown()
        self.server.server_close()
        code, _ = self.run_health()
        self.assertEqual(code, 1)

    def test_missing_or_stale_backup_fails(self):
        old = self.root / "backups/testkit-20261214T031700Z.tgz"
        os.utime(old, (0, 0))
        self.assertEqual(self.run_health()[0], 1)
        self.assertEqual(self.run_health("--no-backup-check")[0], 0)


if __name__ == "__main__":
    unittest.main()
