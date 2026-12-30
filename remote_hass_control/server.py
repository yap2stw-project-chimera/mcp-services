#!/usr/bin/env python3
"""
hass_remote_connect MCP Server — FastMCP over stdio.
Lets the owner (or anyone when visibility is `public` or inside a `time_based` window)
inspect and command entities on connected remote Home Assistant instances.
Auth follows the standard AwoAwo MCP convention (username@token).
Decrypts `v1:...` ha_token values via the local salt daemon (127.0.0.1:8765).
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional

import pymysql
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from nacl.bindings import crypto_aead_xchacha20poly1305_ietf_decrypt

load_dotenv()

MYSQL_HOST = os.getenv("MYSQL_HOST", "localhost")
MYSQL_USER = os.getenv("MYSQL_USER", "")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "awoawo")

SALT_DAEMON_URL = os.getenv("SALT_DAEMON_URL", "http://127.0.0.1:8765/salt")
SALT_DAEMON_TOKEN = os.getenv("SALT_DAEMON_TOKEN", "").strip()
_cached_salt: Optional[str] = None

mcp = FastMCP("hass_remote_connect")


def _get_master_salt() -> str:
    global _cached_salt
    if _cached_salt is not None:
        return _cached_salt
    req = urllib.request.Request(
        SALT_DAEMON_URL,
        headers={"Authorization": f"Bearer {SALT_DAEMON_TOKEN}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    salt = data.get("salt", "")
    if not salt:
        raise RuntimeError("Salt daemon returned empty salt.")
    _cached_salt = salt
    return salt


def _hkdf_sha256(ikm: bytes, info: bytes, length: int = 32) -> bytes:
    """Matches PHP's hash_hkdf('sha256', $ikm, 32, $info) with empty salt."""
    prk = hmac.new(b"\x00" * 32, ikm, hashlib.sha256).digest()
    okm = b""
    t = b""
    counter = 1
    while len(okm) < length:
        t = hmac.new(prk, t + info + bytes([counter]), hashlib.sha256).digest()
        okm += t
        counter += 1
    return okm[:length]


def salt_decrypt(stored: str) -> str:
    if not stored or not stored.startswith("v1:"):
        return stored
    raw = base64.b64decode(stored[3:])
    nonce = raw[:24]
    cipher = raw[24:]
    key = _hkdf_sha256(_get_master_salt().encode("utf-8"), b"awoawo-encrypt-v1", 32)
    plain = crypto_aead_xchacha20poly1305_ietf_decrypt(cipher, None, nonce, key)
    return plain.decode("utf-8")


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


def _is_accessible(row: Dict[str, Any], caller_username: str) -> bool:
    owner = (row.get("owner") or "").strip().lower()
    if owner == caller_username.strip().lower():
        return True

    vis = (row.get("visibility") or "private").lower()
    if vis == "public":
        return True

    if vis == "time_based":
        now = datetime.now()
        p_days = (row.get("public_days") or "daily").strip().lower()
        today = now.strftime("%a").lower()
        if p_days not in ("", "daily") and today not in [d.strip() for d in p_days.split(",")]:
            return False

        p_from = row.get("public_from")
        p_until = row.get("public_until")
        if p_from is None or p_until is None:
            return False

        cur_sec = now.hour * 3600 + now.minute * 60 + now.second
        from_sec = int(p_from.total_seconds()) if hasattr(p_from, "total_seconds") else 0
        until_sec = int(p_until.total_seconds()) if hasattr(p_until, "total_seconds") else 0

        if from_sec <= until_sec:
            return from_sec <= cur_sec <= until_sec
        return cur_sec >= from_sec or cur_sec <= until_sec

    return False


