#!/usr/bin/env bash
# <summary>
# The publish scan: refuses a tree that carries a personal identifier from
# the machine level denylist, a real IP address, or a home path. build-zip.sh
# runs it against both staged trees before anything is zipped; it is also the
# grep gate to run by hand before a commit:
#
#     bash tools/publish-scan.sh <dir> [<dir>...]
#
# Exit 0 clean, 1 on any hit, 2 when the scan could not run.
# </summary>
# <remarks>
# The denylist is ~/.config/github/publish-denylist (override with
# PUBLISH_DENYLIST), one term per line, # comments and blank lines ignored.
# A missing or empty denylist is a hard stop, never a pass: the scan cannot
# call a tree clean against terms it never saw. command grep is used
# throughout so no alias or wrapper changes what the scan sees.
#
# Hits are reported as path and line number only. The matched text is
# deliberately not printed, because this output lands in build logs and in
# chat, which is exactly where the terms must not appear.
#
# Every dotted quad is treated as a real address except loopback, 0.0.0.0,
# the 123.123.123.x placeholder and the RFC 5737 documentation ranges.
# Private and CGNAT ranges are real: they name a network. A quad with an
# octet above 255 is a version number, not an address, and is ignored.
#
# .git and __pycache__ are skipped, and a working tree scan also skips every
# name in the repo's .git/info/exclude, so it sees what a stage would. Those
# names are never written in here, because this script is tracked.
# Binary files are skipped by grep -I.
# </remarks>
set -uo pipefail

denylist="${PUBLISH_DENYLIST:-$HOME/.config/github/publish-denylist}"
[ $# -ge 1 ] || { echo "usage: $0 <dir> [<dir>...]" >&2; exit 2; }
[ -r "$denylist" ] || { echo "ERROR: denylist missing or unreadable: $denylist. Refusing to scan." >&2; exit 2; }

terms="$(mktemp)"
trap 'rm -f "$terms"' EXIT
command grep -v '^[[:space:]]*#' "$denylist" | command grep -v '^[[:space:]]*$' > "$terms"
term_count="$(wc -l < "$terms")"
[ "$term_count" -gt 0 ] || { echo "ERROR: denylist has no terms: $denylist. Refusing to scan." >&2; exit 2; }

skip=( --exclude-dir=.git --exclude-dir=__pycache__ )
# Allowed quads: loopback, unspecified, the house placeholder, RFC 5737.
allowed='^(127\\.|0\\.0\\.0\\.0$|123\\.123\\.123\\.|192\\.0\\.2\\.|198\\.51\\.100\\.|203\\.0\\.113\\.)'

hits=0
report() {
    # <summary>Print one group of hits (path:line per line) under a heading and count them.</summary>
    local heading="$1" lines="$2" n
    [ -n "$lines" ] || return 0
    n="$(printf '%s\n' "$lines" | wc -l)"
    echo "  $heading ($n):"
    printf '%s\n' "$lines" | sed 's/^/    /'
    hits=$(( hits + n ))
}

for dir in "$@"; do
    [ -d "$dir" ] || { echo "ERROR: not a folder: $dir" >&2; exit 2; }
    echo "publish scan: $dir"
    # A working tree's .git/info/exclude names the local only files that the
    # build keeps out of every stage; skip them here too so the by hand scan
    # and the build's scan agree. Staged trees have no .git and skip nothing.
    skip_here=( "${skip[@]}" )
    if [ -f "$dir/.git/info/exclude" ]; then
        while IFS= read -r pattern; do
            pattern="${pattern%/}"
            [ -n "$pattern" ] && skip_here+=( "--exclude=$pattern" "--exclude-dir=$pattern" )
        done < <(command grep -v '^[[:space:]]*#' "$dir/.git/info/exclude" | command grep -v '^[[:space:]]*$')
    fi
    files="$(command grep -rIl "${skip_here[@]}" '' "$dir" | wc -l)"

    # 1. Denylist terms, fixed strings, any case. Path and line only.
    found="$(command grep -rIinF -f "$terms" "${skip_here[@]}" "$dir" | cut -d: -f1,2 | sort -u)"
    report "denylist term" "$found"

    # 2. Dotted quads that are not an allowed placeholder.
    found="$(command grep -rInoE '(^|[^0-9.])([0-9]{1,3}\.){3}[0-9]{1,3}([^0-9.]|$)' "${skip_here[@]}" "$dir" \
        | awk -F: -v allowed="$allowed" '
            {
                match($0, /([0-9]{1,3}\.){3}[0-9]{1,3}/); quad = substr($0, RSTART, RLENGTH)
                split(quad, o, "."); real = 1
                for (i = 1; i <= 4; i++) if (o[i] + 0 > 255) real = 0
                if (real && quad !~ allowed) print $1 ":" $2
            }' | sort -u)"
    report "IP address" "$found"

    # 3. Home paths. Docs use ~/ and scripts use $HOME; a literal one names a machine.
    found="$(command grep -rInE '/(home|Users)/[A-Za-z0-9_][A-Za-z0-9_.-]*' "${skip_here[@]}" "$dir" | cut -d: -f1,2 | sort -u)"
    report "home path" "$found"

    echo "  scanned $files text files against $term_count terms"
done

if [ "$hits" -gt 0 ]; then
    echo "publish scan: FAILED, $hits hit(s). Nothing above may ship." >&2
    exit 1
fi
echo "publish scan: clean"
