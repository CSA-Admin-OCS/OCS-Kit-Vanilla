#!/usr/bin/env python3
"""Check the running stack, and alert a chat webhook when its health changes.

    ./health.py              containers, both backends' /api/kit, disk space, age of the last backup
    ./health.py --public     also the public https hostnames and how long their certificates have left

It prints one line per check and exits 1 if any fails. With a webhook (Discord or Slack incoming
webhook URL) in the environment variable OCS_ALERT_WEBHOOK or in the file ./alert-webhook (mode 600),
it posts only when the result changes: once when something breaks, once when it recovers.

Every 5 minutes (crontab -e, as the deploy user):
    */5 * * * * cd ~/ocs-kit-deploy && ./health.py --public > /dev/null 2>&1

Standard library only.
"""
import argparse
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVICES = ("flask", "socket", "flask_runner", "spring", "spring_runner")
STATE_FILE = ".health-state"


def read_env(path):
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                out[k.strip()] = v.strip().strip("'\"")
    return out


def compose_ps(here):
    """Service name -> (state, health) from `docker compose ps`."""
    result = subprocess.run(["docker", "compose", "ps", "--all", "--format", "json"], cwd=here,
                            capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "docker compose ps failed")
    text = result.stdout.strip()
    rows = json.loads(text) if text.startswith("[") else [json.loads(l) for l in text.splitlines() if l.strip()]
    return {r.get("Service"): (r.get("State", ""), r.get("Health", "")) for r in rows}


def check_containers(here):
    try:
        ps = compose_ps(here)
    except Exception as e:  # docker missing, daemon down, timeout
        return [("containers", False, str(e))]
    out = []
    for name in SERVICES:
        state, health = ps.get(name, ("missing", ""))
        ok = state == "running" and health in ("", "healthy")
        out.append(("container " + name, ok, state + (" (%s)" % health if health else "")))
    return out


def get_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "ocs-kit-health"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode() or "null")


def check_url(label, url):
    try:
        status, body = get_json(url)
        kit = body.get("kit") if isinstance(body, dict) else None
        return (label, status == 200, "%s %s" % (status, "kit " + str(kit) if kit else ""))
    except Exception as e:
        return (label, False, "%s: %s" % (url, e))


def cert_days_left(host, port=443, timeout=10):
    ctx = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as tls:
            not_after = tls.getpeercert()["notAfter"]
    expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), tz=timezone.utc)
    return (expires - datetime.now(timezone.utc)).days


def check_cert(host, min_days):
    try:
        days = cert_days_left(host)
        return ("certificate " + host, days >= min_days, "%d days left" % days)
    except Exception as e:
        return ("certificate " + host, False, str(e))


def check_disk(here, min_free_gb):
    usage = shutil.disk_usage(here)
    free_gb = usage.free / 1e9
    return ("disk", free_gb >= min_free_gb, "%.1f GB free of %.0f GB" % (free_gb, usage.total / 1e9))


def check_backup(here, max_age_hours):
    project = read_env(here / ".env").get("COMPOSE_PROJECT_NAME") or "ocs-kit"
    archives = sorted((here / "backups").glob("%s-*.tgz" % project), key=lambda p: p.stat().st_mtime)
    if not archives:
        return ("backup", False, "no backup yet: run ./backup.py and add it to cron")
    age = (time.time() - archives[-1].stat().st_mtime) / 3600
    return ("backup", age <= max_age_hours, "newest %s, %.0f h old" % (archives[-1].name, age))


def run_checks(here, args):
    env = read_env(here / ".env")
    results = check_containers(here)
    for name, var, default in (("flask", "FLASK_HOST_PORT", 8587), ("spring", "SPRING_HOST_PORT", 8585)):
        port = env.get(var) or default
        results.append(check_url(name + " local", "http://127.0.0.1:%s/api/kit" % port))
    domain = env.get("OCS_DOMAIN", "")
    if args.public:
        if not domain or domain == "example.org":
            results.append(("public", False, "OCS_DOMAIN in .env is not set to your domain"))
        else:
            prefix = env.get("OCS_HOST_PREFIX", "")
            for name in ("flask", "spring"):
                host = "%s%s.%s" % (prefix, name, domain)
                results.append(check_url(name + " public", "https://%s/api/kit" % host))
                results.append(check_cert(host, args.cert_days))
    results.append(check_disk(here, args.min_free_gb))
    if not args.no_backup_check:
        results.append(check_backup(here, args.backup_max_age))
    return results


def webhook_url(here):
    url = os.environ.get("OCS_ALERT_WEBHOOK", "").strip()
    path = here / "alert-webhook"
    if not url and path.is_file():
        url = path.read_text().strip()
    return url


def notify(url, text):
    data = json.dumps({"content": text[:1900], "text": text}).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "ocs-kit-health"})
    with urllib.request.urlopen(req, timeout=10):
        pass


def main(argv=None, here=None):
    here = Path(here or HERE)
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--public", action="store_true", help="also check public hostnames and certificates")
    ap.add_argument("--cert-days", type=int, default=14, help="fail when a certificate has fewer days left (14)")
    ap.add_argument("--min-free-gb", type=float, default=2.0, help="fail below this much free disk (2 GB)")
    ap.add_argument("--backup-max-age", type=float, default=26, help="fail when the newest backup is older, in hours (26)")
    ap.add_argument("--no-backup-check", action="store_true", help="skip the backup age check")
    args = ap.parse_args(argv)

    results = run_checks(here, args)
    failing = [r for r in results if not r[1]]
    for label, ok, detail in results:
        print("%-4s %-28s %s" % ("ok" if ok else "FAIL", label, detail))

    project = read_env(here / ".env").get("COMPOSE_PROJECT_NAME") or "ocs-kit"
    state = "ok" if not failing else "fail:" + ",".join(sorted(r[0] for r in failing))
    state_path = here / STATE_FILE
    previous = state_path.read_text().strip() if state_path.exists() else "ok"
    url = webhook_url(here)
    if state != previous and url:
        if failing:
            text = "%s on %s: %d check%s failing\n%s" % (
                project, socket.gethostname(), len(failing), "" if len(failing) == 1 else "s",
                "\n".join("- %s: %s" % (l, d) for l, _, d in failing))
        else:
            text = "%s on %s: all checks pass again" % (project, socket.gethostname())
        try:
            notify(url, text)
        except Exception as e:
            print("health: could not post the alert: %s" % e, file=sys.stderr)
            return 1  # keep the old state so the next run tries again
    state_path.write_text(state + "\n")
    return 1 if failing else 0


if __name__ == "__main__":
    sys.exit(main())
