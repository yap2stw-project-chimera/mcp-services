#!/usr/bin/env python3
"""
Per-User Nextcloud WebDAV MCP Server (FastMCP over stdio)
---------------------------------------------------------
- Authenticates via ssh_auth.php (requires 'aurum_connected' group)
- Looks up each user's own Nextcloud URL, username, app password, and default folder
  in MariaDB table `user_nextcloud_auths`
- Decrypts `v1:...` app_password values via the local salt daemon (127.0.0.1:8765)
- Tools:
    * save_url_to_nextcloud
    * save_file_to_nextcloud
    * nextcloud_list
    * nextcloud_read_text
    * nextcloud_delete
"""

__version__ = "1.0.1"

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional

import dotenv
import httpx
import pymysql
import requests
from mcp.server.fastmcp import FastMCP
from nacl.bindings import crypto_aead_xchacha20poly1305_ietf_decrypt

dotenv.load_dotenv()

LOG_LEVEL = os.getenv("LOG_LEVEL", "DEBUG").upper()
REQUIRED_GROUP = "aurum_connected"

MYSQL_HOST = os.getenv("MYSQL_HOST", "localhost")
MYSQL_USER = os.getenv("MYSQL_USER", "mole")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "awoawo")

SALT_DAEMON_URL = os.getenv("SALT_DAEMON_URL", "http://127.0.0.1:8765/salt")
SALT_DAEMON_TOKEN = os.getenv("SALT_DAEMON_TOKEN", "").strip()
_cached_salt: str | None = None

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.DEBUG),
    format="[%(asctime)s] %(levelname)-8s %(name)s:%(lineno)d | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stderr,
)
logger = logging.getLogger("nextcloud_mcp")


def _get_master_salt() -> str:
    global _cached_salt
    if _cached_salt is not None:
        return _cached_salt
    r = requests.get(
        SALT_DAEMON_URL,
        headers={"Authorization": f"Bearer {SALT_DAEMON_TOKEN}"},
        timeout=5,
    )
    r.raise_for_status()
    salt = r.json().get("salt", "")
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


class TokenAuthManager:
    def __init__(self):
        self.auth_api_url = os.getenv("SSH_AUTH_API_URL", "http://localhost/ssh_auth.php")
        self.api_key = os.getenv("SSH_AUTH_API_KEY", "")
        if not self.auth_api_url or not self.api_key:
            raise ValueError("Missing SSH_AUTH_API_URL or SSH_AUTH_API_KEY")

    def parse_auth_string(self, auth_string: str) -> tuple[str, str]:
        if "@" not in auth_string:
            raise ValueError("Auth string must be username@token")
        u, t = auth_string.split("@", 1)
        return u.strip(), t.strip()

    def validate_and_resolve(self, auth_string: str) -> tuple[str, int]:
        username, token = self.parse_auth_string(auth_string)
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        r = requests.post(
            self.auth_api_url,
            headers=headers,
            json={"action": "validate", "username": username, "token": token},
            timeout=10,
        )
        if r.status_code != 200 or not r.json().get("valid"):
            raise PermissionError("Authentication failed")
        data = r.json()

        r2 = requests.post(
            self.auth_api_url,
            headers=headers,
            json={
                "action": "check_group",
                "username": username,
                "token": token,
                "groups": [REQUIRED_GROUP],
            },
            timeout=10,
        )
        if r2.status_code != 200 or not r2.json().get("match"):
            raise PermissionError(f"Access denied: Requires '{REQUIRED_GROUP}' group")

        if data.get("user_id") is not None:
            return username.lower(), int(data["user_id"])

        conn = _get_db()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM users WHERE LOWER(name) = %s LIMIT 1", (username.lower(),))
                row = cur.fetchone()
                if not row:
                    raise ValueError(f"Could not resolve user_id for '{username}'")
                return username.lower(), int(row["id"])
        finally:
            conn.close()


