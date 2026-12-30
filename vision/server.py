#!/usr/bin/env python3
"""
Local Vision MCP Server (Ollama Edition - Debug + Auth)
-------------------------------------------------------
- Uses local Ollama vision model (default: qwen2.5vl:3b, CPU-friendly)
- Authenticates via ssh_auth.php
- Only 'aurum_connected' group can analyze images
- Reads images saved in IMAGE_UPLOAD_DIR by aurum.py (or downloads a URL)
- Full DEBUG logging to stderr and vision_mcp.log (stdout stays clean for stdio)
"""

__version__ = "1.0.0"

import asyncio
import base64
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict

import dotenv
import httpx
import requests
from mcp.server.fastmcp import FastMCP

dotenv.load_dotenv()

# ============================================================================
# Configuration
# ============================================================================

LOG_LEVEL = os.getenv("LOG_LEVEL", "DEBUG").upper()
IMAGE_UPLOAD_DIR = Path(os.getenv("IMAGE_UPLOAD_DIR", "/home/sophia/uploaded_images")).resolve()
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/generate")
OLLAMA_MODEL = os.getenv("OLLAMA_VISION_MODEL", "qwen2.5vl:3b")
REQUIRED_GROUP = "aurum_connected"

IMAGE_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# ============================================================================
# Logging (stderr + file, stdout stays clean for MCP stdio)
# ============================================================================

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.DEBUG),
    format="[%(asctime)s] %(levelname)-8s %(name)s:%(lineno)d | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stderr,
)
logger = logging.getLogger("vision_mcp")
fh = logging.FileHandler(Path(__file__).resolve().parent / "vision_mcp.log")
fh.setLevel(logging.DEBUG)
fh.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
logger.addHandler(fh)

logger.debug(
    "Config loaded | LOG_LEVEL=%s | IMAGE_UPLOAD_DIR=%s | OLLAMA_MODEL=%s | REQUIRED_GROUP=%s | SSH_AUTH_API_URL=%s",
    LOG_LEVEL,
    IMAGE_UPLOAD_DIR,
    OLLAMA_MODEL,
    REQUIRED_GROUP,
    os.getenv("SSH_AUTH_API_URL", "http://localhost/ssh_auth.php"),
)

# ============================================================================
# Authentication Manager (mirrors image_gen/server.py)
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

    def _mask_token(self, token: str) -> str:
        if len(token) <= 6:
            return "***"
        return f"{token[:3]}...{token[-3:]}"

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
        logger.debug("validate_auth -> username=%s token=%s url=%s", username, self._mask_token(token), self.auth_api_url)
        try:
            r = requests.post(self.auth_api_url, headers=headers, json=payload, timeout=10)
            logger.debug("validate_auth <- HTTP %s body=%s", r.status_code, r.text[:300])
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
        logger.debug("check_group -> username=%s groups=%s", username, allowed_groups)
        try:
            r = requests.post(self.auth_api_url, headers=headers, json=payload, timeout=10)
            logger.debug("check_group <- HTTP %s body=%s", r.status_code, r.text[:300])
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
    logger.debug("Access granted for username=%s", username.lower())
    return username.lower()


# ============================================================================
# Ollama Vision Helper
# ============================================================================

async def _ollama_analyze(image_bytes: bytes, prompt: str) -> str:
    b64 = base64.b64encode(image_bytes).decode("utf-8")
    payload = {
        "model": OLLAMA_MODEL,
        "prompt": prompt,
        "images": [b64],
        "stream": False,
    }
    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(OLLAMA_URL, json=payload)
        resp.raise_for_status()
        data = resp.json()
        return (data.get("response") or "").strip()


# ============================================================================
# MCP Server & Tools
# ============================================================================

mcp = FastMCP("Local Vision Analyzer")


@mcp.tool()
async def analyze_image(
    auth_string: str,
    image_path: str,
    prompt: str = "Describe this image clearly and concisely, including any visible text.",
) -> Dict[str, Any]:
    """
    Analyze a local image saved inside the uploaded_images directory using local Ollama vision.
    Requires group 'aurum_connected'.
    """
    t0 = time.monotonic()
    logger.debug("analyze_image called | path=%r | prompt=%r", image_path, prompt)
    try:
        username = require_access(auth_string)
        target = Path(image_path).resolve()

        if IMAGE_UPLOAD_DIR not in target.parents:
            return {
                "success": False,
                "error": "forbidden_path",
                "message": f"Image path must be inside {IMAGE_UPLOAD_DIR}",
            }
        if not target.is_file():
            return {
                "success": False,
                "error": "file_not_found",
                "message": f"Image not found: {target}",
            }

        image_bytes = target.read_bytes()
        logger.info("Analyzing %s for %s (%d bytes) with %s", target.name, username, len(image_bytes), OLLAMA_MODEL)
        description = await _ollama_analyze(image_bytes, prompt)
        elapsed = time.monotonic() - t0
        logger.info("Analyzed %s in %.2fs (%d chars)", target.name, elapsed, len(description))

        return {
            "success": True,
            "path": str(target),
            "model": OLLAMA_MODEL,
            "description": description,
            "elapsed_seconds": round(elapsed, 2),
        }
    except PermissionError as exc:
        logger.warning("Permission denied: %s", exc)
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except httpx.HTTPError as exc:
        logger.exception("Ollama HTTP request failed")
        return {"success": False, "error": "ollama_http_error", "message": str(exc)}
    except Exception as exc:
        logger.exception("Image analysis failed")
        return {"success": False, "error": "analysis_failed", "message": str(exc)}


@mcp.tool()
async def analyze_image_url(
    auth_string: str,
    image_url: str,
    prompt: str = "Describe this image clearly and concisely, including any visible text.",
) -> Dict[str, Any]:
    """
    Download an image from a URL and analyze it using local Ollama vision.
    Requires group 'aurum_connected'.
    """
    t0 = time.monotonic()
    logger.debug("analyze_image_url called | url=%r | prompt=%r", image_url, prompt)
    try:
        username = require_access(auth_string)
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            img_resp = await client.get(image_url)
            img_resp.raise_for_status()
            content_type = img_resp.headers.get("content-type", "")
            if not content_type.startswith("image/"):
                return {
                    "success": False,
                    "error": "invalid_content_type",
                    "message": f"Expected image/*, got {content_type}",
                }
            image_bytes = img_resp.content

        logger.info("Analyzing URL image for %s (%d bytes) with %s", username, len(image_bytes), OLLAMA_MODEL)
        description = await _ollama_analyze(image_bytes, prompt)
        elapsed = time.monotonic() - t0
        return {
            "success": True,
            "url": image_url,
            "model": OLLAMA_MODEL,
            "description": description,
            "elapsed_seconds": round(elapsed, 2),
        }
    except PermissionError as exc:
        logger.warning("Permission denied: %s", exc)
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except httpx.HTTPError as exc:
        logger.exception("HTTP error during analyze_image_url")
        return {"success": False, "error": "http_error", "message": str(exc)}
    except Exception as exc:
        logger.exception("analyze_image_url failed")
        return {"success": False, "error": "analysis_failed", "message": str(exc)}


# ============================================================================
# Main
# ============================================================================

async def main():
    logger.info("Starting Local Vision MCP server (v%s)...", __version__)
    await mcp.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
