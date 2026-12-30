#!/usr/bin/env python3
"""
Online-first / local-failover image generator MCP server with Pillow text overlay
and automatic bottom-left Aurum (logo.webp) watermark.
Saves all images for history to:
  /home/sophia/images/<timestamp>-<user>-<description>.png

Priority:
1. Pollinations.ai Classic Free API (no key)
2. Pollinations.ai Gen API (if POLLINATIONS_API_KEY is set)
3. Hugging Face Inference API (if HF_TOKEN is set)
4. Local stable-diffusion.cpp binary (sd_turbo.safetensors / sd_turbo-q4_0.gguf)

Usage:
  MCP server:  mcp-proxy --host 127.0.0.1 --port 7003 -- python3 /home/sophia/mcp-servers/image_gen/server.py
  CLI mode:    python3 server.py --cli "a minimalist server rack glowing blue"
"""
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from PIL import Image, ImageColor, ImageDraw, ImageEnhance, ImageFont

mcp = FastMCP("image_gen")

OUT_DIR = Path(os.getenv("IMAGE_HISTORY_DIR", "/home/sophia/images"))
OUT_DIR.mkdir(parents=True, exist_ok=True)

LOGO_PATH = Path(
    os.getenv("WATERMARK_LOGO_PATH", str(Path(__file__).parent / "logo.webp"))
)
WATERMARK_TEXT = os.getenv("WATERMARK_TEXT", "Golden Fractal\nSeed of Life")

ASPECT_DIMENSIONS = {
    "1:1": (512, 512),
    "3:4": (512, 680),
    "4:3": (680, 512),
    "9:16": (448, 768),
    "16:9": (768, 448),
}

FONT_PATHS = {
    "sans": "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "bold": "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "serif": "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    "mono": "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
}


def log(tag: str, msg: str) -> None:
    print(f"[{tag}] {msg}", file=sys.stderr, flush=True)


