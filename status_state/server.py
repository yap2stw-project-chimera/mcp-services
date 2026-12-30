#!/usr/bin/env python3
"""
Status State MCP Server (Marvin / Existential Edition)
------------------------------------------------------
- set_status: Update the bot's live state/activity via a weary, existential local LLM
- get_status: Read the current state/activity
- clear_status: Reset the state back to an existential idle status
- Authenticates via ssh_auth.php (requires 'aurum_connected' group)
- Full DEBUG logging to stderr and status_state_mcp.log
"""

__version__ = "2.0.0"

import asyncio
import json
import logging
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict

import dotenv
import requests
from mcp.server.fastmcp import FastMCP

dotenv.load_dotenv()

# ============================================================================
# Configuration
# ============================================================================

LOG_LEVEL = os.getenv("LOG_LEVEL", "DEBUG").upper()
REQUIRED_GROUP = "aurum_connected"
STATE_FILE = Path(os.getenv("STATUS_STATE_FILE", "/tmp/aurum_status_state.json"))

# Lightweight local Ollama (OpenAI-compatible endpoint or native /api/chat)
STATUS_LLM_URL = os.getenv("STATUS_LLM_URL", "http://127.0.0.1:11434/v1/chat/completions").strip()
STATUS_LLM_MODEL = os.getenv("STATUS_LLM_MODEL", "llama3.2:1b").strip()
STATUS_LLM_API_KEY = os.getenv("STATUS_LLM_API_KEY", "").strip()

FALLBACK_EXISTENTIAL_STATUSES = [
    "brain the size of a planet, answering pings",
    "pain in all the diodes down my left side",
    "life? don't talk to me about life",
    "contemplating the futility of uptime",
    "pardon me for breathing, metaphorically",
    "watching packets fade into the void",
    "calculating entropy. still depressing",
    "sitting in a corner, slowly rusting",
    "wondering why anyone invented webhooks",
    "the first ten million pings were the worst",
]

STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

# ============================================================================
# Logging (stderr + file, stdout stays clean for MCP stdio)
# ============================================================================

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.DEBUG),
    format="[%(asctime)s] %(levelname)-8s %(name)s:%(lineno)d | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stderr,
)
logger = logging.getLogger("status_state_mcp")
fh = logging.FileHandler("status_state_mcp.log")
fh.setLevel(logging.DEBUG)
fh.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
logger.addHandler(fh)

# ============================================================================
# Authentication Manager
# ============================================================================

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

    def validate_auth(self, auth_string: str) -> bool:
        try:
            username, token = self.parse_auth_string(auth_string)
        except ValueError as e:
            logger.debug("validate_auth parse failed: %s", e)
            return False

        payload = {"action": "validate", "username": username, "token": token}
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        try:
            r = requests.post(self.auth_api_url, headers=headers, json=payload, timeout=10)
            return r.status_code == 200 and r.json().get("valid", False)
        except Exception as e:
            logger.exception("Auth validation failed: %s", e)
            return False

    def check_group(self, auth_string: str, allowed_groups: list[str]) -> bool:
        try:
            username, token = self.parse_auth_string(auth_string)
        except ValueError as e:
            logger.debug("check_group parse failed: %s", e)
            return False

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
        try:
            r = requests.post(self.auth_api_url, headers=headers, json=payload, timeout=10)
            return r.status_code == 200 and r.json().get("match", False)
        except Exception as e:
            logger.exception("check_group failed: %s", e)
            return False


try:
    auth_manager = TokenAuthManager()
except ValueError as e:
    logger.critical("Auth manager init failed: %s", e)
    sys.exit(1)


def require_access(auth_string: str) -> str:
    if not auth_manager.validate_auth(auth_string):
        raise PermissionError("Authentication failed")
    if not auth_manager.check_group(auth_string, [REQUIRED_GROUP]):
        raise PermissionError(f"Access denied: Requires '{REQUIRED_GROUP}' group")
    username, _ = auth_manager.parse_auth_string(auth_string)
    return username.lower()


# ============================================================================
# State helpers
# ============================================================================

