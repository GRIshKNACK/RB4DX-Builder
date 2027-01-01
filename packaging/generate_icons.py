"""Generate banner.png-styled Windows .ico and .png icons for RB4DX PKGDX.

Derives pixel-authentic RB4DX and PKGDX wordmarks directly from docs/images/banner.png
and outputs:
  - docs/images/app-icon.png (512x512 high-res PNG for Qt / docs)
  - docs/images/app-icon.ico (multi-resolution Windows ICO: 16..256px for EXE & Installer)
"""
from collections import deque
from pathlib import Path
import struct
import sys
from PySide6.QtCore import QBuffer, QIODevice, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (
    QColor, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
BANNER_PATH = REPO_ROOT / 'docs/images/banner.png'
OUT_PNG = REPO_ROOT / 'docs/images/app-icon.png'
OUT_ICO = REPO_ROOT / 'docs/images/app-icon.ico'
ICO_SIZES = (256, 128, 64, 48, 32, 24, 16)


def _extract_wordmark(banner: QImage, x0: int, x1: int, y0: int, y1: int, side: str) -> QImage:
    """Crop either 'left' (RB4DX) or 'right' (PKGDX) wordmark and key out outer black background."""
    crop = banner.copy(QRect(x0, y0, x1 - x0 + 1, y1 - y0 + 1)).convertToFormat(QImage.Format_ARGB32)
    w, h = crop.width(), crop.height()

    # Mask the opposite wordmark along the clean diagonal seam between X and P
    for ly in range(h):
        gy = y0 + ly
        if gy <= 565:
            seam_x = 1352
        elif gy <= 690:
            seam_x = int(1352 + (1388 - 1352) * (gy - 565) / (690 - 565))
        else:
            seam_x = 1388
        local_seam = seam_x - x0
        if side == 'left':
            start = max(0, local_seam)
            for lx in range(start, w):
                crop.setPixelColor(lx, ly, QColor(0, 0, 0, 0))
        else:
            end = min(w, local_seam)
            for lx in range(0, end):
                crop.setPixelColor(lx, ly, QColor(0, 0, 0, 0))

    # Flood-fill near-black exterior pixels from image edges so interior letter fills stay opaque
    visited = bytearray(w * h)
    q = deque()

    def is_bg(lx: int, ly: int) -> bool:
        c = crop.pixelColor(lx, ly)
        if c.alpha() == 0:
            return True
        return max(c.red(), c.green(), c.blue()) < 26

    for lx in range(w):
        for ly in (0, h - 1):
            idx = ly * w + lx
            if not visited[idx] and is_bg(lx, ly):
                visited[idx] = 1
                q.append((lx, ly))
    for ly in range(h):
        for lx in (0, w - 1):
            idx = ly * w + lx
            if not visited[idx] and is_bg(lx, ly):
                visited[idx] = 1
                q.append((lx, ly))

    while q:
        cx, cy = q.popleft()
        crop.setPixelColor(cx, cy, QColor(0, 0, 0, 0))
        for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
            if 0 <= nx < w and 0 <= ny < h:
                nidx = ny * w + nx
                if not visited[nidx] and is_bg(nx, ny):
                    visited[nidx] = 1
                    q.append((nx, ny))

    # Soften 1-px dark halo adjacent to transparent background for clean compositing
    for ly in range(h):
        for lx in range(w):
            c = crop.pixelColor(lx, ly)
            if c.alpha() == 0:
                continue
            lum = max(c.red(), c.green(), c.blue())
            if lum < 52:
                if any(
                    0 <= nx < w and 0 <= ny < h and crop.pixelColor(nx, ny).alpha() == 0
                    for nx, ny in ((lx - 1, ly), (lx + 1, ly), (lx, ly - 1), (lx, ly + 1))
                ):
                    alpha = int(max(0, min(255, (lum - 18) * 7)))
                    c.setAlpha(alpha)
                    crop.setPixelColor(lx, ly, c)

    # Drop tiny disconnected specks (e.g. stray outline tips across the seam)
    comp_seen = bytearray(w * h)
    components = []
    for ly in range(h):
        for lx in range(w):
            idx = ly * w + lx
            if comp_seen[idx] or crop.pixelColor(lx, ly).alpha() <= 16:
                continue
            comp = []
            cq = deque([(lx, ly)])
            comp_seen[idx] = 1
            while cq:
                cx, cy = cq.popleft()
                comp.append((cx, cy))
                for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                    if 0 <= nx < w and 0 <= ny < h:
                        nidx = ny * w + nx
                        if not comp_seen[nidx] and crop.pixelColor(nx, ny).alpha() > 16:
                            comp_seen[nidx] = 1
                            cq.append((nx, ny))
            components.append(comp)
    if components:
        largest = max(len(c) for c in components)
        for comp in components:
            if len(comp) < largest * 0.05:
                for cx, cy in comp:
                    crop.setPixelColor(cx, cy, QColor(0, 0, 0, 0))

    # Trim tightly to non-transparent pixels
    min_x, min_y, max_x, max_y = w, h, -1, -1
    for ly in range(h):
        for lx in range(w):
            if crop.pixelColor(lx, ly).alpha() > 16:
                if lx < min_x:
                    min_x = lx
                if lx > max_x:
                    max_x = lx
                if ly < min_y:
                    min_y = ly
                if ly > max_y:
                    max_y = ly
    if max_x < min_x or max_y < min_y:
        raise RuntimeError(f'Failed to extract {side} wordmark from {BANNER_PATH}')
    return crop.copy(QRect(min_x, min_y, max_x - min_x + 1, max_y - min_y + 1))


def render_icon(rb4dx: QImage, pkgdx: QImage, size: int = 512) -> QImage:
    """Render a crisp rounded-square app icon matching banner.png's colors and outline style."""
    canvas = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
    canvas.fill(Qt.transparent)

    p = QPainter(canvas)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)

    margin = size * 0.035
    rect = QRectF(margin, margin, size - 2 * margin, size - 2 * margin)
    radius = size * 0.21

    tile_path = QPainterPath()
    tile_path.addRoundedRect(rect, radius, radius)

    # Deep obsidian stage backdrop matching banner.png's pure-black contrast
    bg_grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
    bg_grad.setColorAt(0.0, QColor('#090b10'))
    bg_grad.setColorAt(0.5, QColor('#05060a'))
    bg_grad.setColorAt(1.0, QColor('#080d18'))
    p.fillPath(tile_path, bg_grad)

    # Subtle clipped ambient dual-glow reflecting RB4DX warm orange/red + PKGDX electric blue
    p.save()
    p.setClipPath(tile_path)

    warm_glow = QRadialGradient(QPointF(size * 0.34, size * 0.31), size * 0.56)
    warm_glow.setColorAt(0.0, QColor(245, 110, 35, 72))
    warm_glow.setColorAt(0.55, QColor(185, 28, 72, 30))
    warm_glow.setColorAt(1.0, QColor(0, 0, 0, 0))
    p.fillRect(rect, warm_glow)

    cool_glow = QRadialGradient(QPointF(size * 0.66, size * 0.72), size * 0.58)
    cool_glow.setColorAt(0.0, QColor(37, 99, 235, 84))
    cool_glow.setColorAt(0.55, QColor(67, 56, 202, 34))
    cool_glow.setColorAt(1.0, QColor(0, 0, 0, 0))
    p.fillRect(rect, cool_glow)

    # Subtle top glossy highlight edge
    sheen = QLinearGradient(rect.topLeft(), QPointF(rect.left(), rect.top() + rect.height() * 0.28))
    sheen.setColorAt(0.0, QColor(255, 255, 255, 22))
    sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
    p.fillRect(QRectF(rect.left(), rect.top(), rect.width(), rect.height() * 0.28), sheen)

    # Draw authentic RB4DX (top) and PKGDX (bottom) wordmarks
    inner_w = rect.width() * 0.87
    # Scale both wordmarks to the same display width so letter heights match banner.png proportions
    top_scale = inner_w / rb4dx.width()
    bot_scale = inner_w / pkgdx.width()
    top_w = rb4dx.width() * top_scale
    top_h = rb4dx.height() * top_scale
    bot_w = pkgdx.width() * bot_scale
    bot_h = pkgdx.height() * bot_scale

    # Slight visual overlap accounts for the downward spike on 'R'/'4' and 'P'/'K'
    gap = size * 0.014
    total_h = top_h + bot_h + gap
    top_y = rect.center().y() - total_h / 2.0 + size * 0.004
    bot_y = top_y + top_h + gap

    top_rect = QRectF(rect.center().x() - top_w / 2.0, top_y, top_w, top_h)
    bot_rect = QRectF(rect.center().x() - bot_w / 2.0, bot_y, bot_w, bot_h)

    p.drawImage(top_rect, rb4dx)
    p.drawImage(bot_rect, pkgdx)
    p.restore()

    # Signature banner.png gradient border rim (orange -> crimson -> purple -> electric blue)
    border_grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
    border_grad.setColorAt(0.0, QColor('#fb923c'))
    border_grad.setColorAt(0.32, QColor('#e11d48'))
    border_grad.setColorAt(0.65, QColor('#6366f1'))
    border_grad.setColorAt(1.0, QColor('#2563eb'))
    border_w = max(2.0, size * 0.030)
    pen = QPen(border_grad, border_w)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.drawPath(tile_path)

    p.end()
    return canvas