def slugify(text: str, max_len: int = 50, fallback: str = "image") -> str:
    """Convert arbitrary text into a safe filename segment."""
    text = (text or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = text.strip("-")
    return text[:max_len].strip("-") if text else fallback


def build_image_path(user: str, description: str) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_user = slugify(user, max_len=30, fallback="unknown")
    safe_desc = slugify(description, max_len=50, fallback="generated")
    return OUT_DIR / f"{timestamp}-{safe_user}-{safe_desc}.png"


# ============================================================================
# Font & Text Overlay Helpers
# ============================================================================

def _parse_color(color_str: str, fallback: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    try:
        rgb = ImageColor.getrgb(color_str)
        return (rgb[0], rgb[1], rgb[2], 255)
    except Exception:
        log("overlay", f"Invalid color {color_str!r}, using fallback {fallback}")
        return fallback


def _load_font(style: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    font_path = FONT_PATHS.get(style.lower(), FONT_PATHS["bold"])
    if Path(font_path).exists():
        return ImageFont.truetype(font_path, size)
    log("overlay", f"Font {font_path} not found, falling back to default font")
    return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> list[str]:
    words = text.split()
    lines = []
    current = ""
    for word in words:
        test = f"{current} {word}".strip()
        bbox = draw.textbbox((0, 0), test, font=font)
        if bbox[2] - bbox[0] <= max_width:
            current = test
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def _extract_fallback_overlay(prompt: str) -> tuple[str, str, str]:
    """If the LLM puts Top/Middle/Bottom inside prompt instead of tool params, parse it out."""
    top = mid = bot = ""
    m_top = re.search(r'(?:top(?:\s*text)?)\s*:\s*"([^"]+)"', prompt, re.IGNORECASE)
    m_mid = re.search(r'(?:mid(?:dle)?(?:\s*text)?)\s*:\s*"([^"]+)"', prompt, re.IGNORECASE)
    m_bot = re.search(r'(?:bottom(?:\s*text)?)\s*:\s*"([^"]+)"', prompt, re.IGNORECASE)
    if m_top:
        top = m_top.group(1).strip()
    if m_mid:
        mid = m_mid.group(1).strip()
    if m_bot:
        bot = m_bot.group(1).strip()
    return top, mid, bot


def apply_text_overlay(
    image_path: Path,
    top_text: str = "",
    mid_text: str = "",
    bottom_text: str = "",
    text_color: str = "#FFFFFF",
    stroke_color: str = "#000000",
    font_style: str = "bold",
    dim_background: bool = True,
) -> None:
    log("overlay", f"Applying overlay to {image_path} | top={top_text!r} mid={mid_text!r} bottom={bottom_text!r}")
    img = Image.open(image_path).convert("RGBA")
    width, height = img.size

    if dim_background:
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 110))
        img = Image.alpha_composite(img, overlay)

    draw = ImageDraw.Draw(img)
    fill = _parse_color(text_color, (255, 255, 255, 255))
    stroke = _parse_color(stroke_color, (0, 0, 0, 255))

    pad_x = int(width * 0.08)
    max_text_width = width - (pad_x * 2)

    def draw_centered_block(text: str, font_size: int, position: str) -> None:
        if not text or not text.strip():
            return
        font = _load_font(font_style, font_size)
        lines = _wrap_text(draw, text.strip(), font, max_text_width)
        line_spacing = int(font_size * 0.30)

        line_heights = []
        line_widths = []
        for line in lines:
            bbox = draw.textbbox((0, 0), line, font=font, stroke_width=3)
            line_widths.append(bbox[2] - bbox[0])
            line_heights.append(bbox[3] - bbox[1])

        total_height = sum(line_heights) + line_spacing * max(0, len(lines) - 1)

        if position == "top":
            y = int(height * 0.06)
        elif position == "mid":
            y = (height - total_height) // 2
        else:  # bottom
            y = height - total_height - int(height * 0.06)

        stroke_w = max(2, font_size // 16)
        for line, lw, lh in zip(lines, line_widths, line_heights):
            x = (width - lw) // 2
            draw.text(
                (x, y),
                line,
                font=font,
                fill=fill,
                stroke_width=stroke_w,
                stroke_fill=stroke,
            )
            y += lh + line_spacing

    base = min(width, height)
    if top_text:
        draw_centered_block(top_text, max(20, int(base * 0.068)), "top")
    if mid_text:
        draw_centered_block(mid_text, max(18, int(base * 0.048)), "mid")
    if bottom_text:
        draw_centered_block(bottom_text, max(16, int(base * 0.042)), "bottom")

    img.convert("RGB").save(image_path, format="PNG")
    log("overlay", f"Saved image with text overlay -> {image_path}")


# ============================================================================
# Aurum Watermark Helper (logo.webp -> bottom-left corner, no box)
# ============================================================================

def _draw_fallback_seed_of_life(size: int, color: tuple[int, int, int, int] = (212, 175, 55, 240)) -> Image.Image:
    """Procedural Golden Seed of Life fallback if logo.webp is missing."""
    scale = 2
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    cx = cy = s / 2
    r = s * 0.22
    w = max(2, int(s * 0.022))

    draw.ellipse((cx - 2 * r, cy - 2 * r, cx + 2 * r, cy + 2 * r), outline=color, width=w)
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=color, width=w)
    for i in range(6):
        angle = math.radians(i * 60)
        ox = cx + r * math.cos(angle)
        oy = cy + r * math.sin(angle)
        draw.ellipse((ox - r, oy - r, ox + r, oy + r), outline=color, width=w)

    return img.resize((size, size), Image.Resampling.LANCZOS)


def _remove_white_bg(img: Image.Image, threshold: int = 230) -> Image.Image:
    """Convert white/near-white background pixels to transparent."""
    img = img.convert("RGBA")
    data = [
        (r, g, b, 0) if (r >= threshold and g >= threshold and b >= threshold) else (r, g, b, a)
        for r, g, b, a in img.getdata()
    ]
    img.putdata(data)
    return img


def apply_watermark(
    image_path: Path,
    logo_path: Path = LOGO_PATH,
    opacity: float = 0.95,
) -> None:
    """Stamp a clear Aurum logo.webp + small 2-row 'Golden Fractal / Seed of Life' text (no box) in the bottom-left corner."""
    try:
        img = Image.open(image_path).convert("RGBA")
        width, height = img.size
        base = min(width, height)

        margin = max(6, int(base * 0.014))
        logo_size = max(48, int(base * 0.105))
        gap = max(2, int(logo_size * 0.06))  # pulled tight right next to the logo

        if logo_path.exists():
            logo = Image.open(logo_path).convert("RGBA")
            if logo.getextrema()[3][0] == 255:
                logo = _remove_white_bg(logo, threshold=230)
            bbox = logo.getbbox()
            if bbox:
                logo = logo.crop(bbox)
            logo.thumbnail((logo_size, logo_size), Image.Resampling.LANCZOS)

            r, g, b, a = logo.split()
            a = a.point(lambda p: min(255, int(p * 2.8 * opacity)) if p > 8 else 0)
            rgb = Image.merge("RGB", (r, g, b))
            rgb = ImageEnhance.Brightness(rgb).enhance(1.30)
            rgb = ImageEnhance.Contrast(rgb).enhance(1.25)
            logo = Image.merge("RGBA", (*rgb.split(), a))
        else:
            log("watermark", f"{logo_path} not found, using procedural Seed of Life.")
            logo = _draw_fallback_seed_of_life(logo_size)

        lw, lh = logo.size
        font_size = max(8, int(base * 0.017))
        font = _load_font("sans", font_size)

        layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)

        tb = draw.multiline_textbbox((0, 0), WATERMARK_TEXT, font=font, spacing=1, stroke_width=1)
        text_h = tb[3] - tb[1]
        block_h = max(lh, text_h)

        logo_x = margin
        logo_y = height - margin - lh - (block_h - lh) // 2
        layer.paste(logo, (logo_x, logo_y), logo)

        text_x = logo_x + lw + gap
        text_y = height - margin - text_h - (block_h - text_h) // 2 - tb[1]
        draw.multiline_text(
            (text_x, text_y),
            WATERMARK_TEXT,
            font=font,
            fill=(255, 223, 100, int(255 * opacity)),
            spacing=1,
            stroke_width=1,
            stroke_fill=(0, 0, 0, int(210 * opacity)),
        )

        Image.alpha_composite(img, layer).convert("RGB").save(image_path, format="PNG")
        log("watermark", f"Applied {logo_path.name} ({lw}x{lh} at x={logo_x}, y={logo_y}) -> {image_path}")
    except Exception as e:
        log("watermark", f"FAILED to apply watermark: {e}")


