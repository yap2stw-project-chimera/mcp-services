#!/usr/bin/env python3
"""
Personal Horoscope & Vedic Esoteric MCP Server (Multi-user / MySQLdb Edition)
-----------------------------------------------------------------------------
- Uses MySQL credentials from .env
- Works with python3-mysqldb
- Authenticates via ssh_auth.php
- Only 'aurum_connected' group can use these tools
- Reads birth data (read-only) from `user_astro` (`birth_name`, `city`, `country`, `born_date`)
- Exposes:
    * daily_horoscope
    * horoscope_status
    * numerology_reading      -> VedAstro get_numerology_prediction (uses birth_name)
    * dasa_at_time            -> VedAstro get_dasa_at_time
    * dasa_for_life           -> VedAstro get_dasa_for_life
    * horary_reading          -> VedAstro get_horary_prediction (requires 100-999 from user)
- Full DEBUG logging to stderr and horoscope_mcp.log
"""

__version__ = "2.2.2"

import asyncio
import datetime
import logging
import os
import sys
import time
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

import dotenv
import httpx
import MySQLdb
import requests
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP
from MySQLdb import Error, cursors

dotenv.load_dotenv()

# ============================================================================
# Configuration
# ============================================================================

VEDASTRO_MCP_URL = os.getenv(
    "VEDASTRO_MCP_URL",
    "https://mcp.vedastro.org/api/mcp/public",
)
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
LOG_LEVEL = os.getenv("LOG_LEVEL", "DEBUG").upper()
REQUIRED_GROUP = "aurum_connected"

# ============================================================================
# Logging (stderr + file, so stdout stays clean for MCP stdio)
# ============================================================================

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.DEBUG),
    format="[%(asctime)s] %(levelname)-8s %(name)s:%(lineno)d | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stderr,
)
logger = logging.getLogger("horoscope_mcp")
fh = logging.FileHandler("horoscope_mcp.log")
fh.setLevel(logging.DEBUG)
fh.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
logger.addHandler(fh)

logger.debug(
    "Config loaded | VEDASTRO_MCP_URL=%s | LOG_LEVEL=%s | REQUIRED_GROUP=%s | MYSQL_DB=%s",
    VEDASTRO_MCP_URL,
    LOG_LEVEL,
    REQUIRED_GROUP,
    os.getenv("MYSQL_DATABASE"),
)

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

    def validate_auth(self, auth_string: str) -> Optional[Dict[str, Any]]:
        try:
            username, token = self.parse_auth_string(auth_string)
        except ValueError as e:
            logger.debug("validate_auth parse failed: %s", e)
            return None

        payload = {"action": "validate", "username": username, "token": token}
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        logger.debug("validate_auth -> user=%s token=%s", username, self._mask_token(token))
        try:
            r = requests.post(self.auth_api_url, headers=headers, json=payload, timeout=10)
            logger.debug("validate_auth <- HTTP %s body=%s", r.status_code, r.text[:300])
            if r.status_code == 200:
                data = r.json()
                if data.get("valid", False):
                    return data
            return None
        except Exception as e:
            logger.exception("Auth validation failed: %s", e)
            return None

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
        logger.debug("check_group -> user=%s groups=%s", username, allowed_groups)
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


async def authenticate_and_get_user_id(auth_string: str) -> tuple[str, int]:
    auth_data = auth_manager.validate_auth(auth_string)
    if not auth_data:
        raise PermissionError("Authentication failed")

    if not auth_manager.check_group(auth_string, [REQUIRED_GROUP]):
        raise PermissionError(f"Access denied: Requires '{REQUIRED_GROUP}' group")

    username, _ = auth_manager.parse_auth_string(auth_string)
    username = username.lower()

    user_id = auth_data.get("user_id")
    if user_id is not None:
        logger.debug("Resolved user_id=%s directly from ssh_auth.php", user_id)
        return username, int(user_id)

    user_id = db.get_user_id_by_name(username)
    if user_id is None:
        raise ValueError(f"Could not resolve user_id for name '{username}'")

    logger.debug("Resolved user_id=%s from MySQL users.name=%s", user_id, username)
    return username, int(user_id)


# ============================================================================
# MySQL Database (MySQLdb, read-only)
# ============================================================================

