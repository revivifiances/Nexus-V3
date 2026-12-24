"""Animated GIF helpers for playful ping commands.

Web GIFs are pulled from Tenor's public search page; the locally drawn
Pillow GIFs remain as an offline fallback so the commands never break if
the network is down.
"""

import asyncio
import io
import math
import random
import re
import urllib.parse

from PIL import Image, ImageDraw, ImageFont

_TENOR_SEARCH = "https://tenor.com/search/{query}-gifs"
_GIF_RE = re.compile(r'https://media\d?\.tenor\.com/[^"\'\\\s<>]+?\.gif')
_PREVIEW_SUFFIX = "AAAAM"
_FULL_SUFFIX = "AAAAC"
MAX_GIF_BYTES = 7_500_000

# Hand-checked Tenor pools so !bonk / !flirt stay clean instead of pulling
# random corny memes off the search page. Search remains the fallback.
CURATED_GIFS = {
    "bonk": [
        "https://media1.tenor.com/m/iDdGxlZZfGoAAAAC/powerful-head-slap.gif",
    ],
    "flirt": [
        "https://media1.tenor.com/m/ZglUG-3bnOAAAAAC/anime-shikimoris-not-just-cute.gif",
    ],
}


def _extract_gif_urls(html: str) -> list:
    """Extract unique full-size Tenor GIF URLs from a search page."""
    urls = []
    seen = set()
    for raw in _GIF_RE.findall(html or ""):
        url = raw.replace("&amp;", "&")
        if _PREVIEW_SUFFIX in url:
            url = url.replace(_PREVIEW_SUFFIX, _FULL_SUFFIX, 1)
        if url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


async def _download_capped(session, url: str, cap: int = MAX_GIF_BYTES):
    async with session.get(url) as resp:
        if resp.status != 200:
            return None
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if ctype and "gif" not in ctype and "image" not in ctype:
            return None
        chunks = []
        size = 0
        async for chunk in resp.content.iter_chunked(32768):
            size += len(chunk)
            if size > cap:
                return None
            chunks.append(chunk)
        data = b"".join(chunks)
        if len(data) < 512 or not data.startswith((b"GIF87a", b"GIF89a")):
            return None
        return data


def _gif_name(url: str) -> str:
    name = url.rsplit("/", 1)[-1].split("?")[0] or "fun.gif"
    if not name.lower().endswith(".gif"):
        name = "fun.gif"
    return name


def fixed_gif_url(query: str):
    """Return the one fixed URL for a command, or None."""
    pool = CURATED_GIFS.get((query or "").strip().lower())
    return pool[0] if pool else None


async def _try_urls(session, urls, attempts: int = 2):
    urls = list(urls)
    for _ in range(attempts):
        for url in urls:
            try:
                data = await _download_capped(session, url)
            except asyncio.CancelledError:
                raise
            except Exception:
                continue
            if data:
                return data, _gif_name(url)
    return None


async def fetch_random_gif(query: str, timeout: float = 20.0):
    """Fetch the fixed Tenor GIF for a command. Returns (bytes, filename) or None."""
    import aiohttp

    urls = CURATED_GIFS.get((query or "").strip().lower())
    if not urls:
        return None
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
        ),
    }
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    try:
        async with aiohttp.ClientSession(timeout=client_timeout, headers=headers) as session:
            return await _try_urls(session, urls)
    except asyncio.CancelledError:
        raise
    except Exception:
        return None


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1 has no size argument
        return ImageFont.load_default()


def _gif(frames, duration=80):
    out = io.BytesIO()
    frames[0].save(
        out,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=duration,
        loop=0,
        optimize=True,
    )
    out.seek(0)
    return out


def _text_center(draw, box, text, font, fill):
    x0, y0, x1, y1 = box
    try:
        l, t, r, b = draw.textbbox((0, 0), text, font=font)
        w, h = r - l, b - t
    except Exception:
        w, h = draw.textsize(text, font=font)
    draw.text(
        (x0 + (x1 - x0 - w) / 2, y0 + (y1 - y0 - h) / 2),
        text,
        font=font,
        fill=fill,
    )


def _heart(draw, cx, cy, size, color):
    pts = []
    for i in range(40):
        t = math.pi * 2 * i / 40
        x = 16 * math.sin(t) ** 3
        y = 13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t)
        pts.append((cx + x * size / 16, cy - y * size / 16))
    draw.polygon(pts, fill=color)


def bonk_gif() -> io.BytesIO:
    """Animated 'BONK!' hammer swing, 320x200."""
    w, h, n = 320, 200, 10
    frames = []
    big = _font(64)
    small = _font(22)
    for i in range(n):
        img = Image.new("RGB", (w, h), (255, 244, 214))
        d = ImageDraw.Draw(img)
        # impact splat rays
        if i >= 5:
            for a in range(0, 360, 45):
                rad = math.radians(a)
                r0, r1 = 70, 95
                d.line(
                    (w / 2 + math.cos(rad) * r0, h / 2 + math.sin(rad) * r0,
                     w / 2 + math.cos(rad) * r1, h / 2 + math.sin(rad) * r1),
                    fill=(240, 150, 40), width=6,
                )
        # hammer swings down from the right toward the text
        swing = i / (n - 1)
        angle = math.radians(165 - 45 * min(1.0, swing * 1.4))
        px, py = 300, 40
        hx, hy = px + math.cos(angle) * 150, py + math.sin(angle) * 150
        d.line((px, py, hx, hy), fill=(140, 90, 45), width=12)
        # hammer head
        d.ellipse((hx - 30, hy - 20, hx + 30, hy + 20), fill=(120, 120, 130),
                  outline=(70, 70, 80), width=4)
        # text bounce
        dy = -18 if 5 <= i <= 7 else 0
        col = (220, 60, 40) if i >= 5 else (60, 60, 70)
        _text_center(d, (0, 90 + dy, w, 170 + dy), "BONK!", big, col)
        _text_center(d, (0, 165, w, h), "ow!", small, (120, 90, 60))
        frames.append(img)
    return _gif(frames, 70)


def flirt_gif() -> io.BytesIO:
    """Animated floating hearts, 320x200."""
    w, h, n = 320, 200, 12
    frames = []
    big = _font(40)
    small = _font(20)
    seed_hearts = [
        (40, 30, 16, (255, 105, 150)),
        (90, 150, 22, (255, 140, 180)),
        (150, 40, 14, (255, 80, 130)),
        (230, 140, 18, (255, 120, 160)),
        (280, 40, 20, (255, 150, 190)),
        (70, 90, 12, (255, 170, 200)),
        (260, 95, 13, (255, 110, 155)),
    ]
    for i in range(n):
        img = Image.new("RGB", (w, h), (255, 235, 245))
        d = ImageDraw.Draw(img)
        for idx, (x, y, s, col) in enumerate(seed_hearts):
            yy = (y - i * 6 - idx * 3) % (h + 30) - 15
            _heart(d, x + math.sin((i + idx) * 0.7) * 5, yy, s, col)
        _text_center(d, (0, 70, w, 130), "smooch!", big, (220, 70, 120))
        _text_center(d, (0, 130, w, 170), "ur cute <3", small, (150, 90, 120))
        frames.append(img)
    return _gif(frames, 90)
