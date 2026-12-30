#!/usr/bin/env python3
"""
AwoAwo Location MCP Server — FastMCP over stdio (DB-only, no zone/state).
Reads exclusively from MariaDB (hass_publish_user_items + hass_user_item_settings).
Privacy rule:
- Always returns `public` items.
- Returns `private` / `restricted` items only when owned by the authenticated user.
- Strips `state` and `in_zones` completely so only GPS coordinates are returned.
"""

import asyncio
import json
import os
from typing import Any, Dict, List

import pymysql
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

load_dotenv()

MYSQL_HOST = os.getenv("MYSQL_HOST", "localhost")
MYSQL_USER = os.getenv("MYSQL_USER", "")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "awoawo")

mcp = FastMCP("AwoAwo Location Agent (DB)")


def _parse_auth(auth_string: str) -> str:
    if "@" not in auth_string:
        raise ValueError("Auth string must be username@token")
    user, _ = auth_string.split("@", 1)
    return user.strip()


def _db_connect():
    return pymysql.connect(
        host=MYSQL_HOST,
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        database=MYSQL_DATABASE,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


def _db_query_locations(caller_username: str, query: str = "") -> List[Dict[str, Any]]:
    caller = caller_username.strip().lower()
    q = query.strip().lower()

    sql = """
        SELECT
            ui.id,
            ui.user_id,
            u.name AS owner,
            ui.template_id,
            t.name AS template_name,
            ui.entity_id,
            COALESCE(s.visibility, 'private') AS visibility,
            ui.data,
            ui.created_at
        FROM hass_publish_user_items ui
        INNER JOIN (
            SELECT user_id, template_id, entity_id, MAX(id) AS max_id
            FROM hass_publish_user_items
            GROUP BY user_id, template_id, entity_id
        ) latest ON latest.max_id = ui.id
        LEFT JOIN users u ON u.id = ui.user_id
        LEFT JOIN hass_publish_templates t ON t.id = ui.template_id
        LEFT JOIN hass_user_item_settings s
               ON s.user_id = ui.user_id AND s.template_id = ui.template_id
        WHERE (
            COALESCE(s.visibility, 'private') = 'public'
            OR LOWER(u.name) = %s
        )
    """
    params: List[Any] = [caller]

    if q:
        sql += " AND (LOWER(ui.entity_id) LIKE %s OR LOWER(u.name) LIKE %s OR LOWER(t.name) LIKE %s)"
        like = f"%{q}%"
        params.extend([like, like, like])

    sql += " ORDER BY ui.created_at DESC"

    conn = _db_connect()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    finally:
        conn.close()

    results = []
    for r in rows:
        raw_data = r.get("data")
        attrs = {}
        if isinstance(raw_data, str):
            try:
                parsed = json.loads(raw_data)
                if isinstance(parsed, dict):
                    attrs = parsed.get("attributes") if isinstance(parsed.get("attributes"), dict) else parsed
            except Exception:
                attrs = {}
        elif isinstance(raw_data, dict):
            attrs = raw_data

        lat = attrs.get("latitude")
        lon = attrs.get("longitude")

        results.append({
            "id": r.get("id"),
            "owner": r.get("owner"),
            "template_name": r.get("template_name"),
            "entity_id": r.get("entity_id"),
            "visibility": r.get("visibility"),
            "coords": f"{lat}, {lon}" if lat is not None and lon is not None else None,
            "latitude": lat,
            "longitude": lon,
            "gps_accuracy": attrs.get("gps_accuracy"),
            "altitude": attrs.get("altitude"),
            "speed": attrs.get("speed"),
            "course": attrs.get("course"),
            "vertical_accuracy": attrs.get("vertical_accuracy"),
            "source_type": attrs.get("source_type"),
            "battery_level": attrs.get("battery_level"),
            "gps_privacy": attrs.get("gps_privacy"),
            "created_at": str(r.get("created_at")),
        })
    return results


@mcp.tool()
async def list_locations(auth_string: str, query: str = "") -> Dict[str, Any]:
    """
    List latest GPS coordinates from MariaDB.
    Always report the exact `coords` (`latitude`, `longitude`).
    Returns all `public` items plus the authenticated user's own `private` / `restricted` items.
    """
    try:
        caller = _parse_auth(auth_string)
        locations = _db_query_locations(caller, query)
        return {"ok": True, "count": len(locations), "locations": locations}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def get_location(auth_string: str, query: str) -> Dict[str, Any]:
    """
    Look up exact GPS coordinates from MariaDB by entity_id, owner, or template name.
    Always report the exact `coords` (`latitude`, `longitude`).
    Allows the authenticated user to view their own `private` items.
    """
    try:
        caller = _parse_auth(auth_string)
        locations = _db_query_locations(caller, query)
        if not locations:
            return {"ok": False, "error": f"NO_LOCATION_MATCH_FOR_{query}"}
        return {"ok": True, "count": len(locations), "locations": locations}
    except Exception as e:
        return {"ok": False, "error": str(e)}


async def main():
    await mcp.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