class DatabaseManager:
    def __init__(self):
        try:
            self.conn = MySQLdb.connect(
                host=os.getenv("MYSQL_HOST"),
                user=os.getenv("MYSQL_USER"),
                passwd=os.getenv("MYSQL_PASSWORD"),
                db=os.getenv("MYSQL_DATABASE"),
                autocommit=True,
                cursorclass=cursors.DictCursor,
            )
            self.cursor = self.conn.cursor()
            logger.debug("MySQL connection established.")
        except Error as e:
            logger.critical("MySQL connection failed: %s", e)
            sys.exit(1)

    def _ensure_connection(self):
        try:
            self.conn.ping(True)
        except Error:
            logger.debug("MySQL ping failed, reconnecting...")
            self.conn = MySQLdb.connect(
                host=os.getenv("MYSQL_HOST"),
                user=os.getenv("MYSQL_USER"),
                passwd=os.getenv("MYSQL_PASSWORD"),
                db=os.getenv("MYSQL_DATABASE"),
                autocommit=True,
                cursorclass=cursors.DictCursor,
            )
            self.cursor = self.conn.cursor()

    def get_user_id_by_name(self, name: str) -> Optional[int]:
        self._ensure_connection()
        self.cursor.execute(
            "SELECT id FROM users WHERE LOWER(name) = %s LIMIT 1",
            (name.lower(),),
        )
        row = self.cursor.fetchone()
        return int(row["id"]) if row else None

    def get_user_astro(self, user_id: int) -> Optional[Dict[str, Any]]:
        self._ensure_connection()
        self.cursor.execute(
            "SELECT birth_name, city, country, born_date FROM user_astro WHERE user_id = %s LIMIT 1",
            (user_id,),
        )
        row = self.cursor.fetchone()
        logger.debug("get_user_astro(user_id=%s) -> %s", user_id, row)
        if not row:
            return None

        birth_name = (row.get("birth_name") or "").strip()
        city = (row.get("city") or "").strip()
        country = (row.get("country") or "").strip()
        born_date_raw = row.get("born_date")

        if not city or not country or not born_date_raw:
            raise ValueError(
                "Incomplete birth data in user_astro (city, country, or born_date missing)."
            )

        if isinstance(born_date_raw, datetime.datetime):
            born_dt = born_date_raw
        elif isinstance(born_date_raw, datetime.date):
            born_dt = datetime.datetime(
                born_date_raw.year, born_date_raw.month, born_date_raw.day, 12, 0
            )
        else:
            born_dt = datetime.datetime.fromisoformat(str(born_date_raw).strip())

        return {
            "birth_name": birth_name,
            "birth_date_iso": born_dt.date().isoformat(),
            "birth_date_vedastro": born_dt.strftime("%d/%m/%Y"),
            "birth_time": born_dt.strftime("%H:%M"),
            "birth_dt": born_dt,
            "birth_city": city,
            "birth_country": country,
        }


db = DatabaseManager()

# ============================================================================
# Geocoding & Timezone
# ============================================================================

async def resolve_birth_location(city: str, country: str) -> Dict[str, Any]:
    query = f"{city}, {country}"
    logger.info("Resolving location: %s", query)

    params = {"name": city, "count": 10, "language": "en", "format": "json"}
    headers = {"User-Agent": "personal-horoscope-mcp/2.2 (local MCP server)"}

    async with httpx.AsyncClient(timeout=20.0, headers=headers) as client:
        response = await client.get(GEOCODING_URL, params=params)
        response.raise_for_status()
        data = response.json()

    results = data.get("results", [])
    if not results:
        raise RuntimeError(f"Could not geocode location: {query}")

    country_lower = country.lower()
    selected = None
    for result in results:
        result_country = str(result.get("country", "")).lower()
        if country_lower in result_country or result_country in country_lower:
            selected = result
            break
    if selected is None:
        selected = results[0]

    loc = {
        "name": selected.get("name", city),
        "country": selected.get("country", country),
        "latitude": float(selected["latitude"]),
        "longitude": float(selected["longitude"]),
        "timezone": selected["timezone"],
    }
    logger.debug("Resolved location: %s", loc)
    return loc


def timezone_to_offset(timezone_name: str, target_date: datetime.date) -> str:
    zone = ZoneInfo(timezone_name)
    dt = datetime.datetime(
        target_date.year, target_date.month, target_date.day, 12, 0, 0, tzinfo=zone
    )
    offset = dt.utcoffset()
    if offset is None:
        raise RuntimeError(f"Could not determine UTC offset for timezone '{timezone_name}'.")

    total_minutes = int(offset.total_seconds() / 60)
    sign = "+" if total_minutes >= 0 else "-"
    total_minutes = abs(total_minutes)
    return f"{sign}{total_minutes // 60:02d}:{total_minutes % 60:02d}"


