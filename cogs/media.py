"""Image transform commands ported from zipp (plugins/utilities/media.py).

PIL-only: blur, caption, imagetogif, colorize, togif. The zipp originals
depend on imagetext-py + ffmpeg + bundled font/asset files which don't exist
here, so these are dependency-free equivalents using Pillow (already required).
"""

import asyncio
import io
import re

import aiohttp
import discord
from discord.ext import commands
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageSequence

from core import ui

_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_CUSTOM_EMOJI_RE = re.compile(r"<(a?):(\w+):(\d+)>")
_MENTION_RE = re.compile(r"<@!?(\d{15,22})>")
_BARE_ID_RE = re.compile(r"\d{15,22}")

# Color-emoji fonts for rendering raw unicode emoji (😂) into a canvas.
EMOJI_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/noto-color-emoji/NotoColorEmoji.ttf",
    "C:\\Windows\\Fonts\\seguiemj.ttf",
    "/System/Library/Fonts/Apple Color Emoji.ttc",
)

_MAX_INPUT_BYTES = 8 * 1024 * 1024
_MAX_FRAMES = 150
_MAX_DIM = 1024


def _resolve_image(ctx):
    """Attachment from the command, else from the replied message."""
    if ctx.message.attachments:
        return ctx.message.attachments[0]
    ref = ctx.message.reference
    resolved = getattr(ref, "resolved", None) if ref else None
    if resolved is not None:
        atts = getattr(resolved, "attachments", None) or []
        if atts:
            return atts[0]
    return None


def _load_frames(data: bytes):
    img = Image.open(io.BytesIO(data))
    frames = []
    durations = []
    try:
        for frame in ImageSequence.Iterator(img):
            frames.append(frame.copy().convert("RGBA"))
            durations.append(frame.info.get("duration", 100))
    except Exception:
        frames = [img.convert("RGBA")]
        durations = [100]
    if not frames:
        frames = [img.convert("RGBA")]
        durations = [100]
    return frames, durations, img.info.get("duration", 100)


def _save_gif(frames, durations):
    out = io.BytesIO()
    frames[0].save(
        out, format="GIF", save_all=True, append_images=frames[1:],
        duration=durations, loop=0,
    )
    out.seek(0)
    return out


def _fit(frames, durations):
    """Cap frame count and dimensions so output stays uploadable."""
    n = len(frames)
    if n > _MAX_FRAMES:
        step = n / _MAX_FRAMES
        keep = [int(i * step) for i in range(_MAX_FRAMES)]
        frames = [frames[i] for i in keep]
        durations = [durations[min(i, len(durations) - 1)] for i in keep]
    w = max(f.width for f in frames)
    h = max(f.height for f in frames)
    if w > _MAX_DIM or h > _MAX_DIM:
        scale = _MAX_DIM / max(w, h)
        frames = [
            f.resize((max(1, int(f.width * scale)), max(1, int(f.height * scale))),
                     Image.LANCZOS)
            for f in frames
        ]
    return frames, durations


