"""Render bookforge.svg to 256x256 PNG and multi-resolution PNG-in-ICO.

Uses PyMuPDF to rasterize vector masks straight from bookforge.svg and evaluates
SVG linearGradient/radialGradient paints in NumPy (since MuPDF's SVG loader does
not evaluate url(#gradient) paints directly).
"""
from __future__ import annotations

import math
import re
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pymupdf

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "bookforge" / "assets"
SVG_PATH = ASSETS / "bookforge.svg"
PNG_PATH = ASSETS / "bookforge.png"
ICO_PATH = ASSETS / "bookforge.ico"

SIZES = (16, 24, 32, 48, 64, 128, 256)
SVG_NS = "http://www.w3.org/2000/svg"
ET.register_namespace("", SVG_NS)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_hex(color: str) -> np.ndarray:
    c = color.strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    return np.array([int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)], dtype=np.float32) / 255.0


def _parse_offset(val: str) -> float:
    val = val.strip()
    return float(val[:-1]) / 100.0 if val.endswith("%") else float(val)


def _parse_rotate(transform: str | None) -> tuple[float, float, float] | None:
    if not transform:
        return None
    m = re.search(r"rotate\(\s*([-\d.]+)(?:\s+([-\d.]+)\s+([-\d.]+))?\s*\)", transform)
    if not m:
        return None
    return (float(m.group(1)), float(m.group(2) or 0.0), float(m.group(3) or 0.0))


def _sample_stops(t: np.ndarray, stops: list[tuple[float, np.ndarray, float]]) -> np.ndarray:
    t_c = np.clip(t, 0.0, 1.0)
    out = np.zeros(t_c.shape + (4,), dtype=np.float32)
    offsets = [s[0] for s in stops]
    for ch in range(3):
        out[..., ch] = np.interp(t_c, offsets, [s[1][ch] for s in stops])
    out[..., 3] = np.interp(t_c, offsets, [s[2] for s in stops])
    return out


def _eval_gradient(
    grad_el: ET.Element,
    gx: np.ndarray,
    gy: np.ndarray,
    bbox: tuple[float, float, float, float],
) -> np.ndarray:
    stops = []
    for st in grad_el:
        if _local(st.tag) == "stop":
            stops.append((
                _parse_offset(st.attrib.get("offset", "0")),
                _parse_hex(st.attrib.get("stop-color", "#000000")),
                float(st.attrib.get("stop-opacity", "1")),
            ))
    stops.sort(key=lambda s: s[0])

    units = grad_el.attrib.get("gradientUnits", "objectBoundingBox")
    bx, by, bw, bh = bbox

    kind = _local(grad_el.tag)
    if kind == "linearGradient":
        x1 = float(grad_el.attrib.get("x1", "0"))
        y1 = float(grad_el.attrib.get("y1", "0"))
        x2 = float(grad_el.attrib.get("x2", "1"))
        y2 = float(grad_el.attrib.get("y2", "0"))
        if units != "userSpaceOnUse":
            x1, x2 = bx + x1 * bw, bx + x2 * bw
            y1, y2 = by + y1 * bh, by + y2 * bh
        dx, dy = x2 - x1, y2 - y1
        denom = max(dx * dx + dy * dy, 1e-9)
        t = ((gx - x1) * dx + (gy - y1) * dy) / denom
        return _sample_stops(t, stops)

    if kind == "radialGradient":
        cx = float(grad_el.attrib.get("cx", "0.5"))
        cy = float(grad_el.attrib.get("cy", "0.5"))
        r = float(grad_el.attrib.get("r", "0.5"))
        if units != "userSpaceOnUse":
            cx = bx + cx * bw
            cy = by + cy * bh
            r = r * max(bw, bh)
        dist = np.sqrt((gx - cx) ** 2 + (gy - cy) ** 2)
        t = dist / max(r, 1e-9)
        return _sample_stops(t, stops)

    raise ValueError(f"Unsupported gradient tag: {kind}")


def _rasterize_mask(
    width: int,
    height: int,
    viewbox: str,
    elem_xml: str,
    transforms: list[str],
    size: int,
) -> np.ndarray:
    """Rasterize a single SVG primitive to a float32 alpha mask [0..1]."""
    body = elem_xml
    for tr in reversed(transforms):
        body = f'<g transform="{tr}">{body}</g>'
    svg = (
        f'<svg xmlns="{SVG_NS}" width="{width}" height="{height}" '
        f'viewBox="{viewbox}" fill="none">{body}</svg>'
    ).encode("utf-8")
    with pymupdf.open(stream=svg, filetype="svg") as doc:
        page = doc[0]
        matrix = pymupdf.Matrix(size / page.rect.width, size / page.rect.height)
        pix = page.get_pixmap(matrix=matrix, colorspace=pymupdf.csRGB, alpha=True)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
        return arr[..., 3].astype(np.float32) / 255.0