def build_base_birth_args(birth: Dict[str, Any], location: Dict[str, Any]) -> Dict[str, str]:
    birth_timezone = timezone_to_offset(location["timezone"], birth["birth_dt"].date())
    return {
        "location_name": f"{location['name']}, {location['country']}",
        "latitude": str(location["latitude"]),
        "longitude": str(location["longitude"]),
        "timezone": birth_timezone,
        "birth_time": birth["birth_time"],
        "birth_date": birth["birth_date_vedastro"],
    }


# ============================================================================
# VedAstro MCP Client Helpers
# ============================================================================

def extract_tool_result(result: Any) -> Any:
    structured = getattr(result, "structuredContent", None) or getattr(
        result, "structured_content", None
    )
    if structured:
        return structured

    content = getattr(result, "content", None)
    if not content:
        return result

    texts = [getattr(item, "text", None) for item in content if getattr(item, "text", None)]
    if len(texts) == 1:
        return texts[0]
    if texts:
        return "\n\n".join(texts)
    return result


async def call_vedastro_tool(tool_name: str, arguments: Dict[str, Any]) -> Any:
    t0 = time.monotonic()
    logger.debug("VedAstro call -> tool=%s args=%s", tool_name, arguments)
    async with streamable_http_client(VEDASTRO_MCP_URL) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            result = await session.call_tool(tool_name, arguments=arguments)
            extracted = extract_tool_result(result)
            elapsed = time.monotonic() - t0
            logger.debug(
                "VedAstro response <- tool=%s elapsed=%.2fs preview=%s",
                tool_name,
                elapsed,
                str(extracted)[:400],
            )
            return extracted


async def call_vedastro_horoscope(birth: Dict[str, Any], location: Dict[str, Any]) -> Dict[str, Any]:
    today = datetime.date.today()
    base_args = build_base_birth_args(birth, location)

    logger.info(
        "Calling VedAstro horoscope for %s (birth tz=%s, lat=%s, lon=%s)",
        today.isoformat(),
        base_args["timezone"],
        base_args["latitude"],
        base_args["longitude"],
    )

    async with streamable_http_client(VEDASTRO_MCP_URL) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            transits_result = await session.call_tool("get_current_transits", arguments=base_args)
            transits = extract_tool_result(transits_result)
            logger.info("VedAstro get_current_transits OK")

            predictions_result = await session.call_tool(
                "get_horoscope_predictions",
                arguments={
                    **base_args,
                    "query_text": (
                        f"Give a personalized daily horoscope for today ({today.isoformat()}) "
                        "based on this person's natal birth chart and today's planetary transits. "
                        "Cover career, money, relationships, communication, energy, "
                        "opportunities, and cautions."
                    ),
                },
            )
            predictions = extract_tool_result(predictions_result)
            logger.info("VedAstro get_horoscope_predictions OK")

            return {
                "current_transits": transits,
                "horoscope_predictions": predictions,
            }


# ============================================================================
# MCP Server & Tools
# ============================================================================

mcp = FastMCP("Personal Daily Horoscope & Vedic Tools")


@mcp.tool()
async def daily_horoscope(auth_string: str) -> Dict[str, Any]:
    """
    Calculate the authenticated user's personalized horoscope for TODAY
    based on their read-only birth data in `user_astro`.
    Requires group 'aurum_connected'.
    """
    today = datetime.date.today()
    try:
        username, user_id = await authenticate_and_get_user_id(auth_string)
        birth = db.get_user_astro(user_id)
        if not birth:
            return {
                "success": False,
                "error": "not_configured",
                "message": "No birth data found for your account in user_astro.",
            }

        location = await resolve_birth_location(birth["birth_city"], birth["birth_country"])
        horoscope = await call_vedastro_horoscope(birth, location)

        return {
            "success": True,
            "username": username,
            "birth_name": birth["birth_name"],
            "date": today.isoformat(),
            "source": "VedAstro",
            "birth_location": f"{location['name']}, {location['country']}",
            "horoscope": horoscope,
        }
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except ValueError as exc:
        return {"success": False, "error": "invalid_configuration", "message": str(exc)}
    except httpx.HTTPError as exc:
        logger.exception("Geocoding HTTP request failed")
        return {"success": False, "error": "geocoding_error", "message": str(exc)}
    except Exception as exc:
        logger.exception("Daily horoscope failed")
        return {"success": False, "error": "vedastro_error", "message": str(exc)}


