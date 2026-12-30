#!/usr/bin/python3
import random
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from PIL import Image, ImageDraw, ImageFont

OUT_DIR = Path("/home/sophia/images")
OUT_DIR.mkdir(parents=True, exist_ok=True)

FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_SANS = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"

Card = Dict[str, Any]  # {"card_id": int, "code": str, "name": str, "is_reversed": bool, "image_path": str}


# ============================================================================
# Mechanical Shuffle Techniques
# ============================================================================

def op_riffle(deck: List[Card]) -> List[Card]:
    """Split near the middle and interleave imperfect clumps of 1-3 cards."""
    n = len(deck)
    split = n // 2 + random.randint(-5, 5)
    split = max(1, min(n - 1, split))
    left, right = deck[:split], deck[split:]
    out: List[Card] = []
    i = j = 0
    while i < len(left) or j < len(right):
        if i < len(left):
            take = random.randint(1, 3)
            out.extend(left[i:i + take])
            i += take
        if j < len(right):
            take = random.randint(1, 3)
            out.extend(right[j:j + take])
            j += take
    return out


def op_overhand(deck: List[Card]) -> List[Card]:
    """Pull random packets off the top and drop them onto the new front."""
    remaining = deck[:]
    out: List[Card] = []
    while remaining:
        packet = random.randint(3, 12)
        chunk = remaining[:packet]
        remaining = remaining[packet:]
        out = chunk + out
    return out


def op_cut(deck: List[Card]) -> List[Card]:
    """Classic single cut (or slight off-center cut)."""
    n = len(deck)
    cut = random.randint(int(n * 0.2), int(n * 0.8))
    return deck[cut:] + deck[:cut]


def op_hindu(deck: List[Card]) -> List[Card]:
    """Draw small packets from the middle/top and stack on top."""
    remaining = deck[:]
    out: List[Card] = []
    while remaining:
        packet = random.randint(4, 10)
        chunk = remaining[:packet]
        remaining = remaining[packet:]
        out = chunk + out
    return out


def op_strip(deck: List[Card]) -> List[Card]:
    """Strip the deck into 3-5 packets and reverse packet order."""
    remaining = deck[:]
    packets: List[List[Card]] = []
    while remaining:
        size = random.randint(12, 22)
        packets.append(remaining[:size])
        remaining = remaining[size:]
    packets.reverse()
    return [c for p in packets for c in p]


def op_pile(deck: List[Card], piles_count: int | None = None) -> List[Card]:
    """Deal cards one by one into 3-7 piles, then gather them in random order."""
    k = piles_count or random.randint(3, 7)
    piles: List[List[Card]] = [[] for _ in range(k)]
    for idx, card in enumerate(deck):
        piles[idx % k].append(card)
    random.shuffle(piles)
    return [c for p in piles for c in p]


def op_wash(deck: List[Card]) -> List[Card]:
    """Table wash/smoosh: full scramble + ~35% organic chance each card rotates."""
    out = deck[:]
    random.shuffle(out)
    for c in out:
        if random.random() < 0.35:
            c["is_reversed"] = not c["is_reversed"]
    return out


def op_human_flip(deck: List[Card], full_deck_chance: float = 0.25) -> List[Card]:
    """Human factor: either flip the whole deck or accidentally invert a small segment."""
    out = deck[:]
    if random.random() < full_deck_chance:
        out.reverse()
        for c in out:
            c["is_reversed"] = not c["is_reversed"]
        return out
    # Flip a random small packet of 4-14 cards in place
    size = random.randint(4, min(14, len(out)))
    start = random.randint(0, len(out) - size)
    segment = out[start:start + size]
    segment.reverse()
    for c in segment:
        c["is_reversed"] = not c["is_reversed"]
    out[start:start + size] = segment
    return out


