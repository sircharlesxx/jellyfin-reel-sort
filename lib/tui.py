"""Zero-dependency modern ANSI/VT100 TUI engine for Jellyfin Reel Sort."""

from __future__ import annotations

import os
import re
import select
import shutil
import signal
import sys
import termios
import threading
import time
import tty
import unicodedata
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
ITALIC = "\033[3m"
UNDERLINE = "\033[4m"
REVERSE = "\033[7m"

# Jellyfin-inspired modern dark color palette (RGB tuples)
PALETTE = {
    "purple": (170, 92, 195),     # #AA5CC3 Jellyfin purple
    "indigo": (124, 108, 246),    # #7C6CF6 Electric indigo
    "cyan": (0, 164, 220),        # #00A4DC Jellyfin cyan
    "sky": (56, 189, 248),        # #38BDF8 Active border / highlights
    "emerald": (52, 211, 153),    # #34D399 Success / reclaimed
    "amber": (251, 191, 36),      # #FBBF24 Warning / partial
    "rose": (244, 63, 94),        # #F43F5E Danger / delete
    "white": (248, 250, 252),     # #F8FAFC Primary crisp text
    "muted": (148, 163, 184),     # #94A3B8 Secondary metadata
    "slate": (71, 85, 105),       # #475569 Subtle borders
    "divider": (51, 65, 85),      # #334155 Inner rules
    "panel_bg": (30, 41, 59),     # #1E293B Selected row / pill bg
    "danger_bg": (127, 29, 29),   # #7F1D1D Danger button bg
    "ok_bg": (6, 95, 70),         # #065F46 Success pill bg
}

FULL_ASCII_LOGO: Tuple[str, ...] = (
    "██████╗ ███████╗███████╗██╗      ███████╗ ██████╗ ██████╗ ████████╗",
    "██╔══██╗██╔════╝██╔════╝██║      ██╔════╝██╔═══██╗██╔══██╗╚══██╔══╝",
    "██████╔╝█████╗  █████╗  ██║      ███████╗██║   ██║██████╔╝   ██║   ",
    "██╔══██╗██╔══╝  ██╔══╝  ██║      ╚════██║██║   ██║██╔══██╗   ██║   ",
    "██║  ██║███████╗███████╗███████╗ ███████║╚██████╔╝██║  ██║   ██║   ",
    "╚═╝  ╚═╝╚══════╝╚══════╝╚══════╝ ╚══════╝ ╚═════╝ ╚═╝  ╚═╝   ╚═╝   ",
)

COMPACT_ASCII_LOGO: Tuple[str, ...] = (
    "█▀█ █▀▀ █▀▀ █   █▀ █▀█ █▀█ ▀█▀",
    "█▀▄ ██▄ ██▄ █▄▄ ▄█ █▄█ █▀▄  █ ",
)

SPINNER_FRAMES: Tuple[str, ...] = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


def _rgb_to_ansi256(r: int, g: int, b: int) -> int:
    if r == g == b:
        if r < 8:
            return 16
        if r > 248:
            return 231
        return round(((r - 8) / 247) * 24) + 232
    ri = round(r / 255 * 5)
    gi = round(g / 255 * 5)
    bi = round(b / 255 * 5)
    return 16 + (36 * ri) + (6 * gi) + bi


def _rgb_to_ansi16(r: int, g: int, b: int, background: bool = False) -> int:
    base = 40 if background else 30
    bright = 60 if (r > 180 or g > 180 or b > 180) else 0
    idx = (1 if r > 110 else 0) + (2 if g > 110 else 0) + (4 if b > 110 else 0)
    return base + bright + idx


