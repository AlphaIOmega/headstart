#!/bin/bash
# Builds Headstart.app and its disk image for this Mac's architecture. Run from the repository root:
#   packaging/macos/build.sh
#
# Environment:
#   PYTHON            Python 3.12 to build with (default: python3.12). Releases are built only on GitHub's
#                     runners with python.org's Python; a Homebrew Python works for local tests, but its
#                     libraries target this Mac's macOS version, so the minimum-version check only warns.
#   RELEASE=1         CI: every check is fatal (minimum macOS version of every library included).
#   SIGN_P12, SIGN_P12_PASSWORD
#                     the self-made signing identity (make-signing-identity.sh). Without them the app is
#                     ad-hoc signed (works, but the Keychain asks again after every update). RELEASE=1 requires them,
#                     unless ALLOW_ADHOC=1 (CI on pull requests, which get no secrets). With them and RELEASE=1, the
#                     app's designated requirement must equal packaging/macos/designated-requirement.txt, so a
#                     swapped or renewed identity cannot slip into a release unnoticed (a fork with its own
#                     identity writes its own line there).
#   HS_REPO, HS_COMMIT  baked into the app for the update check (owner/name, commit SHA).
#
# Output (build/macos/): Headstart.app, Headstart-<version>-<apple-silicon|intel>.dmg, SHA256SUMS.txt
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
MAC="$ROOT/packaging/macos"
OUT="$ROOT/build/macos"
PYTHON="${PYTHON:-python3.12}"
RELEASE="${RELEASE:-0}"
ARCH="$(uname -m)"                                   # arm64 or x86_64: always a native build
case "$ARCH" in
  arm64) LABEL="apple-silicon" ;;
  x86_64) LABEL="intel" ;;
  *) echo "unsupported architecture $ARCH" >&2; exit 1 ;;
esac
MIN_MACOS="13.5"                                     # Playwright's bundled Node needs 13.5
export MACOSX_DEPLOYMENT_TARGET="$MIN_MACOS"

step() { printf '\n==> %s\n' "$*"; }
fail() { echo "build.sh: $*" >&2; exit 1; }
warn_or_fail() { if [[ "$RELEASE" == 1 ]]; then fail "$*"; else echo "WARNING: $*" >&2; fi; }

VERSION="$("$PYTHON" -c 'import re,sys; sys.path.insert(0,"."); from headstart import __version__ as v; assert re.fullmatch(r"\d+\.\d+\.\d+", v); print(v)')"
step "Headstart $VERSION for $ARCH ($LABEL)"
rm -rf "$OUT"
mkdir -p "$OUT"

# ---- 1. build environment from hash-locked packages ---------------------------------------------------
step "Python packages (hash-locked)"
VENV="$ROOT/build/macos-venv"
if [[ ! -x "$VENV/bin/python" ]]; then
  "$PYTHON" -m venv "$VENV"
fi
"$VENV/bin/python" -m pip install --quiet --disable-pip-version-check --require-hashes --no-deps \
  -r "$MAC/requirements.lock"
"$VENV/bin/python" -m pip check

# ---- 2. stamp the repository and commit into the engine, restored afterwards ------------------------
BUILD_INFO="$ROOT/headstart/desktop/build_info.py"
ORIG_INFO="$(cat "$BUILD_INFO")"
restore_info() { printf '%s\n' "$ORIG_INFO" > "$BUILD_INFO"; }
trap restore_info EXIT
"$VENV/bin/python" "$ROOT/packaging/windows/stamp.py" --repo "${HS_REPO:-}" --commit "${HS_COMMIT:-}"
REPO="$("$VENV/bin/python" -c 'import sys; sys.path.insert(0,"."); from headstart.desktop import build_info as b; print(b.REPO)')"
COMMIT="$("$VENV/bin/python" -c 'import sys; sys.path.insert(0,"."); from headstart.desktop import build_info as b; print(b.COMMIT)')"

# ---- 3. the engine ---------------------------------------------------------------------------------------
step "Engine (PyInstaller)"
"$VENV/bin/pyinstaller" --noconfirm --clean --log-level WARN --distpath "$OUT/dist" --workpath "$OUT/work" \
  "$MAC/engine.spec"
restore_info
trap - EXIT
ENGINE_SRC="$OUT/dist/engine"
[[ -x "$ENGINE_SRC/headstart-engine" ]] || fail "PyInstaller did not produce headstart-engine"

# ---- 4. the Swift app ------------------------------------------------------------------------------------
step "Swift app"
swift build --package-path "$MAC" --scratch-path "$ROOT/build/macos-swift" -c release --arch "$ARCH" \
  --product Headstart 2>&1 | grep -v "search path .* not found" || true
