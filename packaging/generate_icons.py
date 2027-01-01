"""Generate banner.png-styled Windows .ico, .png, and Inno Setup 24-bit .bmp branding assets.

Derives pixel-authentic RB4DX and PKGDX wordmarks directly from docs/images/banner.png
and outputs:
  - docs/images/app-icon.png (512x512 high-res PNG for Qt / docs)
  - docs/images/app-icon.ico (multi-resolution Windows ICO: 16..256px for EXE & Installer)
  - docs/images/installer-sidebar.bmp (164x314 24-bit BMP for Inno Setup WizardImageFile)
  - docs/images/installer-small.bmp (58x58 24-bit BMP for Inno Setup WizardSmallImageFile)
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
OUT_SIDEBAR_BMP = REPO_ROOT / 'docs/images/installer-sidebar.bmp'
OUT_SMALL_BMP = REPO_ROOT / 'docs/images/installer-small.bmp'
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


def _extract_subtitle_line(banner: QImage, x0: int, x1: int, y0: int = 965, y1: int = 1048) -> QImage:
    """Extract a crisp transparent subtitle crop from banner.png (font-independent)."""
    crop = banner.copy(QRect(x0, y0, x1 - x0 + 1, y1 - y0 + 1)).convertToFormat(QImage.Format_ARGB32)
    w, h = crop.width(), crop.height()
    min_x, min_y, max_x, max_y = w, h, -1, -1
    for ly in range(h):
        for lx in range(w):
            c = crop.pixelColor(lx, ly)
            lum = max(c.red(), c.green(), c.blue())
            if lum < 18:
                crop.setPixelColor(lx, ly, QColor(0, 0, 0, 0))
            else:
                alpha = int(min(255, (lum - 14) * 3))
                # Brighten slightly for high legibility on dark obsidian installer sidebar
                r = min(255, int(c.red() * 1.35 + 45))
                g = min(255, int(c.green() * 1.35 + 55))
                b = min(255, int(c.blue() * 1.25 + 65))
                crop.setPixelColor(lx, ly, QColor(r, g, b, alpha))
                if alpha > 24:
                    if lx < min_x:
                        min_x = lx
                    if lx > max_x:
                        max_x = lx
                    if ly < min_y:
                        min_y = ly
                    if ly > max_y:
                        max_y = ly
    if max_x < min_x or max_y < min_y:
        return QImage()
    return crop.copy(QRect(min_x, min_y, max_x - min_x + 1, max_y - min_y + 1))


def render_installer_sidebar(
    app_icon: QImage,
    subtitle_line1: QImage | None = None,
    subtitle_line2: QImage | None = None,
    width: int = 164,
    height: int = 314,
) -> QImage:
    """Render 164x314 24-bit Inno Setup WizardImageFile vertical banner matching banner.png."""
    canvas = QImage(width, height, QImage.Format_RGB888)
    canvas.fill(QColor('#080b12'))

    p = QPainter(canvas)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)

    # Dark obsidian vertical backdrop
    bg = QLinearGradient(QPointF(0, 0), QPointF(width, height))
    bg.setColorAt(0.0, QColor('#0a0d16'))
    bg.setColorAt(0.55, QColor('#06080e'))
    bg.setColorAt(1.0, QColor('#0b1326'))
    p.fillRect(0, 0, width, height, bg)

    # Warm orange/crimson glow behind upper emblem + electric blue glow below
    warm = QRadialGradient(QPointF(width * 0.48, height * 0.32), width * 0.85)
    warm.setColorAt(0.0, QColor(249, 115, 22, 68))
    warm.setColorAt(0.5, QColor(225, 29, 72, 28))
    warm.setColorAt(1.0, QColor(0, 0, 0, 0))
    p.fillRect(0, 0, width, height, warm)

    cool = QRadialGradient(QPointF(width * 0.56, height * 0.72), width * 0.90)
    cool.setColorAt(0.0, QColor(37, 99, 235, 78))
    cool.setColorAt(0.55, QColor(79, 70, 229, 28))
    cool.setColorAt(1.0, QColor(0, 0, 0, 0))
    p.fillRect(0, 0, width, height, cool)

    # Sleek left gradient accent strip (orange -> crimson -> indigo -> electric blue)
    strip = QLinearGradient(QPointF(0, 0), QPointF(0, height))
    strip.setColorAt(0.0, QColor('#fb923c'))
    strip.setColorAt(0.35, QColor('#e11d48'))
    strip.setColorAt(0.70, QColor('#6366f1'))
    strip.setColorAt(1.0, QColor('#2563eb'))
    p.fillRect(QRectF(0, 0, 5, height), strip)

    # Subtle right divider hairline
    p.fillRect(QRectF(width - 1, 0, 1, height), QColor('#242f45'))

    # Centered banner-styled app badge in upper half
    icon_sz = 118
    icon_x = (width - icon_sz) / 2.0 + 2
    icon_y = 54.0
    p.drawImage(QRectF(icon_x, icon_y, icon_sz, icon_sz), app_icon)

    # Subtle horizontal gradient accent rule below emblem
    rule_w = 104.0
    rule_x = (width - rule_w) / 2.0 + 2
    rule_y = icon_y + icon_sz + 22.0
    rule_grad = QLinearGradient(QPointF(rule_x, rule_y), QPointF(rule_x + rule_w, rule_y))
    rule_grad.setColorAt(0.0, QColor('#fb923c'))
    rule_grad.setColorAt(0.5, QColor('#e11d48'))
    rule_grad.setColorAt(1.0, QColor('#2563eb'))
    p.fillRect(QRectF(rule_x, rule_y, rule_w, 2.5), rule_grad)

    # Authentic subtitle lines extracted from banner.png (works identically headless/offscreen)
    cur_y = rule_y + 16.0
    max_sub_w = width - 26.0
    for sub in (subtitle_line1, subtitle_line2):
        if sub is not None and not sub.isNull():
            scale = min(max_sub_w / sub.width(), 14.0 / sub.height())
            sw = sub.width() * scale
            sh = sub.height() * scale
            sx = (width - sw) / 2.0 + 2
            p.drawImage(QRectF(sx, cur_y, sw, sh), sub)
            cur_y += sh + 8.0

    p.end()
    return canvas.convertToFormat(QImage.Format_RGB888)


def render_installer_small(app_icon: QImage, size: int = 58) -> QImage:
    """Render 58x58 24-bit Inno Setup WizardSmallImageFile icon on dark obsidian backdrop."""
    canvas = QImage(size, size, QImage.Format_RGB888)
    canvas.fill(QColor('#0a0d13'))

    p = QPainter(canvas)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
    pad = 2.0
    p.drawImage(QRectF(pad, pad, size - 2 * pad, size - 2 * pad), app_icon)
    p.end()
    return canvas.convertToFormat(QImage.Format_RGB888)


def generate_icons(
    banner_path: Path = BANNER_PATH,
    out_png: Path = OUT_PNG,
    out_ico: Path = OUT_ICO,
    out_sidebar_bmp: Path = OUT_SIDEBAR_BMP,
    out_small_bmp: Path = OUT_SMALL_BMP,
) -> None:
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

    sub1 = _extract_subtitle_line(banner, 550, 1230)
    sub2 = _extract_subtitle_line(banner, 1315, 2150)
    sidebar = render_installer_sidebar(master, sub1, sub2)
    if not sidebar.save(str(out_sidebar_bmp), 'BMP'):
        raise RuntimeError(f'Failed to write {out_sidebar_bmp}')
    small = render_installer_small(master)
    if not small.save(str(out_small_bmp), 'BMP'):
        raise RuntimeError(f'Failed to write {out_small_bmp}')


if __name__ == '__main__':
    generate_icons()
    print(f'Generated {OUT_PNG}, {OUT_ICO}, {OUT_SIDEBAR_BMP}, and {OUT_SMALL_BMP}')