def _get_db():
    return pymysql.connect(
        host=MYSQL_HOST,
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        database=MYSQL_DATABASE,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


def _get_user_nc_creds(user_id: int) -> Dict[str, str]:
    conn = _get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT nextcloud_url, nc_username, app_password, default_folder
                FROM user_nextcloud_auths
                WHERE user_id = %s
                LIMIT 1
                """,
                (user_id,),
            )
            row = cur.fetchone()
    finally:
        conn.close()

    if not row or not row.get("app_password"):
        raise PermissionError(
            "No Nextcloud credentials configured for your account. "
            "Please save your Nextcloud app password on the Nextcloud Auth web page."
        )
    return {
        "base_url": row["nextcloud_url"].rstrip("/"),
        "username": row["nc_username"].strip(),
        "password": salt_decrypt(row["app_password"].strip()),
        "default_folder": "/" + (row.get("default_folder") or "/Aurum").strip("/"),
    }


def _dav_url(creds: Dict[str, str], remote_path: str) -> str:
    clean = "/" + remote_path.lstrip("/")
    encoded = urllib.parse.quote(clean, safe="/")
    user_enc = urllib.parse.quote(creds["username"], safe="")
    return f"{creds['base_url']}/remote.php/dav/files/{user_enc}{encoded}"


async def _ensure_folder(client: httpx.AsyncClient, creds: Dict[str, str], folder: str) -> None:
    parts = [p for p in folder.strip("/").split("/") if p]
    cur = ""
    for part in parts:
        cur += f"/{part}"
        url = _dav_url(creds, cur)
        r = await client.request("MKCOL", url, auth=(creds["username"], creds["password"]))
        if r.status_code not in (201, 405):
            r.raise_for_status()


try:
    auth_manager = TokenAuthManager()
except ValueError as e:
    logger.critical("Auth manager init failed: %s", e)
    sys.exit(1)

mcp = FastMCP("Nextcloud Per-User WebDAV MCP")


@mcp.tool()
async def save_url_to_nextcloud(
    auth_string: str,
    url: str,
    filename: str = "",
    folder: str = "",
) -> Dict[str, Any]:
    """Download a file from a URL and upload it to the authenticated user's own Nextcloud."""
    try:
        username, user_id = auth_manager.validate_and_resolve(auth_string)
        creds = _get_user_nc_creds(user_id)
        target_folder = "/" + (folder or creds["default_folder"]).strip("/")
        fname = (filename or Path(urllib.parse.urlparse(url).path).name or "download.bin").strip()
        remote_path = f"{target_folder}/{fname}"

        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
            dl = await client.get(url)
            dl.raise_for_status()
            await _ensure_folder(client, creds, target_folder)
            put = await client.put(
                _dav_url(creds, remote_path),
                content=dl.content,
                auth=(creds["username"], creds["password"]),
            )
            put.raise_for_status()

        return {
            "success": True,
            "username": username,
            "remote_path": remote_path,
            "bytes": len(dl.content),
        }
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@mcp.tool()
async def save_file_to_nextcloud(
    auth_string: str,
    local_path: str,
    remote_filename: str = "",
    folder: str = "",
) -> Dict[str, Any]:
    """Upload a local file to the authenticated user's own Nextcloud."""
    try:
        username, user_id = auth_manager.validate_and_resolve(auth_string)
        creds = _get_user_nc_creds(user_id)
        src = Path(local_path)
        if not src.is_file():
            return {"success": False, "error": f"Local file not found: {local_path}"}

        target_folder = "/" + (folder or creds["default_folder"]).strip("/")
        fname = (remote_filename or src.name).strip()
        remote_path = f"{target_folder}/{fname}"
        data = src.read_bytes()

        async with httpx.AsyncClient(timeout=60.0) as client:
            await _ensure_folder(client, creds, target_folder)
            put = await client.put(
                _dav_url(creds, remote_path),
                content=data,
                auth=(creds["username"], creds["password"]),
            )
            put.raise_for_status()

        return {
            "success": True,
            "username": username,
            "remote_path": remote_path,
            "bytes": len(data),
        }
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@mcp.tool()
async def nextcloud_list(auth_string: str, folder: str = "") -> Dict[str, Any]:
    """List files and folders inside the authenticated user's own Nextcloud directory."""
    try:
        username, user_id = auth_manager.validate_and_resolve(auth_string)
        creds = _get_user_nc_creds(user_id)
        target_folder = "/" + (folder or creds["default_folder"]).strip("/")

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.request(
                "PROPFIND",
                _dav_url(creds, target_folder),
                headers={"Depth": "1"},
                auth=(creds["username"], creds["password"]),
            )
            resp.raise_for_status()

        root = ET.fromstring(resp.text)
        ns = {"d": "DAV:"}
        items: List[Dict[str, Any]] = []
        for el in root.findall("d:response", ns):
            href = urllib.parse.unquote(el.findtext("d:href", default="", namespaces=ns))
            name = href.rstrip("/").split("/")[-1]
            is_dir = el.find(".//d:collection", ns) is not None
            size = el.findtext(".//d:getcontentlength", default="", namespaces=ns)
            items.append({"name": name, "is_dir": is_dir, "size": int(size) if size.isdigit() else None})

        return {"success": True, "username": username, "folder": target_folder, "items": items[1:]}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@mcp.tool()
async def nextcloud_read_text(auth_string: str, remote_path: str, max_chars: int = 8000) -> Dict[str, Any]:
    """Read a text/markdown/json/csv file from the authenticated user's own Nextcloud."""
    try:
        username, user_id = auth_manager.validate_and_resolve(auth_string)
        creds = _get_user_nc_creds(user_id)
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(
                _dav_url(creds, remote_path),
                auth=(creds["username"], creds["password"]),
            )
            resp.raise_for_status()
        return {
            "success": True,
            "username": username,
            "remote_path": remote_path,
            "content": resp.text[:max_chars],
        }
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@mcp.tool()
async def nextcloud_delete(auth_string: str, remote_path: str) -> Dict[str, Any]:
    """Delete a file or folder inside the authenticated user's own Nextcloud."""
    try:
        username, user_id = auth_manager.validate_and_resolve(auth_string)
        creds = _get_user_nc_creds(user_id)
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.delete(
                _dav_url(creds, remote_path),
                auth=(creds["username"], creds["password"]),
            )
            resp.raise_for_status()
        return {"success": True, "username": username, "deleted": remote_path}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


async def main():
    logger.info("Starting Nextcloud Per-User WebDAV MCP v%s...", __version__)
    await mcp.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