def _save_gif_capped(frames, durations, max_bytes=7_500_000):
    """Save, halving dimensions until the file fits Discord's upload limit."""
    buf = _save_gif(frames, durations)
    for _ in range(3):
        if buf.getbuffer().nbytes <= max_bytes:
            break
        frames = [
            f.resize((max(1, f.width // 2), max(1, f.height // 2)), Image.LANCZOS)
            for f in frames
        ]
        buf = _save_gif(frames, durations)
    return buf


_CAPTION_FONTS = (
    "C:/Windows/Fonts/ariblk.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "arialbd.ttf",
    "DejaVuSans-Bold.ttf",
    "LiberationSans-Bold.ttf",
)


def _caption_font(size: int) -> ImageFont.FreeTypeFont:
    for path in _CAPTION_FONTS:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()


def _wrap_caption(draw, text: str, font, max_width: int) -> list[str]:
    """Word-wrap caption text; hard-break words longer than the line."""
    lines = []
    for paragraph in text.splitlines() or [""]:
        if not paragraph.strip():
            lines.append("")
            continue
        cur = ""
        for word in paragraph.split():
            while draw.textlength(word, font=font) > max_width:
                if cur:
                    lines.append(cur)
                    cur = ""
                cut = len(word)
                while cut > 1 and draw.textlength(word[:cut], font=font) > max_width:
                    cut -= 1
                lines.append(word[:cut])
                word = word[cut:]
            trial = f"{cur} {word}".strip()
            if draw.textlength(trial, font=font) <= max_width or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
    return lines or [""]


def _balance_lines(draw, text: str, font, max_width: int, count: int) -> list[str]:
    """Tighten the wrap width to the narrowest value that keeps the same
    number of lines, so multi-line captions come out visually even."""
    if count <= 1:
        return _wrap_caption(draw, text, font, max_width)
    lo, hi = max_width // 3, max_width
    best = _wrap_caption(draw, text, font, max_width)
    while lo <= hi:
        mid = (lo + hi) // 2
        lines = _wrap_caption(draw, text, font, mid)
        if len(lines) <= count:
            best = lines
            hi = mid - 1
        else:
            lo = mid + 1
    return best


def _caption_layout(base_w: int, text: str):
    """Pick font size, wrapped lines and padding for a bold meme caption."""
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    text = (text or "").strip()[:300] or " "
    max_w = int(base_w * 0.86)
    size = max(24, min(180, int(base_w * 0.11)))
    while True:
        font = _caption_font(size)
        lines = _wrap_caption(probe, text, font, max_w)
        if len(lines) <= 4 or size <= 22:
            break
        size -= 2
    if 1 < len(lines) <= 4:
        lines = _balance_lines(probe, text, font, max_w, len(lines))
    line_h = int(size * 1.16)
    pad_v = max(14, int(size * 0.42))
    block_h = line_h * len(lines)
    return font, lines, line_h, block_h, pad_v, max_w


def _caption_frames(frames, text):
    """White caption bar above every frame, heavy black bold text centered.
    The bar is rendered at 2x and downsampled for crisp antialiased glyphs."""
    base_w = max(f.width for f in frames)
    font, lines, line_h, block_h, pad_v, _ = _caption_layout(base_w, text)
    bar_h = block_h + pad_v * 2
    ss = 2
    big_font = _caption_font(font.size * ss)
    big_bar = Image.new("RGBA", (base_w * ss, bar_h * ss), (255, 255, 255, 255))
    big_draw = ImageDraw.Draw(big_bar)
    y = pad_v * ss
    for line in lines:
        if line:
            big_draw.text((base_w * ss // 2, y), line, font=big_font,
                          fill=(17, 17, 17, 255), anchor="ma")
        y += line_h * ss
    bar = big_bar.resize((base_w, bar_h), Image.LANCZOS)
    done = []
    for frame in frames:
        scale = base_w / frame.width if frame.width != base_w else 1.0
        if scale != 1.0:
            frame = frame.resize((base_w, int(frame.height * scale)), Image.LANCZOS)
        combo = Image.new("RGBA", (base_w, bar_h + frame.height), (255, 255, 255, 255))
        combo.paste(bar, (0, 0))
        combo.paste(frame, (0, bar_h), frame)
        done.append(combo)
    return done


def _is_unicode_emoji(text: str) -> bool:
    """True for a short run of raw unicode emoji (😂 or 👨‍👩‍👧 style ZWJ chains)."""
    if not text or len(text) > 8:
        return False
    for ch in text:
        o = ord(ch)
        if ch in "\u200d\ufe0f":  # ZWJ / variation selector
            continue
        if not (0x1F000 <= o <= 0x1FAFF or 0x2600 <= o <= 0x27BF
                or 0x2B00 <= o <= 0x2BFF or 0x1F1E6 <= o <= 0x1F1FF):
            return False
    return True


def _render_unicode_emoji(char: str):
    """Draw a raw unicode emoji on a transparent canvas via the system emoji font."""
    font = None
    for path in EMOJI_FONT_CANDIDATES:
        try:
            # Noto Color Emoji only supports its native strike size; other
            # color fonts accept any size, so 109 works everywhere.
            font = ImageFont.truetype(path, 109)
            break
        except Exception:
            continue
    if font is None:
        return None
    canvas = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.text((128, 128), char, font=font, fill="white", anchor="mm",
              embedded_color=True)
    return canvas


async def _fetch_bytes(url: str, token: str = None):
    """Download an image; Discord-hosted URLs get the full client headers."""
    from core import api

    headers = api.headers(token) if (token and "discord" in url) else {}
    try:
        timeout = aiohttp.ClientTimeout(total=25)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    return None, f"fetch failed HTTP {resp.status}"
                data = await resp.read()
                if len(data) > _MAX_INPUT_BYTES:
                    return None, "image too large (8mb max)"
                return data, None
    except Exception as exc:
        return None, f"fetch failed: {str(exc)[:80]}"


class Media(commands.Cog):
    category = "utilities"

    def __init__(self, bot):
        self.bot = bot

    @commands.command(name="blur", aliases=["blurimage"], description="Blur an attached image")
    async def blur(self, ctx, radius: int = 8):
        image = _resolve_image(ctx)
        if image is None:
            await ui.send(ctx, ui.err("attach an image or reply to one"))
            return
        if not (image.content_type or "").startswith("image/"):
            await ui.send(ctx, ui.err("attachment must be an image"))
            return
        radius = max(1, min(int(radius or 8), 40))

        def _work(data):
            frames, durations, _ = _load_frames(data)
            done = [f.filter(ImageFilter.GaussianBlur(radius=radius)) for f in frames]
            return _save_gif(done, durations)

        try:
            data = await image.read()
            out = await asyncio.to_thread(_work, data)
            await ctx.send(file=discord.File(out, filename="blurred.gif"))
            try:
                await ctx.message.delete()
            except Exception:
                pass
        except Exception as exc:
            await ui.send(ctx, ui.err(f"blur failed: {exc}"[:120]))

    @commands.command(name="caption", aliases=["addcaption"], description="Add a caption bar on top of an image")
    async def caption(self, ctx, *, text: str):
        text = (text or "").strip()
        if not text:
            await ui.send(ctx, ui.err("caption <text> (attach image or reply)"))
            return
        image = _resolve_image(ctx)
        if image is None:
            await ui.send(ctx, ui.err("attach an image or reply to one"))
            return
        if not (image.content_type or "").startswith("image/"):
            await ui.send(ctx, ui.err("attachment must be an image"))
            return

        def _work(data):
            frames, durations, _ = _load_frames(data)
            animated = len(frames) > 1
            if animated:
                frames, durations = _fit(frames, durations)
            frames = _caption_frames(frames, text)
            if animated:
                return _save_gif_capped(frames, durations), "caption.gif"
            out = io.BytesIO()
            frames[0].convert("RGB").save(out, format="PNG", optimize=True)
            out.seek(0)
            return out, "caption.png"

        try:
            data = await image.read()
            out, filename = await asyncio.to_thread(_work, data)
            await ctx.send(file=discord.File(out, filename=filename))
            try:
                await ctx.message.delete()
            except Exception:
                pass
        except Exception as exc:
            await ui.send(ctx, ui.err(f"caption failed: {exc}"[:120]))

    @commands.command(name="imagetogif", aliases=["img2gif"], description="Re-send an attached/replied still image as GIF")
    async def imagetogif(self, ctx):
        image = _resolve_image(ctx)
        if image is None:
            await ui.send(ctx, ui.err("attach an image or reply to one"))
            return
        if (image.filename or "").lower().endswith(".gif"):
            await ui.send(ctx, ui.warn("already a gif"))
            return
        try:
            data = await image.read()
            img = await asyncio.to_thread(Image.open, io.BytesIO(data))
            out = io.BytesIO()
            await asyncio.to_thread(
                lambda: img.save(out, format="GIF")
            )
            out.seek(0)
            name = (image.filename or "image").rsplit(".", 1)[0] + ".gif"
            await ctx.send(file=discord.File(out, filename=name))
            try:
                await ctx.message.delete()
            except Exception:
                pass
        except Exception as exc:
            await ui.send(ctx, ui.err(f"convert failed: {exc}"[:120]))

    @commands.command(
        name="togif",
        description="Turn an image into a GIF: togif <url|emoji|@user>, "
                    "togif caption <text> (attached/replied image), or just togif with an attachment",
    )
    async def togif(self, ctx, *, target: str = ""):
        target = (target or "").strip()

        # --- caption mode: togif caption <text> -------------------------
        if target.lower().startswith("caption "):
            text = target[8:].strip()
            if not text:
                await ui.send(ctx, ui.err("togif caption <text> (attach/reply an image)"))
                return
            image = _resolve_image(ctx)
            if image is not None:
                data = await image.read()
            else:
                m = _URL_RE.search(text)
                if m:
                    url = m.group(0)
                    text = (text[:m.start()] + text[m.end():]).strip()
                    data, err = await _fetch_bytes(url, self.bot.http.token)
                    if err:
                        await ui.send(ctx, ui.err(err))
                        return
                else:
                    await ui.send(ctx, ui.err("attach an image, reply to one, or include a url"))
                    return

            def _work(data):
                frames, durations, _ = _load_frames(data)
                frames, durations = _fit(frames, durations)
                frames = _caption_frames(frames, text)
                return _save_gif_capped(frames, durations)

            try:
                out = await asyncio.to_thread(_work, data)
                await ctx.send(file=discord.File(out, filename="caption.gif"))
                try:
                    await ctx.message.delete()
                except Exception:
                    pass
            except Exception as exc:
                await ui.send(ctx, ui.err(f"togif failed: {exc}"[:120]))
            return

        # --- resolve the image source -----------------------------------
        data = None
        name = "togif.gif"

        m = _CUSTOM_EMOJI_RE.search(target)
        if m:
            # custom emoji — animated (<a:..>) comes down as gif already
            animated = bool(m.group(1))
            url = f"https://cdn.discordapp.com/emojis/{m.group(3)}.{'gif' if animated else 'png'}"
            data, err = await _fetch_bytes(url, self.bot.http.token)
        elif _MENTION_RE.search(target):
            uid = int(_MENTION_RE.search(target).group(1))
            user = ctx.guild.get_member(uid) if ctx.guild else None
            user = user or self.bot.get_user(uid)
            if user is None:
                try:
                    user = await self.bot.fetch_user(uid)
                except Exception:
                    user = None
            if user is None:
                await ui.send(ctx, ui.err("user not found"))
                return
            member = ctx.guild.get_member(uid) if ctx.guild else None
            avatar = getattr(member, "guild_avatar_url", None) if member else None
            url = str(avatar) if avatar else str(user.avatar_url)
            data, err = await _fetch_bytes(url, self.bot.http.token)
            name = "avatar.gif"
        elif _BARE_ID_RE.fullmatch(target):
            uid = int(target)
            user = ctx.guild.get_member(uid) if ctx.guild else None
            user = user or self.bot.get_user(uid)
            if user is None:
                try:
                    user = await self.bot.fetch_user(uid)
                except Exception:
                    user = None
            if user is None:
                await ui.send(ctx, ui.err("user not found"))
                return
            member = ctx.guild.get_member(uid) if ctx.guild else None
            avatar = getattr(member, "guild_avatar_url", None) if member else None
            url = str(avatar) if avatar else str(user.avatar_url)
            data, err = await _fetch_bytes(url, self.bot.http.token)
            name = "avatar.gif"
        elif (m := _URL_RE.search(target)):
            data, err = await _fetch_bytes(m.group(0), self.bot.http.token)
        elif _is_unicode_emoji(target):
            canvas = await asyncio.to_thread(_render_unicode_emoji, target)
            if canvas is None:
                await ui.send(ctx, ui.err("no emoji font found on this system"))
                return
            buf = io.BytesIO()
            await asyncio.to_thread(lambda: canvas.save(buf, format="GIF"))
            data = buf.getvalue()
            err = None
        else:
            image = _resolve_image(ctx)
            if image is None:
                await ui.send(ctx, ui.err(
                    "usage: togif <url|emoji|@user|id> · togif caption <text> · or attach an image"
                ))
                return
            data = await image.read()
            err = None

        if err:
            await ui.send(ctx, ui.err(err))
            return

        def _work(data):
            frames, durations, _ = _load_frames(data)
            frames, durations = _fit(frames, durations)
            return _save_gif_capped(frames, durations)

        try:
            out = await asyncio.to_thread(_work, data)
            await ctx.send(file=discord.File(out, filename=name))
            try:
                await ctx.message.delete()
            except Exception:
                pass
        except Exception as exc:
            await ui.send(ctx, ui.err(f"togif failed: {exc}"[:120]))

    @commands.command(name="colorize", aliases=["colourize", "color"], description="Boost color/saturation of an image")
    async def colorize(self, ctx, intensity: float = 50.0):
        image = _resolve_image(ctx)
        if image is None:
            await ui.send(ctx, ui.err("attach an image or reply to one"))
            return
        if not (image.content_type or "").startswith("image/"):
            await ui.send(ctx, ui.err("attachment must be an image"))
            return
        try:
            intensity = max(0.0, min(float(intensity), 100.0))
        except (TypeError, ValueError):
            await ui.send(ctx, ui.err("intensity 0-100"))
            return

        def _work(data):
            frames, durations, _ = _load_frames(data)
            done = []
            for frame in frames:
                rgb = frame.convert("RGB")
                img = ImageEnhance.Color(rgb).enhance(1.0 + intensity / 100.0)
                img = ImageEnhance.Contrast(img).enhance(1.0 + intensity / 300.0)
                done.append(img.convert("RGBA"))
            return _save_gif(done, durations)

        try:
            data = await image.read()
            out = await asyncio.to_thread(_work, data)
            await ctx.send(file=discord.File(out, filename="colorized.gif"))
            try:
                await ctx.message.delete()
            except Exception:
                pass
        except Exception as exc:
            await ui.send(ctx, ui.err(f"colorize failed: {exc}"[:120]))


def setup(bot):
    bot.add_cog(Media(bot))
