#!/usr/bin/env python3
"""
Download the 78 public-domain Rider-Waite-Smith tarot cards into ./tarot_images/
and seed the `tarot_cards` table in MySQL.
"""
import os
import sys
import time
from pathlib import Path

import dotenv
import MySQLdb
import requests

dotenv.load_dotenv()

OUT_DIR = Path(__file__).parent / "tarot_images"
OUT_DIR.mkdir(parents=True, exist_ok=True)

BASE_URL = "https://www.sacred-texts.com/tarot/pkt/img/{code}.jpg"
HEADERS = {"User-Agent": "TarotMCP-DeckFetcher/1.0"}

MAJOR_ARCANA = [
    ("ar00", "The Fool"), ("ar01", "The Magician"), ("ar02", "The High Priestess"),
    ("ar03", "The Empress"), ("ar04", "The Emperor"), ("ar05", "The Hierophant"),
    ("ar06", "The Lovers"), ("ar07", "The Chariot"), ("ar08", "Strength"),
    ("ar09", "The Hermit"), ("ar10", "Wheel of Fortune"), ("ar11", "Justice"),
    ("ar12", "The Hanged Man"), ("ar13", "Death"), ("ar14", "Temperance"),
    ("ar15", "The Devil"), ("ar16", "The Tower"), ("ar17", "The Star"),
    ("ar18", "The Moon"), ("ar19", "The Sun"), ("ar20", "Judgement"),
    ("ar21", "The World"),
]

SUITS = [
    ("wa", "Wands"),
    ("cu", "Cups"),
    ("sw", "Swords"),
    ("pe", "Pentacles"),
]

RANKS = [
    ("ac", "Ace"), ("02", "Two"), ("03", "Three"), ("04", "Four"),
    ("05", "Five"), ("06", "Six"), ("07", "Seven"), ("08", "Eight"),
    ("09", "Nine"), ("10", "Ten"), ("pa", "Page"), ("kn", "Knight"),
    ("qu", "Queen"), ("ki", "King"),
]


def build_deck_manifest():
    cards = []
    cid = 0
    for code, name in MAJOR_ARCANA:
        cards.append((cid, code, name, "Major", None))
        cid += 1
    for prefix, suit_name in SUITS:
        for rcode, rname in RANKS:
            cards.append((cid, f"{prefix}{rcode}", f"{rname} of {suit_name}", "Minor", suit_name))
            cid += 1
    return cards


def main():
    manifest = build_deck_manifest()
    conn = MySQLdb.connect(
        host=os.getenv("MYSQL_HOST"),
        user=os.getenv("MYSQL_USER"),
        passwd=os.getenv("MYSQL_PASSWORD"),
        db=os.getenv("MYSQL_DATABASE"),
        autocommit=True,
    )
    cur = conn.cursor()

    for cid, code, name, arcana, suit in manifest:
        img_path = OUT_DIR / f"{code}.jpg"
        if not img_path.exists() or img_path.stat().st_size < 1000:
            url = BASE_URL.format(code=code)
            print(f"[{cid+1:02d}/78] Downloading {name} ({url})...")
            try:
                r = requests.get(url, headers=HEADERS, timeout=20)
                if r.status_code == 200 and r.headers.get("Content-Type", "").startswith("image"):
                    img_path.write_bytes(r.content)
                else:
                    print(f"  -> FAILED HTTP {r.status_code} ({r.headers.get('Content-Type')})", file=sys.stderr)
            except Exception as e:
                print(f"  -> ERROR: {e}", file=sys.stderr)
            time.sleep(0.2)

        cur.execute(
            """
            INSERT INTO tarot_cards (id, code, name, arcana, suit, image_path)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                name=VALUES(name), arcana=VALUES(arcana), suit=VALUES(suit), image_path=VALUES(image_path)
            """,
            (cid, code, name, arcana, suit, str(img_path)),
        )

    cur.close()
    conn.close()
    print(f"Done. Seeded {len(manifest)} cards into MySQL and {OUT_DIR}/")


if __name__ == "__main__":
    main()
