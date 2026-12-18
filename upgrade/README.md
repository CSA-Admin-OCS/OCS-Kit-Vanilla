# ocs-upgrade

One-button, self-testing, zero-downtime upgrades of **spring** and **flask** on cockpit.

This is the Open Coding Society production edition: the app definitions at the top of
`bin/ocs-upgrade` (`APPS`, `UPSTREAMS`) name cockpit's checkouts, ports and containers. The kit
installer does not set it up yet. Installed copies on cockpit live in `~/ocs-upgrade/`; update them
from this folder with `./install.sh --skip-nginx`.

## Use it

Open **cockpit.opencodingsociety.com → App upgrades**.

| Button | What it does | Touches production? |
|---|---|---|
| **Upgrade now** | Backs up, builds, rehearses on a copy, swaps each app with no downtime, verifies, and rolls back automatically on any failure | yes |
| **Rehearse only** | Backs up, builds, boots the new code on a copy of the data with no internet access, and runs every check | no |
| **Check for updates** | `git fetch`, then shows the new commits | no |
| **Nightly automatic upgrade** | Runs the same upgrade at 4:15 AM when there are new commits. It never retries commits that already failed | yes |
| **Roll back last upgrade…** | Puts back the previous images with no downtime. You can also restore the databases from the pre-upgrade backup | yes |

Jobs run as systemd user units, so closing the page or losing the connection doesn't stop them.

From a terminal:

```bash
systemctl --user start ocs-upgrade@deploy      # or rehearse / redeploy / rollback / rollback-db / heal
journalctl --user -fu ocs-upgrade@deploy        # follow it
~/ocs-upgrade/bin/ocs-upgrade status | jq .     # state as JSON
```

## What a deploy does

1. **Preflight.** It needs at least 6 GB of free disk, swap on, and 1.5 GB of memory plus swap free. nginx must use the managed upstreams, both apps must answer, and the spare ports must be free. Each checkout must be on its branch with no local commits, and no file edited by hand may also change upstream. If anything fails here, the deploy stops before changing anything.
2. **Backups** go to `~/upgrade_backups/<run>/`:
   - spring: an online SQLite backup (WAL-safe, made self-contained, then checked with `integrity_check`).
   - flask: a `mysqldump`, checked for completion and for every table.
3. **Build.** Candidate images are built under the `:ocs-candidate` tag from a clean clone at the target commit. Local edits and untracked files are included, the same as a `git pull` would give. The spring build runs its unit tests. If production stops answering for 90 s during a build, the build is cancelled.
4. **Rehearsal.** Each candidate boots on an internal Docker network with no internet, so it can't send email, AI calls or push notifications.
   - spring: runs against a copy of the backup.
   - flask: runs against a scratch `mysql:8.4` loaded from the dump. Loading the dump also proves the backup restores with the same tables and row counts.
   - Checks: the app starts and answers; there are no fatal startup errors; every table, column and row survives; nobody loses roles and admins remain (spring).
   - flask's `db_upgrade.py --check`: new tables and nullable columns are applied automatically. `NOT NULL` columns, `CANNOT ADD` and "Rebuild needed" stop the run for a person to decide.
5. **Cutover, one app at a time:**
   1. Take a fresh backup.
   2. Tag the running image `:ocs-previous`.
   3. flask only: apply the schema change.
   4. Start a **bridge** container on the new image (ports 18585/18589/18587) and wait until it's healthy.
   5. Point nginx at the bridge with a graceful reload.
   6. Recreate the live container on the new image and wait until it's healthy.
   7. Point nginx back at the live container and remove the bridge.
   8. Fast-forward the checkout.
6. **Verify for 45 s:** HTTP locally and on the public URL, no container restarts, no fatal log lines, and the database compared with the cutover backup. For flask, `db_upgrade.py --check` must also be clean.
7. **Any failure after step 5 rolls that app back automatically.** The previous image comes back through the same bridge swap, and the database is restored from the cutover backup.

## Files

| Path | What |
|---|---|
| `~/ocs-upgrade/bin/ocs-upgrade` | the tool (Python 3 standard library only) |
| `~/ocs-upgrade/state/` | `status.json` (current/last run), `history.jsonl`, `last_deploy.json`, `nginx.json` |
| `~/ocs-upgrade/runs/<run>/` | `run.log`, build logs, rehearsal logs, schema reports |
| `~/upgrade_backups/<run>/` | database backups (the last 10 runs are kept) |
| `/etc/nginx/conf.d/ocs-upstreams.conf` | upstreams `ocs_spring`, `ocs_spring_chat`, `ocs_flask` (generated) |
| `~/ocs-upgrade/nginx-backup/` | nginx site files from before `setup-nginx` (`ocs-upgrade setup-nginx --undo`) |
| `~/.config/systemd/user/ocs-upgrade@.service`, `*-auto.timer`, `*-heal.timer` | jobs, nightly run, and a heal after reboot |
| `~/.local/share/cockpit/ocs-upgrade/` | the cockpit page |

## When it stops for a decision

| Message | What to do |
|---|---|
| *files edited by hand on the server are also changed upstream* | commit or discard those edits (`git -C ~/open/<app> diff`) |
| *detached HEAD* / *not on branch* | someone pinned the app by hand. Find out why, then `git checkout master` (spring) or `git checkout main` (flask) |
| *new NOT NULL column(s) need a decision* | decide what existing rows should get, then run `db_upgrade.py --fill table.column=value` by hand (see the flask runbook) |
| *table X lost N rows during the rehearsal* | read the migration. If the loss is intended: `~/ocs-upgrade/bin/ocs-upgrade run deploy --allow-row-loss X` |
| *build failed* | the run log shows the failing tests or compile errors. Fix them upstream |

## Install / update

```bash
rsync -a ocs-upgrade/ cockpit:ocs-upgrade-src/ && ssh cockpit 'ocs-upgrade-src/install.sh'
```

`install.sh` runs the unit tests and installs the files, units and cockpit page. It enables linger for the user and makes the one-time nginx change: `proxy_pass` lines for 8585/8587/8589 move to the managed upstreams. Before that change it backs up the site files and runs `nginx -t`, and it reverts automatically on any error.
