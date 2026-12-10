#!/bin/sh
# Remove omenctl. The stop path writes 255, so the fans return to the EC.
# PREFIX (default /usr/local) must match the install.
set -eu

PREFIX=${PREFIX:-/usr/local}
case $PREFIX in
    */) PREFIX=${PREFIX%/} ;;
esac

[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo ./uninstall.sh" >&2; exit 1; }

systemctl disable --now omenctl.service omenctl-profile.service \
    omenctl-profile.timer omenctl-watch.service 2>/dev/null || true
rm -f "$PREFIX/bin/omenctl" \
      "$PREFIX/bin/omenctl-run.sh" \
      "$PREFIX/bin/omenctl-tui" \
      "$PREFIX/share/applications/omenctl.desktop" \
      "$PREFIX/share/icons/hicolor/scalable/apps/omenctl.svg" \
      /etc/systemd/system/omenctl.service \
      /etc/systemd/system/omenctl-profile.service \
      /etc/systemd/system/omenctl-profile.timer \
      /etc/systemd/system/omenctl-watch.service \
      "$PREFIX/lib/systemd/system/omenctl.service" \
      "$PREFIX/lib/systemd/system/omenctl-profile.service" \
      "$PREFIX/lib/systemd/system/omenctl-profile.timer" \
      "$PREFIX/lib/systemd/system/omenctl-watch.service"
systemctl daemon-reload

echo "omenctl removed. The fans are on the EC's own curve."
