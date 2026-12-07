#!/bin/bash
# End-to-end check of a built Headstart.app and its disk image (run after build.sh, on CI and on a real Mac):
#   packaging/macos/test-app.sh [build/macos/Headstart.app] [build/macos/Headstart-*.dmg]
#
# Uses a scratch data folder (HEADSTART_HOME) and a throwaway Keychain item ("Headstart settings key (test
# <random>)"), both removed at the end. It never touches a real Headstart install, its data, its Keychain item,
# its port, or the owner's own launchd copy (com.headstart).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
APP="${1:-$ROOT/build/macos/Headstart.app}"
DMG="${2:-$(ls "$ROOT"/build/macos/Headstart-*.dmg 2>/dev/null | head -1 || true)}"
BIN="$APP/Contents/MacOS/Headstart"
ENGINE="$APP/Contents/Resources/engine/headstart-engine"
ARCH="$(uname -m)"
BUNDLE_ID="io.github.alphaiomega.headstart"
PASS=0
FAILS=0

ok() { PASS=$((PASS + 1)); echo "  ok    $*"; }
bad() { FAILS=$((FAILS + 1)); echo "  FAIL  $*"; }
check() { local name="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$name"; else bad "$name"; fi; }
step() { printf '\n==> %s\n' "$*"; }

WORK="$(mktemp -d)"
HOME_DIR="$WORK/home"
SERVICE="Headstart settings key (test $(uuidgen))"
APP_PID=""
cleanup() {
  [[ -n "$APP_PID" ]] && kill -9 "$APP_PID" 2>/dev/null || true
  security delete-generic-password -s "$SERVICE" -a v1 >/dev/null 2>&1 || true
  defaults delete "$BUNDLE_ID.test" >/dev/null 2>&1 || true
  if [[ -n "${MOUNT:-}" && -d "$MOUNT" ]]; then hdiutil detach -quiet "$MOUNT" || true; fi
  rm -rf "$WORK"
}
trap cleanup EXIT

json() { /usr/bin/plutil -extract "$2" raw -o - "$1" 2>/dev/null; }      # plutil reads JSON too
runtime="$HOME_DIR/data/runtime.json"

start_app() {
  HEADSTART_HOME="$HOME_DIR" HEADSTART_KEYCHAIN_SERVICE="$SERVICE" HEADSTART_NO_LOGIN_ITEM=1 \
    "$BIN" --background >/dev/null 2>&1 &
  APP_PID=$!
}

