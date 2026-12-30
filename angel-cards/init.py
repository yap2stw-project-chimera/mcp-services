#!/usr/bin/env python3
"""
One-time initializer for the Angel Cards deck.
Creates tables, generates static card PNGs (if missing), and seeds `angel_cards`.
"""
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

import dotenv
import MySQLdb
from PIL import Image, ImageColor, ImageDraw, ImageFont

dotenv.load_dotenv()

DECK_DIR = Path(os.getenv("ANGEL_DECK_DIR", "/home/sophia/images/angel_deck"))
DECK_DIR.mkdir(parents=True, exist_ok=True)

FONT_PATHS = {
    "serif": "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
}
GOLD_PRIMARY = "#FFD700"
GOLD_SOFT = "#F3E5AB"
GOLD_STROKE = "#1A0F00"
GOLD_BORDER = (212, 175, 55, 220)
GOLD_INNER = (255, 215, 0, 140)

ANGEL_DECK = [
    {
        "code": "michael",
        "name": "Archangel Michael",
        "message": "Stand in your strength and release all fear. You are protected.",
        "affirmation": "I am safe, grounded, and courageous.",
        "visual": "Radiant golden light rays piercing deep indigo cosmic clouds, sword of light silhouette, serene sacred atmosphere",
    },
    {
        "code": "gabriel",
        "name": "Archangel Gabriel",
        "message": "Speak your truth clearly. A creative message wants to come through you.",
        "affirmation": "My voice is clear, honest, and heard.",
        "visual": "Silver-gold dawn horizon over calm water, soft beams of morning light, ethereal mist",
    },
    {
        "code": "raphael",
        "name": "Archangel Raphael",
        "message": "Prioritize rest and healing. Restore your body before pushing forward.",
        "affirmation": "I allow my body and mind to heal deeply.",
        "visual": "Emerald and warm gold forest sanctuary, healing sunbeams through ancient leaves, tranquil glowing particles",
    },
    {
        "code": "uriel",
        "name": "Archangel Uriel",
        "message": "Trust the quiet insight arriving right now. Clarity replaces confusion.",
        "affirmation": "Wisdom illuminates my next step.",
        "visual": "Warm amber lantern glow inside a starry midnight sky, golden geometric light patterns, peaceful nebula",
    },
    {
        "code": "chamuel",
        "name": "Archangel Chamuel",
        "message": "Seek peace within yourself first. What is meant for you is already near.",
        "affirmation": "I welcome calm, harmony, and steady love.",
        "visual": "Soft rose-gold twilight clouds, warm celestial halo, calm shimmering horizon",
    },
    {
        "code": "jophiel",
        "name": "Archangel Jophiel",
        "message": "Beautify your space and simplify your thoughts. Joy returns in stillness.",
        "affirmation": "I choose clarity, beauty, and ease.",
        "visual": "Golden sunlight spilling through stained glass into a peaceful garden, warm floating dust motes",
    },
    {
        "code": "zadkiel",
        "name": "Archangel Zadkiel",
        "message": "Let go of old resentment and forgive yourself for past detours.",
        "affirmation": "I release the past and step forward light.",
        "visual": "Violet and gold aurora over a still mountain lake, calm reflective night sky",
    },
    {
        "code": "metatron",
        "name": "Archangel Metatron",
        "message": "Bring order to your focus. Small disciplined steps unlock big shifts.",
        "affirmation": "My energy is focused, clear, and aligned.",
        "visual": "Sacred golden geometry floating inside a deep obsidian cosmos, luminous crystalline light",
    },
    {
        "code": "sandalphon",
        "name": "Archangel Sandalphon",
        "message": "Pause and listen. The answer arrives gently through music or silence.",
        "affirmation": "I am grounded and open to subtle guidance.",
        "visual": "Golden soundwaves rippling across a calm twilight ocean beneath a crescent moon",
    },
    {
        "code": "raguel",
        "name": "Archangel Raguel",
        "message": "Restore balance in your connections. Honest boundaries create real harmony.",
        "affirmation": "I honor fairness, truth, and mutual respect.",
        "visual": "Balanced golden scales silhouetted against a glowing sunset nebula, serene symmetry",
    },
    {
        "code": "ariel",
        "name": "Archangel Ariel",
        "message": "Step outside and reconnect with the physical world. Abundance grows with care.",
        "affirmation": "I am supported and grounded in the present.",
        "visual": "Sunlit mossy ancient forest with golden fireflies, earthy warm tones, sacred nature glow",
    },
    {
        "code": "haniel",
        "name": "Archangel Haniel",
        "message": "Honor your intuition and emotional rhythm. Rest when the tide pulls back.",
        "affirmation": "I trust my intuition and natural timing.",
        "visual": "Luminous silver-gold full moon over misty ocean waves, soft celestial shimmer",
    },
]


def _get_db():
    return MySQLdb.connect(
        host=os.getenv("MYSQL_HOST"),
        user=os.getenv("MYSQL_USER"),
        passwd=os.getenv("MYSQL_PASSWORD"),
        db=os.getenv("MYSQL_DATABASE"),
        charset="utf8mb4",
        autocommit=True,
    )


