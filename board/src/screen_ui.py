from __future__ import annotations

"""Pure touch-edge detector and button layout helpers (unit-testable on Mac).

The on-board ScreenUI drawing class is a B2 integration point and will import maix
lazily using only display.Display() and image.Image canvases.
"""


class TapDetector:
    """Converts touch (x, y, down) streams into one-shot button hits on press edge."""

    def __init__(self, buttons: list[dict]):
        self.buttons = buttons
        self._prev_down = False

    def update(self, x: int | float, y: int | float, down: bool) -> str | None:
        is_tap = bool(down) and not self._prev_down
        self._prev_down = bool(down)
        if not is_tap:
            return None
        for b in self.buttons:
            bx, by, bw, bh = b["rect"]
            if bx <= x < bx + bw and by <= y < by + bh:
                return str(b["id"])
        return None


def main_screen_buttons() -> list[dict]:
    """Four large non-overlapping buttons at the bottom of a 640x480 screen (70px tall)."""
    margin = 14
    gap = 10
    total_w = 640 - 2 * margin
    bw = (total_w - 3 * gap) // 4
    y = 396
    h = 70
    specs = [
        ("pause", "暂停/继续"),
        ("ask", "问报告"),
        ("voice_review", "语音复盘"),
        ("export", "标定/导出"),
    ]
    out = []
    for i, (bid, label) in enumerate(specs):
        out.append({"id": bid, "label": label, "rect": (margin + i * (bw + gap), y, bw, h)})
    return out


GAZE_ZH = {
    "tv": "看屏幕",
    "phone": "看手机",
    "person": "看人/聊天",
    "away": "没看屏幕",
    "unclear": "不确定",
    "tv_estimated": "估计看屏幕",
}
POSTURE_ZH = {
    "sitting": "坐",
    "standing": "站",
    "lying": "躺",
    "leaving": "离席",
    "unclear": "-",
}
EXPR_ZH = {
    "neutral": "平静",
    "happy": "微笑",
    "surprised": "惊讶",
    "frown": "皱眉",
    "sad": "低落",
    "unclear": "-",
}


def translate_label(value: str, table: dict[str, str]) -> str:
    return table.get(str(value or "unclear"), str(value or "-"))