def _qimage_to_png_bytes(img: QImage) -> bytes:
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    if not img.save(buf, 'PNG'):
        raise RuntimeError('Failed to encode QImage to PNG')
    return bytes(buf.data())


def write_ico(master_img: QImage, out_ico: Path, sizes=ICO_SIZES) -> None:
    """Write a standard Windows multi-resolution ICO file with PNG-compressed frames."""
    frames = []
    for sz in sizes:
        scaled = master_img.scaled(sz, sz, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        frames.append((sz, _qimage_to_png_bytes(scaled)))

    header = struct.pack('<HHH', 0, 1, len(frames))
    directory = bytearray()
    payload = bytearray()
    offset = 6 + 16 * len(frames)

    for sz, png_bytes in frames:
        dim = 0 if sz >= 256 else sz
        directory.extend(struct.pack('<BBBBHHII', dim, dim, 0, 0, 1, 32, len(png_bytes), offset))
        payload.extend(png_bytes)
        offset += len(png_bytes)

    out_ico.parent.mkdir(parents=True, exist_ok=True)
    out_ico.write_bytes(header + bytes(directory) + bytes(payload))


def generate_icons(banner_path: Path = BANNER_PATH, out_png: Path = OUT_PNG, out_ico: Path = OUT_ICO) -> None:
    banner = QImage(str(banner_path))
    if banner.isNull():
        raise RuntimeError(f'Could not load banner image: {banner_path}')
    rb4dx = _extract_wordmark(banner, 110, 1410, 535, 960, side='left')
    pkgdx = _extract_wordmark(banner, 1340, 2565, 535, 960, side='right')
    master = render_icon(rb4dx, pkgdx, size=512)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    if not master.save(str(out_png), 'PNG'):
        raise RuntimeError(f'Failed to write {out_png}')
    write_ico(master, out_ico)


if __name__ == '__main__':
    generate_icons()
    print(f'Generated {OUT_PNG} and {OUT_ICO}')
