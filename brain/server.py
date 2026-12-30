#!/usr/bin/env python3
"""
Aurum Brain MCP Server
----------------------
- seed_brainfart: Create a new pending thought/brainfart with priority (1-10)
- get_next_thought: Fetch the highest-priority pending thought (plus related past thoughts)
- complete_thought: Save conclusion, mark completed, record rethink_score (0-10) and touched thoughts.
                    If rethink_score >= 6 or touched thoughts trigger reflection, auto-queues a new rethink!
- list_thoughts: Inspect recent/pending thoughts in the brain database
- Authenticates via ssh_auth.php (requires 'aurum_connected' group)
"""

__version__ = "1.0.0"

import asyncio
import json
import logging
import os
import sys
from typing import Any, Dict, List, Optional

import dotenv
import pymysql
import requests
from mcp.server.fastmcp import FastMCP

dotenv.load_dotenv()

# ============================================================================
# Configuration
# ============================================================================

LOG_LEVEL = os.getenv("LOG_LEVEL", "DEBUG").upper()
REQUIRED_GROUP = "aurum_connected"

MYSQL_HOST = os.getenv("MYSQL_HOST", "127.0.0.1")
MYSQL_USER = os.getenv("MYSQL_USER", "")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "")

RETHINK_THRESHOLD = int(os.getenv("RETHINK_THRESHOLD", "6"))

# ============================================================================
# Logging
# ============================================================================

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.DEBUG),
    format="[%(asctime)s] %(levelname)-8s %(name)s:%(lineno)d | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stderr,
)
logger = logging.getLogger("aurum_brain_mcp")
fh = logging.FileHandler("aurum_brain_mcp.log")
fh.setLevel(logging.DEBUG)
fh.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
logger.addHandler(fh)


# ============================================================================
# Auth Manager (matches your existing MCPs)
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
        except ValueError:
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
        except ValueError:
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


def get_db():
    return pymysql.connect(
        host=MYSQL_HOST,
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        database=MYSQL_DATABASE,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


# ============================================================================
# MCP Tools
# ============================================================================

mcp = FastMCP("Aurum Brain MCP")


@mcp.tool()
async def seed_brainfart(
    auth_string: str,
    topic: str,
    seed_prompt: str,
    priority: int = 5,
    parent_thought_id: Optional[int] = None,
    origin_kind: str = "brainfart",
) -> Dict[str, Any]:
    """Store a new pending brainfart/thought in aurum_thoughts with a priority (1-10)."""
    try:
        require_access(auth_string)
        priority = max(1, min(10, int(priority)))
        kind = origin_kind if origin_kind in ("brainfart", "rethink", "external") else "brainfart"

        conn = get_db()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO aurum_thoughts (parent_thought_id, origin_kind, topic, seed_prompt, priority, status)
                    VALUES (%s, %s, %s, %s, %s, 'pending')
                    """,
                    (parent_thought_id, kind, topic[:255], seed_prompt, priority),
                )
                tid = cur.lastrowid
        finally:
            conn.close()
        return {"success": True, "thought_id": tid, "topic": topic, "priority": priority}
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except Exception as exc:
        logger.exception("seed_brainfart failed")
        return {"success": False, "error": "db_error", "message": str(exc)}


@mcp.tool()
async def get_next_thought(auth_string: str) -> Dict[str, Any]:
    """Return the highest-priority pending thought along with recent completed thoughts for cross-linking."""
    try:
        require_access(auth_string)
        conn = get_db()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, parent_thought_id, origin_kind, topic, seed_prompt, priority, times_thought, created_at
                    FROM aurum_thoughts
                    WHERE status = 'pending'
                    ORDER BY priority DESC, created_at ASC
                    LIMIT 1
                    """
                )
                thought = cur.fetchone()
                cur.execute(
                    """
                    SELECT id, topic, conclusion, rethink_score
                    FROM aurum_thoughts
                    WHERE status = 'completed'
                    ORDER BY completed_at DESC
                    LIMIT 5
                    """
                )
                recent = cur.fetchall()
        finally:
            conn.close()

        if thought and thought.get("created_at"):
            thought["created_at"] = str(thought["created_at"])

        return {"success": True, "thought": thought, "recent_completed": recent}
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except Exception as exc:
        logger.exception("get_next_thought failed")
        return {"success": False, "error": "db_error", "message": str(exc)}


