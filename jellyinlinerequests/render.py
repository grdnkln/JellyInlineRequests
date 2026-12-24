"""Posters, backdrops, and the status video.

Stub images are drawn here from TMDB art. The status video is one still
frame held for VIDEO_SECONDS, encoded as H.264/AAC MP4 or VP9/Opus WebM.
Clients fetch that file after Play; it is the only media a stub can play.

Encoded files are cached under CACHE_DIR. The cache key includes
ENCODE_VERSION, so a change to the picture or the encoder settings must
bump that value or old clips keep being served.

The closed-gate card ignores the title and the movie art, so every title
shares one encoded clip. The hero fade is an RGB blend into the card
color. The source PNG's alpha channel produced edge artifacts, so the
fade does not use it.
"""

import hashlib
import io
import os
import subprocess
import tempfile
import threading

from PIL import Image, ImageDraw, ImageFont

POSTER = (400, 600)
BACKDROP = (1280, 720)
VIDEO = (1920, 1080)
VIDEO_SECONDS = 30
# One input frame covers the whole clip. A still card does not need 30
# seconds of distinct 1080p frames, and encoding those made Play slow.
VIDEO_FPS = "1/30"
# Bump when the drawn card or the ffmpeg settings change. Cached files
# are named from this value and are not otherwise invalidated.
ENCODE_VERSION = "compat9"
SERVER_FULL = "Sorry! The server is full. Requests are closed until a little room opens up."
HERO_PATH = os.path.join(os.path.dirname(__file__), "stuffed-server.png")
# Text is placed as if the hero were this size. The drawn hero is larger and
# may overlap the heading slightly.
HERO_LAYOUT = 640
HERO_SIZE = 768
CLOSED_BG = (28, 36, 47)

_ENCODE_LOCKS = {}
_ENCODE_GUARD = threading.Lock()
_HERO = None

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


def dim_image(art_bytes=None, size=BACKDROP, shade=150):
    """Cover the whole frame with a dim overlay."""
    canvas = _canvas(size, art_bytes, (12, 14, 20)).convert("RGBA")
    canvas.alpha_composite(Image.new("RGBA", size, (0, 0, 0, shade)))
    return canvas.convert("RGB")


def poster_image(banner, art_bytes=None):
    """Dim the whole poster and put the request state in the center."""
    canvas = dim_image(art_bytes, POSTER, shade=185).convert("RGBA")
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


def fade_hero_edges(hero, card=CLOSED_BG):
    """Fade the square hero into the card color using the artwork RGB only."""
    width, height = hero.size
    faded = hero.copy()
    source = hero.load()
    dest = faded.load()
    cx = (width - 1) * 0.50
    cy = (height - 1) * 0.47
    rx = width * 0.52
    ry = height * 0.52
    # Half the previous fade band, starting later so the fade finishes sooner.
    inner = 0.81
    outer = 0.92
    for y in range(height):
        dy = (y - cy) / ry
        for x in range(width):
            dx = (x - cx) / rx
            distance = (dx * dx + dy * dy) ** 0.5
            if distance <= inner:
                continue
            if distance >= outer:
                amount = 1.0
            else:
                amount = (distance - inner) / (outer - inner)
                amount = amount * amount * (3 - 2 * amount)
            color = source[x, y]
            dest[x, y] = tuple(
                int(round(color[i] * (1 - amount) + card[i] * amount)) for i in range(3)
            )
    return faded


def prepared_hero():
    global _HERO
    if _HERO is not None:
        return _HERO or None
    try:
        hero = Image.open(HERO_PATH).convert("RGB")
        hero = hero.resize((HERO_SIZE, HERO_SIZE), Image.Resampling.LANCZOS)
        _HERO = fade_hero_edges(hero)
    except Exception:
        _HERO = False
    return _HERO or None


