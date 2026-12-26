"""The control window: one switch, a few dials, a scope and a log.

Plain tkinter, so there is nothing extra to install. Streaming runs on the
engine's own thread (see ``engine.py``); this file only reads numbers ten times
a second and turns clicks and keys into commands.
"""

from __future__ import annotations

import ctypes
import math
import sys
import time
import tkinter as tk
import tkinter.font as tkfont
from ctypes import wintypes
from pathlib import Path
from typing import Callable, List, Optional

import numpy as np

from airout import __version__, config, single
from airout.player import (
    LATENCY_STEP_MS,
    MAX_BUFFER_MS,
    MIN_BUFFER_MS,
    MIN_LATENCY_MS,
    VOLUME_STEP,
    apply_setting,
    saved_options,
)

# phosphor on black
BG = "#030603"
FG = "#3dff7c"
MID = "#1f9c4a"
DIM = "#12552a"
FAINT = "#0a2714"
AMBER = "#ffb428"
RED = "#ff4466"

TITLE = "airout"
ICON = Path(__file__).with_name("airout.ico")
ENGAGE_SCANS = 20  # with --engage, keep looking for the speaker this many times
RESCAN_MS = 6000
MAX_LATENCY_SLIDER = 1000
LOG_LINES = 200
PHASES = {
    "idle": ("STANDBY", MID),
    "scanning": ("SCANNING", AMBER),
    "connecting": ("LINKING", AMBER),
    "live": ("LIVE", FG),
}