def layout_for_screen(screen_w: int, screen_h: int) -> dict:
    """Adaptive layout in real display pixels for both 640x480 landscape and 480x640 portrait.

    Returns non-overlapping button rects for `exit` (top-right) and 4 bottom action buttons.
    """
    sw, sh = int(screen_w), int(screen_h)
    m = max(8, min(18, sw // 40))
    header_h = max(42, min(64, sh // 8))
    btn_h = max(52, min(76, sh // 7))
    btn_y = sh - btn_h - m

    # Exit button top right
    exit_w = max(76, min(132, sw // 5))
    exit_rect = (sw - exit_w - m // 2, 6, exit_w - m // 2, header_h - 12)

    # Four bottom buttons
    gap = max(6, min(12, sw // 60))
    bw = (sw - 2 * m - 3 * gap) // 4
    specs = [
        ("pause", "暂停/继续"),
        ("ask", "问报告"),
        ("export", "导出CSV"),
        ("quit", "保存退出"),
    ]
    buttons = [
        {"id": bid, "label": label, "rect": (m + i * (bw + gap), btn_y, bw if i < 3 else (sw - m - (m + i * (bw + gap))), btn_h)}
        for i, (bid, label) in enumerate(specs)
    ]
    body_top = header_h + 6
    body_bottom = btn_y - 8
    return {
        "w": sw,
        "h": sh,
        "margin": m,
        "header_h": header_h,
        "exit_rect": exit_rect,
        "body_top": body_top,
        "body_h": max(60, body_bottom - body_top),
        "buttons": buttons,
    }


def wrap_text_lines(text: str, max_chars: int, max_lines: int = 4) -> list[str]:
    """Wrap CJK/ASCII text by character count into at most max_lines lines."""
    clean = " ".join(str(text or "").split())
    if not clean:
        return []
    max_chars = max(4, int(max_chars))
    lines: list[str] = []
    i = 0
    while i < len(clean) and len(lines) < max_lines:
        chunk = clean[i : i + max_chars]
        i += len(chunk)
        if i < len(clean) and len(lines) == max_lines - 1:
            chunk = chunk[:-1] + "…" if len(chunk) >= 2 else "…"
        lines.append(chunk)
    return lines


class MaixScreen:
    """2.4 inch screen renderer + touch reader using only display.Display() and image.Image."""

    FONT_PATH = "/maixapp/share/font/SourceHanSansCN-Regular.otf"

    def __init__(self) -> None:
        self.screen = None
        self.touch = None
        self.w = 640
        self.h = 480
        self.layout = layout_for_screen(640, 480)
        self._tap = None
        self._prev_exit_down = False
        self.font_ok = False

    def open(self) -> None:
        from maix import display, image, touchscreen  # type: ignore

        try:
            image.load_font("tvr_ui", self.FONT_PATH, size=24)
            image.set_default_font("tvr_ui")
            self.font_ok = True
        except Exception:
            self.font_ok = False

        self.screen = display.Display()
        self.touch = touchscreen.TouchScreen()
        self.w = int(self.screen.width())
        self.h = int(self.screen.height())
        self.layout = layout_for_screen(self.w, self.h)
        self._tap = TapDetector(self.layout["buttons"])

    def read_input(self) -> str | None:
        """Poll touch once; return button id ('exit' for top-right or action id) on tap edge."""
        if self.touch is None or self._tap is None:
            return None
        try:
            x, y, down = self.touch.read()
        except Exception:
            return None
        bid = self._tap.update(x, y, bool(down))
        if bid:
            return bid
        ex, ey, ew, eh = self.layout["exit_rect"]
        is_down = bool(down)
        if is_down and not self._prev_exit_down and ex <= x < ex + ew and ey <= y < ey + eh:
            self._prev_exit_down = is_down
            return "exit"
        self._prev_exit_down = is_down
        return None

    def show(self, model: dict) -> None:
        from maix import image  # type: ignore

        C = image.Color.from_rgb
        ink = C(18, 28, 34)
        paper = C(242, 246, 244)
        card = C(34, 50, 58)
        accent = C(76, 205, 165)
        warn = C(242, 175, 64)
        danger = C(215, 78, 58)
        muted = C(150, 170, 176)

        lay = self.layout
        m = lay["margin"]
        canvas = image.Image(lay["w"], lay["h"], image.Format.FMT_RGB888, bg=ink)

        def rect(x, y, w, h, color, fill=True):
            canvas.draw_rect(int(x), int(y), int(w), int(h), color, thickness=(-1 if fill else 2))

        def text(x, y, s, color=paper, scale=0.85):
            canvas.draw_string(int(x), int(y), str(s), color, scale=scale)

        # Header
        rect(0, 0, lay["w"], lay["header_h"], card)
        text(m, 14, model.get("title", "收视洞察"), paper, scale=0.95)
        ex, ey, ew, eh = lay["exit_rect"]
        rect(ex, ey, ew, eh, danger)
        text(ex + 12, ey + 8, "退出", paper, scale=0.85)

        y = lay["body_top"]
        # Status line 1: running + sound + profile
        running_txt = "已暂停" if model.get("paused") else "测量中"
        text(m, y, f"{running_txt} | 声音:{model.get('sound_label', '-')} | 档位:{model.get('profile', 'normal')}", accent, scale=0.78)
        y += int(28 * min(1.2, max(0.8, lay["h"] / 480.0)))
        text(m, y, f"识别: {model.get('content_label', '本地声场监测（未接指纹云）')}"[:26], paper, scale=0.72)
        y += int(26 * min(1.2, max(0.8, lay["h"] / 480.0)))

        # Metrics card
        card_h = max(44, int(lay["h"] * 0.11))
        rect(m, y, lay["w"] - 2 * m, card_h, card)
        text(m + 10, y + 8, f"在场 {model.get('present_n', 0)}人   面向电视 {model.get('facing_n', 0)}人", paper, scale=0.92)
        text(m + 10, y + card_h - 24, model.get("vlm_line", "VLM: 本地模式")[:28], muted, scale=0.72)
        y += card_h + 8

        # Viewers rows (up to 4)
        viewers = list(model.get("viewers") or [])[:4]
        row_h = max(22, int(lay["h"] * 0.052))
        if not viewers:
            text(m + 4, y + 4, "暂未检测到观众（镜头请对准沙发）", muted, scale=0.8)
            y += row_h * 2
        else:
            for v in viewers:
                vid = v.get("viewer_key", "-")
                gz = translate_label(v.get("gaze_target", "unclear"), GAZE_ZH)
                ps = translate_label(v.get("posture", "unclear"), POSTURE_ZH)
                ex_l = translate_label(v.get("expression", "unclear"), EXPR_ZH)
                mark = "●" if v.get("present") else "○"
                line = f"{vid} {mark} {gz} | 姿态:{ps} | {ex_l}"
                color = accent if v.get("facing_tv") else (warn if v.get("present") else muted)
                text(m + 4, y, line[:30], color, scale=0.76)
                y += row_h

        # Highlight banner if tool highlighted an index
        if model.get("highlight") is not None:
            text(m + 4, y, f"高亮标记: 区间 #{model.get('highlight')}", warn, scale=0.78)
        y += row_h + 4

        # Agent / notice box in remaining space before buttons
        btn_top = lay["buttons"][0]["rect"][1]
        box_h = max(36, btn_top - y - 10)
        if box_h >= 34:
            rect(m, y, lay["w"] - 2 * m, box_h, card)
            note_lines = wrap_text_lines(model.get("note", ""), max_chars=max(10, int((lay["w"] - 3 * m) / 13)), max_lines=max(1, min(5, int(box_h // 24))))
            for idx, ln in enumerate(note_lines[: max(1, int(box_h // 23))]):
                text(m + 8, y + 6 + idx * 23, ln, paper, scale=0.75)

        # Bottom action buttons
        for b in lay["buttons"]:
            bx, by, bw, bh = b["rect"]
            bid = b["id"]
            if bid == "pause":
                bg_c = warn if model.get("paused") else accent
                lbl = "继续测量" if model.get("paused") else "暂停"
            elif bid == "quit":
                bg_c, lbl = danger, "保存退出"
            else:
                bg_c, lbl = card, b["label"]
            rect(bx, by, bw, bh, bg_c)
            if not (bid == "pause" and not model.get("paused")) and bid not in ("quit",):
                pass
            lbl_x = bx + max(4, (bw - len(lbl) * 14) // 2)
            text(lbl_x, by + bh // 2 - 12, lbl, ink if (bid == "pause" and not model.get("paused")) else paper, scale=0.85)

        self.screen.show(canvas)

    def close(self) -> None:
        import contextlib

        for obj in (self.touch, self.screen):
            if obj is not None:
                with contextlib.suppress(Exception):
                    obj.close()
        self.touch = None
        self.screen = None
