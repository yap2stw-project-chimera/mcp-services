#!/usr/bin/env python3
"""
Web Browse MCP Server (SearXNG + PyMuPDF Document Extraction)
-------------------------------------------------------------
- google_search / web_search: Search the web via local SearXNG JSON API
- web_get: Fetch an HTML page, PDF, EPUB, MOBI, XPS, CBZ, CBR, FB2, plain text,
           or direct image URL. Extracts readable text and saves embedded/linked
           images locally, returning [IMAGE:/full/path] tags for Discord attachment.
- Authenticates via ssh_auth.php (requires 'aurum_connected' group)
- Full DEBUG logging to stderr and web_browse_mcp.log
"""

__version__ = "2.1.0"

import asyncio
import logging
import os
import sys
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Dict, List

import dotenv
import httpx
import pymupdf
import requests
from bs4 import BeautifulSoup
from mcp.server.fastmcp import FastMCP

dotenv.load_dotenv()

# ============================================================================
# Configuration
# ============================================================================

LOG_LEVEL = os.getenv("LOG_LEVEL", "DEBUG").upper()
IMAGE_OUTPUT_DIR = Path(os.getenv("IMAGE_OUTPUT_DIR", "/home/sophia/generated_images/web_browse"))
REQUIRED_GROUP = "aurum_connected"

SEARXNG_URL = os.getenv("SEARXNG_URL", "http://127.0.0.1:5005/search")

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PYMUPDF_TYPES = {
    "application/pdf": "pdf",
    "application/x-pdf": "pdf",
    "application/epub+zip": "epub",
    "application/x-mobipocket-ebook": "mobi",
    "application/vnd.ms-xpsdocument": "xps",
    "application/oxps": "oxps",
    "application/x-cbz": "cbz",
    "application/x-cbr": "cbr",
    "application/x-fictionbook+xml": "fb2",
}

PYMUPDF_EXTS = (".pdf", ".epub", ".mobi", ".xps", ".oxps", ".cbz", ".cbr", ".fb2")

IMAGE_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# ============================================================================
# Logging (stderr + file, stdout stays clean for MCP stdio)
# ============================================================================

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.DEBUG),
    format="[%(asctime)s] %(levelname)-8s %(name)s:%(lineno)d | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stderr,
)
logger = logging.getLogger("web_browse_mcp")
fh = logging.FileHandler("web_browse_mcp.log")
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
# Helper: Download Images (HTML pages)
# ============================================================================

async def _download_images(
    client: httpx.AsyncClient,
    img_urls: List[str],
    username: str,
    max_images: int = 3,
) -> List[Dict[str, str]]:
    downloaded = []
    seen = set()

    for raw_url in img_urls:
        if len(downloaded) >= max_images:
            break
        if not raw_url or raw_url in seen or raw_url.startswith("data:"):
            continue
        seen.add(raw_url)

        try:
            resp = await client.get(raw_url, timeout=15.0)
            ctype = resp.headers.get("content-type", "").lower()
            if resp.status_code != 200 or not ctype.startswith("image/"):
                continue
            if len(resp.content) < 5000:  # Skip tiny icons / tracking pixels
                continue

            if "png" in ctype:
                ext = ".png"
            elif "webp" in ctype:
                ext = ".webp"
            elif "gif" in ctype:
                ext = ".gif"
            else:
                ext = ".jpg"

            filename = f"{username}_web_{uuid.uuid4().hex[:8]}{ext}"
            filepath = (IMAGE_OUTPUT_DIR / filename).resolve()
            filepath.write_bytes(resp.content)

            downloaded.append({
                "source_url": raw_url,
                "path": str(filepath),
                "discord_tag": f"[IMAGE:{filepath}]",
            })
            logger.info("Downloaded web image %s (%d bytes)", filepath, len(resp.content))
        except Exception as e:
            logger.debug("Skipping image %s: %s", raw_url, e)

    return downloaded


# ============================================================================
# Helper: Detect & Extract Documents via PyMuPDF
# ============================================================================

def _detect_pymupdf_type(url: str, content_type: str) -> str | None:
    ct = content_type.split(";", 1)[0].strip().lower()
    if ct in PYMUPDF_TYPES:
        return PYMUPDF_TYPES[ct]
    path = urllib.parse.urlparse(url).path.lower()
    for ext in PYMUPDF_EXTS:
        if path.endswith(ext):
            return ext.lstrip(".")
    return None