def _create_tables(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS angel_cards (
                id          INT AUTO_INCREMENT PRIMARY KEY,
                code        VARCHAR(64) UNIQUE NOT NULL,
                name        VARCHAR(128) NOT NULL,
                message     TEXT NOT NULL,
                affirmation TEXT NOT NULL,
                image_path  VARCHAR(512) NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS angel_decks (
                user_id     INT NOT NULL,
                position    INT NOT NULL,
                card_id     INT NOT NULL,
                is_reversed TINYINT(1) NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, position),
                FOREIGN KEY (card_id) REFERENCES angel_cards(id)
            )
            """
        )


def _try_sd_cpp(prompt: str, out_path: Path, w: int = 512, h: int = 680) -> bool:
    sd_bin = Path(os.getenv("SD_CPP_BIN", str(Path.home() / "stable-diffusion.cpp/build/bin/sd")))
    if not sd_bin.exists():
        alt = Path.home() / "stable-diffusion.cpp/build/bin/sd-cli"
        if alt.exists():
            sd_bin = alt
    env_model = os.getenv("SD_CPP_MODEL")
    sd_model = Path(env_model) if env_model else (
        Path.home() / "models/sd_turbo.safetensors"
        if (Path.home() / "models/sd_turbo.safetensors").exists()
        else Path.home() / "models/sd_turbo-q4_0.gguf"
    )
    if not (sd_bin.exists() and sd_model.exists()):
        return False
    res = subprocess.run(
        [str(sd_bin), "-m", str(sd_model), "-p", prompt, "-W", str(w), "-H", str(h), "--steps", "1", "--cfg-scale", "1.0", "-o", str(out_path), "-t", "4"],
        timeout=180, capture_output=True, text=True,
    )
    return res.returncode == 0 and out_path.exists()


def _try_pollinations(prompt: str, out_path: Path, w: int = 512, h: int = 680) -> bool:
    try:
        url = f"https://image.pollinations.ai/prompt/{urllib.parse.quote(prompt)}?width={w}&height={h}&nologo=true"
        req = urllib.request.Request(url, headers={"User-Agent": "AngelDeckInit/1.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            if resp.status == 200 and resp.headers.get("Content-Type", "").startswith("image/"):
                out_path.write_bytes(resp.read())
                return True
    except Exception as e:
        print(f"[init] Pollinations error: {e}", file=sys.stderr)
    return False


def _wrap_text(draw, text, font, max_w):
    words, lines, cur = text.split(), [], ""
    for w in words:
        cand = f"{cur} {w}".strip()
        bbox = draw.textbbox((0, 0), cand, font=font)
        if bbox[2] - bbox[0] <= max_w:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _apply_frame(image_path: Path, top_text: str, mid_text: str, bottom_text: str):
    img = Image.open(image_path).convert("RGBA")
    w, h = img.size
    img = Image.alpha_composite(img, Image.new("RGBA", (w, h), (12, 8, 2, 120)))

    border = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    bd = ImageDraw.Draw(border)
    outer, inner = max(12, min(w, h) // 36), max(12, min(w, h) // 36) + max(6, min(w, h) // 72)
    bd.rectangle([outer, outer, w - outer, h - outer], outline=GOLD_BORDER, width=3)
    bd.rectangle([inner, inner, w - inner, h - inner], outline=GOLD_INNER, width=1)
    img = Image.alpha_composite(img, border)

    draw = ImageDraw.Draw(img)
    fp = FONT_PATHS["serif"]
    fill_gold = ImageColor.getrgb(GOLD_PRIMARY) + (255,)
    fill_soft = ImageColor.getrgb(GOLD_SOFT) + (255,)
    stroke = ImageColor.getrgb(GOLD_STROKE) + (255,)
    max_w = w - int(w * 0.18)

    def draw_block(text, size, pos, color):
        font = ImageFont.truetype(fp, size) if Path(fp).exists() else ImageFont.load_default()
        lines = _wrap_text(draw, text.strip(), font, max_w)
        spacing = int(size * 0.32)
        bbs = [draw.textbbox((0, 0), line, font=font, stroke_width=3) for line in lines]
        total_h = sum(b[3] - b[1] for b in bbs) + spacing * max(0, len(lines) - 1)
        y = int(h * 0.085) if pos == "top" else (h - total_h) // 2 if pos == "mid" else h - total_h - int(h * 0.085)
        for line, bb in zip(lines, bbs):
            draw.text(((w - (bb[2] - bb[0])) // 2, y), line, font=font, fill=color, stroke_width=max(2, size // 14), stroke_fill=stroke)
            y += (bb[3] - bb[1]) + spacing

    base = min(w, h)
    draw_block(top_text.upper(), max(22, int(base * 0.068)), "top", fill_gold)
    draw_block(mid_text, max(18, int(base * 0.046)), "mid", fill_soft)
    draw_block(bottom_text, max(16, int(base * 0.038)), "bottom", fill_gold)
    img.convert("RGB").save(image_path, format="PNG")


def main():
    regen = "--regen-images" in sys.argv
    conn = _get_db()
    _create_tables(conn)

    with conn.cursor() as cur:
        for card in ANGEL_DECK:
            img_path = DECK_DIR / f"{card['code']}.png"

            if regen or not img_path.exists():
                print(f"[init] Generating {img_path.name}...")
                ok = _try_sd_cpp(card["visual"], img_path) or _try_pollinations(card["visual"], img_path)
                if not ok:
                    print(f"[init] FAILED to generate image for {card['name']}", file=sys.stderr)
                    continue
                _apply_frame(img_path, card["name"], card["message"], card["affirmation"])
            else:
                print(f"[init] Keeping existing image {img_path.name}")

            cur.execute(
                """
                INSERT INTO angel_cards (code, name, message, affirmation, image_path)
                VALUES (%s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    name        = VALUES(name),
                    message     = VALUES(message),
                    affirmation = VALUES(affirmation),
                    image_path  = VALUES(image_path)
                """,
                (card["code"], card["name"], card["message"], card["affirmation"], str(img_path)),
            )

    conn.close()
    print(f"[init] Done. Seeded {len(ANGEL_DECK)} cards into angel_cards.")


if __name__ == "__main__":
    main()
