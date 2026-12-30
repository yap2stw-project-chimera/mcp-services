#!/usr/bin/env python3
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Optional

import pymysql
import requests
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

load_dotenv(os.getenv("ENV_FILE", "/home/sophia/discord/.env"))
mcp = FastMCP("temple_mcp")

SSH_AUTH_API_URL = os.getenv("SSH_AUTH_API_URL", "").rstrip("/")
SSH_AUTH_API_KEY = os.getenv("SSH_AUTH_API_KEY", "")
WIKI_API = "https://en.wikipedia.org/w/api.php"
WIKI_UA = os.getenv("WIKI_USER_AGENT", "ProjectChimeraTempleBot/1.0 (https://www.awoawo.org)")
EAGLE_API_URL = os.getenv("EAGLE_API_URL", "http://127.0.0.1:5500").rstrip("/")
EAGLE_API_KEY = os.getenv("EAGLE_API_KEY", "")
NEXTCLOUD_URL = os.getenv("NEXTCLOUD_URL", "").rstrip("/")
NEXTCLOUD_USER = os.getenv("NEXTCLOUD_USER", "")
NEXTCLOUD_APP_PASSWORD = os.getenv("NEXTCLOUD_APP_PASSWORD", "")
BANNER_OUTPUT_DIR = Path(os.getenv("BANNER_OUTPUT_DIR", "/var/www/html/wordpress/ch_sys/temples/banners"))
IMAGE_GEN_SCRIPT = Path(os.getenv("IMAGE_GEN_SCRIPT", "/home/sophia/mcp-servers/image_gen/server.py"))


REQUIRED_GROUP = "aurum_connected"