def _ha_request(
    ha_url: str,
    ha_token: str,
    endpoint: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    url = ha_url.rstrip("/") + endpoint
    token = salt_decrypt(ha_token.strip())
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return {"ok": True, "http_code": resp.status, "body": json.loads(raw) if raw else None}
    except urllib.error.HTTPError as e:
        return {"ok": False, "http_code": e.code, "error": e.read().decode("utf-8", errors="replace")}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _fetch_items(caller_username: str, query: str = "", item_id: Optional[int] = None) -> List[Dict[str, Any]]:
    sql = """
        SELECT
            i.*,
            c.name AS conn_name,
            c.ha_url,
            c.ha_token,
            u.name AS owner
        FROM hass_remote_items i
        INNER JOIN hass_remote_connections c ON c.id = i.connection_id AND c.is_active = 1
        LEFT JOIN users u ON u.id = i.user_id
        WHERE 1=1
    """
    params: List[Any] = []
    if item_id is not None:
        sql += " AND i.id = %s"
        params.append(item_id)
    elif query.strip():
        like = f"%{query.strip().lower()}%"
        sql += " AND (LOWER(i.label) LIKE %s OR LOWER(i.entity_id) LIKE %s OR LOWER(u.name) LIKE %s)"
        params.extend([like, like, like])
    sql += " ORDER BY i.id DESC"

    conn = _db_connect()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    finally:
        conn.close()

    return [r for r in rows if _is_accessible(r, caller_username)]


@mcp.tool()
async def list_remote_items(auth_string: str, query: str = "") -> Dict[str, Any]:
    """List remote Home Assistant items you are allowed to access (your own, public, or active time_based)."""
    try:
        caller = _parse_auth(auth_string)
        rows = _fetch_items(caller, query=query)
        out = [
            {
                "id": r["id"],
                "owner": r.get("owner"),
                "connection": r.get("conn_name"),
                "label": r["label"],
                "entity_id": r["entity_id"],
                "domain": r["domain"],
                "allowed_services": r.get("allowed_services"),
                "visibility": r["visibility"],
                "public_from": str(r["public_from"]) if r.get("public_from") is not None else None,
                "public_until": str(r["public_until"]) if r.get("public_until") is not None else None,
                "public_days": r.get("public_days"),
                "description": r.get("description"),
            }
            for r in rows
        ]
        return {"ok": True, "count": len(out), "items": out}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def get_remote_state(auth_string: str, item_id: int) -> Dict[str, Any]:
    """Fetch the live state & attributes of a permitted remote Home Assistant item."""
    try:
        caller = _parse_auth(auth_string)
        rows = _fetch_items(caller, item_id=item_id)
        if not rows:
            return {"ok": False, "error": f"ITEM_{item_id}_NOT_FOUND_OR_DENIED"}
        r = rows[0]
        res = _ha_request(r["ha_url"], r["ha_token"], f"/api/states/{r['entity_id']}")
        return {"ok": res.get("ok", False), "item_id": r["id"], "entity_id": r["entity_id"], "result": res}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def command_remote_item(
    auth_string: str,
    item_id: int,
    service: str,
    service_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Execute a service command on a permitted remote Home Assistant item.
    Checks visibility (private/public/time_based) AND allowed_services.
    """
    try:
        caller = _parse_auth(auth_string)
        rows = _fetch_items(caller, item_id=item_id)
        if not rows:
            return {"ok": False, "error": f"ITEM_{item_id}_NOT_FOUND_OR_DENIED"}

        r = rows[0]
        svc = service.strip().lower()
        allowed = [s.strip().lower() for s in (r.get("allowed_services") or "").split(",") if s.strip()]
        if "*" not in allowed and svc not in allowed:
            return {"ok": False, "error": f"SERVICE_NOT_ALLOWED: {svc} (allowed: {allowed})"}

        payload = dict(service_data or {})
        payload["entity_id"] = r["entity_id"]

        res = _ha_request(
            r["ha_url"],
            r["ha_token"],
            f"/api/services/{r['domain']}/{svc}",
            method="POST",
            payload=payload,
        )
        return {
            "ok": res.get("ok", False),
            "item_id": r["id"],
            "entity_id": r["entity_id"],
            "domain": r["domain"],
            "service": svc,
            "result": res,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


async def main():
    await mcp.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
