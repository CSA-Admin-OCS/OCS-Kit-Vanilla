#!/usr/bin/env bash
# Install or update ocs-upgrade for this user (ubuntu on cockpit). Safe to re-run.
#   ./install.sh               install everything, including the one-time nginx change
#   ./install.sh --skip-nginx  leave nginx alone
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$HOME/ocs-upgrade"

echo "== unit tests (this server's python)"
python3 -m unittest discover -s "$SRC/tests" -q

echo "== files"
mkdir -p "$DEST"/{bin,state,runs,work} "$HOME/.config/systemd/user" "$HOME/.local/share/cockpit/ocs-upgrade"
install -m 755 "$SRC/bin/ocs-upgrade" "$DEST/bin/ocs-upgrade"
install -m 644 "$SRC/README.md" "$DEST/README.md"
install -m 644 "$SRC"/systemd/* "$HOME/.config/systemd/user/"
install -m 644 "$SRC"/cockpit/* "$HOME/.local/share/cockpit/ocs-upgrade/"

echo "== systemd (user units; linger keeps them running without a login)"
sudo -n loginctl enable-linger "$USER"
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
systemctl --user daemon-reload
systemctl --user enable ocs-upgrade-heal.timer
systemctl --user list-timers --all --no-pager | grep -E 'ocs-upgrade|NEXT' || true

if [ "${1:-}" != "--skip-nginx" ]; then
  echo "== nginx"
  "$DEST/bin/ocs-upgrade" setup-nginx
fi
echo "== installed. Open cockpit -> App upgrades."