def _clock(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


class Slider(tk.Canvas):
    """A row of cells; click or drag to set. Reports (value, finished)."""

    def __init__(self, parent, low, high, step, on_change, cells=26, cell=(9, 14)) -> None:
        self._cells = cells
        self._cw, self._ch = cell
        self._gap = max(2, self._cw // 4)
        width = cells * (self._cw + self._gap) - self._gap
        super().__init__(
            parent, width=width, height=self._ch, bg=BG, highlightthickness=0, cursor="hand2"
        )
        self.low, self.high, self.step = low, high, step
        self._on_change = on_change
        self._lit = -1
        self.value = low
        self.dragging = False
        self._hold = 0.0
        self.enabled = True
        self._rects = [
            self.create_rectangle(
                i * (self._cw + self._gap), 0, i * (self._cw + self._gap) + self._cw, self._ch,
                fill=FAINT, width=0,
            )
            for i in range(cells)
        ]
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<ButtonRelease-1>", self._release)

    @property
    def busy(self) -> bool:
        """True during a drag and just after it, while the new value takes effect."""
        return self.dragging or time.perf_counter() < self._hold

    def set(self, value: float) -> None:
        """Show a value that came from elsewhere (ignored while the user has hold of it)."""
        if not self.busy:
            self._show(value)

    def enable(self, enabled: bool) -> None:
        if enabled != self.enabled:
            self.enabled = enabled
            self._lit = -1
            self._show(self.value)

    def _show(self, value: float) -> None:
        self.value = max(self.low, min(self.high, value))
        span = (self.high - self.low) or 1
        lit = round((self.value - self.low) / span * self._cells)
        if self.value > self.low:
            lit = max(1, lit)
        if lit == self._lit:
            return
        self._lit = lit
        on = FG if self.enabled else DIM
        for i, rect in enumerate(self._rects):
            self.itemconfigure(rect, fill=on if i < lit else FAINT)

    def _at(self, x: float) -> float:
        fraction = max(0.0, min(1.0, x / max(1, self.winfo_width())))
        raw = self.low + fraction * (self.high - self.low)
        return max(self.low, min(self.high, round(raw / self.step) * self.step))

    def _press(self, event) -> None:
        if self.enabled:
            self.dragging = True
            self._drag(event)

    def _drag(self, event) -> None:
        if self.dragging:
            value = self._at(event.x)
            if value != self.value:
                self._show(value)
                self._on_change(value, False)

    def _release(self, event) -> None:
        if self.dragging:
            self.dragging = False
            self._hold = time.perf_counter() + 0.6
            self._on_change(self.value, True)


class App:
    def __init__(self, engine, engage: bool = False, minimized: bool = False) -> None:
        self.engine = engine
        self.options = engine.options
        self._want_engage = engage
        self._scans_left = ENGAGE_SCANS if engage else 0
        self._preferred = config.load().get("speaker")
        self._selected: Optional[str] = self._preferred
        self._receivers: List = []
        self._outputs: List = []
        self._out_rows: dict = {}
        self._phase = "idle"
        self._texts: dict = {}
        self._volume_sent = 0.0
        self._cpu = (time.perf_counter(), time.process_time(), 0.0)
        self._ticks = 0
        self._closed = False
        self._fill = 0.0
        self.engine_target = None
        self.claim: Optional[single.Claim] = None  # set by run(): how another start calls us

        try:
            # crisp text on high-DPI screens, and a taskbar button of its own
            # rather than one shared with every other Python program
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("airout.gui")
        except (AttributeError, OSError):
            pass
        self.root = root = tk.Tk()
        root.title(TITLE)
        root.configure(bg=BG)
        self._scale = root.winfo_fpixels("1i") / 96.0
        family = "Cascadia Mono" if "Cascadia Mono" in tkfont.families() else "Consolas"
        self.font = tkfont.Font(family=family, size=10)
        self.small = tkfont.Font(family=family, size=9)
        self.big = tkfont.Font(family=family, size=13, weight="bold")

        self._build()
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Key>", self._key)
        root.resizable(False, False)
        self._dark_title_bar()  # last: changing window styles makes Tk rebuild the frame
        if minimized:
            root.iconify()

        engine.start()
        engine.send("scan")
        self._log("airout %s // control window" % __version__)
        root.after(50, self._tick)

    # --- construction -------------------------------------------------------

    def _px(self, n: float) -> int:
        return int(round(n * self._scale))

    def _label(self, parent, text="", fg=FG, font=None, **kw) -> tk.Label:
        return tk.Label(parent, text=text, fg=fg, bg=BG, font=font or self.font, bd=0, **kw)

    def _box(self, parent, title: str) -> tk.Frame:
        """A framed section with its name in the top-left corner."""
        outer = tk.Frame(parent, bg=BG, highlightbackground=DIM, highlightthickness=1)
        self._label(outer, f"// {title}", fg=MID, font=self.small).pack(
            anchor="w", padx=self._px(10), pady=(self._px(6), 0)
        )
        inner = tk.Frame(outer, bg=BG)
        inner.pack(fill="both", expand=True, padx=self._px(12), pady=(self._px(4), self._px(10)))
        outer.inner = inner
        return outer

    def _button(self, parent, text: str, command: Callable, font=None, fg=FG) -> tk.Label:
        button = tk.Label(
            parent, text=text, fg=fg, bg=BG, font=font or self.font, cursor="hand2",
            padx=self._px(10), pady=self._px(3),
            highlightbackground=DIM, highlightthickness=1,
        )
        button.bind("<Button-1>", lambda event: command())
        button.bind("<Enter>", lambda event: button.configure(bg=FAINT))
        button.bind("<Leave>", lambda event: button.configure(bg=BG))
        return button

    def _build(self) -> None:
        px = self._px
        root = self.root
        pad = px(14)

        # header: name, state, clock
        head = tk.Frame(root, bg=BG)
        head.pack(fill="x", padx=pad, pady=(px(12), px(8)))
        self.name = self._label(head, "airout_", font=self.big)
        self.name.pack(side="left")
        self._label(head, f"  v{__version__}  system audio -> airplay", fg=MID).pack(side="left")
        self.clock = self._label(head, "", fg=MID)
        self.clock.pack(side="right")
        self.state = self._label(head, "[ STANDBY ]", fg=MID, font=self.big)
        self.state.pack(side="right", padx=(0, px(12)))

        top = tk.Frame(root, bg=BG)
        top.pack(fill="x", padx=pad)

        # receivers
        targets = self._box(top, "RECEIVERS")
        targets.pack(side="left", fill="both", expand=True, padx=(0, px(10)))
        self.rows = tk.Frame(targets.inner, bg=BG)
        self.rows.pack(fill="x", anchor="n")
        self.empty = self._label(self.rows, "searching...", fg=MID)
        self.empty.grid(row=0, column=0, sticky="w")
        foot = tk.Frame(targets.inner, bg=BG)
        foot.pack(fill="x", side="bottom", pady=(px(10), 0))
        self.rescan = self._button(foot, "RESCAN", lambda: self._send("scan"), font=self.small, fg=MID)
        self.rescan.pack(side="left")
        # a stereo pair: both speakers, and which of them is the left one
        self.swap = self._label(foot, "", cursor="hand2", font=self.small)
        self.swap.pack(side="right")
        self.swap.bind("<Button-1>", lambda event: self._send("swap", None))
        self.stereo = self._label(foot, "", cursor="hand2", font=self.small)
        self.stereo.pack(side="right", padx=(px(12), px(12)))
        self.stereo.bind("<Button-1>", lambda event: self._send("stereo", None))

        # scope and level
        signal = self._box(top, "SIGNAL")
        signal.pack(side="left", fill="y")
        self._sw, self._sh = px(300), px(96)
        self.scope = tk.Canvas(
            signal.inner, width=self._sw, height=self._sh, bg=BG,
            highlightbackground=FAINT, highlightthickness=1,
        )
        self.scope.pack()
        for i in range(1, 6):
            x = self._sw * i / 6
            self.scope.create_line(x, 0, x, self._sh, fill=FAINT)
        for i in range(1, 4):
            y = self._sh * i / 4
            self.scope.create_line(0, y, self._sw, y, fill=FAINT)
        flat = [0, self._sh / 2, self._sw, self._sh / 2]
        self._glow = self.scope.create_line(*flat, fill=DIM, width=px(3))
        self._trace = self.scope.create_line(*flat, fill=FG, width=1)
        self._flat = True
        meter = tk.Frame(signal.inner, bg=BG)
        meter.pack(fill="x", pady=(px(8), 0))
        self._label(meter, "LVL", fg=MID, font=self.small).pack(side="left")
        self._mcells = 32
        cw, gap, ch = px(6), px(2), px(10)
        self.meter = tk.Canvas(
            meter, width=self._mcells * (cw + gap) - gap, height=ch, bg=BG, highlightthickness=0
        )
        self.meter.pack(side="left", padx=px(8))
        self._mrects = [
            self.meter.create_rectangle(i * (cw + gap), 0, i * (cw + gap) + cw, ch, fill=FAINT, width=0)
            for i in range(self._mcells)
        ]
        self._mlit = 0
        self.db = self._label(meter, "-inf dB", fg=MID, font=self.small, width=8, anchor="e")
        self.db.pack(side="right")

        # the switch
        self.switch = self._button(root, "[  ENGAGE  ]", self.toggle, font=self.big)
        self.switch.configure(pady=px(9))
        self.switch.pack(fill="x", padx=pad, pady=px(10))

        # where Windows itself plays: this is the sound that goes to the receiver
        output = self._box(root, "PC OUTPUT   click a device to make windows play there")
        output.pack(fill="x", padx=pad, pady=(0, px(10)))
        self.outs = tk.Frame(output.inner, bg=BG)
        self.outs.pack(fill="x", anchor="w")
        self.mute = self._label(output.inner, "", cursor="hand2")
        self.mute.pack(anchor="w", pady=(px(6), 0))
        self.mute.bind("<Button-1>", lambda event: self._toggle_mute())

        # dials
        control = self._box(root, "CONTROL")
        control.pack(fill="x", padx=pad)
        grid = control.inner
        cell = (px(9), px(14))
        self.sliders = {}
        self.readouts = {}
        self.notes = {}
        dials = (
            ("volume", "VOLUME", 0, 100, 1),
            ("latency", "LATENCY", MIN_LATENCY_MS, MAX_LATENCY_SLIDER, 10),
            ("buffer", "BUFFER", MIN_BUFFER_MS, min(100, MAX_BUFFER_MS), 5),
            ("max_volume", "CEILING", 1, 100, 1),
        )
        for row, (key, title, low, high, step) in enumerate(dials):
            self._label(grid, title, fg=MID, width=9, anchor="w").grid(
                row=row, column=0, sticky="w", pady=px(4)
            )
            slider = Slider(
                grid, low, high, step,
                lambda value, done, key=key: self._dial(key, value, done), cell=cell,
            )
            slider.grid(row=row, column=1, padx=(0, px(12)))
            self.sliders[key] = slider
            self.readouts[key] = self._label(grid, "", width=7, anchor="e")
            self.readouts[key].grid(row=row, column=2)
            self.notes[key] = self._label(grid, "", fg=MID, font=self.small, anchor="w", width=46)
            self.notes[key].grid(row=row, column=3, sticky="w", padx=(px(12), 0))
        self.game = self._label(grid, "", cursor="hand2", anchor="w")
        self.game.grid(row=len(dials), column=0, columnspan=2, sticky="w", pady=(px(6), 0))
        self.game.bind("<Button-1>", lambda event: self._send("game", None))
        self.game_note = self._label(grid, "", fg=MID, font=self.small, anchor="w")
        self.game_note.grid(
            row=len(dials), column=2, columnspan=2, sticky="w", padx=(px(12), 0), pady=(px(6), 0)
        )
        self.sliders["latency"].set(self.options.latency_ms)
        self.sliders["buffer"].set(self.options.buffer_ms)
        self.sliders["max_volume"].set(self.options.max_volume)


        # numbers
        self.telemetry = self._label(root, "", fg=MID, font=self.small, anchor="w")
        self.telemetry.pack(fill="x", padx=pad, pady=(px(10), px(6)))

        # log
        log = self._box(root, "LOG")
        log.pack(fill="both", expand=True, padx=pad)
        self.log = tk.Text(
            log.inner, height=6, width=84, bg=BG, fg=MID, font=self.small, bd=0,
            highlightthickness=0, state="disabled", wrap="none", cursor="arrow",
            insertwidth=0, selectbackground=DIM, selectforeground=FG,
        )
        self.log.pack(fill="both", expand=True)
        self.log.tag_configure("time", foreground=DIM)
        self.log.tag_configure("good", foreground=FG)
        self.log.tag_configure("warn", foreground=AMBER)
        self.log.tag_configure("bad", foreground=RED)

        self._label(
            root,
            "SPACE engage/disengage   UP/DOWN receiver   O pc output   + - volume   "
            "[ ] latency   G game   M mute pc   P pair as l+r   X swap l/r   R rescan   ESC quit",
            fg=DIM, font=self.small,
        ).pack(anchor="w", padx=pad, pady=(px(8), px(10)))

    def _dark_title_bar(self) -> None:
        try:
            self.root.update()  # the frame window only exists once the window is on screen
            hwnd = wintypes.HWND(int(self.root.wm_frame(), 16))
            on = ctypes.c_int(1)
            for attribute in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE, and its older number
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, wintypes.DWORD(attribute), ctypes.byref(on), wintypes.DWORD(4)
                ) == 0:
                    break
        except (AttributeError, OSError, ValueError):
            pass
        try:
            self.root.iconbitmap(default=str(ICON))
        except tk.TclError:
            pass  # the stock icon will do

    # --- small helpers ------------------------------------------------------

    def _send(self, *command) -> None:
        self.engine.send(*command)

    def _set(self, widget: tk.Label, text: str, fg: Optional[str] = None) -> None:
        """Change a label only if it actually changed."""
        key = (text, fg)
        if self._texts.get(widget) != key:
            self._texts[widget] = key
            if fg is None:
                widget.configure(text=text)
            else:
                widget.configure(text=text, fg=fg)

    def _log(self, text: str) -> None:
        lower = text.lower()
        if "error" in lower or "gave up" in lower or "lost" in lower:
            tag = "bad"
        elif lower.startswith("game mode") or any(
            word in lower for word in ("reconnect", "restarting", "requires pairing")
        ):
            tag = "warn"
        elif lower.startswith("link up"):
            tag = "good"
        else:
            tag = ""
        self.log.configure(state="normal")
        self.log.insert("end", time.strftime("[%H:%M:%S] "), "time")
        self.log.insert("end", text + "\n", tag)
        lines = int(self.log.index("end-1c").split(".")[0])
        if lines > LOG_LINES:
            self.log.delete("1.0", f"{lines - LOG_LINES}.0")
        self.log.configure(state="disabled")
        self.log.see("end")

    # --- actions ------------------------------------------------------------

    def _chosen(self):
        for rx in self._receivers:
            if rx.name == self._selected:
                return rx
        return None

    def toggle(self) -> None:
        if self._phase in ("connecting", "live"):
            self._send("stop")
        else:
            self.engage()

    def engage(self) -> None:
        rx = self._chosen()
        if rx is None:
            self._log("no receiver selected")
        elif rx.needs_pairing:
            self._log(f"{rx.name} requires pairing, which airout does not support yet")
        else:
            self._send("engage", rx)

    def _select(self, name: str, engage: bool = False) -> None:
        self._selected = name
        self._draw_receivers()
        if engage or self._phase in ("connecting", "live"):
            self.engage()  # while live, choosing another receiver moves the stream

    def _move(self, step: int) -> None:
        names = [rx.name for rx in self._receivers]
        if names:
            at = names.index(self._selected) if self._selected in names else -step
            self._selected = names[(at + step) % len(names)]
            self._draw_receivers()

    def _dial(self, key: str, value: float, done: bool) -> None:
        if key == "volume":
            now = time.perf_counter()
            if done or now - self._volume_sent > 0.08:  # do not flood while dragging
                self._volume_sent = now
                self._send("volume", value)
        elif done:
            self._send(key, value)

    def _toggle_mute(self) -> None:
        self._send("mute", None)  # live: flips the PC's mute; idle: flips the preference

    def _pick_output(self, device_id: str) -> None:
        """Make Windows play on this device (a live stream follows it)."""
        if any(out.id == device_id and not out.default for out in self._outputs):
            self._send("output", device_id)

    def _next_output(self) -> None:
        ids = [out.id for out in self._outputs]
        if len(ids) > 1:
            at = next((i for i, out in enumerate(self._outputs) if out.default), -1)
            self._send("output", ids[(at + 1) % len(ids)])

    def _key(self, event) -> None:
        key, char = event.keysym, event.char
        if key == "Escape":
            self.close()
        elif key == "space":
            self.toggle()
        elif key == "Return":
            if self._phase == "idle":
                self.engage()
        elif key == "Up":
            self._move(-1)
        elif key == "Down":
            self._move(+1)
        elif char in ("+", "="):
            self._send("volume_step", +VOLUME_STEP)
        elif char in ("-", "_"):
            self._send("volume_step", -VOLUME_STEP)
        elif char == "[":
            self._send("latency_step", -LATENCY_STEP_MS)
        elif char == "]":
            self._send("latency_step", +LATENCY_STEP_MS)
        elif char in ("m", "M"):
            self._toggle_mute()
        elif char in ("g", "G"):
            self._send("game", None)
        elif char in ("o", "O"):
            self._next_output()
        elif char in ("p", "P"):
            self._send("stereo", None)
        elif char in ("x", "X"):
            self._send("swap", None)
        elif char in ("r", "R"):
            self._send("scan")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.claim is not None:
            self.claim.closing()
        self._set(self.state, "[ SHUTDOWN ]", AMBER)
        self.root.update_idletasks()
        self.engine.close()  # stops the stream and puts the PC's mute back
        self.root.destroy()

    def to_front(self) -> None:
        """Somebody started airout again: this is the window they want."""
        self.root.deiconify()
        self.root.lift()
        # Windows does not always let a program take the front by itself, and
        # the window would then open behind the others. Always-on-top may be
        # set at any time; a moment of it is enough.
        self.root.attributes("-topmost", True)
        self.root.after(300, lambda: self._closed or self.root.attributes("-topmost", False))
        self.root.focus_force()

    # --- drawing ------------------------------------------------------------

    def _draw_receivers(self) -> None:
        for child in self.rows.winfo_children():
            child.destroy()
            self._texts.pop(child, None)
        if not self._receivers:
            text = "searching..." if self._phase == "scanning" else "no receivers in range"
            self._label(self.rows, text, fg=MID).grid(row=0, column=0, sticky="w")
            return
        live = self.engine_target if self._phase in ("connecting", "live") else None
        for row, rx in enumerate(self._receivers):
            picked = rx.name == self._selected
            colour = DIM if rx.needs_pairing else (FG if picked else MID)
            cells = (
                ">" if picked else " ",
                f"{row + 1:02d}",
                rx.name,
                rx.address,
                "LOCKED" if rx.needs_pairing else ("STEREO PAIR" if rx.speakers == 2 else ""),
                "<< LIVE" if live is not None and rx.name == live.name else "",
            )
            for column, text in enumerate(cells):
                label = self._label(self.rows, text, fg=colour, cursor="hand2", anchor="w")
                label.grid(row=row, column=column, sticky="w", padx=(0, self._px(12)), pady=1)
                label.bind("<Button-1>", lambda event, name=rx.name: self._select(name))
                label.bind("<Double-Button-1>", lambda event, name=rx.name: self._select(name, True))

    def _draw_outputs(self, outputs: List, phase: str) -> None:
        """The PC's output devices: which one Windows plays on, and what happens to it."""
        if [(out.id, out.name) for out in outputs] != [(out.id, out.name) for out in self._outputs] \
                or not self._out_rows:
            for child in self.outs.winfo_children():
                child.destroy()
                self._texts.pop(child, None)
            self._out_rows = {}
            if not outputs:
                self._out_rows[None] = (self._label(self.outs, "no output device", fg=MID),)
                self._out_rows[None][0].grid(row=0, column=0, sticky="w")
            for row, out in enumerate(outputs):
                labels = tuple(
                    self._label(self.outs, "", fg=MID, cursor="hand2", anchor="w") for _ in range(3)
                )
                for column, label in enumerate(labels):
                    label.grid(row=row, column=column, sticky="w", padx=(0, self._px(12)), pady=1)
                    label.bind("<Button-1>", lambda event, ident=out.id: self._pick_output(ident))
                self._out_rows[out.id] = labels
        self._outputs = outputs
        for out in outputs:
            marker, name, status = self._out_rows[out.id]
            if not out.default:
                note = "muted in windows" if out.muted else ""
            elif phase == "live":
                note = "-> AIRPLAY   muted here" if out.muted else "-> AIRPLAY   also audible here"
            elif phase == "connecting":
                note = "WINDOWS PLAYS HERE   linking..."
            else:
                note = "WINDOWS PLAYS HERE" + ("   muted in windows" if out.muted else "")
            colour = FG if out.default else MID
            self._set(marker, ">" if out.default else " ", colour)
            self._set(name, out.name, colour)
            self._set(status, note, AMBER if out.default and phase == "live" and not out.muted else colour)

    def _draw_scope(self, wave, peak: float) -> None:
        if wave is None or len(wave) < 8:
            if not self._flat:
                self._flat = True
                flat = [0, self._sh / 2, self._sw, self._sh / 2]
                self.scope.coords(self._glow, *flat)
                self.scope.coords(self._trace, *flat)
        else:
            self._flat = False
            mono = wave[:: max(1, len(wave) // 150)].astype(np.float32).mean(axis=1) / 32768.0
            xs = np.linspace(0, self._sw, len(mono))
            ys = self._sh / 2 - mono * (self._sh / 2 - 3)
            points = np.column_stack((xs, ys)).ravel().tolist()
            self.scope.coords(self._glow, *points)
            self.scope.coords(self._trace, *points)

        db = 20 * math.log10(peak) if peak > 1e-4 else -math.inf
        lit = 0 if db == -math.inf else max(0, min(self._mcells, round((db + 48) / 48 * self._mcells)))
        if lit != self._mlit:
            for i in range(min(lit, self._mlit), max(lit, self._mlit)):
                on = RED if i >= self._mcells - 2 else (AMBER if i >= self._mcells - 6 else FG)
                self.meter.itemconfigure(self._mrects[i], fill=on if i < lit else FAINT)
            self._mlit = lit
        if self._ticks % 3 == 0:  # numbers that flicker are no easier to read
            self._set(self.db, "-inf dB" if db == -math.inf else f"{db:5.1f} dB")

    def _tick(self) -> None:
        if self._closed:
            return
        if self.claim is not None and self.claim.asked_to_show():
            self.to_front()
        snap = self.engine.snapshot()
        self._ticks += 1
        options = self.options
        live = snap.phase == "live"
        self.engine_target = snap.target

        for line in snap.log:
            self._log(line)

        changed = snap.phase != self._phase or snap.receivers is not self._receivers
        scanned = self._phase == "scanning" and snap.phase == "idle"
        self._phase = snap.phase
        if snap.receivers is not self._receivers:
            self._receivers = snap.receivers
            names = [rx.name for rx in self._receivers]
            if self._want_engage and self._preferred in names:
                self._selected = self._preferred
            elif self._selected not in names:
                usable = [rx.name for rx in self._receivers if not rx.needs_pairing]
                self._selected = usable[0] if usable else (names[0] if names else None)
        if self._want_engage and scanned:  # --engage: go as soon as the speaker is found
            wanted = self._chosen()
            if wanted is not None and wanted.name == (self._preferred or wanted.name):
                self._want_engage = False
                self.engage()
            elif self._scans_left > 0:
                # Started at sign-in, the network may not be up yet: look again.
                self._scans_left -= 1
                self.root.after(RESCAN_MS, lambda: self._want_engage and self._send("scan"))
            else:
                self._want_engage = False
        if changed:
            self._draw_receivers()

        # header
        word, colour = PHASES.get(snap.phase, PHASES["idle"])
        self._set(self.state, f"[ {word} ]", colour)
        self._set(self.name, "airout_" if self._ticks // 5 % 2 else "airout ")
        self._set(self.clock, _clock(snap.elapsed) if live else "--:--:--")
        busy = snap.phase in ("connecting", "live")
        self._set(self.switch, "[  DISENGAGE  ]" if busy else "[  ENGAGE  ]", AMBER if busy else FG)
        self._set(self.rescan, "RESCAN", DIM if busy else MID)

        # dials
        volume = self.sliders["volume"]
        volume.enable(live and snap.volume is not None)
        if live and snap.volume is not None:
            volume.set(snap.volume)
            self._set(self.readouts["volume"], f"{volume.value:.0f} %")
            if snap.pc_muted and not options.mute_local:
                note = "windows is muted -> speaker silent"
            elif snap.speaker_volume is None:
                note = "follows the windows volume"
            else:
                note = f"-> speaker at {snap.speaker_volume:.0f} %  (follows windows volume)"
            self._set(self.notes["volume"], note)
        else:
            self._set(self.readouts["volume"], "--")
            self._set(self.notes["volume"], "live only: follows the windows volume")
        for key, value in (("latency", options.latency_ms), ("buffer", options.buffer_ms),
                           ("max_volume", options.max_volume)):
            self.sliders[key].set(value)
        shown = self.sliders["latency"]
        latency = shown.value if shown.busy else options.latency_ms
        self._set(self.readouts["latency"], f"{latency:.0f} ms")
        self._set(self.readouts["buffer"], f"{self.sliders['buffer'].value:.0f} ms")
        self._set(self.readouts["max_volume"], f"{self.sliders['max_volume'].value:.0f} %")
        if self._ticks % 5 == 0 or not live:
            self._fill = snap.fill_ms  # shown twice a second
        if live:
            total = options.latency_ms + self._fill + 10
            self._set(self.notes["latency"], f"speaker buffer   total ~{total:.0f} ms end to end")
            self._set(self.notes["buffer"], f"local jitter buffer   holding {self._fill:4.1f} ms")
        else:
            self._set(self.notes["latency"], "speaker buffer   lower = snappier")
            self._set(self.notes["buffer"], "local jitter buffer")
        self._set(self.notes["max_volume"], "speaker level at windows volume 100")

        self._set(self.game, f"[{'x' if options.game else ' '}] GAME MODE", FG if options.game else MID)
        start = (options.game_latency_ms, options.game_buffer_ms)
        if not options.game:
            note, colour = f"off   {start[0]} + {start[1]:.0f} ms, longer by itself on dropouts", MID
        elif (options.latency_ms, options.buffer_ms) == start:
            note, colour = "shortest latency, longer by itself on dropouts", MID
        else:
            note, colour = f"raised from {start[0]} + {start[1]:.0f} ms because of dropouts", AMBER
        self._set(self.game_note, note, colour)
        self._set(
            self.stereo,
            f"[{'x' if options.stereo else ' '}] PAIR PLAYS LEFT + RIGHT",
            FG if options.stereo else MID,
        )
        self._set(
            self.swap,
            f"[{'x' if options.swap else ' '}] SWAP L/R",
            DIM if not options.stereo else (FG if options.swap else MID),
        )

        self._draw_outputs(snap.outputs, snap.phase)
        muted = snap.pc_muted if live else options.mute_local
        self._set(
            self.mute,
            f"[{'x' if muted else ' '}] MUTE THE PC OUTPUT WHILE AIRPLAY IS LIVE",
            FG if muted else MID,
        )

        # numbers
        now, used = time.perf_counter(), time.process_time()
        then, used_then, cpu = self._cpu
        if now - then >= 2.0:
            cpu = (used - used_then) / (now - then) * 100
            self._cpu = (now, used, cpu)
        if live:
            self._set(
                self.telemetry,
                f"BUF {self._fill:5.1f} ms   UNDERRUN {snap.underruns}   RESENT {snap.resent}   "
                f"DRIFT FIX {snap.slips}   CPU {cpu:4.1f} % of a core",
                AMBER if snap.underruns else MID,
            )
        else:
            self._set(self.telemetry, f"BUF  --        UNDERRUN -   RESENT -   DRIFT FIX -   "
                                      f"CPU {cpu:4.1f} % of a core", MID)

        hidden = self.root.state() == "iconic"
        if not hidden:
            self._draw_scope(snap.wave if live else None, snap.peak if live else 0.0)
        self.root.after(500 if hidden else (100 if live else 200), self._tick)


def run(
    engage: bool = False, demo: bool = False, minimized: bool = False, mute_local: bool = False
) -> int:
    if sys.platform != "win32" and not demo:
        print("airout captures audio through WASAPI and only runs on Windows.")
        return 1
    claim = None
    if not demo:  # the demo touches neither speaker nor mute
        claim = single.claim(single.WINDOW)
        if claim is None:
            return _already_running(minimized)
    try:
        return _run(engage, demo, minimized, mute_local, claim)
    finally:
        if claim is not None:
            claim.release()


def _already_running(minimized: bool) -> int:
    if single.holder() != single.TERMINAL:
        # Minimized means started at sign-in: then nobody asked to see it.
        shown = not minimized and single.show_window()
        print("airout is already running" + ("; here is its window." if shown else "."))
        return 0
    text = "airout is already running in a terminal window. Quit it there first (key: q)."
    print(text)
    if not minimized and sys.stdout is None:  # no console to read that in
        ctypes.windll.user32.MessageBoxW(None, text, TITLE, 0x40)
    return 1


def _run(engage: bool, demo: bool, minimized: bool, mute_local: bool, claim) -> int:
    from airout.engine import DemoEngine, Engine

    options = saved_options()
    options.persistent = True  # a window left running should find its speaker again
    if mute_local and not demo:
        apply_setting(("mute", True), options)
    engine = DemoEngine(options) if demo else Engine(options)
    app = App(engine, engage=engage, minimized=minimized)
    app.claim = claim
    try:
        app.root.mainloop()
    except KeyboardInterrupt:
        app.close()
    return 0


def main() -> int:
    """Entry point of ``airout-gui`` (no console window)."""
    args = sys.argv[1:]
    return run(
        engage="--engage" in args,
        demo="--demo" in args,
        minimized="--minimized" in args,
        mute_local="--mute-local" in args,
    )


if __name__ == "__main__":
    raise SystemExit(main())