def closed_frame_image(message=SERVER_FULL):
    """Centered full-server card with the stuffed-server graphic."""
    canvas = Image.new("RGB", VIDEO, CLOSED_BG)
    hero = prepared_hero()
    draw = ImageDraw.Draw(canvas)
    heading = "Sorry! The server is full."
    lead = "Requests are closed until a little room opens up."
    if message != SERVER_FULL:
        heading = message
        lead = ""
    heading_font = _font(68, bold=True)
    lead_font = _font(36)
    heading_box = draw.textbbox((0, 0), heading, font=heading_font)
    heading_height = heading_box[3] - heading_box[1]
    lead_height = 0
    if lead:
        lead_box = draw.textbbox((0, 0), lead, font=lead_font)
        lead_height = lead_box[3] - lead_box[1]
    lead_gap = 22 if lead else 0
    hero_gap = 40 if hero is not None else 0
    text_height = heading_height + lead_gap + lead_height
    block = (HERO_LAYOUT if hero is not None else 0) + hero_gap + text_height
    layout_top = (VIDEO[1] - block) // 2
    top = layout_top + (HERO_LAYOUT if hero is not None else 0) + hero_gap
    if hero is not None:
        hero_center = layout_top + HERO_LAYOUT // 2
        hero_top = hero_center - HERO_SIZE // 2
        canvas.paste(hero, ((VIDEO[0] - HERO_SIZE) // 2, hero_top))
    center_x = VIDEO[0] // 2
    draw.text((center_x, top + heading_height // 2), heading, font=heading_font, fill=(255, 255, 255), anchor="mm")
    if lead:
        lead_y = top + heading_height + lead_gap + lead_height // 2
        draw.text((center_x, lead_y), lead, font=lead_font, fill=(209, 213, 219), anchor="mm")
    return canvas


def frame_image(title, lines, art_bytes=None):
    if lines == [SERVER_FULL]:
        return closed_frame_image(lines[0])
    canvas = Image.new("RGB", VIDEO, (12, 14, 20))
    if art_bytes:
        try:
            art = Image.open(io.BytesIO(art_bytes)).convert("RGB")
            art = _fit(art, VIDEO[0], VIDEO[1])
            canvas.paste(art, (0, 0))
            shade = Image.new("RGBA", VIDEO, (8, 10, 16, 170))
            canvas = canvas.convert("RGBA")
            canvas.alpha_composite(shade)
            canvas = canvas.convert("RGB")
        except Exception:
            pass
    draw = ImageDraw.Draw(canvas)
    title_font = _font(78, bold=True)
    body_font = _font(48)
    y = 280
    for line in _wrap(draw, title, title_font, VIDEO[0] - 240)[:3]:
        draw.text((120, y), line, font=title_font, fill=(255, 255, 255))
        y += 92
    y += 28
    for line in lines:
        for wrapped in _wrap(draw, line, body_font, VIDEO[0] - 240):
            draw.text((120, y), wrapped, font=body_font, fill=(190, 214, 240))
            y += 64
    return canvas


def jpeg_bytes(image, quality=90):
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _encode_lock(dest):
    with _ENCODE_GUARD:
        lock = _ENCODE_LOCKS.get(dest)
        if lock is None:
            lock = threading.Lock()
            _ENCODE_LOCKS[dest] = lock
        return lock


def video_path(cache_dir, title, lines, art_bytes=None, fmt="mp4"):
    """Return a cached status video, encoding it when this wording is new.

    A per-file lock keeps two Plays of the same card from encoding twice.
    The finished file is renamed into place so a client never reads a
    partial encode.
    """
    if fmt not in ("mp4", "webm"):
        raise ValueError(f"unsupported video format: {fmt}")
    os.makedirs(cache_dir, exist_ok=True)
    # The closed-gate card ignores the title and the movie art, so every title
    # can share one encoded clip.
    if list(lines) == [SERVER_FULL]:
        payload = (ENCODE_VERSION + "\n" + fmt + "\n" + SERVER_FULL).encode()
        art_key = b""
    else:
        payload = (ENCODE_VERSION + "\n" + fmt + "\n" + title + "\n" + "\n".join(lines)).encode()
        art_key = (art_bytes or b"")[:64]
    key = hashlib.sha256(payload + art_key).hexdigest()
    dest = os.path.join(cache_dir, key + "." + fmt)
    if os.path.isfile(dest) and os.path.getsize(dest) > 0:
        return dest
    with _encode_lock(dest):
        if os.path.isfile(dest) and os.path.getsize(dest) > 0:
            return dest
        frame = frame_image(title, lines, art_bytes)
        fd, still = tempfile.mkstemp(suffix=".jpg", dir=cache_dir)
        os.close(fd)
        tmp = dest + ".part." + fmt
        try:
            # JPEG is faster for ffmpeg to read than PNG, and this frame is still.
            frame.save(still, format="JPEG", quality=88)
            command = [
                "ffmpeg", "-y",
                "-loop", "1", "-framerate", str(VIDEO_FPS), "-i", still,
            ]
            if fmt == "webm":
                # PlaybackInfo selects this file when the client profile cannot play H.264.
                command += [
                    "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                    "-c:v", "libvpx-vp9", "-pix_fmt", "yuv420p", "-b:v", "0", "-crf", "36",
                    "-deadline", "realtime", "-cpu-used", "8",
                    "-c:a", "libopus", "-b:a", "48k",
                ]
            else:
                # Baseline and no B-frames keep older TV clients able to direct play.
                # Level 4.0 is required for 1080p. stillimage plus the low frame
                # rate keeps a 30-second card cheap to encode. faststart lets the
                # client begin before the whole file has arrived.
                command += [
                    "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                    "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
                    "-profile:v", "baseline", "-level", "4.0",
                    "-pix_fmt", "yuv420p", "-bf", "0",
                    "-c:a", "aac", "-ac", "2", "-ar", "44100", "-b:a", "64k",
                    "-movflags", "+faststart",
                    "-avoid_negative_ts", "make_zero",
                ]
            command += ["-shortest", "-t", str(VIDEO_SECONDS), tmp]
            subprocess.run(
                command,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            os.replace(tmp, dest)
        finally:
            if os.path.exists(still):
                os.remove(still)
            if os.path.exists(tmp):
                os.remove(tmp)
        return dest
