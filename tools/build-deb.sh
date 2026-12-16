#!/usr/bin/env bash
# <summary>
# Builds the Debian package from a Dist stage that build-zip.sh has already
# version stamped and checked:
#
#     bash tools/build-deb.sh <stage> <version> <output folder>
#
# Writes bakery_<version>_all.deb.
# </summary>
# <param name="1">The stage: bakery_app, icons, bakery.desktop and LICENSE.</param>
# <param name="2">The version, which must match the stamp in the stage.</param>
# <param name="3">The folder to write the package to.</param>
# <remarks>
# The app normally keeps bakery.json beside itself, which a packaged copy
# cannot do: its folder belongs to root and is shared by every user. The
# packaged launcher therefore sets BAKERY_FILE to the user's config folder.
# The package has no maintainer scripts: nothing is started, no setting is
# touched, and removing it leaves the user's connections alone.
# The path /usr/lib/bakery/bakery_app is also in bakery_app/updaterules.py, as
# PACKAGE_DIR. It is how an installed copy knows it can update itself, so the
# two must move together; this script stops if they disagree.
# The SVG icon plugin was part of libqt6svg6 before Qt 6.7 and is a package of
# its own since, so the dependency names both, newest first.
# </remarks>
set -euo pipefail

# <summary>Print an error and stop.</summary>
die() { echo "ERROR: $*" >&2; exit 1; }

[ $# -eq 3 ] || { echo "usage: $0 <stage> <version> <output folder>" >&2; exit 2; }
stage="$(cd "$1" && pwd)"; version="$2"; out="$(cd "$3" && pwd)"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "not a version: $version"
grep -qxF "__version__ = \"$version\"" "$stage/bakery_app/__init__.py" || die "the stage is not stamped $version"
grep -qxF 'PACKAGE_DIR = "/usr/lib/bakery/bakery_app"' "$stage/bakery_app/updaterules.py" \
    || die "PACKAGE_DIR in updaterules.py is not where this package puts the app"
for tool in dpkg-deb rsync; do
    command -v "$tool" >/dev/null || die "$tool not found: sudo apt install ${tool/dpkg-deb/dpkg}"
done

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
tree="$work/bakery"
lib="$tree/usr/lib/bakery"
doc="$tree/usr/share/doc/bakery"
hicolor="$tree/usr/share/icons/hicolor"
mkdir -p "$lib" "$doc" "$tree/usr/bin" "$tree/usr/share/applications" "$tree/DEBIAN"

# The app, with icons/ beside the package because that is where gui.py looks.
rsync -a --exclude='__pycache__/' "$stage/bakery_app" "$stage/icons" "$lib/"
install -D -m 644 "$stage/icons/bakery.svg" "$hicolor/scalable/apps/bakery.svg"
for png in "$stage"/icons/bakery-*.png; do
    size="${png##*-}"; size="${size%.png}"
    install -D -m 644 "$png" "$hicolor/${size}x${size}/apps/bakery.png"
done
# The comment lines in the source entry are about install.sh, so they are dropped.
grep -v '^#' "$stage/bakery.desktop" > "$tree/usr/share/applications/bakery.desktop"

cat > "$tree/usr/bin/bakery" <<'SH'
#!/bin/sh
# <summary>Starts the packaged Bakery, with its settings and connections in the user's config folder.</summary>
# <remarks>-I keeps Python from loading modules from the current folder, the user's own
# packages or anything named in the environment, which could otherwise stand in for the
# ones this was installed with.</remarks>
BAKERY_FILE="${BAKERY_FILE:-${XDG_CONFIG_HOME:-$HOME/.config}/bakery/bakery.json}"
export BAKERY_FILE
exec /usr/bin/python3 -I -c '
import sys
sys.argv[0] = "bakery"
sys.path.insert(0, "/usr/lib/bakery")
from bakery_app.gui import main
sys.exit(main())' "$@"
SH

cat > "$doc/copyright" <<'TXT'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: Bakery
Source: https://github.com/Sigma-Group-CI/Bakery

Files: *
Copyright: 2026 Rob Ford
License: GPL-3+
 Bakery is free software: you can redistribute it and/or modify it under the
 terms of the GNU General Public License as published by the Free Software
 Foundation, either version 3 of the License, or (at your option) any later
 version.
 .
 It is distributed in the hope that it will be useful, but WITHOUT ANY
 WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR
 A PARTICULAR PURPOSE.
 .
 On Debian systems the full text is in /usr/share/common-licenses/GPL-3.
TXT

# Modes are set here rather than trusted: a synced folder can change them.
find "$tree" -type d -exec chmod 755 {} +
find "$tree" -type f -exec chmod 644 {} +
chmod 755 "$tree/usr/bin/bakery"

cat > "$tree/DEBIAN/control" <<CTL
Package: bakery
Version: $version
Architecture: all
Maintainer: c0def0rc0ffee <c0def0rc0ffee@users.noreply.github.com>
Installed-Size: $(du -sk --apparent-size "$tree/usr" | cut -f1)
Section: database
Priority: optional
Homepage: https://github.com/Sigma-Group-CI/Bakery
Depends: python3 (>= 3.10), python3-pyqt6, python3-pymssql, qt6-svg-plugins | libqt6svg6
Recommends: pkexec
Suggests: docker.io
Description: desktop client for SQL Server
 Connects to SQL Server, runs T-SQL, pages through tables, builds queries on a
 diagram and restores a database from a .bak file. When the server runs in a
 Docker container it copies the backup in first.
CTL
chmod 644 "$tree/DEBIAN/control"
( cd "$tree" && find usr -type f -print0 | LC_ALL=C sort -z | xargs -0 md5sum > DEBIAN/md5sums )
chmod 644 "$tree/DEBIAN/md5sums"
if command -v desktop-file-validate >/dev/null; then
    desktop-file-validate "$tree/usr/share/applications/bakery.desktop" || die "the menu entry is not valid"
fi
dpkg-deb --root-owner-group --build "$tree" "$out/bakery_${version}_all.deb" >/dev/null
echo "Built: bakery_${version}_all.deb"
