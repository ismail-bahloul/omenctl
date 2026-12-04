#!/bin/sh
# Install omenctl (fan governor) into /usr/local and enable the unit.
set -eu

[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo ./install.sh" >&2; exit 1; }

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

install -Dm755 "$HERE/omenctl.py" /usr/local/bin/omenctl
install -Dm755 "$HERE/omenctl-run.sh" /usr/local/bin/omenctl-run.sh
install -Dm755 "$HERE/omenctl-tui" /usr/local/bin/omenctl-tui
install -Dm644 "$HERE/omenctl.service" /etc/systemd/system/omenctl.service
install -Dm644 "$HERE/omenctl.desktop" /usr/local/share/applications/omenctl.desktop
install -Dm644 "$HERE/icons/hicolor/scalable/apps/omenctl.svg" \
    /usr/local/share/icons/hicolor/scalable/apps/omenctl.svg

systemctl daemon-reload

if systemctl enable --now omenctl.service; then
    echo "omenctl installed: the fan governor now owns the setpoints."
    echo "Stop it with: sudo systemctl stop omenctl   (fans return to the EC)"
else
    systemctl disable --now omenctl.service >/dev/null 2>&1 || true
    echo "omenctl installed, but the fan daemon is not available on this board."
    echo "Power and monitoring still work: sudo omenctl probe / profile ..."
fi
