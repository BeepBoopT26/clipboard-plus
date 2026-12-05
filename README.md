# Clipboard Plus

A fast, good-looking clipboard manager for **Windows** and **Linux (Fedora)** with a built-in **Snake** tab.
Pure Python standard library (tkinter) - nothing to `pip install`.

## Features
- **History with memory** - everything you copy is saved and survives restarts (last 200, pinned ones are kept forever).
- **Snippets with titles** - save your own pastes with a separate title; pin, edit, search.
- **Drag to reorder** - drag cards where you want them; drop into *Pinned* to pin. `Alt+Up/Down` works too.
- **Discord-style preview** - bold, italic, `code`, code blocks, lists, clickable links and `<#channel>` mentions
  are rendered like in Discord. What gets pasted is always the original text.
- **Image pastes** - PNG/GIF clips with thumbnails; pasting puts the real picture on the clipboard.
- **Import** - bring in a folder or `.zip` of text files (file name = title) and images.
- **Global hotkeys that don't clash with Discord** - all use `Ctrl+Alt+Shift`.
- **Snake** - a separate tab, best score is saved.

## Hotkeys
| Key | Action |
|---|---|
| `Ctrl+Alt+Shift+V` | show / hide the window (global) |
| `Ctrl+Alt+Shift+1..9` | paste item #1..#9 into the focused app (global) |
| `Ctrl+F` / `Ctrl+N` | search / new snippet |
| `Up` `Down` `Enter` | move / paste |
| `P` `E` `Del` | pin / edit / delete |
| `Alt+Up` `Alt+Down` | move the selected clip |
| `Esc` | minimize |

## Windows
- Download `ClipboardPlus.exe` from the [Releases](../../releases) page, or run from source:
  `python clipboard_plus.py` (Python 3.9+ with tkinter, which is included in the standard installer).
- Build the exe yourself: `build-windows.bat` (uses PyInstaller) -> `dist\ClipboardPlus.exe`.
- Data: `%APPDATA%\ClipboardPlus\`

## Fedora / Linux
```bash
bash install-fedora.sh            # add --autostart to start with your session
```
Installs `python3-tkinter`, `xdotool`, `xclip`, `wl-clipboard`, the `clipboardplus` command, an app-grid entry and
GNOME shortcuts. Works on Wayland and X11. Details (Russian): [docs/TUTORIAL-fedora.txt](docs/TUTORIAL-fedora.txt).

- Global keys on Linux are owned by the desktop, so the installer binds them to
  `clipboardplus --toggle` and `clipboardplus --paste N`. On KDE/XFCE bind those commands yourself.
- Auto-paste needs `xdotool` (X11 / XWayland apps, e.g. Discord) or `ydotool` (native Wayland apps).
  Without them the clip is copied and you press `Ctrl+V`.
- Data: `~/.local/share/ClipboardPlus/`
- Status: written to work on Fedora but tested mainly on Windows - bug reports welcome.

## Command line
```
clipboardplus               start, or bring the running window to the front
clipboardplus --toggle      show / hide
clipboardplus --show        show
clipboardplus --paste N     paste item N (1-9)
```

## Notes
- Only text and PNG/GIF images are stored (no JPG, no files).
- The app is single-instance. Closing the window with X quits; `Esc` / the hotkey only minimizes.

## License
MIT - see [LICENSE](LICENSE).