def _composite_over(canvas: np.ndarray, src: np.ndarray) -> np.ndarray:
    """Porter-Duff src-over in straight alpha float32 [0..1]."""
    sa = src[..., 3:4]
    da = canvas[..., 3:4]
    out_a = sa + da * (1.0 - sa)
    safe_a = np.where(out_a > 1e-6, out_a, 1.0)
    out_rgb = (src[..., :3] * sa + canvas[..., :3] * da * (1.0 - sa)) / safe_a
    out = np.concatenate([out_rgb, out_a], axis=-1)
    out[..., :3] = np.where(out_a > 1e-6, out[..., :3], 0.0)
    return out


def _apply_transforms_inv(
    x: np.ndarray,
    y: np.ndarray,
    transforms: list[str],
) -> tuple[np.ndarray, np.ndarray]:
    """Map canvas coords back into element local coords for object/user gradients."""
    lx, ly = x, y
    for tr in transforms:
        rot = _parse_rotate(tr)
        if rot is not None:
            deg, cx, cy = rot
            rad = -math.radians(deg)
            c, s = math.cos(rad), math.sin(rad)
            dx, dy = lx - cx, ly - cy
            lx = cx + dx * c - dy * s
            ly = cy + dx * s + dy * c
    return lx, ly


def _elem_bbox(el: ET.Element) -> tuple[float, float, float, float]:
    tag = _local(el.tag)
    if tag == "rect":
        return (
            float(el.attrib.get("x", "0")),
            float(el.attrib.get("y", "0")),
            float(el.attrib.get("width", "0")),
            float(el.attrib.get("height", "0")),
        )
    if tag == "ellipse":
        cx = float(el.attrib.get("cx", "0"))
        cy = float(el.attrib.get("cy", "0"))
        rx = float(el.attrib.get("rx", "0"))
        ry = float(el.attrib.get("ry", "0"))
        return (cx - rx, cy - ry, 2 * rx, 2 * ry)
    return (0.0, 0.0, 256.0, 256.0)


def _paint_layer(
    canvas: np.ndarray,
    el: ET.Element,
    is_stroke: bool,
    paint: str,
    opacity: float,
    defs: dict[str, ET.Element],
    transforms: list[str],
    vb_w: float,
    vb_h: float,
    viewbox: str,
    xs: np.ndarray,
    ys: np.ndarray,
    size: int,
) -> np.ndarray:
    mask_el = ET.Element(el.tag, dict(el.attrib))
    if is_stroke:
        mask_el.attrib["fill"] = "none"
        mask_el.attrib["stroke"] = "#ffffff"
        mask_el.attrib.pop("stroke-opacity", None)
    else:
        mask_el.attrib["fill"] = "#ffffff"
        mask_el.attrib.pop("fill-opacity", None)
        mask_el.attrib["stroke"] = "none"

    elem_xml = ET.tostring(mask_el, encoding="unicode")
    mask = _rasterize_mask(int(vb_w), int(vb_h), viewbox, elem_xml, transforms, size)

    if paint.startswith("url(#") and paint.endswith(")"):
        grad_id = paint[5:-1]
        grad_el = defs[grad_id]
        lx, ly = _apply_transforms_inv(xs, ys, transforms)
        src = _eval_gradient(grad_el, lx, ly, _elem_bbox(el))
    else:
        rgb = _parse_hex(paint)
        src = np.empty((size, size, 4), dtype=np.float32)
        src[..., :3] = rgb
        src[..., 3] = 1.0

    src[..., 3] *= mask * opacity
    return _composite_over(canvas, src)


