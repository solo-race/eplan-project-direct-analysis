"""Cairo worker for Ubuntu's system Python, independent of the project's venv.

Reads trusted drawing commands from render.py via stdin; never receives input
project paths or opens any project tables itself.
"""

import base64
import io
import json
import math
import struct
import sys
from functools import lru_cache
from itertools import groupby

import cairo

PT = 72 / 25.4
# Preview palette, not conductor color codes.
PALETTE = {
    "frame": ((0.22, 0.31, 0.40), 0.17),
    "wire": ((0.17, 0.28, 0.37), 0.22),
    "drawing": ((0.08, 0.20, 0.33), 0.22),
    "symbol": ((0.07, 0.25, 0.68), 0.27),
    "label": ((0.05, 0.16, 0.39), 0.22),
    "unresolved": ((0.60, 0.32, 0.01), 0.24),
    "strike": ((0.84, 0.09, 0.11), 1.1),
}
FONTS = ("Noto Sans CJK SC", "DejaVu Sans")


def png_surface(encoded):
    data = base64.b64decode(encoded, validate=True)
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"):
        raise ValueError("Invalid embedded PNG")
    w, h = struct.unpack_from(">II", data, 16)
    if not 0 < w * h <= 32_000_000:
        raise ValueError("Unsupported embedded PNG dimensions")
    return cairo.ImageSurface.create_from_png(io.BytesIO(data))


class PagePainter:
    def __init__(self, surface, images=None):
        self.ctx = cairo.Context(surface)
        self.images = images
        self.missing = 0
        self.ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        self.ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        self.ctx.scale(PT, PT)

    @staticmethod
    @lru_cache(maxsize=8192)
    def font_for(ch):
        ctx = cairo.Context(cairo.ImageSurface(cairo.FORMAT_A8, 1, 1))
        for name in FONTS:
            ctx.select_font_face(name)
            glyphs = ctx.get_scaled_font().text_to_glyphs(0, 0, ch, False)
            if glyphs and glyphs[0].index:
                return name
        return None

    def label(self, point, text, height, angle=0, align=7, limit=None):
        if height <= 0 or not 1 <= align <= 12:
            raise ValueError("Unsupported text size or alignment")
        ctx = self.ctx
        ctx.save()
        ctx.translate(*point)
        ctx.rotate(angle)
        ctx.scale(1, -1)
        # EPLAN sizes refer to the printed capital height, not the font em.
        ctx.set_font_size(height * 1.28)
        lines = text.expandtabs(4).replace("\x7f", "").splitlines()
        row, col = divmod(align - 1, 3)
        advance = height * 1.52
        # 10–12 use the first line's baseline, not the bottom of a paragraph.
        y = 0 if row == 3 else height - row * (height + (len(lines) - 1) * advance) / 2
        for line in lines:
            runs = []
            width = 0
            for font, chars in groupby(line, self.font_for):
                segment = "".join(chars)
                if font is None:
                    self.missing += len(segment)
                    font = FONTS[0]
                ctx.select_font_face(font)
                width += ctx.text_extents(segment).x_advance
                runs.append((font, segment))
            ctx.save()
            if limit and width > limit:
                ctx.scale(limit / width, 1)
            ctx.move_to(-col * width / 2, y)
            for font, segment in runs:
                ctx.select_font_face(font)
                ctx.show_text(segment)
            ctx.restore()
            y += advance
        ctx.restore()

    def drawing(self, commands):
        ctx = self.ctx
        for layer, item in commands:
            if layer == "image":
                image = self.images[item["image"]]
                (x0, y0), (x1, y1) = item["points"]
                ctx.save()
                ctx.translate(x0, y1)
                ctx.scale((x1 - x0) / image.get_width(), (y0 - y1) / image.get_height())
                ctx.set_source_surface(image, 0, 0)
                ctx.paint()
                ctx.restore()
                continue
            color, pen = PALETTE[layer]
            ctx.set_source_rgb(*color)
            ctx.set_line_width(pen)
            if "text" in item:
                self.label(**item)
            elif "points" in item:
                start, *points = item["points"]
                ctx.save()
                if item["dashed"]:
                    ctx.set_dash([2.0, 1.4])
                if item["width"]:
                    ctx.set_line_width(item["width"])
                ctx.move_to(*start)
                for point in points:
                    ctx.line_to(*point)
                if item["fill"]:
                    # Fills in pictorial variants can be backgrounds. Never
                    # conceal overlaid linework with an unknown opaque color.
                    if layer != "wire":
                        ctx.set_source_rgba(*color, 0.12)
                    ctx.fill_preserve()
                    ctx.set_source_rgb(*color)
                ctx.stroke()
                ctx.restore()
            else:
                ctx.new_sub_path()
                ctx.save()
                ctx.translate(*item["center"])
                ctx.rotate(item["rotation"])
                ctx.scale(1, item["ratio"])
                start, end = item["start"] % math.tau, item["end"] % math.tau
                ctx.arc(0, 0, item["radius"], start, end if end != start else start + math.tau)
                ctx.restore()
                ctx.stroke()

    def paint(self, report, commands, width, height):
        ctx = self.ctx
        ctx.translate(0, height)
        ctx.scale(1, -1)
        # Fit into the original paper size and keep review metadata off the drawing.
        footer = min(8.5, height * 0.11)
        margin = footer / 5
        scale = (height - footer - 2 * margin) / height
        ctx.save()
        ctx.translate(width * (1 - scale) / 2, footer + margin)
        ctx.scale(scale, scale)
        ctx.rectangle(0, 0, width, height)
        ctx.set_source_rgb(0.54, 0.61, 0.68)
        ctx.set_line_width(0.19)
        ctx.stroke_preserve()
        ctx.clip()
        (x, y), _ = report["bounds_mm"]
        ctx.translate(-x, -y)
        self.drawing(commands)
        ctx.restore()

        ctx.set_source_rgb(0.08, 0.18, 0.29)
        ctx.rectangle(0, 0, width, footer)
        ctx.fill()
        ctx.set_source_rgb(1, 1, 1)
        caption = "   /   ".join(
            filter(None, [report["group"], report["page"], " ".join(report["title"].splitlines())])
        )
        self.label((margin * 2, footer / 2), caption, footer * 0.34, align=4, limit=width * 0.45)
        status = "PREVIEW   ·   ID " + str(report["page_id"])
        status += f"   ·   Links {report['routed_connections']}/{report['connections']}"
        if report["drawn_primitives"] == report["frame_primitives"]:
            status += "   ·   NO DRAWABLE CONTENT"
        short = report["short_symbol_paths"]
        skipped = sum(report["skipped_records_by_kind"].values())
        skipped += report["skipped_symbol_primitives"] - short
        if skipped:
            status += f"   ·   Skipped {skipped}"
        if short:
            status += f"   ·   Paths with <2 vertices: {short}"
        if report["strike"]:
            status += "   ·   Marked " + ", ".join(map(str, report["strike"]))
        self.label(
            (width - margin * 2, footer / 2), status, footer * 0.26, align=6, limit=width * 0.45
        )
        ctx.show_page()