class TokenAuthManager:
    def __init__(self):
        self.auth_api_url = os.getenv("SSH_AUTH_API_URL", "http://localhost/ssh_auth.php")
        self.api_key = os.getenv("SSH_AUTH_API_KEY", "")
        if not self.auth_api_url or not self.api_key:
            raise ValueError("Missing SSH_AUTH_API_URL or SSH_AUTH_API_KEY")

    def parse_auth_string(self, auth_string: str) -> tuple[str, str]:
        if "@" not in auth_string:
            raise ValueError("Auth string must be username@token")
        username, token = auth_string.split("@", 1)
        return username.strip(), token.strip()

    def validate_auth(self, auth_string: str) -> Optional[dict]:
        username, token = self.parse_auth_string(auth_string)
        payload = {"action": "validate", "username": username, "token": token}
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        r = requests.post(self.auth_api_url, headers=headers, json=payload, timeout=10)
        if r.status_code == 200:
            data = r.json()
            if data.get("valid", False):
                return data
        return None

    def check_group(self, auth_string: str, allowed_groups: list[str]) -> bool:
        username, token = self.parse_auth_string(auth_string)
        payload = {
            "action": "check_group",
            "username": username,
            "token": token,
            "groups": allowed_groups,
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        r = requests.post(self.auth_api_url, headers=headers, json=payload, timeout=10)
        return r.status_code == 200 and r.json().get("match", False)


auth_manager = TokenAuthManager()


def authenticate_and_get_user(auth_string: str) -> dict:
    auth_data = auth_manager.validate_auth(auth_string)
    if not auth_data:
        raise PermissionError("Authentication failed")
    if not auth_manager.check_group(auth_string, [REQUIRED_GROUP]):
        raise PermissionError(f"Access denied: Requires '{REQUIRED_GROUP}' group")

    username, _ = auth_manager.parse_auth_string(auth_string)
    username = username.lower()
    user_id = auth_data.get("user_id")
    discord_id = auth_data.get("discord_id")

    if user_id is None or discord_id is None:
        with get_db() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, discord_id FROM users WHERE LOWER(name) = %s LIMIT 1", (username,))
            row = cur.fetchone()
            if row:
                user_id = user_id or row.get("id")
                discord_id = discord_id or row.get("discord_id")

    return {
        "username": username,
        "user_id": int(user_id) if user_id is not None else 0,
        "discord_id": int(discord_id) if discord_id is not None else 0,
    }

def get_db():
    return pymysql.connect(
        host=os.getenv("DB_HOST", "127.0.0.1"),
        port=int(os.getenv("DB_PORT", "3306")),
        user=os.getenv("DB_USER", "sophia"),
        password=os.getenv("DB_PASSWORD", ""),
        database=os.getenv("DB_NAME", "awoawo"),
        charset="utf8mb4",
        autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )


def slugify(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")


def lookup_wikipedia(query: str) -> dict:
    params = {
        "action": "query", "format": "json", "redirects": 1,
        "prop": "extracts|info", "exintro": 1, "explaintext": 1,
        "inprop": "url", "titles": query.strip(),
    }
    r = requests.get(WIKI_API, params=params, headers={"User-Agent": WIKI_UA}, timeout=15)
    r.raise_for_status()
    page = next(iter(r.json().get("query", {}).get("pages", {}).values()), {})
    if not page or "missing" in page:
        raise ValueError(f"No English Wikipedia article found for '{query}'.")
    title = page["title"]
    return {
        "god_name": title,
        "god_slug": slugify(title),
        "wikipedia_url": page.get("fullurl", f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"),
        "summary": (page.get("extract") or "").strip()[:1200],
    }


def generate_banner(god_name: str, god_slug: str, summary: str, creator_label: str = "temple") -> Optional[str]:
    """Generate a single 16:9 clean banner using the existing image_gen/server.py module."""
    if not IMAGE_GEN_SCRIPT.exists():
        return None
    import importlib.util
    spec = importlib.util.spec_from_file_location("existing_image_gen", str(IMAGE_GEN_SCRIPT))
    if not spec or not spec.loader:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    BANNER_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    result = mod.generate_image(
        prompt=f"Sacred atmospheric temple banner of {god_name}. {summary[:200]}",
        user=creator_label,
        description=f"temple-{god_slug}",
        aspect_ratio="16:9",
        skip_watermark=True,
    )
    m = re.search(r"\[IMAGE:([^\]]+)\]", str(result))
    if not m:
        return None
    src_path = Path(m.group(1))
    if not src_path.exists():
        return None
    out_path = BANNER_OUTPUT_DIR / f"{god_slug}.png"
    shutil.copy2(src_path, out_path)
    return str(out_path)


def eagle_create_and_assign_roles(creator_discord_id: int, slug: str) -> tuple[str, str]:
    admin_role, devotee_role = f"awo_{slug}_admin", f"awo_{slug}_devotee"
    headers = {"X-API-Key": EAGLE_API_KEY, "Content-Type": "application/json"}
    for role in (admin_role, devotee_role):
        requests.post(f"{EAGLE_API_URL}/api/add_roles/{creator_discord_id}/{role}", headers=headers, timeout=15)
    requests.post(f"{EAGLE_API_URL}/api/del_roles/{creator_discord_id}/{devotee_role}", headers=headers, timeout=15)
    return admin_role, devotee_role


def nextcloud_setup_temple_folder(slug: str, admin_role: str, devotee_role: str) -> Optional[str]:
    if not (NEXTCLOUD_URL and NEXTCLOUD_USER and NEXTCLOUD_APP_PASSWORD):
        return None
    nc_path = f"/Temples/{slug}"
    auth = (NEXTCLOUD_USER, NEXTCLOUD_APP_PASSWORD)
    requests.request("MKCOL", f"{NEXTCLOUD_URL}/remote.php/dav/files/{NEXTCLOUD_USER}/Temples", auth=auth, timeout=15)
    requests.request("MKCOL", f"{NEXTCLOUD_URL}/remote.php/dav/files/{NEXTCLOUD_USER}{nc_path}", auth=auth, timeout=15)
    ocs_url = f"{NEXTCLOUD_URL}/ocs/v2.php/apps/files_sharing/api/v1/shares"
    headers = {"OCS-APIRequest": "true", "Accept": "application/json"}
    for group_name, perms in ((admin_role, 15), (devotee_role, 1)):
        requests.post(ocs_url, auth=auth, headers=headers,
                      data={"path": nc_path, "shareType": 1, "shareWith": group_name, "permissions": perms}, timeout=15)
    return nc_path


@mcp.tool()
def create_temple(god_query: str, auth_string: str, discord_thread_id: Optional[int] = None) -> dict:
    user = authenticate_and_get_user(auth_string)
    creator_discord_id = int(user["discord_id"])
    creator_label = str(user["username"])
    wiki = lookup_wikipedia(god_query)
    slug = wiki["god_slug"]
    with get_db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM temples WHERE god_slug = %s LIMIT 1", (slug,))
        if existing := cur.fetchone():
            return {"status": "exists", "temple": existing}
    banner_path = None
    try:
        banner_path = generate_banner(wiki["god_name"], slug, wiki["summary"], creator_label)
    except Exception:
        pass
    admin_role, devotee_role = eagle_create_and_assign_roles(creator_discord_id, slug)
    nc_path = None
    try:
        nc_path = nextcloud_setup_temple_folder(slug, admin_role, devotee_role)
    except Exception:
        pass
    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO temples (god_name, god_slug, wikipedia_url, summary, banner_image_path,
               discord_thread_id, admin_role_name, devotee_role_name, nextcloud_path, created_by_discord_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (wiki["god_name"], slug, wiki["wikipedia_url"], wiki["summary"], banner_path,
             discord_thread_id, admin_role, devotee_role, nc_path, creator_discord_id),
        )
        temple_id = cur.lastrowid
    return {"status": "created", "temple_id": temple_id, "god_name": wiki["god_name"],
            "god_slug": slug, "admin_role": admin_role, "devotee_role": devotee_role,
            "banner_image_path": banner_path, "nextcloud_path": nc_path,
            "created_by_discord_id": creator_discord_id}


@mcp.tool()
def get_temple(god_query: str, auth_string: str) -> dict:
    authenticate_and_get_user(auth_string)
    wiki = lookup_wikipedia(god_query)
    with get_db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM temples WHERE god_slug = %s LIMIT 1", (wiki["god_slug"],))
        row = cur.fetchone()
    return {"wiki": wiki, "temple": row}


if __name__ == "__main__":
    mcp.run()