SWIFT_BIN="$(swift build --package-path "$MAC" --scratch-path "$ROOT/build/macos-swift" -c release --arch "$ARCH" --show-bin-path)/Headstart"
[[ -x "$SWIFT_BIN" ]] || fail "swift build did not produce Headstart"
swift run --package-path "$MAC" --scratch-path "$ROOT/build/macos-swift" CoreChecks 2>&1 | tail -1 | tee "$OUT/core-checks.txt"
grep -q " 0 failed" "$OUT/core-checks.txt" || fail "Swift core checks failed"

# ---- 5. assemble the bundle --------------------------------------------------------------------------------
step "Assemble Headstart.app"
APP="$OUT/Headstart.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$SWIFT_BIN" "$APP/Contents/MacOS/Headstart"
cp "$ROOT/headstart/desktop/assets/headstart.icns" "$APP/Contents/Resources/Headstart.icns"
cp "$ROOT/LICENSE" "$APP/Contents/Resources/LICENSE.txt"
ditto "$ENGINE_SRC" "$APP/Contents/Resources/engine"
sed -e "s/@VERSION@/$VERSION/g" -e "s#@REPO@#$REPO#g" -e "s/@COMMIT@/$COMMIT/g" "$MAC/Info.plist.in" > "$APP/Contents/Info.plist"
plutil -lint "$APP/Contents/Info.plist" >/dev/null
printf 'APPL????' > "$APP/Contents/PkgInfo"
# No extended attributes (quarantine, Finder info) may be sealed into the signature.
xattr -cr "$APP"

# ---- 6. checks on every Mach-O file: architecture and minimum macOS ------------------------------------------
step "Check architecture and minimum macOS of every binary"
MACHO_LIST="$OUT/macho.txt"
: > "$MACHO_LIST"
while IFS= read -r -d '' f; do
  kind="$(file -b "$f")"
  if [[ "$kind" == *Mach-O* ]]; then printf '%s\n' "$f" >> "$MACHO_LIST"; fi
done < <(find "$APP" -type f -print0)
COUNT="$(wc -l < "$MACHO_LIST" | tr -d ' ')"
echo "$COUNT Mach-O files"
BAD_ARCH=0; NEWER=0
ver_gt() { [[ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -1)" == "$1" && "$1" != "$2" ]]; }
while IFS= read -r f; do
  archs=" $(lipo -archs "$f" 2>/dev/null || true) "
  if [[ "$archs" != *" $ARCH "* ]]; then
    echo "  wrong architecture: ${f#$APP/} ($(lipo -archs "$f" 2>/dev/null))"; BAD_ARCH=$((BAD_ARCH + 1))
  fi
  minos="$(otool -arch "$ARCH" -l "$f" 2>/dev/null | awk '/LC_BUILD_VERSION/{b=1} b&&/minos/{print $2; exit} /LC_VERSION_MIN_MACOSX/{v=1} v&&/version/{print $2; exit}')"
  if [[ -n "$minos" ]] && ver_gt "$minos" "$MIN_MACOS"; then
    echo "  needs macOS $minos: ${f#$APP/}"; NEWER=$((NEWER + 1))
  fi
done < "$MACHO_LIST"
[[ "$BAD_ARCH" == 0 ]] || fail "$BAD_ARCH binaries lack $ARCH"
[[ "$NEWER" == 0 ]] || warn_or_fail "$NEWER binaries need a macOS newer than $MIN_MACOS"

# ---- 7. sign, inside out -----------------------------------------------------------------------------------
step "Sign"
KC=""
IDENTITY="-"
if [[ -n "${SIGN_P12:-}" ]]; then
  [[ -f "$SIGN_P12" && -n "${SIGN_P12_PASSWORD:-}" ]] || fail "SIGN_P12 must be a file and SIGN_P12_PASSWORD set"
  KC="$OUT/signing.keychain-db"
  KCPASS="$(openssl rand -hex 16)"
  # codesign on macOS 15 finds an identity only in a keychain on the user's search list, even with
  # --keychain ("The specified item could not be found in the keychain"). Put ours first for the build;
  # on exit, success or failure, put the original list back and delete the keychain.
  KC_LIST=()
  while IFS= read -r k; do
    k="${k#"${k%%[![:space:]]*}"}"; k="${k#\"}"; k="${k%\"}"
    [[ -n "$k" ]] && KC_LIST+=("$k")
  done < <(security list-keychains -d user)
  cleanup_kc() {
    security list-keychains -d user -s ${KC_LIST[@]+"${KC_LIST[@]}"} 2>/dev/null || true
    security delete-keychain "$KC" 2>/dev/null || true
  }
  trap cleanup_kc EXIT
  security create-keychain -p "$KCPASS" "$KC"
  security set-keychain-settings -lut 3600 "$KC"
  security unlock-keychain -p "$KCPASS" "$KC"
  security import "$SIGN_P12" -k "$KC" -P "$SIGN_P12_PASSWORD" -T /usr/bin/codesign >/dev/null
  security set-key-partition-list -S apple-tool:,apple:,codesign: -s -k "$KCPASS" "$KC" >/dev/null
  security list-keychains -d user -s "$KC" ${KC_LIST[@]+"${KC_LIST[@]}"}
  # Sign by the certificate's SHA-1 fingerprint, so no other identity can match by name.
  IDENTITY_NAME="Headstart Self-Signed Code Signing"
  IDENTITY="$(security find-identity -p codesigning "$KC" \
    | awk -v want="\"$IDENTITY_NAME\"" 'index($0, want) && !n++ { print $2 }')"
  [[ "$IDENTITY" =~ ^[0-9A-F]{40}$ ]] || fail "no \"$IDENTITY_NAME\" identity in $SIGN_P12"
  [[ "$(security find-identity -p codesigning)" == *"$IDENTITY"* ]] \
    || fail "the signing identity is not visible on the keychain search list"
  echo "identity: $IDENTITY_NAME ($IDENTITY)"
elif [[ "$RELEASE" == 1 && "${ALLOW_ADHOC:-0}" != 1 ]]; then
  fail "RELEASE=1 needs SIGN_P12 and SIGN_P12_PASSWORD (a stable signature across versions)"
else
  echo "identity: ad-hoc (no SIGN_P12)"
fi
sign() {
  local ent="$1"; shift
  local args=(--force --options runtime --timestamp=none -s "$IDENTITY")
  [[ -n "$KC" ]] && args+=(--keychain "$KC")
  [[ -n "$ent" ]] && args+=(--entitlements "$ent")
  codesign "${args[@]}" "$@" 2>&1 | { grep -v ": replacing existing signature$" || true; }
  return "${PIPESTATUS[0]}"
}
# Deepest files first, so each container is signed after what it holds.
awk '{ print gsub("/", "/"), $0 }' "$MACHO_LIST" | sort -rn | cut -d' ' -f2- | while IFS= read -r f; do
  case "$f" in
    "$APP/Contents/MacOS/Headstart") continue ;;                       # the bundle signature covers it
    */playwright/driver/node) sign "$MAC/node.entitlements" "$f" ;;
    "$APP/Contents/Resources/engine/headstart-engine") sign "$MAC/engine.entitlements" "$f" ;;
    *) sign "" "$f" ;;
  esac
