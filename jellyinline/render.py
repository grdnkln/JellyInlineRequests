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


def poster_image(title, subtitle, art_bytes=None):
    canvas = Image.new("RGB", POSTER, (18, 22, 32))
    if art_bytes:
        try:
            art = Image.open(io.BytesIO(art_bytes)).convert("RGB")
            art = _fit(art, POSTER[0], POSTER[1])
            canvas.paste(art, (0, 0))
        except Exception:
            pass
    overlay = Image.new("RGBA", POSTER, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    draw.rectangle((0, 430, POSTER[0], POSTER[1]), fill=(8, 10, 16, 220))
    canvas = canvas.convert("RGBA")
    canvas.alpha_composite(overlay)
    draw = ImageDraw.Draw(canvas)
    title_font = _font(28, bold=True)
    sub_font = _font(22)
    y = 444
    for line in _wrap(draw, title, title_font, POSTER[0] - 32)[:2]:
        draw.text((16, y), line, font=title_font, fill=(255, 255, 255, 255))
        y += 32
    draw.text((16, 548), subtitle, font=sub_font, fill=(120, 190, 255, 255))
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
