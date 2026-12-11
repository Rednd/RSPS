#!/bin/sh
# RSPS launcher for Linux and macOS (run-linux.sh and run-mac.command are the same script).
#
# Finds a Python to run RSPS with, in this order:
#   1. python3 / python on your PATH, if it is 3.9 or newer (and has tkinter, for the GUI)
#   2. the portable Python in this folder's python/ directory
#   3. otherwise downloads a portable Python 3.12 (python-build-standalone) into python/,
#      checks its SHA-256, and uses that. Nothing is installed system-wide and PATH is
#      not changed; delete the python/ folder to remove it.
set -eu

cd "$(dirname "$0")"
HERE=$(pwd)

PBS_TAG=20261210
PBS_VER=3.12.16
PBS_BASE="https://github.com/astral-sh/python-build-standalone/releases/download/$PBS_TAG"

# The GUI (no arguments, or "gui") needs tkinter; command-line use doesn't.
NEED_TK=0
if [ $# -eq 0 ] || [ "$1" = "gui" ]; then NEED_TK=1; fi

usable() {
	[ -n "$1" ] || return 1
	if [ "$NEED_TK" = 1 ]; then
		# Tk 8.6+: Apple's built-in python3 has Tk 8.5, which crashes on current macOS.
		"$1" -c 'import sys, tkinter; sys.exit(sys.version_info < (3, 9) or tkinter.TkVersion < 8.6)' >/dev/null 2>&1
	else
		"$1" -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1
	fi
}

download_python() {
	case "$(uname -s)" in
	Linux) os=unknown-linux-gnu ;;
	Darwin) os=apple-darwin ;;
	*) echo "RSPS: no portable Python for $(uname -s); please install Python 3.9+." >&2; return 1 ;;
	esac
	machine=$(uname -m)
	# A Terminal running under Rosetta reports x86_64 on Apple Silicon; use the native build.
	if [ "$os" = apple-darwin ] && [ "$(sysctl -n hw.optional.arm64 2>/dev/null)" = 1 ]; then
		machine=arm64
	fi
	case "$machine" in
	x86_64 | amd64) arch=x86_64 ;;
	arm64 | aarch64) arch=aarch64 ;;
	*) echo "RSPS: no portable Python for $machine; please install Python 3.9+." >&2; return 1 ;;
	esac
	case "$arch-$os" in
	x86_64-unknown-linux-gnu) sum=d9f2542139c783f5a26c42fec82b6a3cb0b1a3bef3b3863e3db9e7d67b650122 ;;
	aarch64-unknown-linux-gnu) sum=4d9a73041a0e06f8f55673fd6875920b1f7487df8e928ec1f90436c34b3d3da4 ;;
	x86_64-apple-darwin) sum=0a8aa09ecadf0326222b04b9231f8817cbd83f6f0969633d0d438be22e60b4a1 ;;
	aarch64-apple-darwin) sum=09bc5cc10372eb947395743c722b3521c6e9d951cacda831522029e2d9b1ace7 ;;
	esac
	file="cpython-$PBS_VER+$PBS_TAG-$arch-$os-install_only.tar.gz"

	echo "RSPS: no compatible Python found; downloading portable Python $PBS_VER into $HERE/python ..."
	tmp="$HERE/.python-download"
	rm -rf "$tmp"
	mkdir -p "$tmp"
	if command -v curl >/dev/null 2>&1; then
		curl -fL --progress-bar -o "$tmp/python.tar.gz" "$PBS_BASE/$file" || { rm -rf "$tmp"; return 1; }
	elif command -v wget >/dev/null 2>&1; then
		wget -q --show-progress -O "$tmp/python.tar.gz" "$PBS_BASE/$file" || { rm -rf "$tmp"; return 1; }
	else
		echo "RSPS: need curl or wget to download Python." >&2
		rm -rf "$tmp"
		return 1
	fi

	if command -v sha256sum >/dev/null 2>&1; then
		got=$(sha256sum "$tmp/python.tar.gz" | cut -d' ' -f1)
	else
		got=$(shasum -a 256 "$tmp/python.tar.gz" | cut -d' ' -f1)
	fi
	if [ "$got" != "$sum" ]; then
		echo "RSPS: downloaded Python failed its checksum check; not using it." >&2
		rm -rf "$tmp"
		return 1
	fi

	# Extract beside the final location, then swap in, so an interrupted run never
	# leaves a half-unpacked python/ folder behind.
	tar -xzf "$tmp/python.tar.gz" -C "$tmp" || { rm -rf "$tmp"; return 1; }
	rm -rf "$HERE/python"
	mv "$tmp/python" "$HERE/python"
	rm -rf "$tmp"
	# If the project came from a browser download, macOS may have quarantined files.
	if command -v xattr >/dev/null 2>&1; then
		xattr -dr com.apple.quarantine "$HERE/python" 2>/dev/null || true
	fi
	echo "RSPS: portable Python ready."
}

PY=""
for cand in python3 python; do
	if p=$(command -v "$cand" 2>/dev/null) && usable "$p"; then
		PY=$p
		break
	fi
done

if [ -z "$PY" ] && usable "$HERE/python/bin/python3"; then
	PY="$HERE/python/bin/python3"
fi

if [ -z "$PY" ]; then
	download_python || exit 1
	if ! usable "$HERE/python/bin/python3"; then
		echo "RSPS: the portable Python doesn't run on this system; please install Python 3.9+." >&2
		exit 1
	fi
	PY="$HERE/python/bin/python3"
fi

# Print a Python traceback even if the process is killed by a crash signal.
export PYTHONFAULTHANDLER=1
rc=0
"$PY" rsps.py "$@" || rc=$?
if [ "$rc" -ne 0 ]; then
	echo >&2
	if [ "$rc" -gt 128 ]; then
		echo "RSPS crashed (signal $((rc - 128))) using $PY" >&2
	else
		echo "RSPS exited with error code $rc using $PY" >&2
	fi
	echo "Please send everything shown in this window when reporting the problem." >&2
fi
exit "$rc"
