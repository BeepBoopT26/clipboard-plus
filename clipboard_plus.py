"""Clipboard Plus - clipboard history with memory, snippets, global hotkeys and a Snake tab.

Pure standard library (tkinter). Runs on Windows 10/11 and Linux (Fedora, X11 and Wayland).
Everything is saved to a small JSON file and survives restarts:
    Windows  %APPDATA%\\ClipboardPlus\\data.json
    Linux    ~/.local/share/ClipboardPlus/data.json

GLOBAL HOTKEYS (Ctrl+Alt+Shift, so they never clash with Discord):
    Ctrl+Alt+Shift+V        show / hide the window
    Ctrl+Alt+Shift+1..9     paste item #1..#9 straight into the focused app
On Windows the app registers them itself. On Linux your desktop owns global keys, so the
installer binds them to the commands below (works on Wayland too):
    clipboardplus --toggle      clipboardplus --show      clipboardplus --paste N
"""
import ctypes
import hashlib
import json
import math
import os
import queue
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
import zipfile
from ctypes import wintypes
from tkinter import filedialog, messagebox, ttk

try:
    from icon_data import ICON_B64
except ImportError:  # icon is optional
    ICON_B64 = ""

APP = "Clipboard Plus"
IS_WIN = sys.platform.startswith("win")
if IS_WIN:
    DATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "ClipboardPlus")
else:
    DATA_DIR = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
                            "ClipboardPlus")
DATA_FILE = os.path.join(DATA_DIR, "data.json")

MAX_ITEMS = 200      # unpinned items kept
MAX_LEN = 20000      # ignore absurdly large clips
MAX_RENDER = 100     # cards drawn at once (search to reach the rest)
POLL_MS = 400

# ---- global hotkeys ---------------------------------------------------------
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x4000
HOTKEY_MODS = MOD_CONTROL | MOD_ALT | MOD_SHIFT
HOTKEY_LABEL = "Ctrl+Alt+Shift"
VK_TOGGLE = 0x56
VK_DIGITS = {n: 0x30 + n for n in range(1, 10)}

# ---- look -------------------------------------------------------------------
BG, SURFACE, LINE = "#0d0f15", "#151823", "#232738"
CARD, CARD_HOVER, CARD_SEL = "#1b1f2d", "#232839", "#2a2760"
FG, MUTED = "#eceef5", "#7f869b"
ACCENT, PINK, GOLD, TEAL, DANGER = "#7c5cff", "#ff5ca8", "#ffc857", "#2de2b3", "#ff5470"
FONT, MONO = "Segoe UI", "Consolas"      # replaced by pick_fonts() with whatever the system has

user32 = ctypes.windll.user32 if IS_WIN else None


def pick_fonts(root):
    """Windows ships Segoe UI/Consolas; Fedora has Cantarell/DejaVu - use the first one installed."""
    global FONT, MONO
    have = set(tkfont.families(root))
    FONT = next((f for f in ("Segoe UI", "Inter", "Cantarell", "Noto Sans", "Ubuntu", "DejaVu Sans")
                 if f in have), "TkDefaultFont")
    MONO = next((f for f in ("Consolas", "JetBrains Mono", "Fira Code", "DejaVu Sans Mono",
                             "Liberation Mono", "Noto Sans Mono", "Courier New") if f in have), "TkFixedFont")


# ============================================================================
# Storage
# ============================================================================
def load_data():
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        items = [i for i in d.get("items", []) if isinstance(i.get("text"), str)]
        return {"items": items, "snake_best": int(d.get("snake_best", 0))}
    except (OSError, ValueError):
        return {"items": [], "snake_best": 0}


def save_data(data):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, DATA_FILE)
    except OSError:
        pass


# ============================================================================
# Global hotkeys
# ============================================================================
class Hotkeys(threading.Thread):
    def __init__(self, out_queue):
        super().__init__(daemon=True)
        self.q = out_queue
        self.failed = []
        self.ready = threading.Event()

    def run(self):
        ids = {}
        bindings = [("toggle", VK_TOGGLE)] + [(f"paste{n}", vk) for n, vk in VK_DIGITS.items()]
        for i, (name, vk) in enumerate(bindings, 1):
            if user32.RegisterHotKey(None, i, HOTKEY_MODS | MOD_NOREPEAT, vk):
                ids[i] = name
            else:
                self.failed.append(name)
        self.ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == 0x0312:  # WM_HOTKEY
                name = ids.get(msg.wParam)
                if name:
                    self.q.put(name)


def send_paste():
    """Send Ctrl+V to whichever window has focus. Returns False if this system can't do it."""
    if IS_WIN:
        for vk, flags in ((0x11, 0), (0x56, 0), (0x56, 2), (0x11, 2)):
            user32.keybd_event(vk, 0, flags, 0)
        return True
    tools = [("xdotool", ["xdotool", "key", "--clearmodifiers", "ctrl+v"]),
             ("ydotool", ["ydotool", "key", "29:1", "47:1", "47:0", "29:0"]),
             ("wtype", ["wtype", "-M", "ctrl", "v", "-m", "ctrl"])]
    if os.environ.get("WAYLAND_DISPLAY"):
        tools.insert(0, tools.pop(1))  # ydotool first on Wayland (xdotool only reaches XWayland apps)
    for name, cmd in tools:
        if shutil.which(name):
            try:
                if subprocess.run(cmd, timeout=2, capture_output=True).returncode == 0:
                    return True
            except (OSError, subprocess.SubprocessError):
                pass
    return False


def modifiers_held():
    if not IS_WIN:
        return False
    return any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in (0x10, 0x11, 0x12))


# ============================================================================
# Remote commands: `clipboardplus --toggle / --show / --paste N` talk to the running app.
# Also makes the app single-instance. (Linux: unix socket, Windows: localhost TCP.)
# ============================================================================
IPC_PORT = 47653


def ipc_path():
    return os.path.join(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir(), "clipboard-plus.sock")


def ipc_send(cmd):
    """Send a command to a running instance. True if one answered."""
    try:
        if IS_WIN:
            s = socket.create_connection(("127.0.0.1", IPC_PORT), timeout=1)
        else:
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(1)
            s.connect(ipc_path())
        with s:
            s.sendall((cmd + "\n").encode())
        return True
    except OSError:
        return False


def ipc_listen():
    try:
        if IS_WIN:
            s = socket.socket()
            s.bind(("127.0.0.1", IPC_PORT))
        else:
            p = ipc_path()
            if os.path.exists(p):
                os.unlink(p)  # stale socket: nobody answered a moment ago
            s = socket.socket(socket.AF_UNIX)
            s.bind(p)
            os.chmod(p, 0o600)
        s.listen(4)
        return s
    except OSError:
        return None


class IpcServer(threading.Thread):
    def __init__(self, sock, out_queue):
        super().__init__(daemon=True)
        self.sock, self.q = sock, out_queue

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(1)
                try:
                    parts = conn.recv(64).decode("utf-8", "ignore").split()
                except OSError:
                    continue
            if parts[:1] in (["toggle"], ["show"]):
                self.q.put(parts[0])
            elif len(parts) == 2 and parts[0] == "paste" and parts[1] in tuple("123456789"):
                self.q.put("paste" + parts[1])


# ============================================================================
# Small UI helpers
# ============================================================================
def button(parent, text, cmd, bg=CARD, fg=FG, hover=CARD_HOVER, padx=14):
    b = tk.Label(parent, text=text, bg=bg, fg=fg, font=(FONT, 9, "bold"), padx=padx, pady=7, cursor="hand2")
    b.bind("<Button-1>", lambda e: cmd())
    b.bind("<Enter>", lambda e: b.configure(bg=hover))
    b.bind("<Leave>", lambda e: b.configure(bg=bg))
    return b


def heading(parent, text, sub=None, size=13, bg=BG):
    f = tk.Frame(parent, bg=bg)
    tk.Label(f, text=text, bg=bg, fg=FG, font=(FONT, size, "bold")).pack(anchor="w")
    if sub:
        tk.Label(f, text=sub, bg=bg, fg=MUTED, font=(FONT, 9)).pack(anchor="w")
    return f


