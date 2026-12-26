#!/usr/bin/env bash
# One-command Windows + WSL launcher for the local Osiris Eye hostname.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST_SCRIPT="$ROOT/scripts/windows/add_osiris_eye_host.ps1"
command -v powershell.exe >/dev/null 2>&1 || { echo "Run this from WSL on Windows; powershell.exe not found." >&2; exit 1; }
command -v wslpath >/dev/null 2>&1 || { echo "wslpath not found." >&2; exit 1; }
WIN_SCRIPT="$(wslpath -w "$HOST_SCRIPT")"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$WIN_SCRIPT" -Hostname osiris-eye
echo "Dashboard URL: http://osiris-eye:5173/"
export OSIRIS_WEB_PORT=5173
exec bash "$ROOT/scripts/quickstart.sh"
