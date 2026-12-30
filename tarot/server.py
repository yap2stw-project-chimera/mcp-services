#!/usr/bin/env python3
"""Standalone Tarot Shuffle & Draw MCP Server."""
import asyncio
import os
import sys
from typing import Any, Dict, List

import dotenv
import MySQLdb
import requests
from mcp.server.fastmcp import FastMCP
from MySQLdb import cursors

import tarot_engine

dotenv.load_dotenv()

REQUIRED_GROUP = "aurum_connected"
SSH_AUTH_API_URL = os.getenv("SSH_AUTH_API_URL", "http://localhost/ssh_auth.php")
SSH_AUTH_API_KEY = os.getenv("SSH_AUTH_API_KEY", "")

def parse_auth_string(auth_string: str) -> tuple[str, str]:
    if "@" not in auth_string:
        raise ValueError("Auth string must be username@token")
    u, t = auth_string.split("@", 1)
    return u.strip(), t.strip()

def get_db():
    return MySQLdb.connect(
        host=os.getenv("MYSQL_HOST"),
        user=os.getenv("MYSQL_USER"),
        passwd=os.getenv("MYSQL_PASSWORD"),
        db=os.getenv("MYSQL_DATABASE"),
        autocommit=True,
        cursorclass=cursors.DictCursor,
    )

def auth_and_user_id(auth_string: str) -> tuple[str, int]:
    username, token = parse_auth_string(auth_string)
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {SSH_AUTH_API_KEY}"}
    r = requests.post(SSH_AUTH_API_URL, headers=headers, json={"action": "validate", "username": username, "token": token}, timeout=10)
    if r.status_code != 200 or not r.json().get("valid"):
        raise PermissionError("Authentication failed")
    data = r.json()
    r2 = requests.post(SSH_AUTH_API_URL, headers=headers, json={"action": "check_group", "username": username, "token": token, "groups": [REQUIRED_GROUP]}, timeout=10)
    if r2.status_code != 200 or not r2.json().get("match"):
        raise PermissionError(f"Access denied: Requires '{REQUIRED_GROUP}' group")
    if data.get("user_id") is not None:
        return username.lower(), int(data["user_id"])
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM users WHERE LOWER(name) = %s LIMIT 1", (username.lower(),))
            row = cur.fetchone()
            if not row:
                raise ValueError(f"Could not resolve user_id for '{username}'")
            return username.lower(), int(row["id"])
    finally:
        conn.close()

def ensure_user_deck(user_id: int) -> List[Dict[str, Any]]:
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT d.position, d.card_id, d.is_reversed, c.code, c.name, c.image_path
                FROM tarot_decks d
                JOIN tarot_cards c ON c.id = d.card_id
                WHERE d.user_id = %s
                ORDER BY d.position ASC
                """,
                (user_id,),
            )
            rows = cur.fetchall()
            if rows:
                return [
                    {
                        "card_id": int(r["card_id"]),
                        "code": r["code"],
                        "name": r["name"],
                        "is_reversed": bool(r["is_reversed"]),
                        "image_path": r["image_path"],
                    }
                    for r in rows
                ]
            cur.execute("SELECT id, code, name, image_path FROM tarot_cards ORDER BY id ASC")
            cards = cur.fetchall()
            for pos, c in enumerate(cards, start=1):
                cur.execute(
                    "INSERT INTO tarot_decks (user_id, position, card_id, is_reversed) VALUES (%s, %s, %s, 0)",
                    (user_id, pos, int(c["id"])),
                )
            return [
                {"card_id": int(c["id"]), "code": c["code"], "name": c["name"], "is_reversed": False, "image_path": c["image_path"]}
                for c in cards
            ]
    finally:
        conn.close()

def save_user_deck(user_id: int, deck: List[Dict[str, Any]]) -> None:
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM tarot_decks WHERE user_id = %s", (user_id,))
            for pos, card in enumerate(deck, start=1):
                cur.execute(
                    "INSERT INTO tarot_decks (user_id, position, card_id, is_reversed) VALUES (%s, %s, %s, %s)",
                    (user_id, pos, int(card["card_id"]), 1 if card["is_reversed"] else 0),
                )
    finally:
        conn.close()

mcp = FastMCP("Tarot MCP Server")

@mcp.tool()
async def tarot_shuffle(auth_string: str, techniques: str = "") -> Dict[str, Any]:
    """Shuffle the user's persistent 78-card tarot deck. Optional comma-separated techniques."""
    try:
        username, user_id = auth_and_user_id(auth_string)
        deck = ensure_user_deck(user_id)
        seq = [t.strip().lower() for t in techniques.split(",") if t.strip()] if techniques.strip() else tarot_engine.generate_random_shuffle_set()
        new_deck, applied = tarot_engine.execute_shuffle_set(deck, seq)
        if not applied:
            return {"success": False, "error": "invalid_techniques", "message": f"Valid: {', '.join(tarot_engine.TECHNIQUES.keys())}"}
        save_user_deck(user_id, new_deck)
        return {"success": True, "username": username, "shuffle_set": applied, "deck_size": len(new_deck)}
    except Exception as exc:
        print(f"[tarot_shuffle] {exc}", file=sys.stderr, flush=True)
        return {"success": False, "error": str(exc)}

@mcp.tool()
async def tarot_draw(auth_string: str, picks: str = "1", title: str = "Tarot Draw") -> str:
    """Draw 1 or more cards (positions 1-10) from the user's persistent tarot deck."""
    try:
        username, user_id = auth_and_user_id(auth_string)
        deck = ensure_user_deck(user_id)
        positions = sorted({int(p.strip()) for p in picks.split(",") if p.strip().isdigit() and 1 <= int(p.strip()) <= 10}) or [1]
        drawn, remaining = [], []
        for idx, card in enumerate(deck, start=1):
            (drawn if idx in positions else remaining).append(card)
        save_user_deck(user_id, remaining + drawn)
        img_path = tarot_engine.render_spread_image(drawn, username=username, title=title)
        summary = ", ".join(f"{c['name']} ({'Reversed' if c['is_reversed'] else 'Upright'})" for c in drawn)
        return f"Drawn cards: {summary} [IMAGE:{img_path}]"
    except Exception as exc:
        print(f"[tarot_draw] {exc}", file=sys.stderr, flush=True)
        return f"Tarot draw failed: {exc}"

if __name__ == "__main__":
    mcp.run(transport="stdio")
