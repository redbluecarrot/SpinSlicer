#!/usr/bin/env bash
# Run after pip on the Ubuntu CI and release runners. Qt's generic cursor
# warning also appears when another XCB library is missing.
set -euo pipefail

plugin="$(python -c 'from pathlib import Path; import PyQt6; print(Path(PyQt6.__file__).parent / "Qt6/plugins/platforms/libqxcb.so")')"
echo "Unresolved Qt X11 dependencies on the runner before installation:"
ldd "$plugin" | grep 'not found' | sort -u || true

sudo apt-get update
sudo apt-get install -y --no-install-recommends \
    libegl1 libgl1 libgl1-mesa-dri xvfb xauth \
    libxkbcommon-x11-0 libxkbcommon0 libdbus-1-3 libglib2.0-0 \
    libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 \
    libx11-xcb1 libxcb-randr0 libxcb-shape0 libxcb-shm0 libxcb-sync1 libxcb-xfixes0 libxcb-render0

dependencies="$(ldd "$plugin")"
if grep -F 'not found' <<< "$dependencies"; then
    echo "::error::Qt cannot load its X11 platform plugin"
    exit 1
fi