def section(parent, text, color=MUTED, bg=BG):
    """Small caps section title with a hairline."""
    f = tk.Frame(parent, bg=bg)
    tk.Label(f, text=text.upper(), bg=bg, fg=color, font=(FONT, 8, "bold")).pack(side="left")
    tk.Frame(f, bg=LINE, height=1).pack(side="left", fill="x", expand=True, padx=(10, 0))
    return f


def lerp(c1, c2, t):
    return "#%02x%02x%02x" % tuple(int(a + (b - a) * t) for a, b in zip(c1, c2))


# ============================================================================
# Discord-style markdown (so pastes look in the preview the way they do in Discord)
# + helpers for importing pastes and putting images on the clipboard
# ============================================================================
IMG_EXT = (".png", ".gif")          # what Tk can draw without extra libraries
MAX_FILE = 5_000_000
INLINE = re.compile(
    r"`([^`\n]+)`"                                  # 1 inline code
    r"|\*\*(.+?)\*\*"                               # 2 bold
    r"|__(.+?)__"                                   # 3 underline
    r"|\*(?!\s)(.+?)(?<!\s)\*"                      # 4 italic *
    r"|(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)"           # 5 italic _
    r"|(https?://[^\s<>]+)"                         # 6 link
    r"|<#(\d+)>|<@&(\d+)>|<@!?(\d+)>"               # 7 #channel  8 @role  9 @user
)


def img_dir():
    return os.path.join(os.path.dirname(DATA_FILE), "images")


def plain(text):
    """Text with the markdown markers removed - for one-line card previews and titles."""
    t = re.sub(r"```(?:\w*\n)?(.*?)```", r"\1", text, flags=re.S)
    t = re.sub(r"<#\d+>", "#channel", t)
    t = re.sub(r"<@&\d+>", "@role", t)
    t = re.sub(r"<@!?\d+>", "@user", t)
    t = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), t)
    t = re.sub(r"(?<!\w)[*_](?!\s)(.+?)(?<!\s)[*_](?!\w)", r"\1", t)
    t = t.replace("`", "")
    t = re.sub(r"^\s*[-*]\s+", "\u2022 ", t, flags=re.M)
    return " ".join(t.split())


def title_from(name, text):
    """Title for an imported paste. File names are the title, except names that Discord cut at 40 chars:
    for those the first line of the paste is the real title."""
    base = name
    for ext in (".txt", ".md"):
        if base.lower().endswith(ext):
            base = base[:-len(ext)]
    title = re.sub(r"[-_]+", " ", base).strip()
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    line = re.sub(r"https?://\S+", "", plain(first)).strip(" \t:;,-")
    norm = lambda t: re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()
    # a cut name -> the first line is the real title; otherwise use the first line only when it is the
    # same words (it just keeps the apostrophes and punctuation the file name lost)
    if len(line) >= 3 and (len(base) >= 40 or norm(line) == norm(title)):
        title = line
    if len(title) > 70:
        title = title[:69].rstrip() + "\u2026"
    return title[:1].upper() + title[1:]


def setup_markdown_tags(w):
    w.tag_configure("md_block", font=(MONO, 10), background="#0b0d12", foreground="#d7dae6",
                    lmargin1=10, lmargin2=10, rmargin=10, spacing1=3, spacing3=3)
    w.tag_configure("md_ul0", lmargin1=6, lmargin2=22)
    w.tag_configure("md_ul1", lmargin1=26, lmargin2=42)
    w.tag_configure("md_quote", lmargin1=12, lmargin2=12, foreground="#aab0c4")
    w.tag_configure("ptitle", font=(FONT, 12, "bold"), foreground="#b7a6ff", spacing3=4)


def _style_tag(w, styles):
    name = "t:" + ",".join(sorted(styles))
    if name not in w.tag_names():
        weight = " ".join(x for x in ("bold" if ("b" in styles or "h" in styles) else "",
                                      "italic" if "i" in styles else "") if x) or "normal"
        opts = {"font": (MONO if "code" in styles else FONT, 12 if "h" in styles else 10, weight)}
        if "u" in styles or "link" in styles:
            opts["underline"] = True
        if "code" in styles:
            opts.update(background="#262b3d", foreground="#ffb86c")
        if "mention" in styles:
            opts.update(background="#34407a", foreground="#d5dcff")
        if "link" in styles:
            opts["foreground"] = "#6ea8ff"
        w.tag_configure(name, **opts)
    return name


def _put(w, text, styles, extra=()):
    w.insert("end", text, (_style_tag(w, styles), *extra))


def _inline(w, txt, styles):
    pos = 0
    for m in INLINE.finditer(txt):
        if m.start() > pos:
            _put(w, txt[pos:m.start()], styles)
        g = m.lastindex
        if g == 1:
            _put(w, m.group(1), styles | {"code"})
        elif g == 2:
            _inline(w, m.group(2), styles | {"b"})
        elif g == 3:
            _inline(w, m.group(3), styles | {"u"})
        elif g in (4, 5):
            _inline(w, m.group(g), styles | {"i"})
        elif g == 6:
            url, trail = m.group(6), ""
            while url and url[-1] in ".,;:!?)":
                url, trail = url[:-1], url[-1] + trail
            w._nurl = getattr(w, "_nurl", 0) + 1
            tag = f"url{w._nurl}"
            _put(w, url, styles | {"link"}, (tag,))
            w.tag_bind(tag, "<Button-1>", lambda e, u=url: webbrowser.open(u))
            w.tag_bind(tag, "<Enter>", lambda e: w.configure(cursor="hand2"))
            w.tag_bind(tag, "<Leave>", lambda e: w.configure(cursor=""))
            if trail:
                _put(w, trail, styles)
        else:
            _put(w, {7: "#channel", 8: "@role", 9: "@user"}[g], styles | {"mention"})
        pos = m.end()
    if pos < len(txt):
        _put(w, txt[pos:], styles)


def _line(w, line):
    m = re.match(r"^(\s*)[-*]\s+(.*)$", line)
    if m:
        start = w.index("end-1c")
        w.insert("end", "\u2022  ")
        _inline(w, m.group(2), set())
        w.tag_add(f"md_ul{min(1, len(m.group(1)) // 2)}", start, "end-1c")
        return
    m = re.match(r"^(#{1,3})\s+(.*)$", line)
    if m:
        _inline(w, m.group(2), {"h"})
        return
    m = re.match(r"^>\s?(.*)$", line)
    if m:
        start = w.index("end-1c")
        _inline(w, m.group(1), set())
        w.tag_add("md_quote", start, "end-1c")
        return
    _inline(w, line, set())


def _ensure_nl(w):
    if w.index("end-1c") != "1.0" and w.get("end-2c", "end-1c") != "\n":
        w.insert("end", "\n")


def render_markdown(w, text):
    """Render Discord markdown into an (enabled) Text widget: bold, italic, underline, `code`,
    code blocks, links, lists, headings, quotes and <#channel> / <@user> mentions."""
    for t in w.tag_names():
        if t.startswith("url"):
            w.tag_delete(t)
    parts = re.split(r"```(?:[A-Za-z0-9_+-]*\n)?(.*?)```", text, flags=re.S)
    for i, part in enumerate(parts):
        if i % 2:
            _ensure_nl(w)
            w.insert("end", part.strip("\n") + "\n", "md_block")
            continue
        if i:
            part = part.lstrip("\n")
        if i + 1 < len(parts):
            part = part.rstrip("\n")
        if not part:
            continue
        for j, line in enumerate(part.split("\n")):
            if j:
                w.insert("end", "\n")
            _line(w, line)
    if w.index("end-1c") != "1.0" and w.get("end-2c", "end-1c") == "\n":
        w.delete("end-2c", "end-1c")