def fit_labels(box, commands):
    """Measure actual ink for unframed pages, including rotated and multiline labels."""
    recording = cairo.RecordingSurface(cairo.CONTENT_COLOR_ALPHA, None)
    painter = PagePainter(recording)
    painter.drawing((layer, item) for layer, item in commands if item.get("text"))
    x, y, width, height = recording.ink_extents()
    if not width or not height:
        return box
    (x0, y0), (x1, y1) = box
    return (
        (min(x0, x / PT - 3), min(y0, y / PT - 3)),
        (max(x1, (x + width) / PT + 3), max(y1, (y + height) / PT + 3)),
    )


def main():
    pdf = cairo.PDFSurface(sys.argv[1], 1, 1)
    pdf.set_metadata(cairo.PDF_METADATA_CREATOR, "eplan-direct · approximate preview")
    folders = {}
    results = []
    fit, pages, assets = json.load(sys.stdin)
    images = {ref: png_surface(data) for ref, data in assets.items()}
    for index, (report, commands) in enumerate(pages, 1):
        if fit:
            report["bounds_mm"] = fit_labels(report["bounds_mm"], commands)
        (x0, y0), (x1, y1) = report["bounds_mm"]
        width, height = x1 - x0, y1 - y0
        if width > 5000 or height > 5000:
            raise ValueError("Labels exceed 5000 mm; specify a frame")
        pdf.set_size(width * PT, height * PT)
        group = report["group"]
        if group not in folders:
            folders[group] = pdf.add_outline(
                cairo.PDF_OUTLINE_ROOT, group or "—", f"page={index}", 0
            )
        title = " ".join(report["title"].splitlines())
        pdf.add_outline(folders[group], f"{report['page']}   {title}", f"page={index}", 0)
        painter = PagePainter(pdf, images)
        painter.paint(report, commands, width, height)
        results.append((report["bounds_mm"], painter.missing))
    pdf.finish()
    print(json.dumps(results))


if __name__ == "__main__":
    main()
