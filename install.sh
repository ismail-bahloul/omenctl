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

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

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

# omenctl.service and omenctl-run.sh name the binary by its installed path;
# substitute PREFIX into the installed copies (the repo copies keep the
# /usr/local default). This is the only path rewriting, and it lives here so
# packagers (PKGBUILD) just call this script instead of reimplementing it.
sed "s|/usr/local|$PREFIX|g" "$HERE/omenctl-run.sh" \
    > "$DESTDIR$PREFIX/bin/omenctl-run.sh"
chmod 755 "$DESTDIR$PREFIX/bin/omenctl-run.sh"
sed "s|/usr/local|$PREFIX|g" "$HERE/omenctl.service" \
    > "$DESTDIR$UNITDIR/omenctl.service"
chmod 644 "$DESTDIR$UNITDIR/omenctl.service"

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
    echo "omenctl installed, but the fan daemon is not available on this board."
    echo "Power and monitoring still work: sudo omenctl probe / profile ..."
fi