@mcp.tool()
async def complete_thought(
    auth_string: str,
    thought_id: int,
    conclusion: str,
    rethink_score: int = 0,
    touched_thought_ids: Optional[List[int]] = None,
    rethink_topic: str = "",
    rethink_seed: str = "",
) -> Dict[str, Any]:
    """
    Mark a thought as completed with a conclusion and rethink_score (0-10).
    If rethink_score >= RETHINK_THRESHOLD (default 6) or touched_thought_ids are provided
    with a rethink_seed, a new linked 'rethink' thought is automatically queued.
    """
    try:
        require_access(auth_string)
        rethink_score = max(0, min(10, int(rethink_score)))
        touched = [int(x) for x in (touched_thought_ids or []) if str(x).isdigit()]

        conn = get_db()
        new_thought_id = None
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id, topic, priority FROM aurum_thoughts WHERE id=%s", (thought_id,))
                row = cur.fetchone()
                if not row:
                    return {"success": False, "error": "not_found", "message": f"Thought {thought_id} not found"}

                cur.execute(
                    """
                    UPDATE aurum_thoughts
                    SET status='completed',
                        conclusion=%s,
                        rethink_score=%s,
                        touched_thought_ids=%s,
                        times_thought=times_thought + 1,
                        completed_at=NOW()
                    WHERE id=%s
                    """,
                    (conclusion, rethink_score, json.dumps(touched), thought_id),
                )

                # Spawn a recursive rethink if the thought wants to be revisited
                if rethink_score >= RETHINK_THRESHOLD and rethink_seed.strip():
                    next_priority = max(1, min(10, int((row["priority"] + rethink_score) / 2)))
                    next_topic = (rethink_topic or f"Rethink: {row['topic']}")[:255]
                    cur.execute(
                        """
                        INSERT INTO aurum_thoughts (parent_thought_id, origin_kind, topic, seed_prompt, priority, status)
                        VALUES (%s, 'rethink', %s, %s, %s, 'pending')
                        """,
                        (thought_id, next_topic, rethink_seed.strip(), next_priority),
                    )
                    new_thought_id = cur.lastrowid
        finally:
            conn.close()

        return {
            "success": True,
            "completed_thought_id": thought_id,
            "rethink_score": rethink_score,
            "spawned_rethink_id": new_thought_id,
        }
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except Exception as exc:
        logger.exception("complete_thought failed")
        return {"success": False, "error": "db_error", "message": str(exc)}


@mcp.tool()
async def list_thoughts(
    auth_string: str,
    status: str = "all",
    limit: int = 10,
) -> Dict[str, Any]:
    """List thoughts from aurum_thoughts (status: all, pending, completed)."""
    try:
        require_access(auth_string)
        limit = max(1, min(50, int(limit)))
        conn = get_db()
        try:
            with conn.cursor() as cur:
                if status in ("pending", "thinking", "completed"):
                    cur.execute(
                        """
                        SELECT id, parent_thought_id, origin_kind, topic, priority, status, rethink_score, conclusion, created_at
                        FROM aurum_thoughts
                        WHERE status=%s
                        ORDER BY priority DESC, created_at DESC
                        LIMIT %s
                        """,
                        (status, limit),
                    )
                else:
                    cur.execute(
                        """
                        SELECT id, parent_thought_id, origin_kind, topic, priority, status, rethink_score, conclusion, created_at
                        FROM aurum_thoughts
                        ORDER BY created_at DESC
                        LIMIT %s
                        """,
                        (limit,),
                    )
                rows = cur.fetchall()
                for r in rows:
                    if r.get("created_at"):
                        r["created_at"] = str(r["created_at"])
        finally:
            conn.close()
        return {"success": True, "thoughts": rows}
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except Exception as exc:
        logger.exception("list_thoughts failed")
        return {"success": False, "error": "db_error", "message": str(exc)}


async def main():
    logger.info("Starting Aurum Brain MCP server (v%s)...", __version__)
    await mcp.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