def render_svg_master(svg_bytes: bytes, size: int = 512) -> np.ndarray:
    """Render SVG to a premultiplied-safe straight-RGBA float32 array."""
    root = ET.fromstring(svg_bytes)
    viewbox = root.attrib.get("viewBox", "0 0 256 256")
    _, _, vb_w, vb_h = map(float, viewbox.split())

    defs: dict[str, ET.Element] = {}
    for el in root.iter():
        if "id" in el.attrib and _local(el.tag) in ("linearGradient", "radialGradient"):
            defs[el.attrib["id"]] = el

    coords_x = (np.arange(size, dtype=np.float32) + 0.5) * (vb_w / size)
    coords_y = (np.arange(size, dtype=np.float32) + 0.5) * (vb_h / size)
    xs, ys = np.meshgrid(coords_x, coords_y)

    canvas = np.zeros((size, size, 4), dtype=np.float32)

    def walk(node: ET.Element, transforms: list[str]) -> None:
        for child in node:
            tag = _local(child.tag)
            if tag == "defs":
                continue
            tr = child.attrib.get("transform")
            next_tr = transforms + [tr] if tr else transforms
            if tag == "g":
                walk(child, next_tr)
                continue
            if tag in ("rect", "ellipse", "circle", "path", "polygon"):
                nonlocal canvas
                fill = child.attrib.get("fill")
                if fill and fill != "none":
                    fop = float(child.attrib.get("fill-opacity", "1"))
                    canvas = _paint_layer(
                        canvas, child, False, fill, fop, defs, next_tr,
                        vb_w, vb_h, viewbox, xs, ys, size,
                    )
                stroke = child.attrib.get("stroke")
                if stroke and stroke != "none":
                    sop = float(child.attrib.get("stroke-opacity", "1"))
                    canvas = _paint_layer(
                        canvas, child, True, stroke, sop, defs, next_tr,
                        vb_w, vb_h, viewbox, xs, ys, size,
                    )

    walk(root, [])
    return canvas


def downsample_rgba(master: np.ndarray, size: int) -> np.ndarray:
    """High-quality premultiplied box downsample to an exact target size."""
    mh, mw, _ = master.shape
    if mh == size and mw == size:
        out = master
    else:
        assert mh % size == 0 and mw % size == 0, f"Master {mw}x{mh} not divisible by {size}"
        factor = mh // size
        # Convert to premultiplied alpha so dark RGB doesn't bleed around transparent edges.
        pm = master.copy()
        pm[..., :3] *= pm[..., 3:4]
        pm = pm.reshape(size, factor, size, factor, 4).mean(axis=(1, 3))
        out = pm.copy()
        a = out[..., 3:4]
        safe_a = np.where(a > 1e-6, a, 1.0)
        out[..., :3] = np.where(a > 1e-6, out[..., :3] / safe_a, 0.0)
    return np.clip(np.rint(out * 255.0), 0, 255).astype(np.uint8)


def rgba_to_png(rgba: np.ndarray) -> bytes:
    """Encode a HxWx4 uint8 RGBA numpy array to PNG via PyMuPDF."""
    h, w, _ = rgba.shape
    pix = pymupdf.Pixmap(pymupdf.csRGB, w, h, rgba.tobytes(), True)
    return pix.tobytes("png")


def build_ico(entries: list[tuple[int, bytes]]) -> bytes:
    """Build a standard Vista/Windows 11 PNG-in-ICO container."""
    count = len(entries)
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    directory = bytearray()
    payload = bytearray()

    for size, png_bytes in entries:
        dim = 0 if size >= 256 else size
        # bWidth, bHeight, bColorCount, bReserved, wPlanes, wBitCount, dwBytesInRes, dwImageOffset
        directory += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png_bytes), offset)
        payload += png_bytes
        offset += len(png_bytes)

    return header + bytes(directory) + bytes(payload)


def main() -> None:
    svg_bytes = SVG_PATH.read_bytes()
    # Render a crisp 768x768? Use 1536x1536 -> exact integer factor for 256, 128, 64, 48, 32, 24, 16!
    # lcm(16, 24, 32, 48, 64, 128, 256) = 768.
    master = render_svg_master(svg_bytes, size=768)

    entries: list[tuple[int, bytes]] = []
    for size in SIZES:
        rgba = downsample_rgba(master, size)
        png = rgba_to_png(rgba)
        entries.append((size, png))
        if size == 256:
            PNG_PATH.write_bytes(png)

    ico_bytes = build_ico(entries)
    ICO_PATH.write_bytes(ico_bytes)
    print(f"Wrote {PNG_PATH} ({PNG_PATH.stat().st_size} bytes)")
    print(f"Wrote {ICO_PATH} ({ICO_PATH.stat().st_size} bytes) with sizes {SIZES}")


if __name__ == "__main__":
    main()
