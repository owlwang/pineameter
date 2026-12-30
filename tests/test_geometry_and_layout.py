from __future__ import annotations

from board.src.vision_front import LetterboxMapper
from board.src.contact_sheet import build_contact_layout
from board.src.screen_ui import TapDetector, main_screen_buttons


def test_letterbox_mapper_16_9_into_square_exact_corners_and_center():
    # 1920x1080 into 640x640 -> scale = 1/3, scaled h = 360, pad_y = 140
    m = LetterboxMapper(1920, 1080, 640, 640)
    assert m.pad_y == 140.0 and m.pad_x == 0.0
    cx, cy = m.point_to_src(320.0, 140.0 + 180.0)
    assert (cx, cy) == (960.0, 540.0)
    # Four model corners of the letterboxed content map back to exact source corners (error <= 2px requirement)
    for (mx, my), (ex, ey) in [
        ((0.0, 140.0), (0.0, 0.0)),
        ((640.0, 140.0), (1920.0, 0.0)),
        ((0.0, 500.0), (0.0, 1080.0)),
        ((640.0, 500.0), (1920.0, 1080.0)),
    ]:
        x, y = m.point_to_src(mx, my)
        assert abs(x - ex) <= 2.0 and abs(y - ey) <= 2.0

    # Box extending into black bars clamps cleanly to source bounds
    bx, by, bw, bh = m.box_to_src(0, 0, 640, 640)
    assert bx == 0.0 and by == 0.0 and bw == 1920.0 and bh == 1080.0


def test_letterbox_portrait_source_into_landscape_model():
    # 1080x1920 into 640x360 -> scale = 360/1920 = 0.1875, scaled_w = 202.5, pad_x = (640-202.5)/2 = 218.75
    m = LetterboxMapper(1080, 1920, 640, 360)
    x_mid, y_mid = m.point_to_src(320.0, 180.0)
    assert abs(x_mid - 540.0) < 1e-6 and abs(y_mid - 960.0) < 1e-6


def test_contact_sheet_layout_fixed_slots_and_overflow():
    l1 = build_contact_layout(["V1"])
    l2 = build_contact_layout(["V1", "V2", None])
    l4 = build_contact_layout(["V1", "V2", "V3", "V4", "V5"])
    assert len(l1.slots) == 1 and l1.slots[0].x == 0
    assert len(l2.slots) == 3 and l2.slots[2].viewer_id is None and l2.slots[2].label == "no-face"
    # Fixed column width keeps V2 in same x position regardless of number of people
    assert l1.slots[0].w == l2.slots[1].w == l4.slots[0].w
    assert l4.slots[1].x == l2.slots[1].x
    assert len(l4.slots) == 4 and l4.overflow_ids == ["V5"]
    # All rects inside canvas and non-overlapping horizontally
    prev_right = -1
    for s in l4.slots:
        assert s.y == l4.wide_h and s.x >= prev_right and s.y + s.h <= l4.canvas_h
        prev_right = s.x + s.w


def test_tap_detector_rising_edge_and_buttons_non_overlap():
    btns = main_screen_buttons()
    assert len(btns) == 4
    for i in range(len(btns)):
        x, y, w, h = btns[i]["rect"]
        assert x >= 0 and x + w <= 640 and y >= 0 and y + h <= 480
        for j in range(i + 1, len(btns)):
            x2, y2, w2, h2 = btns[j]["rect"]
            overlap_x = max(0, min(x + w, x2 + w2) - max(x, x2))
            overlap_y = max(0, min(y + h, y2 + h2) - max(y, y2))
            assert overlap_x == 0 or overlap_y == 0

    det = TapDetector(btns)
    x0, y0, w0, h0 = btns[0]["rect"]
    assert det.update(x0 + 5, y0 + 5, True) == btns[0]["id"]
    assert det.update(x0 + 5, y0 + 5, True) is None  # still holding -> no repeat
    assert det.update(x0 + 5, y0 + 5, False) is None  # release
    assert det.update(5, 5, True) is None  # outside buttons
