#!/usr/bin/env bash
# Builds dist/clipboardplus (single binary). Must be run on Linux (Fedora): PyInstaller can't cross-build.
set -e
cd "$(dirname "$0")"
sudo dnf install -y python3-tkinter python3-pip
python3 -m pip install --user --upgrade pyinstaller
python3 -m PyInstaller --noconfirm --clean --onefile --name clipboardplus clipboard_plus.py
echo "Done: $(pwd)/dist/clipboardplus"
