#!/bin/sh
# Install omenctl (fan governor) and enable the unit.
#
# PREFIX (default /usr/local) is where the binaries, desktop entry and icon
# go. DESTDIR (default empty) stages the tree under another root for
# packaging: no root needed, and systemd is not touched.
set -eu

PREFIX=${PREFIX:-/usr/local}
DESTDIR=${DESTDIR:-}
case $PREFIX in
    */) PREFIX=${PREFIX%/} ;;
esac

# The unit lives in /etc for a /usr/local install (historical), and in
# $PREFIX/lib/systemd/system for a packaged /usr install.
if [ "$PREFIX" = "/usr/local" ]; then
    UNITDIR=/etc/systemd/system
else
    UNITDIR="$PREFIX/lib/systemd/system"
fi

HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)

if [ -z "$DESTDIR" ]; then
    [ "$(id -u)" -eq 0 ] || { echo "run as root: sudo ./install.sh" >&2; exit 1; }
fi

install -dm755 "$DESTDIR$PREFIX/bin" \
    "$DESTDIR$UNITDIR" \
    "$DESTDIR$PREFIX/share/applications" \
    "$DESTDIR$PREFIX/share/icons/hicolor/scalable/apps"

install -Dm755 "$HERE/omenctl.py" "$DESTDIR$PREFIX/bin/omenctl"
install -Dm755 "$HERE/omenctl-tui" "$DESTDIR$PREFIX/bin/omenctl-tui"
install -Dm644 "$HERE/omenctl.desktop" \
    "$DESTDIR$PREFIX/share/applications/omenctl.desktop"
install -Dm644 "$HERE/icons/hicolor/scalable/apps/omenctl.svg" \
    "$DESTDIR$PREFIX/share/icons/hicolor/scalable/apps/omenctl.svg"

# omenctl-run.sh and the units name the binary by its installed path;
# substitute PREFIX into the installed copies (the repo copies keep the
# /usr/local default). This is the only path rewriting, and it lives here so
# packagers (PKGBUILD) just call this script instead of reimplementing it.
sed "s|/usr/local|$PREFIX|g" "$HERE/omenctl-run.sh" \
    > "$DESTDIR$PREFIX/bin/omenctl-run.sh"
chmod 755 "$DESTDIR$PREFIX/bin/omenctl-run.sh"
for unit in omenctl.service omenctl-profile.service omenctl-watch.service \
            omenctl-profile.timer; do
    sed "s|/usr/local|$PREFIX|g" "$HERE/$unit" > "$DESTDIR$UNITDIR/$unit"
    chmod 644 "$DESTDIR$UNITDIR/$unit"
done

if [ -n "$DESTDIR" ]; then
    echo "omenctl staged under $DESTDIR$PREFIX (systemd not touched)."
    exit 0
fi

systemctl daemon-reload

if systemctl enable --now omenctl.service; then
    echo "omenctl installed: the fan governor now owns the setpoints."
    echo "Stop it with: sudo systemctl stop omenctl   (fans return to the EC)"
else
    systemctl disable --now omenctl.service >/dev/null 2>&1 || true
    echo "omenctl installed. Power modes work now: sudo omenctl profile auto"
    echo "The fans of this laptop are not calibrated yet, so they stay with HP's"
    echo "firmware. To see whether omenctl can drive them: sudo omenctl calibrate"
fi

# Power persistence, on every board: re-apply the stored mode at boot and
# every 5 minutes (timer + oneshot service), and the instant the firmware
# drifts the limits (watcher). The watcher unit skips itself where there is
# no platform_profile node.
systemctl enable omenctl-profile.service omenctl-profile.timer \
    omenctl-watch.service >/dev/null 2>&1 || true
systemctl start omenctl-profile.service omenctl-profile.timer \
    omenctl-watch.service >/dev/null 2>&1 || true