def set_image_clipboard(path):
    """Put an image file on the system clipboard (so Ctrl+V pastes the picture). True on success."""
    try:
        if IS_WIN:
            ps = ("Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
                  "$i=[System.Drawing.Image]::FromFile($env:CP_IMG);"
                  "[System.Windows.Forms.Clipboard]::SetImage($i);$i.Dispose()")
            r = subprocess.run(["powershell", "-NoProfile", "-STA", "-WindowStyle", "Hidden", "-Command", ps],
                               env=dict(os.environ, CP_IMG=path), capture_output=True, timeout=15,
                               creationflags=0x08000000)  # no console flash
            return r.returncode == 0
        mime = "image/gif" if path.lower().endswith(".gif") else "image/png"
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
            cmd = ["wl-copy", "--type", mime]
        elif shutil.which("xclip"):
            cmd = ["xclip", "-selection", "clipboard", "-t", mime]
        elif shutil.which("wl-copy"):
            cmd = ["wl-copy", "--type", mime]
        else:
            return False
        with open(path, "rb") as f:
            r = subprocess.run(cmd, stdin=f, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# ============================================================================
# Card list (scrollable)
# ============================================================================
class CardList(tk.Frame):
    """The clips are drawn straight onto one canvas. Building widgets for every card instead means hundreds
    of native windows to rebuild on each search keystroke - about a second with 30-50 clips."""

    def __init__(self, master, app):
        super().__init__(master, bg=BG)
        self.app = app
        self.cards = {}             # id(item) -> where and how it is drawn
        self.groups, self.empty_text = [], ""
        self.width, self.height = 460, 0
        self.hover = None           # (card key, "card" | "star" | "close")
        self.drag = None
        self.line = None
        self.auto_id = None
        # a small requested height: in a short window the list shrinks, not the buttons under it
        self.canvas = tk.Canvas(self, bg=BG, highlightthickness=0, takefocus=True, height=60)
        self.sb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.sb.set)
        self.sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind("<Configure>", self._on_resize)
        self.canvas.bind("<FocusIn>", lambda e: self.app.ensure_selection())
        self.canvas.bind("<Button-1>", self._press)
        self.canvas.bind("<Double-Button-1>", self._double)
        self.canvas.bind("<B1-Motion>", self._drag_motion)
        self.canvas.bind("<ButtonRelease-1>", self._drag_end)
        self.canvas.bind("<Motion>", lambda e: self._set_hover(self._hit(e.x, e.y)))
        self.canvas.bind("<Leave>", lambda e: self._set_hover(None))
        for seq, fn in (("<Up>", app.key_up), ("<Down>", app.key_down), ("<Return>", app.paste_selected),
                        ("<Delete>", app.delete_selected), ("<Key-p>", app.toggle_pin),
                        ("<Key-e>", app.edit_selected), ("<Control-c>", app.copy_selected),
                        ("<Alt-Up>", lambda: app.nudge(-1)), ("<Alt-Down>", lambda: app.nudge(1))):
            self.canvas.bind(seq, lambda e, fn=fn: fn())
        top = self.winfo_toplevel()
        top.bind_all("<MouseWheel>", self._wheel, add="+")                 # Windows
        top.bind_all("<Button-4>", lambda e: self._wheel(e, 1), add="+")   # Linux wheel up
        top.bind_all("<Button-5>", lambda e: self._wheel(e, -1), add="+")  # Linux wheel down

    def _wheel(self, e, step=None):
        if step is None:
            step = (e.delta // 120) or (1 if e.delta > 0 else -1)
        w = self.winfo_containing(e.x_root, e.y_root)
        while w is not None:
            if w is self:
                self.canvas.yview_scroll(-step * 2, "units")
                self._set_hover(self._hit(e.x_root - self.canvas.winfo_rootx(),
                                          e.y_root - self.canvas.winfo_rooty()))
                return
            w = w.master

    def _on_resize(self, e):
        if e.width != self.width:
            self.width = e.width
            self._draw(keep_scroll=True)
        else:
            self._set_region()

    def _set_region(self):
        self.canvas.configure(scrollregion=(0, 0, self.width, max(self.height, self.canvas.winfo_height())))

    # ---- drawing ----------------------------------------------------------
    def render(self, groups, empty_text, keep_scroll=False):
        self.groups, self.empty_text = groups, empty_text
        self._draw(keep_scroll)

    def _draw(self, keep_scroll):
        cv = self.canvas
        pos = cv.yview()[0]
        cv.delete("all")
        self.cards, self.hover, self.line = {}, None, None
        width = self.width - 6
        badge_w = tkfont.Font(family=MONO, size=12, weight="bold").measure("00")
        y = 0
        if not any(rows for _, _, rows in self.groups):
            cv.create_text(width // 2, 70, text=self.empty_text, fill=MUTED, font=(FONT, 10), justify="center")
            y = 140
        for title, color, rows in self.groups:
            if not rows:
                continue
            y += 18
            head = cv.create_text(0, y, text=title.upper(), fill=color, font=(FONT, 8, "bold"), anchor="w")
            count = cv.create_text(cv.bbox(head)[2], y, text=f"  {len(rows)}", fill=MUTED, font=(FONT, 8),
                                   anchor="w")
            cv.create_line(cv.bbox(count)[2] + 8, y, width, y, fill=LINE)
            y += 12
            for slot, item in rows:
                y = self._card(slot, item, y + 3, width, badge_w) + 3
        self.height = y
        self._set_region()
        cv.yview_moveto(pos if keep_scroll else 0)

    def _card(self, slot, item, y, width, badge_w):
        """Draw one card with its top at y, return its bottom."""
        cv = self.canvas
        rect = cv.create_rectangle(0, y, width, y, width=0)
        x = 16 + badge_w
        wrap = max(120, width - x - 62)
        cy = y + 9

        def put(text, font, fill):
            nonlocal cy
            drawn = cv.create_text(x, cy, text=text, font=font, fill=fill, anchor="nw", width=wrap)
            cy = cv.bbox(drawn)[3] + 2

        title = (item.get("title") or "").strip()
        if title:
            put(title, (FONT, 11, "bold"), FG)
        ph = self.app.photo(item, 320, 64) if item.get("image") else None
        if ph:
            cv.create_image(x, cy + 1, image=ph[0], anchor="nw")
            cy += ph[0].height() + 4
        elif item.get("image"):
            put("[image file missing]", (FONT, 10), DANGER)
        else:
            limit = 80 if title else 120
            one = plain(item["text"])
            one = one[:limit] + "…" if len(one) > limit else one
            put(one, (FONT, 9 if title else 10), MUTED if title else FG)
        ts = item.get("ts", 0)
        stamp = time.strftime("%H:%M" if time.strftime("%F", time.localtime(ts)) == time.strftime("%F")
                              else "%d %b %H:%M", time.localtime(ts))
        lines = item["text"].count("\n") + 1
        if item.get("image"):
            info = f"{stamp}  ·  image" + (f" {ph[1]}x{ph[2]}" if ph else "")
        else:
            info = f"{stamp}  ·  {len(item['text'])} chars" + (f"  ·  {lines} lines" if lines > 1 else "")
        if item.get("manual"):
            info += "  ·  snippet"
        put(info, (FONT, 8), MUTED)

        bottom = cy + 7
        middle = (y + bottom) // 2
        cv.coords(rect, 0, y, width, bottom)
        bar = cv.create_rectangle(0, y, 4, bottom, width=0)
        cv.create_text(12 + badge_w // 2, middle, text=str(slot) if slot <= 9 else "", fill=ACCENT,
                       font=(MONO, 12, "bold"))
        star = cv.create_text(width - 40, middle, font=(FONT, 13))
        close = cv.create_text(width - 17, middle, text="✕", font=(FONT, 10))
        self.cards[id(item)] = {"item": item, "y0": y, "y1": bottom, "rect": rect, "bar": bar,
                                "star": star, "close": close}
        self.paint(id(item))
        return bottom

    def paint(self, key):
        c = self.cards.get(key)
        if not c:
            return
        cv, item = self.canvas, c["item"]
        sel, pinned = item is self.app.sel, item.get("pinned")
        zone = self.hover[1] if self.hover and self.hover[0] == key else None
        bg = CARD_SEL if sel else (CARD_HOVER if zone else CARD)
        cv.itemconfigure(c["rect"], fill=bg)
        cv.itemconfigure(c["bar"], fill=ACCENT if sel else (GOLD if pinned else bg))
        cv.itemconfigure(c["star"], text="★" if pinned else "☆", fill=GOLD if pinned else MUTED)
        cv.itemconfigure(c["close"], fill=DANGER if zone == "close" else MUTED)

    def repaint_all(self):
        for k in self.cards:
            self.paint(k)

    # ---- mouse --------------------------------------------------------------
    def _hit(self, x, y):
        """(card key, "card" | "star" | "close") under a point of the visible canvas, or None."""
        cv, y = self.canvas, self.canvas.canvasy(y)
        for key, c in self.cards.items():
            if c["y0"] <= y < c["y1"] and 0 <= x < self.width - 6:
                for zone in ("star", "close"):
                    x0, y0, x1, y1 = cv.bbox(c[zone])
                    if x0 - 3 <= x <= x1 + 3 and y0 - 3 <= y <= y1 + 3:
                        return key, zone
                return key, "card"
        return None

    def _set_hover(self, hit):
        if hit == self.hover:
            return
        old, self.hover = self.hover, hit
        self.canvas.configure(cursor="hand2" if hit else "")
        for h in (old, hit):
            if h:
                self.paint(h[0])

    def _press(self, e):
        hit = self._hit(e.x, e.y)
        if not hit:
            return
        item = self.cards[hit[0]]["item"]
        if hit[1] == "star":
            self.app.root.after(1, lambda: self.app.toggle_pin(item))
        elif hit[1] == "close":
            self.app.root.after(1, lambda: self.app.delete_selected(item))
        else:
            self.app.select(item, focus=True)
            self.drag = {"item": item, "y0": e.y_root, "y": e.y_root, "active": False, "warned": False}

    def _double(self, e):
        hit = self._hit(e.x, e.y)
        if hit and hit[1] == "card":
            self.app.paste_selected()
        elif hit:
            self._press(e)          # two quick clicks on the star or the cross are still two clicks

    # ---- drag to reorder -----------------------------------------------------
    def _target(self, y_root):
        """(reference item, drop after it?, line y) for a pointer position."""
        y = self.canvas.canvasy(y_root - self.canvas.winfo_rooty())
        rows = [(it, self.cards[id(it)]) for it in self.app.visible if id(it) in self.cards]
        for it, c in rows:
            if y < (c["y0"] + c["y1"]) / 2:
                return it, False, max(0, c["y0"] - 3)
        if rows:
            it, c = rows[-1]
            return it, True, c["y1"] + 1
        return None, False, 0

    def _drag_motion(self, e):
        d = self.drag
        if not d:
            return
        d["y"] = e.y_root
        if not d["active"]:
            if abs(e.y_root - d["y0"]) < 8:
                return
            if self.app.search_var.get().strip():
                if not d["warned"]:
                    d["warned"] = True
                    self.app.status.set("Clear the search to rearrange clips")
                return
            d["active"] = True
            self.app.status.set("Drop it where you want it  -  drop into Pinned to pin")
            self._autoscroll()
        self._update_line()

    def _update_line(self):
        d = self.drag
        if not d or not d["active"]:
            return
        if self.line is None:
            self.line = self.canvas.create_rectangle(0, 0, 0, 0, fill=ACCENT, width=0)
        y = self._target(d["y"])[2]
        self.canvas.coords(self.line, 0, y, self.width - 6, y + 3)
        self.canvas.tag_raise(self.line)

    def _autoscroll(self):
        if self.auto_id:
            self.after_cancel(self.auto_id)
            self.auto_id = None
        d = self.drag
        if not d or not d["active"]:
            return
        top = self.canvas.winfo_rooty()
        bottom = top + self.canvas.winfo_height()
        if d["y"] < top + 30:
            self.canvas.yview_scroll(-1, "units")
            self._update_line()
        elif d["y"] > bottom - 30:
            self.canvas.yview_scroll(1, "units")
            self._update_line()
        self.auto_id = self.after(50, self._autoscroll)

    def _drag_end(self, e):
        d, self.drag = self.drag, None
        if not d or not d["active"]:
            return
        if self.auto_id:
            self.after_cancel(self.auto_id)
            self.auto_id = None
        if self.line is not None:
            self.canvas.delete(self.line)
            self.line = None
        ref, after, _ = self._target(e.y_root)
        # the list is about to be redrawn: let this event finish first
        self.after(1, lambda: self.app.move_item(d["item"], ref, after))

    def ensure_visible(self, item):
        c = self.cards.get(id(item))
        if not c:
            return
        top, bottom = c["y0"], c["y1"]
        total = max(1, self.height, self.canvas.winfo_height())
        vtop = self.canvas.canvasy(0)
        vh = self.canvas.winfo_height()
        if top < vtop:
            self.canvas.yview_moveto(max(0, (top - 30) / total))
        elif bottom > vtop + vh:
            self.canvas.yview_moveto((bottom - vh + 6) / total)


# ============================================================================
# Add / edit dialog
# ============================================================================
class SnippetDialog(tk.Toplevel):
    def __init__(self, app, item=None):
        super().__init__(app.root)
        self.app, self.item = app, item
        self.title("Edit snippet" if item else "New snippet")
        self.configure(bg=BG)
        self.geometry("480x440")
        self.minsize(400, 360)
        self.transient(app.root)
        if app.icon:
            self.iconphoto(False, app.icon)
        wrap = tk.Frame(self, bg=BG)
        wrap.pack(fill="both", expand=True, padx=18, pady=16)
        # pack order matters: header and buttons first so they never get squeezed out,
        # the text box takes whatever space is left
        heading(wrap, "Edit snippet" if item else "New snippet",
                "Give it a title, paste any time. New snippets are pinned automatically.").pack(side="top", anchor="w")
        row = tk.Frame(wrap, bg=BG)
        row.pack(side="bottom", fill="x")
        tk.Label(row, text="Ctrl+Enter to save", bg=BG, fg=MUTED, font=(FONT, 9)).pack(side="left")
        button(row, "Save", self.save, bg=ACCENT, hover="#9078ff", fg="#ffffff", padx=22).pack(side="right")
        button(row, "Cancel", self.destroy).pack(side="right", padx=8)
        section(wrap, "Title").pack(side="top", fill="x", pady=(14, 6))
        tbox = tk.Frame(wrap, bg=SURFACE, highlightthickness=1, highlightbackground=LINE, highlightcolor=ACCENT)
        tbox.pack(side="top", fill="x")
        self.title_entry = tk.Entry(tbox, bg=SURFACE, fg=FG, insertbackground=FG, relief="flat",
                                    font=(FONT, 12, "bold"), highlightthickness=0)
        self.title_entry.pack(fill="x", ipady=8, padx=10)
        if item and item.get("title"):
            self.title_entry.insert(0, item["title"])
        self.is_image = bool(item and item.get("image"))
        section(wrap, "Image" if self.is_image else "Text").pack(side="top", fill="x", pady=(14, 6))
        box = tk.Frame(wrap, bg=SURFACE, highlightthickness=1, highlightbackground=LINE, highlightcolor=ACCENT)
        box.pack(side="top", fill="both", expand=True, pady=(0, 12))
        if self.is_image:
            self.text = None
            ph = app.photo(item, 380, 200)
            self._ph = ph[0] if ph else None
            tk.Label(box, bg=SURFACE, fg=MUTED, font=(FONT, 9), **({"image": self._ph} if ph else
                     {"text": "image file missing"})).pack(expand=True)
            tk.Label(box, text="Image paste - only the title can be edited.", bg=SURFACE, fg=MUTED,
                     font=(FONT, 9)).pack(pady=(0, 8))
        else:
            self.text = tk.Text(box, wrap="word", bg=SURFACE, fg=FG, insertbackground=FG, relief="flat",
                                font=(MONO, 10), padx=10, pady=8, highlightthickness=0, undo=True,
                                width=10, height=4)
            self.text.pack(fill="both", expand=True)
            if item:
                self.text.insert("1.0", item["text"])
            self.text.bind("<Control-Return>", lambda e: (self.save(), "break")[1])
        self.bind("<Control-Return>", lambda e: self.save())
        self.title_entry.bind("<Return>", lambda e: ((self.text or self.title_entry).focus_set(), "break")[1])
        self.bind("<Escape>", lambda e: self.destroy())
        self.title_entry.focus_set()
        self.wait_visibility()  # X11 refuses a grab on a window that isn't mapped yet
        self.grab_set()

    def save(self):
        t = self.item["text"] if self.is_image else self.text.get("1.0", "end-1c")
        if not self.is_image and not t.strip():
            self.text.focus_set()
            return
        self.app.save_snippet(self.title_entry.get().strip(), t, self.item)
        self.destroy()


# ============================================================================
# Snake tab
# ============================================================================
class SnakeTab(tk.Frame):
    N, C = 22, 20
    KEYS = {37: (-1, 0), 38: (0, -1), 39: (1, 0), 40: (0, 1),
            65: (-1, 0), 87: (0, -1), 68: (1, 0), 83: (0, 1)}  # arrows + WASD (any layout)

    def __init__(self, master, best, on_best):
        super().__init__(master, bg=BG)
        self.best, self.on_best, self.after_id = best, on_best, None
        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", padx=16, pady=(4, 8))
        heading(top, "Snake", "Take a break. Best score is saved.", size=15).pack(side="left")
        chips = tk.Frame(top, bg=BG)
        chips.pack(side="right")
        self.score_lbl = self._chip(chips, "SCORE", TEAL)
        self.best_lbl = self._chip(chips, "BEST", GOLD)
        size = self.N * self.C
        frame = tk.Frame(self, bg=TEAL, padx=2, pady=2)
        frame.pack(pady=4)
        self.cv = tk.Canvas(frame, width=size, height=size, bg="#0a0c11", highlightthickness=0, takefocus=True)
        self.cv.pack()
        tk.Label(self, text="Arrows / WASD to steer    -    Space to start or pause", bg=BG, fg=MUTED,
                 font=(FONT, 9)).pack(pady=8)
        self.cv.bind("<KeyPress>", self.on_key)
        self.cv.bind("<Button-1>", lambda e: self.cv.focus_set())
        self.cv.bind("<FocusOut>", lambda e: self.pause())
        self.reset()

    def _chip(self, parent, caption, color):
        f = tk.Frame(parent, bg=CARD, padx=12, pady=4)
        f.pack(side="left", padx=4)
        tk.Label(f, text=caption, bg=CARD, fg=MUTED, font=(FONT, 7, "bold")).pack(anchor="w")
        v = tk.Label(f, text="0", bg=CARD, fg=color, font=(FONT, 14, "bold"))
        v.pack(anchor="w")
        return v

    def focus_game(self):
        self.cv.focus_set()

    def reset(self):
        mid = self.N // 2
        self.snake = [(mid, mid), (mid - 1, mid), (mid - 2, mid)]
        self.dir, self.queue, self.score, self.state = (1, 0), [], 0, "ready"
        self.food = self.spawn_food()
        self.cancel()
        self.draw()

    def spawn_food(self):
        free = [(x, y) for x in range(self.N) for y in range(self.N) if (x, y) not in self.snake]
        return random.choice(free) if free else None

    def cancel(self):
        if self.after_id:
            self.after_cancel(self.after_id)
            self.after_id = None

    def start(self):
        self.state = "running"
        self.schedule()

    def pause(self):
        if self.state == "running":
            self.state = "paused"
            self.cancel()
            self.draw()

    def schedule(self):
        self.cancel()
        self.after_id = self.after(max(65, 150 - self.score * 3), self.tick)

    def on_key(self, e):
        if e.keycode in self.KEYS:
            if self.state == "dead":
                return
            nd = self.KEYS[e.keycode]
            last = self.queue[-1] if self.queue else self.dir
            if nd != last and nd != (-last[0], -last[1]) and len(self.queue) < 3:
                self.queue.append(nd)
            if self.state in ("ready", "paused"):
                self.start()
        elif e.keycode in (32, 80):  # Space, P
            if self.state in ("ready", "paused"):
                self.start()
            elif self.state == "running":
                self.pause()
            else:
                self.reset()
                self.start()

    def tick(self):
        if self.queue:
            self.dir = self.queue.pop(0)
        hx, hy = self.snake[0]
        head = (hx + self.dir[0], hy + self.dir[1])
        eating = head == self.food
        body = self.snake if eating else self.snake[:-1]
        if not (0 <= head[0] < self.N and 0 <= head[1] < self.N) or head in body:
            self.state = "dead"
            self.draw()
            return
        self.snake.insert(0, head)
        if eating:
            self.score += 1
            if self.score > self.best:
                self.best = self.score
                self.on_best(self.best)
            self.food = self.spawn_food()
            if self.food is None:
                self.state = "dead"
        else:
            self.snake.pop()
        self.draw()
        if self.state == "running":
            self.schedule()

    def draw(self):
        c, cv = self.C, self.cv
        cv.delete("all")
        self.score_lbl.configure(text=str(self.score))
        self.best_lbl.configure(text=str(self.best))
        for x in range(self.N):
            for y in range(self.N):
                if (x + y) % 2:
                    cv.create_rectangle(x * c, y * c, x * c + c, y * c + c, fill="#0e1118", outline="")
        if self.food:
            fx, fy = self.food
            cv.create_oval(fx * c + 2, fy * c + 2, fx * c + c - 2, fy * c + c - 2, fill=PINK, outline="")
            cv.create_oval(fx * c + 6, fy * c + 5, fx * c + 10, fy * c + 9, fill="#ffb3d4", outline="")
        n = len(self.snake)
        for i, (x, y) in enumerate(self.snake):
            col = "#d9fff4" if i == 0 else lerp((45, 226, 179), (92, 140, 255), i / max(1, n - 1))
            pad = 1 if i else 0
            cv.create_rectangle(x * c + pad, y * c + pad, x * c + c - pad, y * c + c - pad, fill=col, outline="")
        text = {"ready": "Press Space or an arrow", "paused": "Paused",
                "dead": f"Game over  -  {self.score}\nSpace to play again"}.get(self.state)
        if text:
            s = self.N * c
            cv.create_rectangle(0, s // 2 - 42, s, s // 2 + 42, fill="#000000", stipple="gray50", outline="")
            cv.create_text(s // 2, s // 2, text=text, fill="#ffffff", justify="center",
                           font=(FONT, 14, "bold"))


# ============================================================================
# Shortcuts page
# ============================================================================
def build_shortcuts(parent):
    page = tk.Frame(parent, bg=BG)
    top = tk.Frame(page, bg=BG)
    top.pack(fill="x", padx=16, pady=(4, 6))
    heading(top, "Shortcuts", "Global ones use Ctrl+Alt+Shift so Discord never notices.", size=15).pack(anchor="w")

    glob = [
        (f"{HOTKEY_LABEL}+V", "Show / hide Clipboard Plus"),
        (f"{HOTKEY_LABEL}+1 ... 9", "Paste clip #1-#9 into the focused app"),
    ]
    if not IS_WIN:
        glob += [("clipboardplus --toggle", "Command behind the show/hide key"),
                 ("clipboardplus --paste N", "Command behind the paste keys")]
    groups = [
        ("Global  -  work in any app", ACCENT, glob),
        ("In the window", TEAL, [
            ("Ctrl+F", "Search"), ("Up / Down", "Move through clips"), ("Enter", "Paste selected clip"),
            ("Drag a card", "Reorder  -  drop in Pinned to pin"), ("Alt+Up / Alt+Down", "Move selected clip"),
            ("Ctrl+C", "Copy only (list focused)"), ("P", "Pin / unpin"), ("E", "Edit snippet"),
            ("Del", "Delete"), ("Ctrl+N", "New snippet"), ("Esc", "Minimize"),
        ]),
        ("Snake", PINK, [("Arrows / WASD", "Steer"), ("Space", "Start / pause / restart")]),
    ]
    for title, color, rows in groups:
        section(page, title, color).pack(fill="x", padx=16, pady=(14, 6))
        for keys, desc in rows:
            row = tk.Frame(page, bg=BG)
            row.pack(fill="x", padx=16, pady=2)
            tk.Label(row, text=keys, bg=SURFACE, fg=FG, font=(MONO, 10, "bold"), padx=10, pady=3,
                     width=24, anchor="w").pack(side="left")
            tk.Label(row, text=desc, bg=BG, fg=MUTED, font=(FONT, 10)).pack(side="left", padx=12)
    return page


# ============================================================================
# Main app
# ============================================================================
class App:
    def __init__(self, ipc_sock=None):
        self.data = load_data()
        self.items = self.data["items"]          # newest first
        self.last_seen = None
        self.sel = None
        self.visible = []
        self.thumbs = {}
        self.hk_queue = queue.Queue()

        self.root = tk.Tk()
        self.root.title(APP)
        pick_fonts(self.root)
        self.root.geometry(f"500x{min(800, self.root.winfo_screenheight() - 90)}")
        self.root.minsize(450, 560)
        self.root.configure(bg=BG)
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self.icon = tk.PhotoImage(data=ICON_B64) if ICON_B64 else None
        if self.icon:
            self.root.iconphoto(True, self.icon)
        self._style()
        self._build()

        if IS_WIN:
            self.hotkeys = Hotkeys(self.hk_queue)
            self.hotkeys.start()
            self.hotkeys.ready.wait(2)
            if self.hotkeys.failed:
                self.status.set(f"Hotkey busy in another app: {', '.join(self.hotkeys.failed)}")
        if ipc_sock:
            IpcServer(ipc_sock, self.hk_queue).start()

        self.refresh()
        self.root.after(100, self.poll_clipboard)
        self.root.after(50, self.pump_hotkeys)

    # ---- layout -------------------------------------------------------------
    def _style(self):
        s = ttk.Style(self.root)
        s.theme_use("clam")
        s.configure("Vertical.TScrollbar", background=CARD, troughcolor=BG, borderwidth=0,
                    arrowcolor=MUTED, gripcount=0, relief="flat")
        s.map("Vertical.TScrollbar", background=[("active", CARD_HOVER)])

    def _build(self):
        r = self.root
        # header
        hdr = tk.Frame(r, bg=BG)
        hdr.pack(fill="x", padx=16, pady=(14, 4))
        if self.icon:
            small = self.icon.subsample(2, 2)
            self._logo = small
            tk.Label(hdr, image=small, bg=BG).pack(side="left", padx=(0, 10))
        titles = tk.Frame(hdr, bg=BG)
        titles.pack(side="left")
        tk.Label(titles, text="Clipboard Plus", bg=BG, fg=FG, font=(FONT, 17, "bold")).pack(anchor="w")
        self.subtitle = tk.StringVar()
        tk.Label(titles, textvariable=self.subtitle, bg=BG, fg=MUTED, font=(FONT, 9)).pack(anchor="w")
        tk.Label(hdr, text=f"{HOTKEY_LABEL}+V", bg=SURFACE, fg=MUTED, font=(MONO, 9), padx=9,
                 pady=4).pack(side="right")

        # nav
        nav = tk.Frame(r, bg=BG)
        nav.pack(fill="x", padx=16, pady=(8, 0))
        self.nav = {}
        for key, label in (("clips", "Clipboard"), ("snake", "Snake"), ("keys", "Shortcuts")):
            b = tk.Label(nav, text=label, font=(FONT, 10, "bold"), padx=16, pady=7, cursor="hand2")
            b.pack(side="left", padx=(0, 6))
            b.bind("<Button-1>", lambda e, k=key: self.show_page(k))
            self.nav[key] = b
        tk.Frame(r, bg=LINE, height=1).pack(fill="x", padx=16, pady=(8, 8))

        # status bar (packed first at bottom)
        bar = tk.Frame(r, bg=SURFACE)
        bar.pack(side="bottom", fill="x")
        self.status = tk.StringVar(value="Watching the clipboard")
        tk.Label(bar, textvariable=self.status, bg=SURFACE, fg=TEAL, font=(FONT, 9), padx=16, pady=6,
                 anchor="w").pack(side="left")
        tk.Label(bar, text="Esc  minimize", bg=SURFACE, fg=MUTED, font=(FONT, 9), padx=16).pack(side="right")

        self.host = tk.Frame(r, bg=BG)
        self.host.pack(fill="both", expand=True)
        self.pages = {"clips": self._build_clips(), "keys": build_shortcuts(self.host)}
        self.snake = SnakeTab(self.host, self.data["snake_best"], self.save_best)
        self.pages["snake"] = self.snake

        r.bind("<Control-f>", lambda e: self.focus_search())
        r.bind("<Control-n>", lambda e: self.new_snippet())
        r.bind("<Escape>", lambda e: r.iconify())
        r.bind("<Unmap>", lambda e: self.snake.pause() if e.widget is r else None)
        self.show_page("clips")

    def _build_clips(self):
        page = tk.Frame(self.host, bg=BG)
        pad = dict(padx=16)

        top = tk.Frame(page, bg=BG)
        top.pack(fill="x", pady=(0, 8), **pad)
        heading(top, "History", "Drag cards to reorder.").pack(side="left")
        button(top, "Clear", self.clear_unpinned, padx=12).pack(side="right")
        imp = button(top, "Import  \u25be", lambda: self.import_menu(imp), padx=12)
        imp.pack(side="right", padx=8)
        button(top, "+  New", self.new_snippet, bg=ACCENT, hover="#9078ff", fg="#ffffff").pack(side="right")

        sbox = tk.Frame(page, bg=SURFACE, highlightthickness=1, highlightbackground=LINE, highlightcolor=ACCENT)
        sbox.pack(fill="x", pady=(0, 6), **pad)
        tk.Label(sbox, text="Search", bg=SURFACE, fg=MUTED, font=(FONT, 9), padx=10).pack(side="left")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self.refresh())
        self.search = tk.Entry(sbox, textvariable=self.search_var, bg=SURFACE, fg=FG, insertbackground=FG,
                               relief="flat", font=(FONT, 11), highlightthickness=0)
        self.search.pack(side="left", fill="x", expand=True, ipady=7, padx=(0, 8))
        self.search.bind("<Down>", lambda e: self.search_down())
        self.search.bind("<Return>", lambda e: self.paste_selected())

        # packed before the list and the preview, so a short window squeezes those and keeps the buttons
        acts = tk.Frame(page, bg=BG)
        acts.pack(side="bottom", fill="x", pady=(8, 10), **pad)
        button(acts, "Paste", self.paste_selected, bg=ACCENT, hover="#9078ff", fg="#ffffff", padx=22).pack(side="left")
        button(acts, "Copy", self.copy_selected).pack(side="left", padx=6)
        button(acts, "Pin", self.toggle_pin).pack(side="left")
        button(acts, "Edit", self.edit_selected).pack(side="left", padx=6)
        button(acts, "Delete", self.delete_selected, fg=DANGER).pack(side="left")

        self.list = CardList(page, self)
        self.list.pack(fill="both", expand=True, padx=(16, 10))

        section(page, "Preview").pack(fill="x", pady=(10, 6), **pad)
        self.preview = tk.Text(page, height=9, wrap="word", bg=SURFACE, fg=FG, relief="flat",
                               font=(FONT, 10), padx=10, pady=8, state="disabled", highlightthickness=0,
                               spacing1=1, spacing3=1)
        self.preview.pack(fill="x", **pad)
        setup_markdown_tags(self.preview)

        return page

    def show_page(self, key):
        for k, f in self.pages.items():
            f.pack_forget()
        self.pages[key].pack(fill="both", expand=True)
        for k, b in self.nav.items():
            on = k == key
            b.configure(bg=ACCENT if on else BG, fg="#ffffff" if on else MUTED)
        self.page = key
        if key == "snake":
            self.root.after(60, self.snake.focus_game)
        else:
            self.snake.pause()

    # ---- data ---------------------------------------------------------------
    def ordered(self):
        """Pinned first, then newest first. This order defines the 1..9 hotkeys."""
        return sorted(self.items, key=lambda i: not i.get("pinned"))

    def persist(self):
        save_data(self.data)

    def save_best(self, best):
        self.data["snake_best"] = best
        self.persist()

    def add_clip(self, text):
        if not text.strip() or len(text) > MAX_LEN:
            return
        pinned, manual, title = False, False, ""
        for it in self.items:
            if it["text"] == text:
                pinned, manual, title = it.get("pinned", False), it.get("manual", False), it.get("title", "")
                self.items.remove(it)
                break
        new = {"text": text, "pinned": pinned, "ts": time.time()}
        if manual:
            new["manual"] = True
        if title:
            new["title"] = title
        self.items.insert(0, new)
        for extra in [i for i in self.items if not i.get("pinned")][MAX_ITEMS:]:
            self.items.remove(extra)
        self.persist()
        self.refresh(select=new)

    # ---- clipboard ----------------------------------------------------------
    def poll_clipboard(self):
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            text = None  # empty or non-text clipboard
        if text and text != self.last_seen:
            self.last_seen = text
            self.add_clip(text)
        self.root.after(POLL_MS, self.poll_clipboard)

    def set_clipboard(self, text):
        self.last_seen = text  # our own copy shouldn't be re-added or reordered
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()

    def put(self, item):
        """Put a clip (text or image) on the system clipboard. False if that failed."""
        if item.get("image"):
            ok = set_image_clipboard(os.path.join(img_dir(), item["image"]))
            self.last_seen = None
            if not ok:
                self.status.set("Couldn't copy the image" + ("" if IS_WIN else " (install xclip or wl-clipboard)"))
            return ok
        self.set_clipboard(item["text"])
        return True

    def photo(self, item, max_w, max_h):
        """(PhotoImage scaled to fit, full width, full height) or None - cached."""
        key = (item["image"], max_w, max_h)
        if key not in self.thumbs:
            try:
                img = tk.PhotoImage(master=self.root, file=os.path.join(img_dir(), item["image"]))
            except tk.TclError:
                self.thumbs[key] = None
            else:
                w, h = img.width(), img.height()
                f = max(1, math.ceil(w / max_w), math.ceil(h / max_h))
                self.thumbs[key] = (img.subsample(f, f) if f > 1 else img, w, h)
        return self.thumbs[key]

    # ---- import ---------------------------------------------------------------
    def import_menu(self, widget):
        m = tk.Menu(self.root, tearoff=0, bg=SURFACE, fg=FG, activebackground=ACCENT,
                    activeforeground="#ffffff", bd=0, font=(FONT, 10))
        m.add_command(label="Pastes from a .zip ...", command=self.import_zip)
        m.add_command(label="Pastes from a folder ...", command=self.import_folder)
        m.add_separator()
        m.add_command(label="Image (PNG / GIF) ...", command=self.import_image)
        try:
            m.tk_popup(widget.winfo_rootx(), widget.winfo_rooty() + widget.winfo_height())
        finally:
            m.grab_release()

    def import_zip(self):
        p = filedialog.askopenfilename(parent=self.root, title="Choose a .zip with pastes",
                                       filetypes=[("Zip archive", "*.zip"), ("All files", "*.*")])
        if p:
            self.import_pastes(p)

    def import_folder(self):
        p = filedialog.askdirectory(parent=self.root, title="Choose a folder with pastes")
        if p:
            self.import_pastes(p)

    def import_image(self):
        p = filedialog.askopenfilename(parent=self.root, title="Choose an image",
                                       filetypes=[("PNG / GIF", "*.png *.gif")])
        if p:
            self.import_pastes(p)

    @staticmethod
    def read_entries(source):
        """[(file name, bytes)] from a folder, a .zip or a single file. Names only, nothing is extracted to disk."""
        out = []
        if os.path.isdir(source):
            for fn in os.listdir(source):
                p = os.path.join(source, fn)
                if os.path.isfile(p) and os.path.getsize(p) <= MAX_FILE:
                    with open(p, "rb") as f:
                        out.append((fn, f.read()))
        elif zipfile.is_zipfile(source):
            with zipfile.ZipFile(source) as z:
                for zi in z.infolist()[:500]:
                    name = os.path.basename(zi.filename.replace("\\", "/"))
                    if name and not zi.is_dir() and zi.file_size <= MAX_FILE:
                        out.append((name, z.read(zi)))
        else:
            with open(source, "rb") as f:
                out.append((os.path.basename(source), f.read(MAX_FILE)))
        out.sort(key=lambda e: e[0].lower())
        return out

    def import_pastes(self, source):
        """Every text file becomes a pinned paste (file name = title); PNG/GIF files become image pastes."""
        try:
            entries = self.read_entries(source)
        except (OSError, zipfile.BadZipFile) as e:
            self.status.set(f"Import failed: {e}")
            return
        have = {(i.get("title", ""), i["text"], i.get("image", "")) for i in self.items}
        new, n_text, n_img, dupes, skipped = [], 0, 0, 0, 0
        now = time.time()
        for name, data in entries:
            ext = os.path.splitext(name.lower())[1]
            if ext in IMG_EXT:
                fname = hashlib.sha1(data).hexdigest()[:12] + ext
                os.makedirs(img_dir(), exist_ok=True)
                path = os.path.join(img_dir(), fname)
                fresh = not os.path.exists(path)
                if fresh:
                    with open(path, "wb") as f:
                        f.write(data)
                if self.photo({"image": fname}, 10, 10) is None:   # not a picture Tk can read
                    if fresh:
                        os.remove(path)
                    skipped += 1
                    continue
                title, text, image = title_from(os.path.splitext(name)[0], ""), "", fname
            else:
                try:
                    if b"\0" in data:
                        raise ValueError
                    text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n").strip()
                except (ValueError, UnicodeDecodeError):
                    skipped += 1
                    continue
                if not text:
                    skipped += 1
                    continue
                title, image = title_from(name, text), ""
            if (title, text, image) in have:
                dupes += 1
                continue
            have.add((title, text, image))
            item = {"text": text, "title": title, "pinned": True, "manual": True, "ts": now}
            if image:
                item["image"] = image
                n_img += 1
            else:
                n_text += 1
            new.append(item)
        if new:
            self.items[:0] = new
            self.persist()
            self.search_var.set("")
            self.refresh(select=new[0])
        msg = f"Imported {n_text} pastes" + (f" and {n_img} images" if n_img else "")
        if dupes or skipped:
            msg += f"  ({dupes} already there, {skipped} skipped)"
        self.status.set(msg if new else f"Nothing new to import  ({dupes} already there, {skipped} skipped)")
        return len(new)

    # ---- list state ---------------------------------------------------------
    def refresh(self, select=None, keep_scroll=False):
        order = self.ordered()
        q = self.search_var.get().strip().lower()
        rows = [(i + 1, it) for i, it in enumerate(order) if not q or q in it["text"].lower() or q in it.get("title", "").lower()][:MAX_RENDER]
        self.visible = [it for _, it in rows]
        if select is not None and select in self.visible:
            self.sel = select
        elif self.sel not in self.visible:
            self.sel = self.visible[0] if self.visible else None
        if q:
            groups = [("Results", ACCENT, rows)]
        else:
            groups = [("Pinned", GOLD, [r for r in rows if r[1].get("pinned")]),
                      ("Recent", MUTED, [r for r in rows if not r[1].get("pinned")])]
        self.list.render(groups, "No matches." if q else
                         "Nothing here yet.\nCopy something, or add your own snippet.", keep_scroll)
        pins = sum(1 for i in self.items if i.get("pinned"))
        self.subtitle.set(f"{len(self.items)} clips   ·   {pins} pinned   ·   saved automatically")
        self.show_preview()

    def select(self, item, focus=False):
        self.sel = item
        self.list.repaint_all()
        self.list.ensure_visible(item)
        self.show_preview()
        if focus:
            self.list.canvas.focus_set()

    def ensure_selection(self):
        if self.sel is None and self.visible:
            self.select(self.visible[0])

    def _move(self, delta):
        if not self.visible:
            return "break"
        i = next((k for k, it in enumerate(self.visible) if it is self.sel), -1)
        self.select(self.visible[max(0, min(len(self.visible) - 1, i + delta))])
        return "break"

    def key_up(self):
        return self._move(-1)

    def key_down(self):
        return self._move(1)

    def search_down(self):
        self.list.canvas.focus_set()
        self.ensure_selection()
        return "break"

    def focus_search(self):
        self.show_page("clips")
        self.search.focus_set()
        self.search.select_range(0, "end")

    def show_preview(self):
        p = self.preview
        p.configure(state="normal")
        p.delete("1.0", "end")
        self._prev_img = None
        if self.sel:
            t = (self.sel.get("title") or "").strip()
            first = plain(next((ln for ln in self.sel["text"].splitlines() if ln.strip()), "")).strip(" :")
            if t and t != first:      # don't repeat the title when the paste already starts with it
                p.insert("end", t + "\n", "ptitle")
            if self.sel.get("image"):
                ph = self.photo(self.sel, 420, 145)
                if ph:
                    self._prev_img = ph[0]
                    p.image_create("end", image=ph[0])
                else:
                    p.insert("end", "[image file missing]")
            else:
                render_markdown(p, self.sel["text"][:4000])
        p.configure(state="disabled")

    # ---- actions ------------------------------------------------------------
    def toggle_pin(self, item=None):
        it = item or self.sel
        if it:
            it["pinned"] = not it.get("pinned", False)
            self.persist()
            self.refresh(select=it, keep_scroll=True)
            self.status.set("Pinned." if it["pinned"] else "Unpinned.")
        return "break"

    def delete_selected(self, item=None):
        it = item or self.sel
        if it:
            idx = self.visible.index(it) if it in self.visible else 0
            self.items.remove(it)
            img = it.get("image")
            if img and not any(i.get("image") == img for i in self.items):
                try:
                    os.remove(os.path.join(img_dir(), img))
                except OSError:
                    pass
            self.persist()
            self.sel = None
            self.refresh(keep_scroll=True)
            if self.visible:
                self.select(self.visible[min(idx, len(self.visible) - 1)])
            self.status.set("Deleted.")
        return "break"

    def clear_unpinned(self):
        n = sum(1 for i in self.items if not i.get("pinned"))
        if n and messagebox.askyesno(APP, f"Delete {n} unpinned clips? Pinned ones stay."):
            self.items[:] = [i for i in self.items if i.get("pinned")]
            self.persist()
            self.refresh()
            self.status.set(f"Cleared {n} clips.")

    def move_item(self, item, ref, after=False):
        """Put item before/after ref. Landing inside the pinned block pins it, inside Recent unpins it."""
        if ref is None or ref is item or item not in self.items:
            return
        order = self.ordered()
        pinned_n = sum(1 for i in order if i.get("pinned") and i is not item)
        order.remove(item)
        idx = order.index(ref) + (1 if after else 0)
        was = item.get("pinned", False)
        if idx < pinned_n:
            item["pinned"] = True
        elif idx > pinned_n:
            item["pinned"] = False
        self.items[:] = order[:idx] + [item] + order[idx:]
        self.persist()
        self.refresh(select=item, keep_scroll=True)
        now = item.get("pinned", False)
        self.status.set("Moved and pinned." if now and not was else
                        "Moved and unpinned." if was and not now else "Moved.")

    def nudge(self, delta):
        if not self.sel or self.search_var.get().strip():
            return "break"
        try:
            i = next(k for k, it in enumerate(self.visible) if it is self.sel)
        except StopIteration:
            return "break"
        j = i + delta
        if 0 <= j < len(self.visible):
            self.move_item(self.sel, self.visible[j], after=delta > 0)
        return "break"

    def new_snippet(self):
        SnippetDialog(self)

    def edit_selected(self):
        if self.sel:
            SnippetDialog(self, self.sel)
        return "break"

    def save_snippet(self, title, text, item=None):
        if item:
            item["text"] = text
            item["manual"] = True
            if title:
                item["title"] = title
            else:
                item.pop("title", None)
            self.persist()
            self.refresh(select=item, keep_scroll=True)
            self.status.set("Snippet updated.")
            return
        for old in [i for i in self.items if i["text"] == text]:
            self.items.remove(old)
        new = {"text": text, "pinned": True, "manual": True, "ts": time.time()}
        if title:
            new["title"] = title
        self.items.insert(0, new)
        self.persist()
        self.search_var.set("")
        self.refresh(select=new)
        self.status.set("Snippet added and pinned.")

    def copy_selected(self):
        if self.sel and self.put(self.sel):
            self.status.set("Copied to clipboard.")
        return "break"

    def paste_selected(self):
        """Copy the selected clip, give focus back to the previous app and paste."""
        if not self.sel or not self.put(self.sel):
            return "break"
        self.root.iconify()
        self.root.after(280, self.do_paste)
        return "break"

    def do_paste(self):
        if not send_paste():
            self.status.set("Copied - press Ctrl+V (install xdotool or ydotool for auto-paste)")
            self.root.after(5000, lambda: self.status.set("Watching the clipboard"))

    # ---- hotkeys ------------------------------------------------------------
    def pump_hotkeys(self):
        try:
            while True:
                name = self.hk_queue.get_nowait()
                if name == "toggle":
                    self.toggle_window()
                elif name == "show":
                    self.show_window()
                elif name.startswith("paste"):
                    self.paste_slot(int(name[5:]))
        except queue.Empty:
            pass
        self.root.after(40, self.pump_hotkeys)

    def toggle_window(self):
        if self.root.state() == "normal" and self.root.focus_displayof():
            self.root.iconify()
            return
        self.show_window()

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(150, lambda: self.root.attributes("-topmost", False))
        self.root.focus_force()
        self.focus_search()

    def paste_slot(self, n):
        order = self.ordered()
        if n > len(order):
            return
        if self.put(order[n - 1]):
            self.wait_release_then_paste(time.time())

    def wait_release_then_paste(self, t0):
        # the hotkey's own Ctrl/Alt/Shift are still down: wait so the target gets a clean Ctrl+V
        if modifiers_held() and time.time() - t0 < 1.5:
            self.root.after(25, lambda: self.wait_release_then_paste(t0))
            return
        self.root.after(30 if IS_WIN else 150, self.do_paste)

    def quit(self):
        self.persist()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


USAGE = """Clipboard Plus
  clipboardplus              start (or bring the running window to the front)
  clipboardplus --toggle     show / hide the window of the running instance
  clipboardplus --show       show the window
  clipboardplus --paste N    paste item N (1-9) into the focused app
"""


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    cmd = "show"
    if args[:1] == ["--toggle"]:
        cmd = "toggle"
    elif args[:1] == ["--show"] or not args:
        cmd = "show"
    elif args[:1] == ["--paste"] and len(args) == 2 and args[1] in tuple("123456789"):
        cmd = "paste " + args[1]
    else:
        print(USAGE)
        return 2
    if ipc_send(cmd):          # already running: talk to it and exit
        return 0
    if cmd.startswith("paste"):
        print("Clipboard Plus is not running.")
        return 1
    App(ipc_listen()).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
