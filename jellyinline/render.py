"""Posters and the short status video."""

import hashlib
import io
import os
import subprocess
import tempfile

from PIL import Image, ImageDraw, ImageFont

POSTER = (400, 600)
BACKDROP = (1280, 720)
VIDEO_SECONDS = 8

_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
)


def _font(size, bold=False):
    paths = list(_FONT_CANDIDATES)
    if bold:
        paths.insert(0, "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    for path in paths:
        if os.path.isfile(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _wrap(draw, text, font, width):
    words = (text or "").split()
    lines = []
    current = ""
    for word in words:
        trial = word if not current else current + " " + word
        if draw.textlength(trial, font=font) <= width:
            current = trial
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines or [""]


def _fit(image, width, height):
    if not width and not height:
        return image
    src_w, src_h = image.size
    if width and height:
        scale = max(width / src_w, height / src_h)
        resized = image.resize((max(1, round(src_w * scale)), max(1, round(src_h * scale))), Image.Resampling.LANCZOS)
        left = max(0, (resized.width - width) // 2)
        top = max(0, (resized.height - height) // 2)
        return resized.crop((left, top, left + width, top + height))
    if width:
        height = max(1, round(src_h * (width / src_w)))
        return image.resize((width, height), Image.Resampling.LANCZOS)
    width = max(1, round(src_w * (height / src_h)))
    return image.resize((width, height), Image.Resampling.LANCZOS)


def _canvas(size, art_bytes, fallback):
    canvas = Image.new("RGB", size, fallback)
    if art_bytes:
        try:
            art = Image.open(io.BytesIO(art_bytes)).convert("RGB")
            canvas.paste(_fit(art, size[0], size[1]), (0, 0))
        except Exception:
            pass
    return canvas


def dim_image(art_bytes=None, size=BACKDROP):
    """Cover the whole frame with a dim overlay."""
    canvas = _canvas(size, art_bytes, (12, 14, 20)).convert("RGBA")
    canvas.alpha_composite(Image.new("RGBA", size, (0, 0, 0, 150)))
    return canvas.convert("RGB")


def poster_image(banner, art_bytes=None):
    """Dim the whole poster and put the request state in the center."""
    canvas = dim_image(art_bytes, POSTER).convert("RGBA")
    draw = ImageDraw.Draw(canvas)
    font = _font(44, bold=True)
    lines = _wrap(draw, banner, font, POSTER[0] - 48)
    heights = []
    widths = []
    for line in lines:
        box = draw.textbbox((0, 0), line, font=font)
        widths.append(box[2] - box[0])
        heights.append(box[3] - box[1])
    gap = 8
    total = sum(heights) + gap * (len(lines) - 1)
    y = (POSTER[1] - total) // 2
    for line, width, height in zip(lines, widths, heights):
        x = (POSTER[0] - width) // 2
        draw.text((x + 2, y + 2), line, font=font, fill=(0, 0, 0, 180))
        draw.text((x, y), line, font=font, fill=(255, 255, 255, 255))
        y += height + gap
    return canvas.convert("RGB")


def frame_image(title, lines, art_bytes=None):
    canvas = Image.new("RGB", BACKDROP, (12, 14, 20))
    if art_bytes:
        try:
            art = Image.open(io.BytesIO(art_bytes)).convert("RGB")
            art = _fit(art, BACKDROP[0], BACKDROP[1])
            canvas.paste(art, (0, 0))
            shade = Image.new("RGBA", BACKDROP, (8, 10, 16, 170))
            canvas = canvas.convert("RGBA")
            canvas.alpha_composite(shade)
            canvas = canvas.convert("RGB")
        except Exception:
            pass
    draw = ImageDraw.Draw(canvas)
    title_font = _font(54, bold=True)
    body_font = _font(36)
    y = 180
    for line in _wrap(draw, title, title_font, BACKDROP[0] - 160)[:3]:
        draw.text((80, y), line, font=title_font, fill=(255, 255, 255))
        y += 66
    y += 24
    for line in lines:
        for wrapped in _wrap(draw, line, body_font, BACKDROP[0] - 160):
            draw.text((80, y), wrapped, font=body_font, fill=(190, 214, 240))
            y += 48
    return canvas


def jpeg_bytes(image, quality=90):
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def video_path(cache_dir, title, lines, art_bytes=None):
    os.makedirs(cache_dir, exist_ok=True)
    key = hashlib.sha256(
        (title + "\n" + "\n".join(lines)).encode() + (art_bytes or b"")[:64]
    ).hexdigest()
    dest = os.path.join(cache_dir, key + ".mp4")
    if os.path.isfile(dest) and os.path.getsize(dest) > 0:
        return dest
    frame = frame_image(title, lines, art_bytes)
    fd, png = tempfile.mkstemp(suffix=".png", dir=cache_dir)
    os.close(fd)
    tmp = dest + ".part.mp4"
    try:
        frame.save(png, format="PNG")
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-loop", "1", "-i", png,
                "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-c:v", "libx264", "-tune", "stillimage", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest",
                "-t", str(VIDEO_SECONDS),
                "-movflags", "+faststart",
                tmp,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.replace(tmp, dest)
    finally:
        if os.path.exists(png):
            os.remove(png)
        if os.path.exists(tmp):
            os.remove(tmp)
    return dest
