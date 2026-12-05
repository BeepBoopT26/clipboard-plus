#!/usr/bin/env bash
# Installs Clipboard Plus on Fedora (GNOME, Wayland or X11):
#   - python3-tkinter + xdotool (auto-paste) + xclip/wl-clipboard (image pastes) via dnf
#   - app in ~/.local/share/clipboard-plus, command `clipboardplus` in ~/.local/bin
#   - launcher entry in the app grid
#   - global shortcuts Ctrl+Alt+Shift+V / +1..9 in GNOME keyboard settings
# Usage: ./install-fedora.sh [--autostart]
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
APPDIR="$HOME/.local/share/clipboard-plus"
BIN="$HOME/.local/bin/clipboardplus"

echo "==> Installing dependencies (sudo)"
sudo dnf install -y python3-tkinter xdotool xclip wl-clipboard

echo "==> Copying files"
mkdir -p "$APPDIR" "$HOME/.local/bin" "$HOME/.local/share/applications"
cp "$SRC/clipboard_plus.py" "$SRC/icon_data.py" "$SRC/icon.png" "$APPDIR/"
cat > "$BIN" <<LAUNCH
#!/bin/sh
exec python3 "$APPDIR/clipboard_plus.py" "\$@"
LAUNCH
chmod +x "$BIN"

cat > "$HOME/.local/share/applications/clipboard-plus.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Clipboard Plus
Comment=Clipboard history with snippets and Snake
Exec=$BIN
Icon=$APPDIR/icon.png
Terminal=false
Categories=Utility;
StartupWMClass=tk
DESK

if [ "$1" = "--autostart" ]; then
  mkdir -p "$HOME/.config/autostart"
  cp "$HOME/.local/share/applications/clipboard-plus.desktop" "$HOME/.config/autostart/"
  echo "==> Autostart enabled"
fi

echo "==> Registering global shortcuts (GNOME)"
if command -v gsettings >/dev/null 2>&1 && gsettings list-schemas | grep -qx org.gnome.settings-daemon.plugins.media-keys; then
python3 - "$BIN" <<'PY'
import ast, subprocess, sys
binary = sys.argv[1]
SCHEMA = "org.gnome.settings-daemon.plugins.media-keys"
BASE = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/clipboardplus-%s/"

def gs(*args):
    return subprocess.run(["gsettings", *args], capture_output=True, text=True, check=True).stdout.strip()

raw = gs("get", SCHEMA, "custom-keybindings")
current = ast.literal_eval(raw.split(" ", 1)[1] if raw.startswith("@as") else raw)
entries = [("toggle", "<Control><Alt><Shift>v", "Clipboard Plus: show/hide", f"{binary} --toggle")]
entries += [(str(n), f"<Control><Alt><Shift>{n}", f"Clipboard Plus: paste #{n}", f"{binary} --paste {n}")
            for n in range(1, 10)]
for key, accel, name, cmd in entries:
    path = BASE % key
    schema = f"{SCHEMA}.custom-keybinding:{path}"
    gs("set", schema, "name", name)
    gs("set", schema, "command", cmd)
    gs("set", schema, "binding", accel)
    if path not in current:
        current.append(path)
gs("set", SCHEMA, "custom-keybindings", str(current))
print("   Ctrl+Alt+Shift+V = show/hide, Ctrl+Alt+Shift+1..9 = paste item")
PY
else
  echo "   Not GNOME: bind these commands to keys in your desktop's keyboard settings:"
  echo "     $BIN --toggle        $BIN --paste 1   ...   $BIN --paste 9"
fi

echo "Done. Start it from the app grid (\"Clipboard Plus\") or run: clipboardplus"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "Note: add ~/.local/bin to your PATH to use the 'clipboardplus' command." ;; esac