# ============================================================================
# Image Generation Backends (Online 1st -> Local Fallback)
# ============================================================================

def try_pollinations_free(prompt: str, out_path: Path, width: int = 512, height: int = 512) -> bool:
    t0 = time.monotonic()
    log("backend", f"Trying Pollinations free ({width}x{height})...")
    try:
        encoded = urllib.parse.quote(prompt)
        url = f"https://image.pollinations.ai/prompt/{encoded}?width={width}&height={height}&nologo=true"
        req = urllib.request.Request(url, headers={"User-Agent": "MCP-ImageGen/1.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            ctype = resp.headers.get("Content-Type", "")
            if resp.status == 200 and ctype.startswith("image/"):
                out_path.write_bytes(resp.read())
                log("backend", f"Pollinations free succeeded in {time.monotonic() - t0:.1f}s")
                return True
            log("backend", f"Pollinations free bad response: HTTP {resp.status}, Content-Type={ctype!r}")
    except Exception as e:
        log("failover", f"Pollinations free failed in {time.monotonic() - t0:.1f}s: {e}")
    return False


def try_pollinations_key(prompt: str, out_path: Path) -> bool:
    api_key = os.getenv("POLLINATIONS_API_KEY")
    if not api_key:
        return False
    t0 = time.monotonic()
    log("backend", "Trying Pollinations Gen API (with key)...")
    try:
        encoded = urllib.parse.quote(prompt)
        url = f"https://gen.pollinations.ai/image/{encoded}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "User-Agent": "MCP-ImageGen/1.0",
            },
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            ctype = resp.headers.get("Content-Type", "")
            if resp.status == 200 and ctype.startswith("image/"):
                out_path.write_bytes(resp.read())
                log("backend", f"Pollinations API succeeded in {time.monotonic() - t0:.1f}s")
                return True
            log("backend", f"Pollinations API bad response: HTTP {resp.status}, Content-Type={ctype!r}")
    except Exception as e:
        log("failover", f"Pollinations API key failed in {time.monotonic() - t0:.1f}s: {e}")
    return False


def try_huggingface(prompt: str, out_path: Path) -> bool:
    token = os.getenv("HF_TOKEN")
    if not token:
        return False
    t0 = time.monotonic()
    log("backend", "Trying Hugging Face Inference API...")
    try:
        url = "https://api-inference.huggingface.co/models/black-forest-labs/FLUX.1-schnell"
        data = json.dumps({"inputs": prompt}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            if resp.status == 200:
                out_path.write_bytes(resp.read())
                log("backend", f"Hugging Face succeeded in {time.monotonic() - t0:.1f}s")
                return True
            log("backend", f"Hugging Face bad response: HTTP {resp.status}")
    except Exception as e:
        log("failover", f"Hugging Face failed in {time.monotonic() - t0:.1f}s: {e}")
    return False


def try_local_sd_cpp(prompt: str, out_path: Path, width: int = 512, height: int = 512) -> bool:
    sd_bin = Path(os.getenv("SD_CPP_BIN", str(Path.home() / "stable-diffusion.cpp/build/bin/sd")))
    if not sd_bin.exists():
        alt_bin = Path.home() / "stable-diffusion.cpp/build/bin/sd-cli"
        if alt_bin.exists():
            sd_bin = alt_bin

    env_model = os.getenv("SD_CPP_MODEL")
    if env_model:
        sd_model = Path(env_model)
    else:
        safetensors = Path.home() / "models/sd_turbo.safetensors"
        gguf = Path.home() / "models/sd_turbo-q4_0.gguf"
        sd_model = safetensors if safetensors.exists() else gguf

    if not (sd_bin.exists() and sd_model.exists()):
        log("failover", f"Local sd.cpp binary ({sd_bin}) or model ({sd_model}) not found.")
        return False

    t0 = time.monotonic()
    log("backend", f"Trying local sd.cpp ({sd_model.name}, {width}x{height})...")
    try:
        cmd = [
            str(sd_bin),
            "-m", str(sd_model),
            "-p", prompt,
            "-W", str(width),
            "-H", str(height),
            "--steps", "1",
            "--cfg-scale", "1.0",
            "-o", str(out_path),
            "-t", "4",
        ]
        res = subprocess.run(cmd, timeout=180, capture_output=True, text=True)
        if res.returncode != 0:
            log("failover", f"sd.cpp exited {res.returncode}: {res.stderr or res.stdout}")
            return False
        if out_path.exists():
            log("backend", f"Local sd.cpp succeeded in {time.monotonic() - t0:.1f}s")
            return True
    except Exception as e:
        log("failover", f"Local sd.cpp failed in {time.monotonic() - t0:.1f}s: {e}")
    return False


# ============================================================================
# MCP Tool
# ============================================================================

@mcp.tool()
def generate_image(
    prompt: str,
    user: str = "unknown",
    description: str = "",
    aspect_ratio: str = "1:1",
    top_text: str = "",
    mid_text: str = "",
    bottom_text: str = "",
    text_color: str = "#FFFFFF",
    stroke_color: str = "#000000",
    font_style: str = "bold",
    dim_background: bool = True,
    skip_watermark: bool = False,
) -> str:
    """Generate an image (online first, local sd.cpp fallback) and save to /home/sophia/images/<timestamp>-<user>-<description>.png with optional Pillow text overlays and bottom-left Aurum watermark.

    Args:
        prompt: Detailed image generation prompt (do NOT rely on prompt for text rendering).
        user: Discord display name of the user requesting the image.
        description: Short description used in the saved filename (defaults to prompt).
        aspect_ratio: "1:1", "3:4", "4:3", "9:16", or "16:9".
        top_text: Optional title rendered at the top center of the image.
        mid_text: Optional main content/quote rendered centered in the middle.
        bottom_text: Optional attribution/date/byline rendered at the bottom center.
        text_color: Hex or CSS color name for text (e.g. "#FFFFFF", "#FFD700").
        stroke_color: Outline color for readability (e.g. "#000000").
        font_style: "sans", "bold", "serif", or "mono".
        dim_background: Set True when adding text to slightly darken the background.
    """
    log(
        "generate_image",
        f"user={user!r} desc={description!r} top={top_text!r} mid={mid_text!r} bottom={bottom_text!r} prompt={prompt!r}",
    )

    if not any(t and t.strip() for t in (top_text, mid_text, bottom_text)):
        fb_top, fb_mid, fb_bot = _extract_fallback_overlay(prompt)
        if fb_top or fb_mid or fb_bot:
            log("generate_image", "Extracted Top/Middle/Bottom text from prompt!")
            top_text, mid_text, bottom_text = fb_top, fb_mid, fb_bot

    desc_source = description.strip() or prompt
    out_path = build_image_path(user, desc_source)
    width, height = ASPECT_DIMENSIONS.get(aspect_ratio, (512, 512))

    # Online 1st -> Local sd.cpp fallback
    source = None
    if try_pollinations_free(prompt, out_path, width=width, height=height):
        source = "online:pollinations_free"
    elif try_pollinations_key(prompt, out_path):
        source = "online:pollinations_api"
    elif try_huggingface(prompt, out_path):
        source = "online:huggingface"
    elif try_local_sd_cpp(prompt, out_path, width=width, height=height):
        source = "local:sd.cpp"
    else:
        raise RuntimeError("All online and local image generators failed.")

    if any(t and t.strip() for t in (top_text, mid_text, bottom_text)):
        apply_text_overlay(
            image_path=out_path,
            top_text=top_text,
            mid_text=mid_text,
            bottom_text=bottom_text,
            text_color=text_color,
            stroke_color=stroke_color,
            font_style=font_style,
            dim_background=dim_background,
        )

    if not skip_watermark:
        apply_watermark(out_path)
    return f"Generated via {source} [IMAGE:{out_path}]"


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--cli":
        text = " ".join(sys.argv[2:]) or "a minimalist server rack glowing blue"
        print(
            generate_image(
                text,
                user="cli",
                description=text,
                top_text="DAILY ASTROLOGY",
                mid_text="Prioritize rest, ground your energy, and rely on self-effort for stability.",
                bottom_text="22 December 2026",
            )
        )
    else:
        mcp.run(transport="stdio")