def _extract_document(
    data: bytes,
    filetype: str,
    username: str,
    download_images: bool = True,
    max_images: int = 3,
    max_chars: int = 6000,
) -> Dict[str, Any]:
    """Extract text and embedded images from PDF/EPUB/XPS/etc. bytes via PyMuPDF."""
    doc = pymupdf.open(stream=data, filetype=filetype)
    try:
        title = (doc.metadata or {}).get("title") or ""
        text_parts: List[str] = []
        total_chars = 0

        for page_num, page in enumerate(doc, start=1):
            page_text = page.get_text("text").strip()
            if page_text:
                chunk = f"--- Page {page_num} ---\n{page_text}"
                text_parts.append(chunk)
                total_chars += len(chunk)
                if total_chars >= max_chars:
                    break

        clean_text = "\n\n".join(text_parts)[:max_chars]
        images_info: List[Dict[str, str]] = []
        seen_xrefs = set()

        if download_images and max_images > 0:
            for page in doc:
                if len(images_info) >= max_images:
                    break
                if filetype == "pdf":
                    for img in page.get_images(full=True):
                        if len(images_info) >= max_images:
                            break
                        xref = img[0]
                        if xref in seen_xrefs:
                            continue
                        seen_xrefs.add(xref)
                        try:
                            extracted = doc.extract_image(xref)
                            img_bytes = extracted["image"]
                            if len(img_bytes) < 5000:
                                continue
                            ext = f".{extracted.get('ext', 'png').lower()}"
                            filename = f"{username}_doc_{uuid.uuid4().hex[:8]}{ext}"
                            filepath = (IMAGE_OUTPUT_DIR / filename).resolve()
                            filepath.write_bytes(img_bytes)
                            images_info.append({
                                "source_url": f"embedded:xref:{xref}",
                                "path": str(filepath),
                                "discord_tag": f"[IMAGE:{filepath}]",
                            })
                        except Exception as e:
                            logger.debug("Skipping PDF image xref=%s: %s", xref, e)
                else:
                    for block in page.get_text("dict").get("blocks", []):
                        if len(images_info) >= max_images:
                            break
                        if block.get("type") != 1:
                            continue
                        img_bytes = block.get("image")
                        if not img_bytes or len(img_bytes) < 5000:
                            continue
                        ext = f".{block.get('ext', 'png').lower()}"
                        filename = f"{username}_doc_{uuid.uuid4().hex[:8]}{ext}"
                        filepath = (IMAGE_OUTPUT_DIR / filename).resolve()
                        filepath.write_bytes(img_bytes)
                        images_info.append({
                            "source_url": f"embedded:{filetype}:p{page.number + 1}",
                            "path": str(filepath),
                            "discord_tag": f"[IMAGE:{filepath}]",
                        })

        return {
            "title": title,
            "page_count": len(doc),
            "content": clean_text,
            "images": images_info,
        }
    finally:
        doc.close()


# ============================================================================
# Helper: SearXNG Search
# ============================================================================

