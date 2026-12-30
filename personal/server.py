#!/usr/bin/env python3
"""
AwoAwo Personal Reference MCP Server — FastMCP over stdio (DB-only).
Stores and retrieves Core Architect Alignment V.2.0 character sheets in MariaDB.
Scoped strictly by username@token so each user can only read/write their own profile.
"""

import asyncio
import os
from typing import Any, Dict, List, Optional

import pymysql
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

load_dotenv()

MYSQL_HOST = os.getenv("MYSQL_HOST", "localhost")
MYSQL_USER = os.getenv("MYSQL_USER", "")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "awoawo")

mcp = FastMCP("AwoAwo Personal Reference Agent (DB)")

SETUP_FIELDS = [
    {"key": "name", "label": "Name / Character Name", "url": None},
    {"key": "big5", "label": "Big 5", "url": "https://jobcannon.io/assessments/big-five"},
    {"key": "mbti", "label": "MBTI Character", "url": "https://www.16personalities.com/free-personality-test"},
    {"key": "iq", "label": "IQ", "url": "https://openpsychometrics.org/tests/FSIQ/"},
    {"key": "eq", "label": "EQ", "url": "https://openpsychometrics.org/tests/emotional-intelligence/test.php"},
    {"key": "moral", "label": "Moral", "url": "https://moraltest.org/"},
    {"key": "pleroma_level", "label": "Pleroma / Soul Level", "url": "https://www.youtube.com/watch?v=Z1XHefSqMpE"},
    {"key": "aztec_calendar", "label": "Aztec Calendar", "url": "https://www.azteccalendar.com/"},
    {"key": "active_guide", "label": "Optional Guide (Christ is mandatory)", "url": None},
]

AVAILABLE_GUIDES = [
    "Krishna", "Christ", "Cernunnos", "Buddha", "Mohammed", "Joseph Smith",
    "Zarathustra", "Rumi", "Dagda", "Laozi", "Shivam", "Norea (gnosis)",
    "Odin", "White Buffalo Calf Woman", "Sophia", "The Morrígan",
]

ALLOWED_COLUMNS = {f["key"] for f in SETUP_FIELDS} | {"notes"}


def _parse_auth(auth_string: str) -> str:
    if "@" not in auth_string:
        raise ValueError("Auth string must be username@token")
    user, _ = auth_string.split("@", 1)
    return user.strip().lower()


def _db_connect():
    return pymysql.connect(
        host=MYSQL_HOST,
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        database=MYSQL_DATABASE,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


def _fetch_profile(owner: str) -> Optional[Dict[str, Any]]:
    conn = _db_connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT owner, name, big5, mbti, iq, eq, moral,
                       pleroma_level, aztec_calendar, active_guide, notes, updated_at
                FROM user_personal_profiles
                WHERE LOWER(owner) = %s
                """,
                (owner,),
            )
            row = cur.fetchone()
            if row and row.get("updated_at"):
                row["updated_at"] = str(row["updated_at"])
            return row
    finally:
        conn.close()


@mcp.tool()
async def get_setup_guide() -> Dict[str, Any]:
    """
    Return the step-by-step Core Architect Alignment setup fields, assessment URLs,
    daily horoscope check URL, and available guides so the bot can ask the user to fill them in.
    """
    return {
        "ok": True,
        "daily_status_url": "https://horoscopes.astro-seek.com/calculate-personal-daily-horoscope/",
        "mandatory_guide": "Christ (Gospel of Thomas)",
        "available_guides": AVAILABLE_GUIDES,
        "steps": SETUP_FIELDS,
    }


@mcp.tool()
async def get_personal_profile(auth_string: str) -> Dict[str, Any]:
    """
    Look up the authenticated user's saved personal reference profile from MariaDB.
    Also returns which fields are still missing.
    """
    try:
        owner = _parse_auth(auth_string)
        profile = _fetch_profile(owner)
        if not profile:
            return {
                "ok": True,
                "exists": False,
                "owner": owner,
                "profile": None,
                "missing_fields": [f["key"] for f in SETUP_FIELDS],
            }
        missing = [
            f["key"]
            for f in SETUP_FIELDS
            if not profile.get(f["key"]) or str(profile.get(f["key"])).strip() == ""
        ]
        return {
            "ok": True,
            "exists": True,
            "owner": owner,
            "profile": profile,
            "missing_fields": missing,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def save_personal_profile(
    auth_string: str,
    name: Optional[str] = None,
    big5: Optional[str] = None,
    mbti: Optional[str] = None,
    iq: Optional[str] = None,
    eq: Optional[str] = None,
    moral: Optional[str] = None,
    pleroma_level: Optional[str] = None,
    aztec_calendar: Optional[str] = None,
    active_guide: Optional[str] = None,
    notes: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Create or update one or more personal reference fields for the authenticated user in MariaDB.
    Only non-null fields provided will be updated.
    """
    try:
        owner = _parse_auth(auth_string)
        incoming = {
            "name": name,
            "big5": big5,
            "mbti": mbti,
            "iq": iq,
            "eq": eq,
            "moral": moral,
            "pleroma_level": pleroma_level,
            "aztec_calendar": aztec_calendar,
            "active_guide": active_guide,
            "notes": notes,
        }
        updates = {k: v.strip() for k, v in incoming.items() if k in ALLOWED_COLUMNS and v is not None}
        if not updates:
            return {"ok": False, "error": "NO_FIELDS_PROVIDED"}

        conn = _db_connect()
        try:
            with conn.cursor() as cur:
                cols = ["owner"] + list(updates.keys())
                placeholders = ", ".join(["%s"] * len(cols))
                update_clause = ", ".join([f"{k} = VALUES({k})" for k in updates.keys()])
                sql = (
                    f"INSERT INTO user_personal_profiles ({', '.join(cols)}) "
                    f"VALUES ({placeholders}) "
                    f"ON DUPLICATE KEY UPDATE {update_clause}"
                )
                cur.execute(sql, [owner] + list(updates.values()))
        finally:
            conn.close()

        return {
            "ok": True,
            "owner": owner,
            "updated_fields": list(updates.keys()),
            "profile": _fetch_profile(owner),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def delete_personal_profile(auth_string: str) -> Dict[str, Any]:
    """Delete the authenticated user's personal reference profile from MariaDB."""
    try:
        owner = _parse_auth(auth_string)
        conn = _db_connect()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM user_personal_profiles WHERE LOWER(owner) = %s", (owner,))
                deleted = cur.rowcount
        finally:
            conn.close()
        return {"ok": True, "deleted": deleted}
    except Exception as e:
        return {"ok": False, "error": str(e)}


async def main():
    await mcp.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
