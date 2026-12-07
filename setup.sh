#!/usr/bin/env bash
# Headstart setup for macOS and Linux. Safe to run again; it never overwrites your settings.
set -euo pipefail
cd "$(dirname "$0")"

PY=""
for cand in python3.13 python3.12 python3.11 python3; do
  if command -v "$cand" >/dev/null 2>&1 && "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    PY="$cand"; break
  fi
done
if [ -z "$PY" ]; then
  echo "Headstart needs Python 3.11 or newer, and none was found."
  echo "Install it from https://www.python.org/downloads/ (or with your package manager), then run this again."
  exit 1
fi

echo "== Python environment ($("$PY" --version))"
[ -d .venv ] || "$PY" -m venv .venv
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet -e .

echo "== Chromium (builds the PDFs and fills in application forms)"
if ! .venv/bin/python -m playwright install chromium >/dev/null 2>&1; then
  echo "   Chromium did not install. On Linux this usually needs:  .venv/bin/python -m playwright install --with-deps chromium"
  echo "   Headstart still runs; PDFs and form prefill will not work until this is fixed."
fi

echo "== Settings"
mkdir -p config data
.venv/bin/headstart init

echo "== Start at login"
.venv/bin/headstart service install || echo "   Could not set that up; you can still run  .venv/bin/headstart run  by hand."

cat <<TXT

Installed. Useful later:

  .venv/bin/headstart doctor            check everything
  .venv/bin/headstart setup             open the browser setup again
  .venv/bin/headstart service restart   after changing config/config.yaml
  .venv/bin/headstart service stop      stop it
  Logs: data/headstart.log
TXT

echo
echo "== Setup in your browser"
sleep 3
.venv/bin/headstart setup