async def _searxng_query(
    query: str,
    count: int = 5,
    categories: str = "general",
    language: str = "en",
) -> List[Dict[str, str]]:
    count = max(1, min(int(count), 10))
    params = {
        "q": query,
        "format": "json",
        "categories": categories,
        "language": language,
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(SEARXNG_URL, params=params)
        resp.raise_for_status()
        data = resp.json()

    items = data.get("results", [])[:count]
    return [
        {
            "title": item.get("title", ""),
            "link": item.get("url", ""),
            "snippet": item.get("content", ""),
        }
        for item in items
    ]


# ============================================================================
# MCP Server & Tools
# ============================================================================

mcp = FastMCP("Web Browse MCP")


@mcp.tool()
async def google_search(
    auth_string: str,
    query: str,
    count: int = 5,
    categories: str = "general",
    language: str = "en",
) -> Dict[str, Any]:
    """
    Search the web using the local SearXNG JSON API.
    Returns titles, links, and snippets for the top results.
    Requires group 'aurum_connected'.
    """
    t0 = time.monotonic()
    logger.debug("google_search (SearXNG) called | query=%r | count=%d", query, count)
    try:
        require_access(auth_string)
        results = await _searxng_query(query=query, count=count, categories=categories, language=language)
        logger.info("google_search returned %d results in %.2fs", len(results), time.monotonic() - t0)
        return {
            "success": True,
            "query": query,
            "results": results,
        }
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except httpx.HTTPStatusError as exc:
        logger.error("SearXNG HTTP %s: %s", exc.response.status_code, exc.response.text[:300])
        return {
            "success": False,
            "error": f"http_{exc.response.status_code}",
            "message": exc.response.text[:300],
        }
    except Exception as exc:
        logger.exception("google_search failed")
        return {"success": False, "error": "search_failed", "message": str(exc)}


@mcp.tool()
async def web_search(
    auth_string: str,
    query: str,
    count: int = 5,
    categories: str = "general",
    language: str = "en",
) -> Dict[str, Any]:
    """
    Search the web using the local SearXNG JSON API.
    Returns titles, links, and snippets for the top results.
    Requires group 'aurum_connected'.
    """
    return await google_search(
        auth_string=auth_string,
        query=query,
        count=count,
        categories=categories,
        language=language,
    )


@mcp.tool()
async def web_get(
    auth_string: str,
    url: str,
    download_images: bool = True,
    max_images: int = 3,
    max_chars: int = 6000,
) -> Dict[str, Any]:
    """
    Fetch a web page, PDF, EPUB, XPS, CBZ, CBR, MOBI, FB2, plain text file, or direct image URL.
    Extracts readable text and saves embedded/linked images locally with `[IMAGE:/path]` tags.
    Requires group 'aurum_connected'.
    """
    t0 = time.monotonic()
    logger.debug("web_get called | url=%r | download_images=%s", url, download_images)
    try:
        username = require_access(auth_string)

        if not url.startswith(("http://", "https://")):
            return {
                "success": False,
                "error": "invalid_url",
                "message": "URL must start with http:// or https://",
            }

        headers = {"User-Agent": USER_AGENT}
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True, headers=headers) as client:
            resp = await client.get(url)

            if resp.status_code != 200:
                return {
                    "success": False,
                    "error": f"http_{resp.status_code}",
                    "message": f"Failed to fetch URL (HTTP {resp.status_code})",
                }

            ctype = resp.headers.get("content-type", "").lower()
            doc_type = _detect_pymupdf_type(str(resp.url), ctype)

            # 1. PDF, EPUB, MOBI, XPS, CBZ, CBR, FB2
            if doc_type:
                extracted = _extract_document(
                    data=resp.content,
                    filetype=doc_type,
                    username=username,
                    download_images=download_images,
                    max_images=min(max_images, 5),
                    max_chars=max_chars,
                )
                images_info = extracted["images"]
                result = {
                    "success": True,
                    "url": str(resp.url),
                    "format": doc_type,
                    "page_count": extracted["page_count"],
                    "title": extracted["title"],
                    "content": extracted["content"],
                    "images": images_info,
                    "discord_tags": [img["discord_tag"] for img in images_info],
                }
                if images_info:
                    result["instruction"] = (
                        "Include the exact discord_tag strings in your reply so Discord displays the extracted images."
                    )
                logger.info(
                    "web_get %s done | url=%s | pages=%d | chars=%d | images=%d | elapsed=%.2fs",
                    doc_type, resp.url, extracted["page_count"], len(extracted["content"]),
                    len(images_info), time.monotonic() - t0,
                )
                return result

            # 2. Direct image URL
            if ctype.startswith("image/"):
                if "png" in ctype:
                    ext = ".png"
                elif "webp" in ctype:
                    ext = ".webp"
                elif "gif" in ctype:
                    ext = ".gif"
                else:
                    ext = ".jpg"
                filename = f"{username}_web_{uuid.uuid4().hex[:8]}{ext}"
                filepath = (IMAGE_OUTPUT_DIR / filename).resolve()
                filepath.write_bytes(resp.content)
                tag = f"[IMAGE:{filepath}]"
                return {
                    "success": True,
                    "url": str(resp.url),
                    "format": ext.lstrip("."),
                    "title": Path(urllib.parse.urlparse(str(resp.url)).path).name,
                    "content": "",
                    "images": [{"source_url": str(resp.url), "path": str(filepath), "discord_tag": tag}],
                    "discord_tags": [tag],
                    "instruction": "Include the exact discord_tag string in your reply so Discord displays the image.",
                }

            # 3. Plain text, Markdown, JSON, CSV
            if any(t in ctype for t in ("text/plain", "text/markdown", "text/csv", "application/json")):
                return {
                    "success": True,
                    "url": str(resp.url),
                    "format": "text",
                    "title": Path(urllib.parse.urlparse(str(resp.url)).path).name,
                    "content": resp.text[:max_chars],
                    "images": [],
                    "discord_tags": [],
                }

            # 4. Standard HTML page
            soup = BeautifulSoup(resp.text, "html.parser")
            for tag in soup(["script", "style", "noscript", "header", "footer", "nav", "aside"]):
                tag.decompose()

            title = soup.title.string.strip() if soup.title and soup.title.string else ""
            text = soup.get_text(separator="\n", strip=True)
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            clean_text = "\n".join(lines)[:max_chars]

            images_info = []
            if download_images and max_images > 0:
                img_candidates = []
                for img in soup.find_all("img"):
                    src = img.get("src") or img.get("data-src")
                    if not src:
                        continue
                    full_url = urllib.parse.urljoin(str(resp.url), src)
                    if "/small.jpg" in full_url or "logo" in full_url.lower() or "avatar" in full_url.lower():
                        continue
                    img_candidates.append(full_url)

                images_info = await _download_images(
                    client=client,
                    img_urls=img_candidates,
                    username=username,
                    max_images=min(max_images, 5),
                )

        result = {
            "success": True,
            "url": str(resp.url),
            "format": "html",
            "title": title,
            "content": clean_text,
            "images": images_info,
            "discord_tags": [img["discord_tag"] for img in images_info],
        }
        if images_info:
            result["instruction"] = (
                "Include the exact discord_tag strings in your reply so Discord displays the downloaded images."
            )

        logger.info(
            "web_get html done | url=%s | chars=%d | images=%d | elapsed=%.2fs",
            resp.url, len(clean_text), len(images_info), time.monotonic() - t0,
        )
        return result
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except httpx.HTTPError as exc:
        logger.exception("web_get HTTP error")
        return {"success": False, "error": "http_error", "message": str(exc)}
    except Exception as exc:
        logger.exception("web_get failed")
        return {"success": False, "error": "fetch_failed", "message": str(exc)}


# ============================================================================
# Main
# ============================================================================

async def main():
    logger.info("Starting Web Browse MCP server (v%s)...", __version__)
    await mcp.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
