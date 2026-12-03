#!/bin/sh
# One-time setup: build the plugin host, fetch Bambu's public CA certs, find your printer.
set -eu
cd "$(dirname "$(readlink -f "$0")")"
need() { command -v "$1" >/dev/null 2>&1 || { echo "missing: $1 ($2)"; exit 1; }; }
[ "$(uname -sm)" = "Linux x86_64" ] || { echo "Linux x86_64 only (Bambu ships the plugin for that)"; exit 1; }
need g++  "install your distro's C++ compiler, e.g. build-essential / base-devel"
need curl "install curl"
need uv   "https://docs.astral.sh/uv/  (curl -LsSf https://astral.sh/uv/install.sh | sh)"

echo "==> building agent/cloud_agent"
g++ -std=c++17 -O2 -Wall -Wextra -o agent/cloud_agent agent/cloud_agent.cpp -ldl -lpthread

echo "==> fetching Bambu's CA certs from the open-source BambuStudio repo"
mkdir -p agent/res/cert
for f in slicer_base64.cer printer.cer; do
  curl -fsSL "https://raw.githubusercontent.com/bambulab/BambuStudio/v02.08.04.61/resources/cert/$f" -o "agent/res/cert/$f"
done

chmod +x bambu
mkdir -p "$HOME/.local/bin"
ln -sf "$PWD/bambu" "$HOME/.local/bin/bambu"
echo "==> linked ~/.local/bin/bambu"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "    note: ~/.local/bin is not on your PATH; add it, or run ./bambu from here";; esac

echo "==> finding your printer and a working Bambu Studio login (about a minute)"
./bambu configure "$@"  # pass --ip/--serial/--region CN if needed
echo
echo "done. try:  bambu status"
