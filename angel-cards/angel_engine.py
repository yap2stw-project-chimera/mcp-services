#!/usr/bin/env python3
"""Shuffle & Spread Rendering Engine for Angel Cards."""
import os
import random
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

from PIL import Image, ImageDraw, ImageFont

OUT_DIR = Path(os.getenv("IMAGE_HISTORY_DIR", "/home/sophia/images"))
OUT_DIR.mkdir(parents=True, exist_ok=True)

FONT_SERIF = "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"
GOLD_PRIMARY = (255, 215, 0, 255)
GOLD_BORDER = (212, 175, 55, 220)
BG_DARK = (12, 10, 18, 255)


def _slugify(text: str, max_len: int = 40) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return text[:max_len].strip("-") or "draw"


def _riffle(deck: List[Dict[str, Any]], rng: random.SystemRandom) -> List[Dict[str, Any]]:
    mid = len(deck) // 2 + rng.randint(-1, 1)
    mid = max(1, min(len(deck) - 1, mid))
    left, right = deck[:mid], deck[mid:]
    out = []
    while left or right:
        if left and (not right or rng.random() < 0.5):
            out.append(left.pop(0))
        if right and (not left or rng.random() < 0.5):
            out.append(right.pop(0))
    return out


def _overhand(deck: List[Dict[str, Any]], rng: random.SystemRandom) -> List[Dict[str, Any]]:
    remaining = list(deck)
    out = []
    while remaining:
        chunk_size = rng.randint(1, max(1, len(remaining) // 3))
        chunk = remaining[:chunk_size]
        remaining = remaining[chunk_size:]
        out = chunk + out
    return out


def _cut(deck: List[Dict[str, Any]], rng: random.SystemRandom) -> List[Dict[str, Any]]:
    if len(deck) < 2:
        return deck
    point = rng.randint(1, len(deck) - 1)
    return deck[point:] + deck[:point]


def _wash(deck: List[Dict[str, Any]], rng: random.SystemRandom) -> List[Dict[str, Any]]:
    out = list(deck)
    rng.shuffle(out)
    return out


TECHNIQUES: Dict[str, Callable[[List[Dict[str, Any]], random.SystemRandom], List[Dict[str, Any]]]] = {
    "riffle": _riffle,
    "overhand": _overhand,
    "cut": _cut,
    "wash": _wash,
}


def generate_random_shuffle_set(steps: int = 3) -> List[str]:
    rng = random.SystemRandom()
    keys = list(TECHNIQUES.keys())
    return [rng.choice(keys) for _ in range(steps)]


def execute_shuffle_set(
    deck: List[Dict[str, Any]], sequence: List[str]
) -> Tuple[List[Dict[str, Any]], List[str]]:
    rng = random.SystemRandom()
    current = list(deck)
    applied = []
    for name in sequence:
        fn = TECHNIQUES.get(name.strip().lower())
        if fn:
            current = fn(current, rng)
            applied.append(name.strip().lower())
    return current, applied


def render_spread_image(
    drawn: List[Dict[str, Any]], username: str = "user", title: str = "Angel Draw"
) -> str:
    """Stitch the drawn static card PNGs side-by-side into a single spread image."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = OUT_DIR / f"{ts}-{_slugify(username, 24)}-{_slugify(title, 32)}.png"

    card_imgs = []
    for card in drawn:
        p = Path(card["image_path"])
        if p.exists():
            im = Image.open(p).convert("RGBA")
            if card.get("is_reversed"):
                im = im.rotate(180)
            card_imgs.append(im)

    if not card_imgs:
        raise RuntimeError("No valid card image files found to render spread.")

    # Single-card draw: just copy/save directly without extra padding
    if len(card_imgs) == 1:
        card_imgs[0].convert("RGB").save(out_path, format="PNG")
        return str(out_path)

    card_w, card_h = card_imgs[0].size
    pad = 24
    header_h = 64
    total_w = len(card_imgs) * card_w + (len(card_imgs) + 1) * pad
    total_h = card_h + header_h + pad * 2

    canvas = Image.new("RGBA", (total_w, total_h), BG_DARK)
    draw = ImageDraw.Draw(canvas)
    font = (
        ImageFont.truetype(FONT_SERIF, 28)
        if Path(FONT_SERIF).exists()
        else ImageFont.load_default()
    )

    bb = draw.textbbox((0, 0), title.upper(), font=font)
    tw = bb[2] - bb[0]
    draw.text(((total_w - tw) // 2, (header_h - (bb[3] - bb[1])) // 2 + 8), title.upper(), font=font, fill=GOLD_PRIMARY)

    x = pad
    y = header_h + pad
    for im in card_imgs:
        if im.size != (card_w, card_h):
            im = im.resize((card_w, card_h), Image.Resampling.LANCZOS)
        canvas.paste(im, (x, y), im)
        draw.rectangle([x - 2, y - 2, x + card_w + 2, y + card_h + 2], outline=GOLD_BORDER, width=2)
        x += card_w + pad

    canvas.convert("RGB").save(out_path, format="PNG")
    return str(out_path)