@mcp.tool()
async def horoscope_status(auth_string: str) -> Dict[str, Any]:
    """
    Check whether the authenticated user has valid birth data in `user_astro`.
    Does not return the actual birth data.
    Requires group 'aurum_connected'.
    """
    try:
        username, user_id = await authenticate_and_get_user_id(auth_string)
        birth = db.get_user_astro(user_id)
        if not birth:
            return {
                "success": True,
                "username": username,
                "configured": False,
                "message": "No birth data found for your account in user_astro.",
            }

        return {
            "success": True,
            "username": username,
            "configured": True,
            "birth_name_valid": bool(birth["birth_name"]),
            "birth_date_valid": bool(birth["birth_date_iso"]),
            "birth_time_valid": bool(birth["birth_time"]),
            "birth_city_valid": bool(birth["birth_city"]),
            "birth_country_valid": bool(birth["birth_country"]),
            "today": datetime.date.today().isoformat(),
            "provider": "VedAstro",
        }
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except Exception as exc:
        logger.exception("horoscope_status failed")
        return {"success": False, "configured": False, "message": str(exc)}


@mcp.tool()
async def numerology_reading(auth_string: str, name: str = "") -> Dict[str, Any]:
    """
    Analyze a name using Chaldean numerology via VedAstro.
    Returns name number, ruling planet, and detailed prediction.
    If `name` is empty, uses `birth_name` from `user_astro` (falls back to username).
    Requires group 'aurum_connected'.
    """
    try:
        username, user_id = await authenticate_and_get_user_id(auth_string)
        target_name = name.strip()
        if not target_name:
            birth = db.get_user_astro(user_id)
            if birth and birth.get("birth_name"):
                target_name = birth["birth_name"]
            else:
                target_name = username

        logger.info("numerology_reading for user=%s target_name=%r", username, target_name)

        result = await call_vedastro_tool("get_numerology_prediction", {"name": target_name})
        return {
            "success": True,
            "username": username,
            "analyzed_name": target_name,
            "source": "VedAstro",
            "numerology": result,
        }
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except Exception as exc:
        logger.exception("numerology_reading failed")
        return {"success": False, "error": "vedastro_error", "message": str(exc)}


@mcp.tool()
async def dasa_at_time(
    auth_string: str,
    check_date: str = "",
    check_time: str = "",
    system: str = "Vimshottari",
    levels: int = 3,
    query_text: str = "",
) -> Dict[str, Any]:
    """
    Calculate active Vedic Dasa periods at a specific date/time for the authenticated user.
    - check_date: optional DD/MM/YYYY (defaults to today)
    - check_time: optional HH:MM 24h (defaults to current local time)
    - system: default 'Vimshottari'
    - levels: default 3
    Requires group 'aurum_connected'.
    """
    try:
        username, user_id = await authenticate_and_get_user_id(auth_string)
        birth = db.get_user_astro(user_id)
        if not birth:
            return {
                "success": False,
                "error": "not_configured",
                "message": "No birth data found for your account in user_astro.",
            }

        location = await resolve_birth_location(birth["birth_city"], birth["birth_country"])
        base_args = build_base_birth_args(birth, location)

        now_local = datetime.datetime.now(ZoneInfo(location["timezone"]))
        final_check_date = check_date.strip() or now_local.strftime("%d/%m/%Y")
        final_check_time = check_time.strip() or now_local.strftime("%H:%M")
        check_tz = timezone_to_offset(location["timezone"], now_local.date())

        args: Dict[str, Any] = {
            **base_args,
            "system": system,
            "levels": levels,
            "check_date": final_check_date,
            "check_time": final_check_time,
            "check_timezone": check_tz,
        }
        if query_text.strip():
            args["query_text"] = query_text.strip()

        logger.info("dasa_at_time for user=%s date=%s time=%s system=%s", username, final_check_date, final_check_time, system)
        result = await call_vedastro_tool("get_dasa_at_time", args)
        return {
            "success": True,
            "username": username,
            "check_date": final_check_date,
            "check_time": final_check_time,
            "system": system,
            "source": "VedAstro",
            "dasa": result,
        }
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except Exception as exc:
        logger.exception("dasa_at_time failed")
        return {"success": False, "error": "vedastro_error", "message": str(exc)}


