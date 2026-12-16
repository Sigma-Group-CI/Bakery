#!/usr/bin/env bash
# <summary>
# Per user install of Bakery: a launcher in ~/.local/bin, a menu entry and
# the icon. Needs no root. Reports the distro packages that are missing and
# prints the one apt line for them.
# </summary>
# <remarks>
# The launcher is a small wrapper written into ~/.local/bin rather than a
# symlink into this folder, because a synced project folder can lose its
# executable bits and a symlink to a non executable file breaks the menu entry.
# Re-run after moving the project folder; the wrapper carries the path.
# </remarks>
set -euo pipefail

dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bin="$HOME/.local/bin"
apps="$HOME/.local/share/applications"
icons="$HOME/.local/share/icons/hicolor"

missing=""
python3 -c "import PyQt6.QtWidgets" 2>/dev/null || missing="$missing python3-pyqt6"
python3 -c "import pymssql" 2>/dev/null || missing="$missing python3-pymssql"
if [ -n "$missing" ]; then
    echo "Missing packages. Install them with:"
    echo "    sudo apt install$missing"
fi
command -v docker >/dev/null || echo "Note: docker is not on the PATH; restoring a local .bak into a container needs it."

mkdir -p "$bin" "$apps"
cat > "$bin/bakery.tmp" <<WRAP
#!/bin/sh
# Launcher for Bakery, written by install.sh. Re-run install.sh if the project folder moves.
PYTHONPATH="$dir\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m bakery_app "\$@"
WRAP
chmod 755 "$bin/bakery.tmp"
mv -f "$bin/bakery.tmp" "$bin/bakery"

for size in 16 24 32 48 64 128 256; do
    if [ -f "$dir/icons/bakery-$size.png" ]; then
        mkdir -p "$icons/${size}x${size}/apps"
        cp -f "$dir/icons/bakery-$size.png" "$icons/${size}x${size}/apps/bakery.png"
    fi
done
if [ -f "$dir/icons/bakery.svg" ]; then
    mkdir -p "$icons/scalable/apps"
    cp -f "$dir/icons/bakery.svg" "$icons/scalable/apps/bakery.svg"
fi
sed "s|^Exec=.*|Exec=\"$bin/bakery\"|" "$dir/bakery.desktop" > "$apps/bakery.desktop"
command -v update-desktop-database >/dev/null && update-desktop-database "$apps" 2>/dev/null || true
command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -q -t "$icons" 2>/dev/null || true

echo "Installed. Launch 'Bakery' from your app menu or run: $bin/bakery"
case ":$PATH:" in *":$bin:"*) ;; *) echo "Note: $bin is not on your PATH." ;; esac