class Theme:
    """Adaptive terminal color theme supporting TrueColor, 256-color, 16-color, and NO_COLOR."""

    def __init__(self, no_color: Optional[bool] = None) -> None:
        if no_color is None:
            no_color = bool(os.environ.get("NO_COLOR"))
        self.no_color = no_color

        term = os.environ.get("TERM", "")
        colorterm = os.environ.get("COLORTERM", "").lower()

        if self.no_color or term == "dumb":
            self.mode = "none"
        elif colorterm in ("truecolor", "24bit"):
            self.mode = "truecolor"
        elif "256color" in term or term in ("xterm-kitty", "wezterm", "alacritty", "tmux-256color", "screen-256color"):
            self.mode = "256"
        else:
            self.mode = "16"

        self.reset = "" if self.mode == "none" else RESET
        self.bold = "" if self.mode == "none" else BOLD
        self.dim = "" if self.mode == "none" else DIM
        self.italic = "" if self.mode == "none" else ITALIC
        self.underline = "" if self.mode == "none" else UNDERLINE
        self.reverse = "" if self.mode == "none" else REVERSE

        for name, rgb in PALETTE.items():
            setattr(self, name, self.fg(rgb))
        self.bg_selected = self.bg(PALETTE["panel_bg"])
        self.bg_danger = self.bg(PALETTE["danger_bg"])
        self.bg_ok = self.bg(PALETTE["ok_bg"])

    def fg(self, rgb: Tuple[int, int, int]) -> str:
        r, g, b = rgb
        if self.mode == "none":
            return ""
        if self.mode == "truecolor":
            return f"\033[38;2;{r};{g};{b}m"
        if self.mode == "256":
            return f"\033[38;5;{_rgb_to_ansi256(r, g, b)}m"
        return f"\033[{_rgb_to_ansi16(r, g, b, False)}m"

    def bg(self, rgb: Tuple[int, int, int]) -> str:
        r, g, b = rgb
        if self.mode == "none":
            return ""
        if self.mode == "truecolor":
            return f"\033[48;2;{r};{g};{b}m"
        if self.mode == "256":
            return f"\033[48;5;{_rgb_to_ansi256(r, g, b)}m"
        return f"\033[{_rgb_to_ansi16(r, g, b, True)}m"

    def paint(self, text: str, *styles: str) -> str:
        if self.mode == "none" or not styles:
            return text
        prefix = "".join(s for s in styles if s)
        if not prefix:
            return text
        return f"{prefix}{text}{self.reset}"

    def gradient_text(
        self,
        text: str,
        start_rgb: Tuple[int, int, int] = PALETTE["purple"],
        end_rgb: Tuple[int, int, int] = PALETTE["cyan"],
        bold: bool = True,
    ) -> str:
        """Apply a smooth horizontal color gradient across non-space characters."""
        if self.mode == "none" or not text:
            return text
        if self.mode == "16":
            return self.paint(text, self.bold if bold else "", self.cyan)

        length = len(text)
        out: List[str] = []
        if bold:
            out.append(self.bold)
        denom = max(1, length - 1)
        last_code = None
        for idx, ch in enumerate(text):
            if ch == " ":
                out.append(" ")
                continue
            t = idx / denom
            r = int(start_rgb[0] + (end_rgb[0] - start_rgb[0]) * t)
            g = int(start_rgb[1] + (end_rgb[1] - start_rgb[1]) * t)
            b = int(start_rgb[2] + (end_rgb[2] - start_rgb[2]) * t)
            code = self.fg((r, g, b))
            if code != last_code:
                out.append(code)
                last_code = code
            out.append(ch)
        out.append(self.reset)
        return "".join(out)


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def char_width(ch: str) -> int:
    if not ch:
        return 0
    if ch in ("\n", "\r"):
        return 0
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Mc", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def display_width(text: str) -> int:
    """Calculate exact terminal cell width ignoring ANSI escape sequences."""
    clean = strip_ansi(text)
    return sum(char_width(ch) for ch in clean)


def truncate_ansi(text: str, max_width: int, ellipsis: str = "…") -> str:
    """Truncate text containing ANSI escapes to at most max_width terminal cells."""
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text

    ell_w = display_width(ellipsis)
    target_w = max(0, max_width - ell_w) if max_width > ell_w else max_width
    use_ellipsis = max_width > ell_w

    out: List[str] = []
    cur_w = 0
    has_ansi = False
    pos = 0
    n = len(text)

    while pos < n:
        m = ANSI_RE.match(text, pos)
        if m:
            out.append(m.group(0))
            has_ansi = True
            pos = m.end()
            continue

        ch = text[pos]
        cw = char_width(ch)
        if cur_w + cw > target_w:
            break
        out.append(ch)
        cur_w += cw
        pos += 1

    if use_ellipsis:
        out.append(ellipsis)
    if has_ansi:
        out.append(RESET)
    return "".join(out)


def pad_ansi(text: str, width: int, align: str = "left", fill: str = " ") -> str:
    """Pad or truncate ANSI-styled text to an exact visual cell width."""
    if width <= 0:
        return ""
    truncated = truncate_ansi(text, width)
    w = display_width(truncated)
    diff = max(0, width - w)
    if diff == 0:
        return truncated
    if align == "right":
        return (fill * diff) + truncated
    if align == "center":
        left = diff // 2
        right = diff - left
        return (fill * left) + truncated + (fill * right)
    return truncated + (fill * diff)


