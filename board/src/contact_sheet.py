from __future__ import annotations

"""Pure layout computation for the MiniCPM-V contact sheet, plus lazy MaixPy renderer.

Layout is fixed-width slots so V1..V4 always appear in consistent tile positions.
Pure functions here are unit-tested on Mac; compose_contact_sheet_jpeg imports maix lazily.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class FaceTileSlot:
    viewer_id: str | None  # None means placeholder (no visible face for this slot)
    label: str
    x: int
    y: int
    w: int
    h: int


@dataclass(frozen=True)
class ContactLayout:
    canvas_w: int
    canvas_h: int
    wide_x: int
    wide_y: int
    wide_w: int
    wide_h: int
    slots: list[FaceTileSlot]
    overflow_ids: list[str]


def build_contact_layout(
    viewer_ids: list[str | None],
    canvas_w: int = 960,
    canvas_h: int = 768,
    max_tiles: int = 4,
) -> ContactLayout:
    if canvas_w < 160 or canvas_h < 200 or max_tiles < 1:
        raise ValueError("invalid contact sheet canvas parameters")
    wide_h = int(round(canvas_h * 0.703125))  # 540 of 768 default (~70.3%)
    tile_area_h = canvas_h - wide_h
    slot_w = canvas_w // max_tiles
    used = min(len(viewer_ids), max_tiles)
    slots: list[FaceTileSlot] = []
    for i in range(used):
        vid = viewer_ids[i]
        label = vid if vid is not None else "no-face"
        slots.append(FaceTileSlot(viewer_id=vid, label=label, x=i * slot_w, y=wide_h, w=slot_w, h=tile_area_h))
    overflow = [v for v in viewer_ids[used:] if v is not None]
    return ContactLayout(
        canvas_w=canvas_w,
        canvas_h=canvas_h,
        wide_x=0,
        wide_y=0,
        wide_w=canvas_w,
        wide_h=wide_h,
        slots=slots,
        overflow_ids=overflow,
    )


def compose_contact_sheet_jpeg(frame, people: list[dict], face_crops: dict, quality: int = 80) -> bytes:
    """Compose wide annotated panorama + aligned face ROI tiles into JPEG bytes (board-only maix).

    Pure-layout parameters come from build_contact_layout; imports maix lazily inside function.
    Layout: 800x640 canvas -> 800x450 wide view on top, up to 4 face slots of 200px width below.
    """
    from maix import image  # lazy board import

    viewer_ids = [p["id"] for p in people[:4]]
    layout = build_contact_layout(viewer_ids, canvas_w=800, canvas_h=640, max_tiles=4)

    C = image.Color.from_rgb
    bg = C(18, 26, 32)
    card_bg = C(32, 44, 52)
    accent = C(80, 210, 170)
    warn = C(245, 170, 60)
    white = C(245, 247, 250)

    canvas = image.Image(layout.canvas_w, layout.canvas_h, image.Format.FMT_RGB888, bg=bg)

    wide = frame.resize(layout.wide_w, layout.wide_h)
    if wide is None:
        raise RuntimeError("wide resize failed")
    canvas.draw_image(layout.wide_x, layout.wide_y, wide)

    fw, fh = int(frame.width()), int(frame.height())
    sx = float(layout.wide_w) / float(fw)
    sy = float(layout.wide_h) / float(fh)

    for p in people:
        vid = str(p["id"])
        bx, by, bw, bh = p["box"]
        x = int(round(bx * sx))
        y = int(round(by * sy))
        w = max(4, int(round(bw * sx)))
        h = max(4, int(round(bh * sy)))
        canvas.draw_rect(x, y, w, h, accent, thickness=2)
        canvas.draw_rect(x, max(0, y - 26), 58, 26, accent, thickness=-1)
        canvas.draw_string(x + 8, max(0, y - 24), vid, bg, scale=1.0)

    for slot in layout.slots:
        canvas.draw_rect(slot.x + 2, slot.y + 2, slot.w - 4, slot.h - 4, card_bg, thickness=-1)
        label = slot.label if slot.viewer_id is not None else "-"
        canvas.draw_string(slot.x + 10, slot.y + 8, label, warn if slot.viewer_id else white, scale=1.0)
        fc = face_crops.get(slot.viewer_id) if slot.viewer_id is not None else None
        if fc is not None:
            tw, th = slot.w - 12, slot.h - 34
            resized = fc.resize(tw, th)
            if resized is not None:
                canvas.draw_image(slot.x + 6, slot.y + 28, resized)
        else:
            canvas.draw_string(slot.x + 14, slot.y + 90, "no face", white, scale=0.9)

    jpg_obj = canvas.to_jpeg(int(quality))
    return bytes(jpg_obj.to_bytes())
