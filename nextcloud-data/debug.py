#!/usr/bin/env python3
"""
Full diagnostic for nextcloud-data MCP + salt_deamon + MariaDB + Nextcloud WebDAV.
Run from /home/sophia/mcp-servers/nextcloud-data/:
    python3 debug_nc.py
"""
import base64
import hashlib
import hmac
import os
import sys
import urllib.parse
from pathlib import Path

import dotenv
import httpx
import pymysql
import requests
from nacl.bindings import crypto_aead_xchacha20poly1305_ietf_decrypt

dotenv.load_dotenv(Path(__file__).resolve().parent / ".env")

MYSQL_HOST = os.getenv("MYSQL_HOST", "localhost")
MYSQL_USER = os.getenv("MYSQL_USER", "mole")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "awoawo")

SALT_DAEMON_URL = os.getenv("SALT_DAEMON_URL", "http://127.0.0.1:8765/salt")
SALT_DAEMON_TOKEN = os.getenv("SALT_DAEMON_TOKEN", "").strip()


def mask(s: str, show: int = 4) -> str:
    if not s:
        return "<EMPTY>"
    if len(s) <= show * 2:
        return "*" * len(s)
    return f"{s[:show]}...{s[-show:]} (len={len(s)})"


def hkdf_sha256(ikm: bytes, info: bytes, length: int = 32) -> bytes:
    prk = hmac.new(b"\x00" * 32, ikm, hashlib.sha256).digest()
    okm = b""
    t = b""
    counter = 1
    while len(okm) < length:
        t = hmac.new(prk, t + info + bytes([counter]), hashlib.sha256).digest()
        okm += t
        counter += 1
    return okm[:length]


def salt_decrypt(stored: str, master_salt: str) -> str:
    if not stored or not stored.startswith("v1:"):
        return stored
    raw = base64.b64decode(stored[3:])
    nonce = raw[:24]
    cipher = raw[24:]
    key = hkdf_sha256(master_salt.encode("utf-8"), b"awoawo-encrypt-v1", 32)
    plain = crypto_aead_xchacha20poly1305_ietf_decrypt(cipher, None, nonce, key)
    return plain.decode("utf-8")


print("=== 1. ENV CHECK ===")
print(f"MYSQL_HOST        : {MYSQL_HOST}")
print(f"MYSQL_USER        : {MYSQL_USER}")
print(f"MYSQL_DATABASE    : {MYSQL_DATABASE}")
print(f"SALT_DAEMON_URL   : {SALT_DAEMON_URL}")
print(f"SALT_DAEMON_TOKEN : {mask(SALT_DAEMON_TOKEN)}")

print("\n=== 2. SALT DAEMON CHECK ===")
master_salt = ""
try:
    r = requests.get(
        SALT_DAEMON_URL,
        headers={"Authorization": f"Bearer {SALT_DAEMON_TOKEN}"},
        timeout=5,
    )
    print(f"HTTP {r.status_code}")
    if r.status_code != 200:
        print(f"BODY: {r.text}")
        sys.exit(1)
    master_salt = r.json().get("salt", "")
    print(f"Master salt       : {mask(master_salt)}")
except Exception as e:
    print(f"FAIL: {e}")
    sys.exit(1)

print("\n=== 3. MARIADB `user_nextcloud_auths` CHECK ===")
try:
    conn = pymysql.connect(
        host=MYSQL_HOST,
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        database=MYSQL_DATABASE,
        cursorclass=pymysql.cursors.DictCursor,
    )
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT a.user_id, u.name AS app_username, a.nextcloud_url,
                   a.nc_username, a.app_password, a.default_folder
            FROM user_nextcloud_auths a
            LEFT JOIN users u ON u.id = a.user_id
            """
        )
        rows = cur.fetchall()
    conn.close()
except Exception as e:
    print(f"DB FAIL: {e}")
    sys.exit(1)

if not rows:
    print("No rows found in user_nextcloud_auths!")
    sys.exit(1)

print(f"Found {len(rows)} row(s).")

for row in rows:
    print("\n--- Row ---")
    raw_pw = (row.get("app_password") or "").strip()
    nc_user = (row.get("nc_username") or "").strip()
    app_user = (row.get("app_username") or "").strip()
    base_url = (row.get("nextcloud_url") or "").rstrip("/")
    folder = "/" + (row.get("default_folder") or "/Aurum").strip("/")

    print(f"user_id           : {row['user_id']} (users.name = {app_user!r})")
    print(f"nextcloud_url     : {base_url}")
    print(f"nc_username       : {nc_user!r}")
    print(f"default_folder    : {folder!r}")
    print(f"raw app_password  : starts_with_v1={raw_pw.startswith('v1:')} | {mask(raw_pw, 6)}")

    try:
        dec_pw = salt_decrypt(raw_pw, master_salt)
        print(f"decrypted pw      : {mask(dec_pw, 4)}")
        if dec_pw.startswith("v1:"):
            print("WARN: Still starts with v1: after decrypt!")
    except Exception as e:
        print(f"DECRYPT FAIL      : {e}")
        continue

    print("\n=== 4. NEXTCLOUD WEBDAV AUTH TEST ===")
    user_enc = urllib.parse.quote(nc_user, safe="")
    dav_root = f"{base_url}/remote.php/dav/files/{user_enc}/"
    dav_folder = f"{base_url}/remote.php/dav/files/{user_enc}{urllib.parse.quote(folder, safe='/')}"

    # Test 4a: PROPFIND with nc_username as Basic Auth user
    with httpx.Client(timeout=15.0) as client:
        r1 = client.request("PROPFIND", dav_root, headers={"Depth": "0"}, auth=(nc_user, dec_pw))
        print(f"[A] PROPFIND {dav_root} as {nc_user!r} -> HTTP {r1.status_code}")
        if r1.status_code == 401:
            print(f"    Response snippet: {r1.text[:300].strip()}")

        # Test 4b: If nc_username != app_username, try app_username as Basic Auth user
        if app_user and app_user.lower() != nc_user.lower():
            r2 = client.request("PROPFIND", dav_root, headers={"Depth": "0"}, auth=(app_user, dec_pw))
            print(f"[B] PROPFIND {dav_root} as {app_user!r} -> HTTP {r2.status_code}")

        # Test 4c: MKCOL on default_folder
        r3 = client.request("MKCOL", dav_folder, auth=(nc_user, dec_pw))
        print(f"[C] MKCOL    {dav_folder} as {nc_user!r} -> HTTP {r3.status_code}")
        if r3.status_code not in (201, 405):
            print(f"    Response snippet: {r3.text[:300].strip()}")