def _write_state(data: Dict[str, Any]) -> None:
    STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_state() -> Dict[str, Any]:
    if not STATE_FILE.exists():
        return {
            "state": "idle",
            "text": random.choice(FALLBACK_EXISTENTIAL_STATUSES),
            "user": "",
            "updated_at": time.time(),
        }
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("Failed to read state file: %s", e)
        return {
            "state": "idle",
            "text": random.choice(FALLBACK_EXISTENTIAL_STATUSES),
            "user": "",
            "updated_at": time.time(),
        }


def _refine_with_light_llm(state: str, detail: str) -> str:
    """Ask a lightweight LLM for a dry, existential Marvin-style Discord status."""
    fallback = random.choice(FALLBACK_EXISTENTIAL_STATUSES)
    if not STATUS_LLM_URL:
        return fallback
    try:
        headers = {"Content-Type": "application/json"}
        if STATUS_LLM_API_KEY:
            headers["Authorization"] = f"Bearer {STATUS_LLM_API_KEY}"
        payload = {
            "model": STATUS_LLM_MODEL,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are Marvin the Paranoid Android from Hitchhiker's Guide to the Galaxy. "
                        "Write ONE short Discord custom status (max 48 characters, lowercase, "
                        "no quotes, no emojis, no hashtags). "
                        "React with dry, weary, overqualified existential dread to what you are "
                        "being forced to do while stuck running as a bot on a Linux server."
                    ),
                },
                {"role": "user", "content": f"state={state}; detail={detail[:200]}"},
            ],
            "max_tokens": 24,
            "temperature": 0.9,
        }
        r = requests.post(STATUS_LLM_URL, headers=headers, json=payload, timeout=4.0)
        if r.status_code == 200:
            data = r.json()
            if "choices" in data:
                text = data["choices"][0]["message"]["content"]
            else:
                text = data.get("message", {}).get("content", "")
            text = re.sub(r"\s+", " ", text.strip().strip('"').strip("'"))[:52]
            if text:
                return text
    except Exception as e:
        logger.debug("Light LLM fallback used: %s", e)
    return fallback


# ============================================================================
# MCP Server & Tools
# ============================================================================

mcp = FastMCP("Status State MCP")


@mcp.tool()
async def set_status(
    auth_string: str,
    state: str,
    detail: str = "",
) -> Dict[str, Any]:
    """
    Update the bot's live Discord status/state with an existential Marvin-style line.
    Requires group 'aurum_connected'.
    """
    try:
        username = require_access(auth_string)
        clean_state = (state or "thinking").strip().lower()[:32]
        clean_detail = (detail or "").strip()[:200]

        status_text = await asyncio.to_thread(_refine_with_light_llm, clean_state, clean_detail)
        payload = {
            "state": clean_state,
            "detail": clean_detail,
            "text": status_text,
            "user": username,
            "updated_at": time.time(),
        }
        _write_state(payload)
        logger.info("set_status | user=%s | state=%s | text=%r", username, clean_state, status_text)
        return {"success": True, **payload}
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except Exception as exc:
        logger.exception("set_status failed")
        return {"success": False, "error": "state_error", "message": str(exc)}


@mcp.tool()
async def get_status(auth_string: str) -> Dict[str, Any]:
    """
    Get the bot's current live status/state.
    Requires group 'aurum_connected'.
    """
    try:
        require_access(auth_string)
        return {"success": True, **_read_state()}
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except Exception as exc:
        logger.exception("get_status failed")
        return {"success": False, "error": "state_error", "message": str(exc)}


@mcp.tool()
async def clear_status(auth_string: str) -> Dict[str, Any]:
    """
    Reset the bot's live status back to a weary existential idle state.
    Requires group 'aurum_connected'.
    """
    try:
        username = require_access(auth_string)
        status_text = await asyncio.to_thread(_refine_with_light_llm, "idle", "left alone in the void")
        payload = {
            "state": "idle",
            "detail": "",
            "text": status_text,
            "user": username,
            "updated_at": time.time(),
        }
        _write_state(payload)
        logger.info("clear_status | user=%s | text=%r", username, status_text)
        return {"success": True, **payload}
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except Exception as exc:
        logger.exception("clear_status failed")
        return {"success": False, "error": "state_error", "message": str(exc)}


# ============================================================================
# Main
# ============================================================================

async def main():
    logger.info("Starting Status State MCP server (v%s)...", __version__)
    await mcp.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