wait_healthy() {     # → sets PORT, INSTANCE, ENGINE_PID
  local deadline=$((SECONDS + ${1:-120}))
  PORT=""; INSTANCE=""; ENGINE_PID=""
  while (( SECONDS < deadline )); do
    if [[ -f "$runtime" ]]; then
      PORT="$(json "$runtime" port)"; INSTANCE="$(json "$runtime" instance)"; ENGINE_PID="$(json "$runtime" pid)"
      if [[ -n "$PORT" ]] && [[ "$(curl -s --noproxy '*' -m 3 "http://127.0.0.1:$PORT/health" || true)" == *"\"$INSTANCE\""* ]]; then
        return 0
      fi
    fi
    sleep 0.5
  done
  return 1
}

gone_within() {      # pid seconds
  local deadline=$((SECONDS + $2))
  while (( SECONDS < deadline )); do kill -0 "$1" 2>/dev/null || return 0; sleep 0.25; done
  return 1
}

group_empty() { ! pgrep -g "$1" >/dev/null 2>&1; }

# A real install's footprint, compared at the end: its data folder (present or not), its preferences and its
# Keychain item (dates only; never the secret, so no Keychain prompt).
real_state() {
  [[ -d "$HOME/Library/Application Support/Headstart" ]] && echo "data folder present" || echo "no data folder"
  shasum "$HOME/Library/Preferences/$BUNDLE_ID.plist" 2>/dev/null | cut -d' ' -f1 || true
  security find-generic-password -s "Headstart settings key" -a v1 2>/dev/null | grep -E '"(cdat|mdat)"' || echo "no Keychain item"
}
REAL_BEFORE="$(real_state)"

# ---- the bundle ----------------------------------------------------------------------------------------
step "Bundle"
check "Headstart.app exists" test -x "$BIN"
check "engine exists" test -x "$ENGINE"
check "signature valid (deep, strict)" codesign --verify --deep --strict "$APP"
# flags read "(runtime)" with the signing identity and "(adhoc,runtime)" when ad-hoc signed (pull requests)
check "app has the Hardened Runtime" bash -c "codesign -dv '$APP' 2>&1 | grep -Eq 'flags=0x[0-9a-f]+\([^)]*runtime[,)]'"
check "engine has the Hardened Runtime" bash -c "codesign -dv '$ENGINE' 2>&1 | grep -Eq 'flags=0x[0-9a-f]+\([^)]*runtime[,)]'"
check "app is built for $ARCH" bash -c "lipo -archs '$BIN' | grep -qw $ARCH"
check "engine is built for $ARCH" bash -c "lipo -archs '$ENGINE' | grep -qw $ARCH"
check "Info.plist: bundle id" bash -c "[[ \$(/usr/libexec/PlistBuddy -c 'Print CFBundleIdentifier' '$APP/Contents/Info.plist') == $BUNDLE_ID ]]"
check "Info.plist: menu-bar app (LSUIElement)" bash -c "[[ \$(/usr/libexec/PlistBuddy -c 'Print LSUIElement' '$APP/Contents/Info.plist') == true ]]"
check "app entitlements: none" bash -c "! codesign -d --entitlements - '$BIN' 2>/dev/null | grep -q 'com.apple.security'"
check "engine entitlements: only library validation off" bash -c \
  "e=\$(codesign -d --entitlements - --xml '$ENGINE' 2>/dev/null); [[ \$e == *disable-library-validation* && \$e != *allow-jit* && \$e != *unsigned-executable* && \$e != *get-task-allow* ]]"
check "no quarantine or other extended attributes sealed in" bash -c "[[ -z \$(xattr -r '$APP' 2>/dev/null | grep -v com.apple.provenance) ]]"
check "no Python bytecode caches or .git in the bundle" bash -c "! find '$APP' -name '.git' -o -name '__pycache__' -path '*/headstart/*' | grep -q ."

# ---- the engine alone -----------------------------------------------------------------------------------
step "Engine"
mkdir -p "$WORK/smoke"
check "engine --smoke in a scratch folder" env HEADSTART_HOME="$WORK/smoke" "$ENGINE" --engine --smoke
check "engine refuses to run outside the app" bash -c "! HEADSTART_HOME='$WORK/smoke2' '$ENGINE' --engine"
check "command-line tool answers (--help)" env HEADSTART_HOME="$WORK/smoke" HEADSTART_KEYCHAIN_SERVICE="$SERVICE" "$ENGINE" --help

# ---- the app, end to end -------------------------------------------------------------------------------
step "App: start"
mkdir -p "$HOME_DIR"
start_app
if wait_healthy 150; then ok "engine healthy on port $PORT (instance matches /health)"; else bad "engine did not become healthy"; tail -30 "$HOME_DIR/data/app.log" "$HOME_DIR/data/headstart.log" 2>/dev/null || true; exit 1; fi
check "engine is the app's child" bash -c "[[ \$(ps -o ppid= -p $ENGINE_PID | tr -d ' ') == $APP_PID ]]"
check "engine leads its own process group" bash -c "[[ \$(ps -o pgid= -p $ENGINE_PID | tr -d ' ') == $ENGINE_PID ]]"
check "dashboard listens on loopback only" bash -c "lsof -nP -a -p $ENGINE_PID -iTCP:$PORT -sTCP:LISTEN | grep -q '127.0.0.1:$PORT'"
check "dashboard refuses a foreign Host header (DNS rebinding)" bash -c \
  "[[ \$(curl -s -o /dev/null -w '%{http_code}' --noproxy '*' -H 'Host: evil.example' http://127.0.0.1:$PORT/login) == 4* ]]"
check "dashboard refuses a cross-site POST (Origin check)" bash -c \
  "[[ \$(curl -s -o /dev/null -w '%{http_code}' --noproxy '*' -X POST -H 'Origin: https://evil.example' http://127.0.0.1:$PORT/login) == 403 ]]"
check "dashboard asks for sign-in" bash -c "[[ \$(curl -s -o /dev/null -w '%{http_code}' --noproxy '*' http://127.0.0.1:$PORT/) == 30* ]]"
CFG="$HOME_DIR/config/config.yaml"
check "settings written" test -f "$CFG"
check "dashboard password sealed with the Keychain key (kc:v1)" bash -c "grep -A3 '^dashboard:' '$CFG' | grep -q 'password: kc:v1:'"
check "push topic sealed (kc:v1)" bash -c "grep -q 'topic: kc:v1:' '$CFG'"
check "settings file is private (600)" bash -c "[[ \$(stat -f %Lp '$CFG') == 600 ]]"
check "data folder is private (700)" bash -c "[[ \$(stat -f %Lp '$HOME_DIR') == 700 ]]"
check "Keychain item created (test service)" security find-generic-password -s "$SERVICE" -a v1
# No 64-hex-character string (the key's form) in the engine's argv or environment. Reading the key itself with
# `security -w` would make macOS ask for the login password, since only Headstart may read the item silently.
# The key is 64 hex characters; none may appear in the engine's arguments or environment (reading the item
# with the security tool here would make macOS ask, because that tool is not Headstart).
check "engine's arguments and environment hold no key" bash -c \
  "! ps -E -ww -o command= -p $ENGINE_PID | grep -Eq '(^|[^0-9a-f])[0-9a-f]{64}([^0-9a-f]|\$)'"
check "control pipe not passed to the engine's children (stdin is /dev/null after start)" bash -c \
  "lsof -nP -a -p $ENGINE_PID -d 0 | grep -q /dev/null"

step "App: single instance"
HEADSTART_HOME="$HOME_DIR" HEADSTART_KEYCHAIN_SERVICE="$SERVICE" HEADSTART_NO_LOGIN_ITEM=1 "$BIN" --background >/dev/null 2>&1 &
SECOND=$!
check "a second copy exits by itself" gone_within "$SECOND" 15
check "still one engine" bash -c "[[ \$(pgrep -f -- '--engine --control' | xargs -n1 ps -o ppid= -p 2>/dev/null | tr -d ' ' | grep -cx $APP_PID) == 1 ]]"

step "App: crash recovery"
OLD_INSTANCE="$INSTANCE"; OLD_ENGINE="$ENGINE_PID"
kill -9 "$OLD_ENGINE"
if wait_healthy 60 && [[ "$INSTANCE" != "$OLD_INSTANCE" ]]; then ok "engine restarted after a crash (new instance)"; else bad "engine was not restarted"; fi

step "App: killed outright"
kill -9 "$APP_PID"
check "engine stops when the app is killed (end of file on its pipe)" gone_within "$ENGINE_PID" 20
check "engine's process group is empty" group_empty "$ENGINE_PID"
check "runtime file removed" bash -c "sleep 1; [[ ! -f '$runtime' ]]"
APP_PID=""

step "App: restart and graceful quit"
start_app
if wait_healthy 120; then ok "starts again with the same settings"; else bad "did not start again"; fi
check "settings key reused (password still decrypts: sign-in page renders)" bash -c \
  "curl -s --noproxy '*' http://127.0.0.1:$PORT/login | grep -q '<form'"
LOG_LINES="$(wc -l < "$HOME_DIR/data/headstart.log" | tr -d ' ')"
kill -TERM "$APP_PID"
check "app quits on SIGTERM" gone_within "$APP_PID" 40
check "engine stopped with it" gone_within "$ENGINE_PID" 5
check "engine was asked to stop, then stopped cleanly" bash -c \
  "t=\$(tail -n +$((LOG_LINES + 1)) '$HOME_DIR/data/headstart.log'); [[ \$t == *'stop requested by the Headstart app'* && \$t == *'engine stopped (code 0)'* ]]"
APP_PID=""

# ---- the disk image -------------------------------------------------------------------------------------
if [[ -n "$DMG" && -f "$DMG" ]]; then
  step "Disk image"
  check "image verifies" hdiutil verify -quiet "$DMG"
  MOUNT="$WORK/mnt"
  mkdir -p "$MOUNT"
  if hdiutil attach -quiet -nobrowse -readonly -mountpoint "$MOUNT" "$DMG"; then
    check "image holds Headstart.app" test -x "$MOUNT/Headstart.app/Contents/MacOS/Headstart"
    check "image has an Applications link" bash -c "[[ \$(readlink '$MOUNT/Applications') == /Applications ]]"
    check "app in the image has a valid signature" codesign --verify --deep --strict "$MOUNT/Headstart.app"
    check "app in the image is the one tested" bash -c \
      "[[ \$(codesign -dv '$MOUNT/Headstart.app' 2>&1 | grep CDHash) == \$(codesign -dv '$APP' 2>&1 | grep CDHash) ]]"
    hdiutil detach -quiet "$MOUNT" || true
  else
    bad "image mounts"
  fi
fi

step "A real install"
check "its data folder, preferences and Keychain item are untouched" bash -c '[[ "$1" == "$2" ]]' _ "$REAL_BEFORE" "$(real_state)"

printf '\n%d passed, %d failed\n' "$PASS" "$FAILS"
[[ "$FAILS" == 0 ]]