TECHNIQUES = {
    "riffle": op_riffle,
    "overhand": op_overhand,
    "cut": op_cut,
    "hindu": op_hindu,
    "strip": op_strip,
    "pile": op_pile,
    "wash": op_wash,
    "flip": op_human_flip,
    "human_flip": op_human_flip,
}


def generate_random_shuffle_set() -> List[str]:
    """Step A: Randomly select an organic human-like shuffle sequence."""
    pool = ["riffle", "overhand", "cut", "hindu", "strip", "pile", "wash"]
    count = random.randint(3, 6)
    seq = [random.choice(pool) for _ in range(count)]
    # Frequently end with a cut or human flip
    if random.random() < 0.65:
        seq.append("cut")
    if random.random() < 0.50:
        seq.append("human_flip")
    return seq


def execute_shuffle_set(deck: List[Card], sequence: List[str]) -> tuple[List[Card], List[str]]:
    """Step B: Apply each shuffle technique mechanically in order."""
    applied = []
    cur = [dict(c) for c in deck]
    for step in sequence:
        key = step.strip().lower()
        fn = TECHNIQUES.get(key)
        if fn:
            cur = fn(cur)
            applied.append(key)
    return cur, applied


# ============================================================================
# Pillow Spread Renderer
# ============================================================================

def _load_font(path: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if Path(path).exists():
        return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def render_spread_image(
    drawn_cards: List[Card],
    username: str,
    title: str = "Tarot Spread",
) -> Path:
    """Render 1 or more drawn tarot cards side-by-side with crisp labels."""
    card_w, card_h = 240, 400
    pad = 24
    header_h = 64
    label_h = 54
    n = len(drawn_cards)

    canvas_w = max(480, n * card_w + (n + 1) * pad)
    canvas_h = header_h + card_h + label_h + pad

    canvas = Image.new("RGB", (canvas_w, canvas_h), (18, 16, 26))
    draw = ImageDraw.Draw(canvas)

    title_font = _load_font(FONT_BOLD, 28)
    label_font = _load_font(FONT_BOLD, 16)
    sub_font = _load_font(FONT_SANS, 13)

    # Header
    tb = draw.textbbox((0, 0), title, font=title_font)
    draw.text(((canvas_w - (tb[2] - tb[0])) // 2, 18), title, font=title_font, fill=(235, 198, 95))

    # Cards
    start_x = (canvas_w - (n * card_w + (n - 1) * pad)) // 2
    for idx, card in enumerate(drawn_cards):
        x = start_x + idx * (card_w + pad)
        y = header_h
        img_path = Path(card["image_path"])

        if img_path.exists():
            cimg = Image.open(img_path).convert("RGB").resize((card_w, card_h), Image.Resampling.LANCZOS)
            if card["is_reversed"]:
                cimg = cimg.rotate(180)
            canvas.paste(cimg, (x, y))
        else:
            draw.rectangle((x, y, x + card_w, y + card_h), outline=(212, 175, 55), width=2)

        # Gold border
        draw.rectangle((x, y, x + card_w, y + card_h), outline=(212, 175, 55), width=2)

        # Label underneath
        name = card["name"]
        nb = draw.textbbox((0, 0), name, font=label_font)
        draw.text(
            (x + (card_w - (nb[2] - nb[0])) // 2, y + card_h + 8),
            name,
            font=label_font,
            fill=(255, 255, 255),
        )
        orient = "Reversed" if card["is_reversed"] else "Upright"
        ob = draw.textbbox((0, 0), orient, font=sub_font)
        draw.text(
            (x + (card_w - (ob[2] - ob[0])) // 2, y + card_h + 30),
            orient,
            font=sub_font,
            fill=(220, 140, 120) if card["is_reversed"] else (150, 210, 160),
        )

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_user = "".join(ch if ch.isalnum() else "-" for ch in username.lower()).strip("-") or "user"
    out_path = OUT_DIR / f"{ts}-{safe_user}-tarot-spread.png"
    canvas.save(out_path, format="PNG")
    return out_path