@mcp.tool()
async def dasa_for_life(
    auth_string: str,
    system: str = "Vimshottari",
    levels: int = 1,
    query_text: str = "",
) -> Dict[str, Any]:
    """
    Calculate the complete Vedic Dasa life timeline for the authenticated user.
    - system: default 'Vimshottari'
    - levels: default 1
    Requires group 'aurum_connected'.
    """
    try:
        username, user_id = await authenticate_and_get_user_id(auth_string)
        birth = db.get_user_astro(user_id)
        if not birth:
            return {
                "success": False,
                "error": "not_configured",
                "message": "No birth data found for your account in user_astro.",
            }

        location = await resolve_birth_location(birth["birth_city"], birth["birth_country"])
        base_args = build_base_birth_args(birth, location)

        args: Dict[str, Any] = {
            **base_args,
            "system": system,
            "levels": levels,
        }
        if query_text.strip():
            args["query_text"] = query_text.strip()

        logger.info("dasa_for_life for user=%s system=%s levels=%d", username, system, levels)
        result = await call_vedastro_tool("get_dasa_for_life", args)
        return {
            "success": True,
            "username": username,
            "system": system,
            "levels": levels,
            "source": "VedAstro",
            "dasa_timeline": result,
        }
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except Exception as exc:
        logger.exception("dasa_for_life failed")
        return {"success": False, "error": "vedastro_error", "message": str(exc)}


@mcp.tool()
async def horary_reading(
    auth_string: str,
    question_text: str,
    horary_number: int = 0,
    desired_answer_type: str = "",
) -> Dict[str, Any]:
    """
    Answer a specific question using Vedic Horary / Prasna astrology via VedAstro.
    - question_text: the exact question to answer
    - horary_number: REQUIRED from user, a 3-digit Ashtamangala number (100-999).
      DO NOT invent or randomize this number. If the user hasn't provided one,
      ask them: "Please close your eyes, focus on your question, and pick any
      3-digit number between 100 and 999."
    - desired_answer_type: optional hint ('yes_no', 'guidance', 'timing',
      'percentage', 'marks', 'score', 'rank', 'quantity', 'open')
    Uses existing `user_astro` birth data and current time/location for the query.
    Requires group 'aurum_connected'.
    """
    try:
        username, user_id = await authenticate_and_get_user_id(auth_string)

        if not (100 <= horary_number <= 999):
            return {
                "success": False,
                "error": "horary_number_required",
                "message": (
                    "Please close your eyes, focus on your question, and pick "
                    "any 3-digit number between 100 and 999."
                ),
            }

        birth = db.get_user_astro(user_id)
        if not birth:
            return {
                "success": False,
                "error": "not_configured",
                "message": "No birth data found for your account in user_astro.",
            }

        location = await resolve_birth_location(birth["birth_city"], birth["birth_country"])
        birth_tz = timezone_to_offset(location["timezone"], birth["birth_dt"].date())
        now_local = datetime.datetime.now(ZoneInfo(location["timezone"]))
        query_tz = timezone_to_offset(location["timezone"], now_local.date())
        loc_label = f"{location['name']}, {location['country']}"

        args: Dict[str, Any] = {
            "horary_number": horary_number,
            "question_text": question_text.strip(),
            "birth_location_name": loc_label,
            "birth_latitude": str(location["latitude"]),
            "birth_longitude": str(location["longitude"]),
            "birth_timezone": birth_tz,
            "birth_time": birth["birth_time"],
            "birth_date": birth["birth_date_vedastro"],
            "query_location_name": loc_label,
            "query_latitude": str(location["latitude"]),
            "query_longitude": str(location["longitude"]),
            "query_timezone": query_tz,
            "query_time": now_local.strftime("%H:%M"),
            "query_date": now_local.strftime("%d/%m/%Y"),
        }

        allowed_answer_types = {
            "yes_no", "guidance", "timing", "percentage",
            "marks", "score", "rank", "quantity", "open",
        }
        dat = desired_answer_type.strip().lower()
        if dat in allowed_answer_types:
            args["desired_answer_type"] = dat

        logger.info("horary_reading for user=%s number=%d question=%r", username, horary_number, question_text)
        result = await call_vedastro_tool("get_horary_prediction", args)
        return {
            "success": True,
            "username": username,
            "horary_number": horary_number,
            "question": question_text,
            "source": "VedAstro",
            "horary": result,
        }
    except PermissionError as exc:
        return {"success": False, "error": "access_denied", "message": str(exc)}
    except Exception as exc:
        logger.exception("horary_reading failed")
        return {"success": False, "error": "vedastro_error", "message": str(exc)}


# ============================================================================
# Main
# ============================================================================

async def main():
    logger.info("Starting Horoscope & Vedic MCP server v%s (Multi-user / MySQLdb)...", __version__)
    await mcp.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
