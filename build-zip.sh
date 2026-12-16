#!/usr/bin/env bash
# Build script for Bakery. See 00 Core (All Projects).md section 7.
#
#   ./build-zip.sh              bump the build number, gate, package, mirror
#   ./build-zip.sh --no-bump    same, keeping the current VERSION
#   ./build-zip.sh --skip-tests emergencies only, prints UNVERIFIED BUILD
#
# "Bakery Dist/" gets the runtime zip, the Debian package tools/build-deb.sh makes
# from the same stage, and SHA256SUMS over this version's two files. The updater in
# the app reads SHA256SUMS from the release, so it must be uploaded under that name.
#
# The version bump is written back only after everything has succeeded, so a
# failed build never eats a number.
set -euo pipefail

# ----------------------------------------------------------------------------
# STACK SECTION. This is the part to fill in per project.
# ----------------------------------------------------------------------------
PRODUCT="Bakery"          # names the output folders and the zips
SLUG="bakery"                # lowercase, used in zip filenames
KIND="app"                     # "web" for a Web folder, "app" for an App folder
USES_VITE="no"                 # "yes" adds the Vite folder to the chain
APACHE_NAME=""                 # docroot /var/www/html/<name>, empty for none

# The gate: byte compile the package and the tests, run the unittest suite
# (the GUI is smoke tested by hand), then refuse any dash
# character in text, scripts and source.
run_tests() {
    python3 -m py_compile bakery_app/*.py tools/*.py tests/*.py || return 1
    python3 -W ignore::ResourceWarning -m unittest discover -s tests -t . -q || return 1
    command grep -rnP '\x{2014}|\x{2013}' --include='*.py' --include='*.sh' --include='*.md' \
        --include='*.desktop' --exclude-dir='.git' --exclude-dir='__pycache__' . \
        --exclude-dir='Bakery Dist' --exclude-dir='Bakery Git' \
        --exclude-dir='Bakery App' && { echo "dash characters found" >&2; return 1; }
    return 0
}

# Runtime files that must never reach the Dist zip or a mirror, because the
# server owns them. A stale upload of one of these zeroed a live site once.
SERVER_OWNED=( "bakery.json" "bakery.tmp" )   # the app's runtime data, never in Dist or a mirror

# Files exempted from the house rules gate, each one reviewed. Keep this short.
ALLOW=( )                      # e.g. --allow "api/token.php"
# ----------------------------------------------------------------------------

root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$root"

bump=1; skip_tests=0
for arg in "$@"; do
    case "$arg" in
        --no-bump)    bump=0 ;;
        --skip-tests) skip_tests=1 ;;
        *) echo "unknown flag: $arg" >&2; exit 1 ;;
    esac
done

die()  { echo "ERROR: $*" >&2; exit 1; }
warn() { echo "WARNING: $*" >&2; }

for tool in rsync zip unzip python3 dpkg-deb sha256sum; do
    command -v "$tool" >/dev/null || die "$tool not found: sudo apt install $tool"
done
[ "$USES_VITE" = "yes" ] && { command -v npm >/dev/null || die "npm not found"; }

[ -f VERSION ] || die "no VERSION file"
version="$(tr -d '[:space:]' < VERSION)"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "VERSION is not major.minor.build: $version"
if [ "$bump" = 1 ]; then
    next="${version%.*}.$(( ${version##*.} + 1 ))"
else
    next="$version"
fi
echo "Building $PRODUCT v$next"

# 1. Gate --------------------------------------------------------------------
if [ "$skip_tests" = 1 ]; then
    warn "UNVERIFIED BUILD: tests skipped"
else
    run_tests || die "tests failed: not packaging"
fi

# 2. Stage -------------------------------------------------------------------
stage="$(mktemp -d)"; src_stage="$(mktemp -d)"
deb_check="$(mktemp -d)"
trap 'rm -rf "$stage" "$src_stage" "$deb_check"' EXIT

# Local-only exclusions are kept in .git/info/exclude, not here and not in
# .gitignore, because this script and .gitignore both ship in the source zip
# and a published file must not carry those names. Read them at build time so
# the zips match what git ignores. No patterns means the protection is gone,
# so the build stops rather than packaging without it.
local_excludes=()
local_patterns=()
if [ -f "$root/.git/info/exclude" ]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ -z "${line// }" || "$line" == \#* ]] && continue
        local_excludes+=(--exclude="$line")
        local_patterns+=("$line")
    done < "$root/.git/info/exclude"
fi
[[ ${#local_patterns[@]} -gt 0 ]] || die "no local exclude patterns found: refusing to package"

# Fail closed. An exclusion that silently stopped working is the whole risk
# here, so check the staged trees rather than trusting the patterns above.
assert_local_excluded() {
    local dir="$1" pat clean
    for pat in "${local_patterns[@]}"; do
        clean="${pat%/}"; clean="${clean#/}"
        if [ -n "$(find "$dir" -name "$clean" -print -quit 2>/dev/null)" ]; then
            die "a locally excluded entry reached the stage ($clean): refusing to package"
        fi
    done
}

# .gitignore is the single exclusion list. Everything below is in addition to it.
exclude=( --exclude='.git/' --exclude='node_modules/'
          --exclude="$PRODUCT Dist/" --exclude="$PRODUCT Git/" --exclude="$PRODUCT Web/"
          --exclude="$PRODUCT App/" --exclude="$PRODUCT Vite/" )
[ -f .gitignore ] && exclude+=( --exclude-from=.gitignore )

# rsync does not understand gitignore's "!" negation, so anything .gitignore
# re-includes has to be named as an --include BEFORE the excludes, first match
# winning. A committed *.example.* template must reach the Git zip because a
# fresh deploy needs it, and must NOT reach the Dist zip, where it is
# housekeeping. So the include goes on the source stage only.
keep=( --include='*.example' --include='*.example.*' )

# The Git zip is the whole source tree.
rsync -a --chmod=D755,F644 "${local_excludes[@]}" "${keep[@]}" "${exclude[@]}" ./ "$src_stage/"
assert_local_excluded "$src_stage"

# The Dist zip is runtime files only.
dist_exclude=( "${exclude[@]}"
    --exclude='README.md' --exclude='CHANGELOG.md'
    --exclude='VERSION' --exclude='.gitignore'
    --exclude='.gitattributes' --exclude='build-zip.sh' --exclude='*.example.*'
    --exclude='docs/' --exclude='deploy/' --exclude='dev/' --exclude='tests/'
    --exclude='tools/' --exclude='_dev_*' --exclude='_START HERE.md'
    --exclude='new-project.sh' )
for owned in "${SERVER_OWNED[@]}"; do dist_exclude+=( --exclude="$owned" ); done

if [ "$USES_VITE" = "yes" ]; then
    vite_stage="$(mktemp -d)"
    npm run build -- --outDir "$vite_stage" --emptyOutDir || die "vite build failed"
    rm -rf "$PRODUCT Vite"; mkdir -p "$PRODUCT Vite"
    rsync -a --chmod=D755,F644 "$vite_stage/" "$PRODUCT Vite/"
    rm -rf "$vite_stage"
    rsync -a --chmod=D755,F644 "$PRODUCT Vite/" "$stage/"
    assert_local_excluded "$stage"
else
    rsync -a --chmod=D755,F644 "${local_excludes[@]}" "${dist_exclude[@]}" ./ "$stage/"
    assert_local_excluded "$stage"
fi

# Version stamp (bakery_app)
# Source shows "dev"; the staged copies carry the real version. The grep guard
# fails the build if the placeholder has moved, so a stale stamp cannot ship.
stamp_version() {
    local file
    for file in "$1/bakery_app/__init__.py"; do
        [ -f "$file" ] || die "missing package file in the stage: $file"
        command grep -q '^__version__ = "dev"$' "$file" || die "version placeholder missing in $file"
        sed -i "s/^__version__ = \"dev\"$/__version__ = \"$next\"/" "$file"
    done
}
stamp_version "$stage"
stamp_version "$src_stage"

# 3. House rules gate --------------------------------------------------------
python3 tools/check_house_rules.py "$stage" "${ALLOW[@]}" || die "house rules gate failed"
python3 tools/check_house_rules.py "$src_stage" "${ALLOW[@]}" || die "house rules gate failed"

# 3b. Publish scan: denylist terms, real IP addresses and home paths. It
# refuses to run without the machine level denylist, which is the point.
bash tools/publish-scan.sh "$stage" "$src_stage" || die "publish scan failed: not packaging"

# 4. Package -----------------------------------------------------------------
mkdir -p "$PRODUCT Dist" "$PRODUCT Git"
dist_zip="$root/$PRODUCT Dist/$SLUG-v$next.zip"
git_zip="$root/$PRODUCT Git/$SLUG-v$next-src.zip"
# The .deb is made from the checked Dist stage, then unpacked and put through the same
# checks, because the launcher and control file are written after the stage was
# checked. Nothing in the output folders changes until the package has passed, so
# a failed build cannot leave a zip there that SHA256SUMS does not match.
deb="$root/$PRODUCT Dist/${SLUG}_${next}_all.deb"
deb_out="$deb_check/out"; deb_tree="$deb_check/tree"
mkdir -p "$deb_out"
bash tools/build-deb.sh "$stage" "$next" "$deb_out" || die "deb package failed"
dpkg-deb -R "$deb_out/$(basename "$deb")" "$deb_tree" || die "corrupt package"
assert_local_excluded "$deb_tree"
python3 tools/check_house_rules.py "$deb_tree" "${ALLOW[@]}" || die "house rules gate failed on the package"
bash tools/publish-scan.sh "$deb_tree" || die "publish scan failed on the package"
diff -r "$stage/bakery_app" "$deb_tree/usr/lib/bakery/bakery_app" || die "the package's application differs from the Dist stage"
hits="$(find "$deb_tree" \( -name '__pycache__' -o -name '*.json' -o -iname '*secret*' -o -iname '*password*' -o -iname '*cred*' -o -iname '*.pem' -o -iname '*.key' -o -iname '.env*' \) -print)"
[ -n "$hits" ] && { echo "$hits"; die "bad entries in the package"; }
rm -f "$dist_zip" "$git_zip"
( cd "$stage"     && zip -qr "$dist_zip" . -x '.git/*' )
( cd "$src_stage" && zip -qr "$git_zip"  . -x '.git/*' )
cp -f "$deb_out/$(basename "$deb")" "$deb"
( cd "$PRODUCT Dist" && sha256sum "$(basename "$dist_zip")" "$(basename "$deb")" > SHA256SUMS && sha256sum -c --quiet SHA256SUMS ) || die "SHA256SUMS failed"

# 5. Mirrors -----------------------------------------------------------------
case "$KIND" in
    web) local_copy="$PRODUCT Web" ;;
    app) local_copy="$PRODUCT App" ;;
    *)   die "KIND must be web or app" ;;
esac
mkdir -p "$local_copy"
# The app run from this folder keeps its settings beside itself, so the server
# owned files are protected from --delete here as well as in the docroot.
protect=(); for owned in "${SERVER_OWNED[@]}"; do protect+=( --exclude="/$owned" ); done
rsync -a --delete "${protect[@]}" "$stage/" "$local_copy/"
echo "Mirrored: $local_copy"

if [ -n "$APACHE_NAME" ]; then
    docroot="/var/www/html/$APACHE_NAME"
    if [ -d "$docroot" ] && [ -w "$docroot" ]; then
        protect=(); for owned in "${SERVER_OWNED[@]}"; do protect+=( --exclude="$owned" ); done
        rsync -rlt --delete "${protect[@]}" "$stage/" "$docroot/"
        echo "Mirrored: $docroot"
    else
        warn "$docroot missing or not writable: run deploy/setup-apache.sh with sudo"
    fi
fi

# 6. Verify ------------------------------------------------------------------
echo
for z in "$dist_zip" "$git_zip"; do
    unzip -t "$z" >/dev/null || die "corrupt zip: $z"
    if unzip -l "$z" | grep -qE '\\|\.git/|node_modules/'; then
        die "bad entries in $z: backslashes, .git or node_modules"
    fi
    hits="$(unzip -l "$z" | grep -iE 'cred|secret|passw|token|\.env|\.pem|\.key|sftp' | grep -viE 'example|AuthToken|PasswordSec' || true)"
    [ -n "$hits" ] && { echo "$hits"; die "secret looking entries in $z"; }
    echo "Built: $(basename "$z") ($(du -m "$z" | cut -f1) MB, $(unzip -l "$z" | tail -1 | awk '{print $2}') entries)"
done
echo "Built: $(basename "$deb") ($(du -k "$deb" | cut -f1) KB, $(dpkg-deb -c "$deb" | grep -vc '/$') files), SHA256SUMS"

# 7. Persist the bump only now that everything worked ------------------------
if [ "$bump" = 1 ]; then
    echo "$next" > VERSION
    [ -f package.json ] && python3 - "$next" <<'PY'
import json, sys, pathlib
p = pathlib.Path("package.json"); d = json.loads(p.read_text())
d["version"] = sys.argv[1]
p.write_text(json.dumps(d, indent=2) + "\n")
PY
    echo "VERSION now $next"
fi
echo "Done."