done
sign "$MAC/app.entitlements" "$APP"

step "Verify signatures"
RUNTIME_FLAGS='flags=0x[0-9a-f]+\([^)]*runtime[,)]'
codesign --verify --deep --strict --verbose=1 "$APP"
while IFS= read -r f; do
  codesign --verify --strict "$f" || fail "bad signature: ${f#$APP/}"
  info="$(codesign -dv "$f" 2>&1)"                   # captured first: grep -q in a pipe would cut it short
  # "flags=0x10000(runtime)" with the identity, "flags=0x10002(adhoc,runtime)" when ad-hoc signed
  [[ "$info" =~ $RUNTIME_FLAGS ]] || fail "no Hardened Runtime: ${f#$APP/}"
done < "$MACHO_LIST"
codesign -d -r- "$APP" 2>&1 | { grep designated || true; } | tee "$OUT/designated-requirement.txt"
if [[ "$IDENTITY" != "-" ]]; then
  grep -q 'certificate root = H"' "$OUT/designated-requirement.txt" || fail "designated requirement is not tied to the certificate"
  if [[ "$RELEASE" == 1 ]]; then
    cmp -s "$OUT/designated-requirement.txt" "$MAC/designated-requirement.txt" \
      || fail "designated requirement differs from packaging/macos/designated-requirement.txt (a different signing identity?)"
  fi
fi

# ---- 8. engine smoke test from inside the signed bundle ------------------------------------------------------
step "Engine smoke test (scratch folder)"
SMOKE="$(mktemp -d)"
HEADSTART_HOME="$SMOKE" "$APP/Contents/Resources/engine/headstart-engine" --engine --smoke \
  || { tail -40 "$SMOKE/data/headstart.log" >&2 || true; fail "engine smoke test failed"; }
grep "smoke check passed" "$SMOKE/data/headstart.log"
rm -rf "$SMOKE"

# ---- 9. disk image and checksums -------------------------------------------------------------------------------
step "Disk image"
DMG="$OUT/Headstart-$VERSION-$LABEL.dmg"
STAGE="$OUT/dmg"
mkdir -p "$STAGE"
ditto "$APP" "$STAGE/Headstart.app"
ln -s /Applications "$STAGE/Applications"
hdiutil create -quiet -volname "Headstart $VERSION" -srcfolder "$STAGE" -fs HFS+ -format UDZO -ov "$DMG"
hdiutil verify -quiet "$DMG"
rm -rf "$STAGE"
(cd "$OUT" && shasum -a 256 "$(basename "$DMG")" > SHA256SUMS.txt && cat SHA256SUMS.txt)
du -sh "$APP" "$DMG"
step "Done: $DMG"