def draw_box(
    lines: Sequence[str],
    width: int,
    title: str = "",
    subtitle: str = "",
    border_color: str = "",
    title_color: str = "",
    padding: int = 1,
    fill_height: Optional[int] = None,
    reset_str: str = RESET,
) -> List[str]:
    """Draw a rounded Unicode box where every line has exact display width == width."""
    width = max(4, width)
    inner_w = width - 2
    pad_w = min(padding, max(0, (inner_w - 1) // 2))
    content_w = max(1, inner_w - (pad_w * 2))

    bc = border_color if border_color else ""
    tc = title_color if title_color else bc
    rst = reset_str if (bc or tc) else ""

    def _b(s: str) -> str:
        return f"{bc}{s}{rst}" if bc else s

    # Top border with optional title and right-aligned subtitle
    top_inner_items: List[str] = []
    if title:
        title_seg = f" {title} "
        max_title_w = max(2, inner_w - 2)
        if display_width(title_seg) > max_title_w:
            title_seg = truncate_ansi(title_seg, max_title_w)
        top_inner_items.append(f"{bc}─{rst}{tc}{title_seg}{rst}" if (bc or tc) else f"─{title_seg}")
    used_left = display_width("".join(top_inner_items))

    sub_seg = ""
    if subtitle and inner_w - used_left > 6:
        cand_sub = f" {subtitle} "
        avail_sub = inner_w - used_left - 2
        if display_width(cand_sub) <= avail_sub:
            sub_seg = cand_sub

    sub_w = display_width(sub_seg)
    fill_dashes = max(0, inner_w - used_left - sub_w - (1 if sub_seg else 0))
    top_line = _b("╭") + "".join(top_inner_items) + _b("─" * fill_dashes)
    if sub_seg:
        top_line += (f"{tc}{sub_seg}{rst}" if tc else sub_seg) + _b("─")
    top_line += _b("╮")

    body_lines = list(lines)
    if fill_height is not None:
        target_body = max(0, fill_height - 2)
        if len(body_lines) > target_body:
            body_lines = body_lines[:target_body]
        while len(body_lines) < target_body:
            body_lines.append("")

    out = [top_line]
    pad_str = " " * pad_w
    left_b = _b("│")
    right_b = _b("│")
    for raw_line in body_lines:
        cell = pad_ansi(raw_line, content_w, align="left")
        out.append(f"{left_b}{pad_str}{cell}{pad_str}{right_b}")

    out.append(_b("╰" + ("─" * inner_w) + "╯"))
    return out


def hstack(left_lines: Sequence[str], right_lines: Sequence[str], gap: int = 1) -> List[str]:
    """Place two rendered blocks side by side, matching vertical height cleanly."""
    left_w = max((display_width(l) for l in left_lines), default=0)
    right_w = max((display_width(r) for r in right_lines), default=0)
    height = max(len(left_lines), len(right_lines))
    spacer = " " * max(0, gap)
    empty_l = " " * left_w
    empty_r = " " * right_w

    out: List[str] = []
    for i in range(height):
        l_part = pad_ansi(left_lines[i], left_w) if i < len(left_lines) else empty_l
        r_part = pad_ansi(right_lines[i], right_w) if i < len(right_lines) else empty_r
        out.append(f"{l_part}{spacer}{r_part}")
    return out


def render_bar(
    ratio: float,
    width: int,
    theme: Theme,
    fill_color: Optional[str] = None,
    empty_color: Optional[str] = None,
    fill_char: str = "█",
    empty_char: str = "░",
) -> str:
    """Render a smooth progress/disk usage bar of exact visual width."""
    width = max(1, width)
    clamped = max(0.0, min(1.0, ratio))
    filled = int(round(clamped * width))
    empty = width - filled
    fc = fill_color if fill_color is not None else theme.cyan
    ec = empty_color if empty_color is not None else theme.divider
    if theme.mode == "none":
        return ("#" * filled) + ("-" * empty)
    return f"{fc}{fill_char * filled}{ec}{empty_char * empty}{theme.reset}"


def render_tabs(
    tabs: Sequence[Tuple[str, Optional[str]]],
    active_idx: int,
    width: int,
    theme: Theme,
) -> List[str]:
    """Render a sleek horizontal pill/underlined tab bar fitting within width."""
    parts: List[str] = []
    for idx, (label, badge) in enumerate(tabs):
        badge_str = f" ({badge})" if badge is not None else ""
        if idx == active_idx:
            pill = f" {idx + 1}:{label}{badge_str} "
            parts.append(theme.paint(pill, theme.bold, theme.white, theme.bg_selected))
        else:
            pill = f" {idx + 1}:{label}{badge_str} "
            parts.append(theme.paint(pill, theme.muted))
    tab_row = "  ".join(parts)
    tab_line = pad_ansi(tab_row, width)
    rule_char = "─" if theme.mode != "none" else "-"
    rule_line = theme.paint(rule_char * width, theme.divider)
    return [tab_line, rule_line]


def render_footer(hints: Sequence[Tuple[str, str]], width: int, theme: Theme) -> str:
    """Render a compact keybinding hint bar at the bottom of the screen."""
    chunks: List[str] = []
    for key, desc in hints:
        k_txt = theme.paint(f"[{key}]", theme.bold, theme.sky)
        d_txt = theme.paint(f" {desc}", theme.muted)
        chunks.append(f"{k_txt}{d_txt}")
    joined = "  ".join(chunks)
    return pad_ansi(joined, width)


def render_banner(
    subtitle: str,
    width: int,
    height: int,
    theme: Theme,
    compact: bool = False,
) -> List[str]:
    """Render responsive gradient ASCII art banner for Jellyfin Reel Sort."""
    lines: List[str] = []
    if not compact and width >= 74 and height >= 22:
        for idx, raw in enumerate(FULL_ASCII_LOGO):
            if idx == 0:
                lines.append(pad_ansi(theme.gradient_text(raw, PALETTE["purple"], PALETTE["cyan"]), width, align="center"))
            else:
                lines.append(pad_ansi(theme.gradient_text(raw, PALETTE["purple"], PALETTE["cyan"]), width, align="center"))
        tag = theme.paint(f"◆  JELLYFIN REEL SORT  //  {subtitle.upper()}  ◆", theme.bold, theme.sky)
        lines.append(pad_ansi(tag, width, align="center"))
    elif not compact and width >= 44 and height >= 14:
        for raw in COMPACT_ASCII_LOGO:
            lines.append(pad_ansi(theme.gradient_text(raw, PALETTE["purple"], PALETTE["cyan"]), width, align="center"))
        tag = theme.paint(f"◆ JELLYFIN REEL SORT // {subtitle.upper()}", theme.bold, theme.sky)
        lines.append(pad_ansi(tag, width, align="center"))
    else:
        hdr = theme.paint(f"◆ JELLYFIN REEL SORT // {subtitle.upper()}", theme.bold, theme.cyan)
        lines.append(pad_ansi(hdr, width, align="left"))
    return lines


class ScrollableList:
    """State manager for filterable, scrollable, multi-selectable lists."""

    def __init__(self) -> None:
        self.cursor: int = 0
        self.offset: int = 0
        self.selected: Set[Any] = set()

    def clamp(self, total: int, viewport_height: int) -> None:
        if total <= 0:
            self.cursor = 0
            self.offset = 0
            return
        self.cursor = max(0, min(total - 1, self.cursor))
        vh = max(1, viewport_height)
        if self.cursor < self.offset:
            self.offset = self.cursor
        elif self.cursor >= self.offset + vh:
            self.offset = self.cursor - vh + 1
        max_offset = max(0, total - vh)
        self.offset = max(0, min(max_offset, self.offset))

    def move(self, delta: int, total: int, viewport_height: int) -> None:
        if total <= 0:
            return
        self.cursor = max(0, min(total - 1, self.cursor + delta))
        self.clamp(total, viewport_height)

    def scrollbar_glyph(self, row_idx: int, viewport_height: int, total: int) -> str:
        if total <= viewport_height or viewport_height <= 0:
            return " "
        thumb_size = max(1, round((viewport_height / total) * viewport_height))
        max_offset = max(1, total - viewport_height)
        thumb_pos = round((self.offset / max_offset) * max(0, viewport_height - thumb_size))
        if thumb_pos <= row_idx < thumb_pos + thumb_size:
            return "┃"
        return "│"


class TerminalScreen:
    """Raw-mode alternate-screen VT100 terminal controller with clean restore and suspend."""

    def __init__(self) -> None:
        self.in_fd: int = sys.stdin.fileno()
        self.out_fd: int = sys.stdout.fileno()
        self._orig_termios: Optional[List[Any]] = None
        self._orig_sigwinch: Any = None
        self._in_alt: bool = False
        self._resize_flag: bool = False
        self._suspended: bool = False

    def __enter__(self) -> "TerminalScreen":
        if os.isatty(self.in_fd):
            self._orig_termios = termios.tcgetattr(self.in_fd)
            tty.setraw(self.in_fd)
        self._orig_sigwinch = signal.getsignal(signal.SIGWINCH)
        signal.signal(signal.SIGWINCH, self._on_sigwinch)
        self._write_raw("\033[?1049h\033[?25l\033[2J\033[H")
        self._in_alt = True
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.cleanup()

    def _on_sigwinch(self, signum: int, frame: Any) -> None:
        self._resize_flag = True

    def _write_raw(self, data: str) -> None:
        raw = data.encode("utf-8", errors="replace")
        view = memoryview(raw)
        while view:
            written = os.write(self.out_fd, view)
            view = view[written:]

    def cleanup(self) -> None:
        if self._orig_sigwinch is not None:
            try:
                signal.signal(signal.SIGWINCH, self._orig_sigwinch)
            except Exception:
                pass
            self._orig_sigwinch = None
        if self._in_alt:
            try:
                self._write_raw("\033[0m\033[?25h\033[?1049l")
            except Exception:
                pass
            self._in_alt = False
        if self._orig_termios is not None:
            try:
                termios.tcsetattr(self.in_fd, termios.TCSADRAIN, self._orig_termios)
            except Exception:
                pass
            self._orig_termios = None

    @contextmanager
    def suspend(self):
        """Temporarily exit alt-screen and restore cooked mode for external CLI tools."""
        was_alt = self._in_alt
        if was_alt:
            self._write_raw("\033[0m\033[?25h\033[?1049l")
            self._in_alt = False
        if self._orig_termios is not None:
            try:
                termios.tcsetattr(self.in_fd, termios.TCSADRAIN, self._orig_termios)
            except Exception:
                pass
        self._suspended = True
        try:
            yield
        finally:
            self._suspended = False
            if self._orig_termios is not None and os.isatty(self.in_fd):
                tty.setraw(self.in_fd)
            if was_alt:
                self._write_raw("\033[?1049h\033[?25l\033[2J\033[H")
                self._in_alt = True

    def size(self) -> Tuple[int, int]:
        sz = shutil.get_terminal_size((100, 30))
        return max(30, sz.columns), max(10, sz.lines)

    def render(self, lines: Sequence[str]) -> None:
        cols, rows = self.size()
        buf: List[str] = ["\033[?2026h\033[H"]
        for row_idx in range(rows):
            line = lines[row_idx] if row_idx < len(lines) else ""
            fitted = truncate_ansi(line, cols)
            buf.append(fitted)
            buf.append("\033[K")
            if row_idx < rows - 1:
                buf.append("\r\n")
        buf.append("\033[?2026l")
        self._write_raw("".join(buf))

    def read_key(self, timeout: Optional[float] = None) -> Optional[str]:
        """Read and decode a single logical key event or 'RESIZE' / None on timeout."""
        if self._resize_flag:
            self._resize_flag = False
            return "RESIZE"

        try:
            rlist, _, _ = select.select([self.in_fd], [], [], timeout)
        except InterruptedError:
            if self._resize_flag:
                self._resize_flag = False
                return "RESIZE"
            return None

        if not rlist:
            if self._resize_flag:
                self._resize_flag = False
                return "RESIZE"
            return None

        try:
            b1 = os.read(self.in_fd, 1)
        except InterruptedError:
            return "RESIZE" if self._resize_flag else None

        if not b1:
            return None

        ch = b1[0]
        if ch == 3:
            return "CTRL_C"
        if ch == 4:
            return "CTRL_D"
        if ch == 12:
            return "CTRL_L"
        if ch == 21:
            return "CTRL_U"
        if ch in (10, 13):
            return "ENTER"
        if ch == 9:
            return "TAB"
        if ch in (8, 127):
            return "BACKSPACE"
        if ch == 32:
            return "SPACE"

        if ch == 27:
            seq = self._read_escape_tail()
            return decode_escape_sequence(seq)

        # Handle multi-byte UTF-8 sequence
        if ch >= 0xC0:
            need = 1
            if (ch & 0xE0) == 0xC0:
                need = 1
            elif (ch & 0xF0) == 0xE0:
                need = 2
            elif (ch & 0xF8) == 0xF0:
                need = 3
            extra = bytearray([ch])
            for _ in range(need):
                r, _, _ = select.select([self.in_fd], [], [], 0.03)
                if not r:
                    break
                extra.extend(os.read(self.in_fd, 1))
            return extra.decode("utf-8", errors="replace")

        if 32 <= ch < 127:
            return chr(ch)
        return f"CTRL_{chr(ch + 64)}" if 1 <= ch <= 26 else ""

    def _read_escape_tail(self) -> bytes:
        buf = bytearray()
        deadline = time.monotonic() + 0.04
        while len(buf) < 12:
            remaining = max(0.0, deadline - time.monotonic())
            r, _, _ = select.select([self.in_fd], [], [], remaining)
            if not r:
                break
            chunk = os.read(self.in_fd, 1)
            if not chunk:
                break
            buf.extend(chunk)
            c = chunk[0]
            # Standard CSI ends in 0x40..0x7E after '['; SS3 ends after 'O' + 1 char
            if buf[0:1] == b"[" and len(buf) >= 2 and 0x40 <= c <= 0x7E:
                break
            if buf[0:1] == b"O" and len(buf) >= 2:
                break
            if buf[0:1] not in (b"[", b"O"):
                break
        return bytes(buf)


def decode_escape_sequence(tail: bytes) -> str:
    """Decode bytes following ESC (0x1b) into a canonical key name."""
    if not tail:
        return "ESC"
    mapping = {
        b"[A": "UP",
        b"OA": "UP",
        b"[B": "DOWN",
        b"OB": "DOWN",
        b"[C": "RIGHT",
        b"OC": "RIGHT",
        b"[D": "LEFT",
        b"OD": "LEFT",
        b"[H": "HOME",
        b"OH": "HOME",
        b"[1~": "HOME",
        b"[F": "END",
        b"OF": "END",
        b"[4~": "END",
        b"[3~": "DELETE",
        b"[5~": "PGUP",
        b"[6~": "PGDN",
        b"[Z": "SHIFT_TAB",
    }
    if tail in mapping:
        return mapping[tail]
    if tail.startswith(b"[1;5A"):
        return "UP"
    if tail.startswith(b"[1;5B"):
        return "DOWN"
    return "ESC"


def _overlay_centered_modal(
    screen: TerminalScreen,
    modal_lines: Sequence[str],
    theme: Theme,
    bg_header: Optional[Sequence[str]] = None,
) -> List[str]:
    cols, rows = screen.size()
    m_height = len(modal_lines)
    top_pad = max(0, (rows - m_height) // 2)

    out: List[str] = []
    if bg_header:
        for hline in bg_header[: max(0, top_pad - 1)]:
            out.append(hline)
    while len(out) < top_pad:
        out.append("")

    for mline in modal_lines:
        out.append(pad_ansi(mline, cols, align="center"))
    while len(out) < rows:
        out.append("")
    return out[:rows]


def run_with_spinner(
    screen: TerminalScreen,
    title: str,
    subtitle: str,
    fn: Callable[[], Any],
    theme: Theme,
    banner_subtitle: Optional[str] = None,
) -> Tuple[Any, Optional[BaseException]]:
    """Run fn() in a background thread while animating a sleek modal spinner."""
    result_box: Dict[str, Any] = {"result": None, "error": None, "done": False}

    def _worker() -> None:
        try:
            result_box["result"] = fn()
        except BaseException as exc:
            result_box["error"] = exc
        finally:
            result_box["done"] = True

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()

    frame = 0
    while not result_box["done"]:
        cols, rows = screen.size()
        box_w = min(max(42, cols - 10), 66)
        glyph = theme.paint(SPINNER_FRAMES[frame % len(SPINNER_FRAMES)], theme.bold, theme.cyan)
        lines = [
            "",
            f"{glyph}  {theme.paint(title, theme.bold, theme.white)}",
            f"   {theme.paint(subtitle, theme.muted)}",
            "",
            theme.paint("   Press Ctrl+C to abort", theme.dim, theme.muted),
            "",
        ]
        modal = draw_box(
            lines,
            width=box_w,
            title="Working",
            border_color=theme.sky,
            title_color=theme.bold + theme.sky,
        )
        hdr = render_banner(banner_subtitle, cols, rows, theme, compact=True) if banner_subtitle else None
        screen.render(_overlay_centered_modal(screen, modal, theme, bg_header=hdr))

        key = screen.read_key(timeout=0.08)
        if key == "CTRL_C":
            raise KeyboardInterrupt
        frame += 1

    thread.join(timeout=0.5)
    return result_box["result"], result_box["error"]


def modal_message(
    screen: TerminalScreen,
    title: str,
    body_lines: Sequence[str],
    theme: Theme,
    kind: str = "info",
    button_label: str = "Continue",
) -> None:
    """Display a centered modal alert/summary dialog."""
    border_c = {
        "ok": theme.emerald,
        "warn": theme.amber,
        "danger": theme.rose,
    }.get(kind, theme.sky)

    while True:
        cols, _ = screen.size()
        box_w = min(max(44, cols - 8), 78)
        inner_w = box_w - 4
        lines: List[str] = [""]
        for b in body_lines:
            lines.append(truncate_ansi(b, inner_w))
        lines.append("")
        btn = theme.paint(f"  {button_label}  ", theme.bold, theme.white, theme.bg_selected)
        lines.append(pad_ansi(btn, inner_w, align="center"))
        lines.append("")

        modal = draw_box(
            lines,
            width=box_w,
            title=title,
            border_color=border_c,
            title_color=theme.bold + border_c,
        )
        screen.render(_overlay_centered_modal(screen, modal, theme))
        key = screen.read_key(timeout=0.2)
        if key in ("ENTER", "ESC", "SPACE", "q", "Q"):
            return
        if key == "CTRL_C":
            raise KeyboardInterrupt


def modal_confirm(
    screen: TerminalScreen,
    title: str,
    body_lines: Sequence[str],
    theme: Theme,
    confirm_label: str = "Confirm",
    cancel_label: str = "Cancel",
    danger: bool = False,
    default_confirm: bool = False,
    type_to_confirm: Optional[str] = None,
) -> bool:
    """Render an interactive modal confirmation dialog with optional type-to-confirm."""
    focused_confirm = default_confirm and not danger
    typed = ""
    border_c = theme.rose if danger else theme.sky
    error_msg = ""

    while True:
        cols, _ = screen.size()
        box_w = min(max(48, cols - 6), 82)
        inner_w = box_w - 4
        lines: List[str] = [""]
        for b in body_lines:
            lines.append(truncate_ansi(b, inner_w))
        lines.append("")

        if type_to_confirm:
            prompt = theme.paint(f"Type {type_to_confirm} to confirm: ", theme.bold, theme.amber)
            cursor_ch = theme.paint("█", theme.sky)
            val_txt = theme.paint(typed, theme.bold, theme.white) + cursor_ch
            lines.append(f"{prompt}{val_txt}")
            lines.append("")

        if error_msg:
            lines.append(theme.paint(f"✗ {error_msg}", theme.bold, theme.rose))
            lines.append("")

        cancel_style = (theme.bold, theme.white, theme.bg_selected) if not focused_confirm else (theme.muted,)
        confirm_bg = theme.bg_danger if danger else theme.bg_ok
        confirm_style = (theme.bold, theme.white, confirm_bg) if focused_confirm else (theme.rose if danger else theme.emerald,)

        c_btn = theme.paint(f"  {cancel_label}  ", *cancel_style)
        y_btn = theme.paint(f"  {confirm_label}  ", *confirm_style)
        btn_row = f"{c_btn}    {y_btn}"
        lines.append(pad_ansi(btn_row, inner_w, align="center"))
        lines.append(pad_ansi(theme.paint("←/→ Switch  •  Enter Select  •  Esc Cancel", theme.dim, theme.muted), inner_w, align="center"))

        modal = draw_box(
            lines,
            width=box_w,
            title=title,
            border_color=border_c,
            title_color=theme.bold + border_c,
        )
        screen.render(_overlay_centered_modal(screen, modal, theme))

        key = screen.read_key(timeout=0.2)
        if key is None or key == "RESIZE":
            continue
        if key == "CTRL_C":
            raise KeyboardInterrupt
        if key == "ESC":
            return False
        if key in ("LEFT", "RIGHT", "TAB", "SHIFT_TAB"):
            focused_confirm = not focused_confirm
            error_msg = ""
            continue
        if key == "BACKSPACE" and type_to_confirm:
            typed = typed[:-1]
            error_msg = ""
            continue
        if key == "CTRL_U" and type_to_confirm:
            typed = ""
            error_msg = ""
            continue
        if key == "ENTER":
            if not focused_confirm:
                return False
            if type_to_confirm and typed.strip() != type_to_confirm:
                error_msg = f"Please type '{type_to_confirm}' exactly to confirm."
                continue
            return True
        if type_to_confirm and len(key) == 1 and key.isprintable():
            typed += key
            error_msg = ""
        elif not type_to_confirm:
            if key in ("y", "Y"):
                return True
            if key in ("n", "N"):
                return False


def modal_input(
    screen: TerminalScreen,
    title: str,
    prompt: str,
    theme: Theme,
    default: str = "",
    subtitle: str = "",
    validator: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[str]:
    """Render a centered text input modal; returns None if cancelled via Esc."""
    value = default
    error_msg = ""

    while True:
        cols, _ = screen.size()
        box_w = min(max(48, cols - 8), 80)
        inner_w = box_w - 4

        lines: List[str] = [""]
        if subtitle:
            lines.append(theme.paint(truncate_ansi(subtitle, inner_w), theme.muted))
            lines.append("")
        lines.append(theme.paint(truncate_ansi(prompt, inner_w), theme.bold, theme.white))
        field_w = max(12, inner_w - 2)
        shown = value
        if display_width(shown) >= field_w:
            shown = "…" + shown[-(field_w - 2) :]
        field_content = f" {theme.paint(shown, theme.white)}{theme.paint('█', theme.sky)}"
        lines.append(theme.paint("─" * inner_w, theme.divider))
        lines.append(pad_ansi(field_content, inner_w))
        lines.append(theme.paint("─" * inner_w, theme.divider))
        if error_msg:
            lines.append(theme.paint(f"✗ {error_msg}", theme.bold, theme.rose))
        else:
            lines.append(theme.paint("Enter Confirm  •  Ctrl+U Clear  •  Esc Cancel", theme.dim, theme.muted))
        lines.append("")

        modal = draw_box(
            lines,
            width=box_w,
            title=title,
            border_color=theme.sky,
            title_color=theme.bold + theme.sky,
        )
        screen.render(_overlay_centered_modal(screen, modal, theme))

        key = screen.read_key(timeout=0.2)
        if key is None or key == "RESIZE":
            continue
        if key == "CTRL_C":
            raise KeyboardInterrupt
        if key == "ESC":
            return None
        if key == "ENTER":
            if validator:
                err = validator(value)
                if err:
                    error_msg = err
                    continue
            return value
        if key == "BACKSPACE":
            value = value[:-1]
            error_msg = ""
            continue
        if key == "CTRL_U":
            value = ""
            error_msg = ""
            continue
        if len(key) == 1 and key.isprintable():
            value += key
            error_msg = ""


def select_menu(
    screen: TerminalScreen,
    banner_subtitle: str,
    title: str,
    options: Sequence[Tuple[str, str]],
    theme: Theme,
    selected_idx: int = 0,
    info_lines: Optional[Sequence[str]] = None,
) -> Optional[int]:
    """Render an arrow-key radio/card selection screen; returns chosen index or None on Esc."""
    cursor = max(0, min(len(options) - 1, selected_idx)) if options else 0

    while True:
        cols, rows = screen.size()
        content_w = min(cols, 96)
        banner = render_banner(banner_subtitle, cols, rows, theme)
        frame_lines: List[str] = list(banner)

        if info_lines:
            info_box = draw_box(
                list(info_lines),
                width=content_w,
                title="Overview",
                border_color=theme.slate,
                title_color=theme.muted,
            )
            for l in info_box:
                frame_lines.append(pad_ansi(l, cols, align="center"))

        menu_rows: List[str] = []
        for idx, (label, desc) in enumerate(options):
            is_cur = idx == cursor
            bullet = theme.paint("▸ ●", theme.bold, theme.cyan) if is_cur else theme.paint("  ○", theme.muted)
            lbl_txt = theme.paint(label, theme.bold, theme.white) if is_cur else theme.paint(label, theme.white)
            row = f"{bullet} {lbl_txt}"
            if is_cur:
                row = f"{theme.bg_selected}{pad_ansi(row, content_w - 4)}{theme.reset}"
            menu_rows.append(row)
            if desc:
                menu_rows.append(f"    {theme.paint(desc, theme.muted)}")
            if idx < len(options) - 1:
                menu_rows.append("")

        menu_box = draw_box(
            menu_rows,
            width=content_w,
            title=title,
            border_color=theme.sky,
            title_color=theme.bold + theme.sky,
        )
        for l in menu_box:
            frame_lines.append(pad_ansi(l, cols, align="center"))

        footer = render_footer([("↑↓", "Choose"), ("Enter", "Select"), ("Esc/q", "Cancel")], cols, theme)
        while len(frame_lines) < rows - 1:
            frame_lines.append("")
        frame_lines = frame_lines[: rows - 1] + [footer]
        screen.render(frame_lines)

        key = screen.read_key(timeout=0.2)
        if key is None or key == "RESIZE":
            continue
        if key == "CTRL_C":
            raise KeyboardInterrupt
        if key in ("ESC", "q", "Q"):
            return None
        if key in ("UP", "k"):
            cursor = (cursor - 1) % len(options)
        elif key in ("DOWN", "j"):
            cursor = (cursor + 1) % len(options)
        elif key == "ENTER":
            return cursor
        elif key.isdigit() and 1 <= int(key) <= len(options):
            return int(key) - 1
