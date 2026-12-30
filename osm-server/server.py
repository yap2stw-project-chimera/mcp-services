#!/usr/bin/env python3
"""Standalone OpenStreetMap MCP Server with aurum_connected auth & PNG map rendering."""
import io
import math
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import dotenv
import MySQLdb
import requests
from mcp.server.fastmcp import FastMCP
from MySQLdb import cursors
from PIL import Image, ImageDraw, ImageFont

dotenv.load_dotenv()

REQUIRED_GROUP = "aurum_connected"
SSH_AUTH_API_URL = os.getenv("SSH_AUTH_API_URL", "http://localhost/ssh_auth.php")
SSH_AUTH_API_KEY = os.getenv("SSH_AUTH_API_KEY", "")

OUT_DIR = Path(os.getenv("IMAGE_HISTORY_DIR", "/home/sophia/images"))
OUT_DIR.mkdir(parents=True, exist_ok=True)

OSM_USER_AGENT = os.getenv("OSM_USER_AGENT", "AurumOSM-MCP/1.0 (contact@localhost)")
NOMINATIM_URL = os.getenv("NOMINATIM_URL", "https://nominatim.openstreetmap.org")
OVERPASS_URL = os.getenv("OVERPASS_URL", "https://overpass-api.de/api/interpreter")
OSRM_URL = os.getenv("OSRM_URL", "https://router.project-osrm.org")
TILE_URL = os.getenv("OSM_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png")

FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
_last_nominatim_call = 0.0


def parse_auth_string(auth_string: str) -> tuple[str, str]:
    if "@" not in auth_string:
        raise ValueError("Auth string must be username@token")
    u, t = auth_string.split("@", 1)
    return u.strip(), t.strip()


def get_db():
    return MySQLdb.connect(
        host=os.getenv("MYSQL_HOST"),
        user=os.getenv("MYSQL_USER"),
        passwd=os.getenv("MYSQL_PASSWORD"),
        db=os.getenv("MYSQL_DATABASE"),
        autocommit=True,
        cursorclass=cursors.DictCursor,
    )


def auth_and_user_id(auth_string: str) -> tuple[str, int]:
    username, token = parse_auth_string(auth_string)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {SSH_AUTH_API_KEY}",
    }
    r = requests.post(
        SSH_AUTH_API_URL,
        headers=headers,
        json={"action": "validate", "username": username, "token": token},
        timeout=10,
    )
    if r.status_code != 200 or not r.json().get("valid"):
        raise PermissionError("Authentication failed")

    data = r.json()
    r2 = requests.post(
        SSH_AUTH_API_URL,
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

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM users WHERE LOWER(name) = %s LIMIT 1",
                (username.lower(),),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError(f"Could not resolve user_id for '{username}'")
            return username.lower(), int(row["id"])
    finally:
        conn.close()


def _osm_headers(accept: str = "application/json") -> Dict[str, str]:
    return {"User-Agent": OSM_USER_AGENT, "Accept": accept}


def _throttle_nominatim() -> None:
    global _last_nominatim_call
    elapsed = time.monotonic() - _last_nominatim_call
    if elapsed < 1.05:
        time.sleep(1.05 - elapsed)
    _last_nominatim_call = time.monotonic()


def _slugify(text: str, max_len: int = 36) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return text[:max_len].strip("-") or "map"


# ---------------------------------------------------------------------------
# Web Mercator & Tile Stitching Helpers
# ---------------------------------------------------------------------------

def _latlon_to_world_px(lat: float, lon: float, zoom: int) -> Tuple[float, float]:
    lat = max(-85.05112878, min(85.05112878, lat))
    n = 2.0 ** zoom
    x = (lon + 180.0) / 360.0 * n * 256.0
    lat_rad = math.radians(lat)
    y = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n * 256.0
    return x, y


def _fit_zoom(
    min_lat: float, max_lat: float, min_lon: float, max_lon: float, width: int, height: int
) -> int:
    pad = 80
    for z in range(17, 1, -1):
        x1, y1 = _latlon_to_world_px(max_lat, min_lon, z)
        x2, y2 = _latlon_to_world_px(min_lat, max_lon, z)
        if abs(x2 - x1) <= width - pad and abs(y2 - y1) <= height - pad:
            return z
    return 2


def _fetch_tile(z: int, x: int, y: int) -> Image.Image:
    n = 2 ** z
    x_wrapped = x % n
    if y < 0 or y >= n:
        return Image.new("RGBA", (256, 256), (226, 229, 232, 255))
    url = TILE_URL.format(z=z, x=x_wrapped, y=y)
    try:
        r = requests.get(url, headers=_osm_headers("image/png"), timeout=10)
        if r.status_code == 200:
            return Image.open(io.BytesIO(r.content)).convert("RGBA")
    except Exception as exc:
        print(f"[osm_tile] {url} -> {exc}", file=sys.stderr, flush=True)
    return Image.new("RGBA", (256, 256), (226, 229, 232, 255))


def _render_map_png(
    username: str,
    title: str,
    center_lat: float,
    center_lon: float,
    zoom: int,
    width: int = 800,
    height: int = 600,
    markers: Optional[List[Tuple[float, float, str, Tuple[int, int, int]]]] = None,
    route_coords: Optional[List[Tuple[float, float]]] = None,
) -> str:
    """Stitch OSM tiles around center, optionally draw route polyline & pins, and save PNG."""
    cx, cy = _latlon_to_world_px(center_lat, center_lon, zoom)
    left_px = cx - width / 2
    top_px = cy - height / 2

    tile_x_min = int(math.floor(left_px / 256.0))
    tile_x_max = int(math.floor((left_px + width) / 256.0))
    tile_y_min = int(math.floor(top_px / 256.0))
    tile_y_max = int(math.floor((top_px + height) / 256.0))

    canvas = Image.new("RGBA", (width, height), (226, 229, 232, 255))
    for tx in range(tile_x_min, tile_x_max + 1):
        for ty in range(tile_y_min, tile_y_max + 1):
            tile = _fetch_tile(zoom, tx, ty)
            px = int(round(tx * 256 - left_px))
            py = int(round(ty * 256 - top_px))
            canvas.paste(tile, (px, py))

    draw = ImageDraw.Draw(canvas)

    # Draw route polyline if provided (list of (lat, lon))
    if route_coords and len(route_coords) >= 2:
        pts = []
        for lat, lon in route_coords:
            wx, wy = _latlon_to_world_px(lat, lon, zoom)
            pts.append((wx - left_px, wy - top_px))
        # Dark outline + bright blue inner stroke for readability
        draw.line(pts, fill=(15, 23, 42, 220), width=7, joint="curve")
        draw.line(pts, fill=(37, 99, 235, 255), width=4, joint="curve")

    font = (
        ImageFont.truetype(FONT_PATH, 13)
        if Path(FONT_PATH).exists()
        else ImageFont.load_default()
    )

    # Draw marker pins
    if markers:
        for lat, lon, label, color in markers:
            wx, wy = _latlon_to_world_px(lat, lon, zoom)
            sx, sy = wx - left_px, wy - top_px
            r = 8
            draw.ellipse([sx - r - 2, sy - r - 2, sx + r + 2, sy + r + 2], fill=(255, 255, 255, 255))
            draw.ellipse([sx - r, sy - r, sx + r, sy + r], fill=color + (255,))
            if label:
                bb = draw.textbbox((0, 0), label, font=font)
                tw, th = bb[2] - bb[0], bb[3] - bb[1]
                bx, by = sx + 12, sy - th // 2 - 3
                draw.rectangle([bx - 4, by - 2, bx + tw + 4, by + th + 4], fill=(15, 23, 42, 210))
                draw.text((bx, by), label, font=font, fill=(255, 255, 255, 255))

    # Attribution footer bar (required by OSM tile usage policy)
    attr = f"{title}  |  © OpenStreetMap contributors"
    bb = draw.textbbox((0, 0), attr, font=font)
    draw.rectangle([0, height - 24, width, height], fill=(15, 23, 42, 195))
    draw.text((10, height - 20), attr, font=font, fill=(241, 245, 249, 255))

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = OUT_DIR / f"{ts}-{_slugify(username, 20)}-{_slugify(title, 30)}.png"
    canvas.convert("RGB").save(out_path, format="PNG")
    return str(out_path)


# ---------------------------------------------------------------------------
# MCP Tools
# ---------------------------------------------------------------------------

mcp = FastMCP("OpenStreetMap MCP Server")


@mcp.tool()
async def osm_geocode(auth_string: str, query: str, limit: int = 5) -> Dict[str, Any]:
    """Forward geocode an address or place name to latitude/longitude using Nominatim."""
    try:
        username, _ = auth_and_user_id(auth_string)
        limit = max(1, min(int(limit), 10))
        _throttle_nominatim()
        r = requests.get(
            f"{NOMINATIM_URL}/search",
            params={"q": query, "format": "jsonv2", "limit": limit, "addressdetails": 1},
            headers=_osm_headers(),
            timeout=15,
        )
        r.raise_for_status()
        results = [
            {
                "display_name": item.get("display_name"),
                "lat": float(item["lat"]),
                "lon": float(item["lon"]),
                "type": item.get("type"),
                "category": item.get("category"),
                "osm_type": item.get("osm_type"),
                "osm_id": item.get("osm_id"),
            }
            for item in r.json()
        ]
        return {"success": True, "username": username, "query": query, "results": results}
    except Exception as exc:
        print(f"[osm_geocode] {exc}", file=sys.stderr, flush=True)
        return {"success": False, "error": str(exc)}


@mcp.tool()
async def osm_reverse(auth_string: str, lat: float, lon: float, zoom: int = 18) -> Dict[str, Any]:
    """Reverse geocode coordinates (lat, lon) to a human-readable address using Nominatim."""
    try:
        username, _ = auth_and_user_id(auth_string)
        zoom = max(3, min(int(zoom), 18))
        _throttle_nominatim()
        r = requests.get(
            f"{NOMINATIM_URL}/reverse",
            params={"lat": lat, "lon": lon, "zoom": zoom, "format": "jsonv2"},
            headers=_osm_headers(),
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        return {
            "success": True,
            "username": username,
            "display_name": data.get("display_name"),
            "address": data.get("address", {}),
            "lat": float(data.get("lat", lat)),
            "lon": float(data.get("lon", lon)),
        }
    except Exception as exc:
        print(f"[osm_reverse] {exc}", file=sys.stderr, flush=True)
        return {"success": False, "error": str(exc)}


@mcp.tool()
async def osm_search_nearby(
    auth_string: str,
    lat: float,
    lon: float,
    radius_m: int = 1000,
    tag_key: str = "amenity",
    tag_value: str = "cafe",
    limit: int = 15,
) -> Dict[str, Any]:
    """Search nearby POIs around (lat, lon) using Overpass API (e.g. amenity=cafe, shop=supermarket)."""
    try:
        username, _ = auth_and_user_id(auth_string)
        radius_m = max(50, min(int(radius_m), 10000))
        limit = max(1, min(int(limit), 50))
        key = "".join(c for c in tag_key if c.isalnum() or c in "_:")
        val = "".join(c for c in tag_value if c.isalnum() or c in "_: -")
        overpass_query = f"""
        [out:json][timeout:15];
        (
          node["{key}"="{val}"](around:{radius_m},{lat},{lon});
          way["{key}"="{val}"](around:{radius_m},{lat},{lon});
        );
        out center {limit};
        """
        r = requests.post(
            OVERPASS_URL,
            data={"data": overpass_query},
            headers=_osm_headers(),
            timeout=20,
        )
        r.raise_for_status()
        elements = r.json().get("elements", [])
        places: List[Dict[str, Any]] = []
        for el in elements[:limit]:
            tags = el.get("tags", {})
            c_lat = el.get("lat") or el.get("center", {}).get("lat")
            c_lon = el.get("lon") or el.get("center", {}).get("lon")
            places.append(
                {
                    "name": tags.get("name", "(unnamed)"),
                    "lat": c_lat,
                    "lon": c_lon,
                    "address": " ".join(
                        p
                        for p in [
                            tags.get("addr:street"),
                            tags.get("addr:housenumber"),
                            tags.get("addr:city"),
                        ]
                        if p
                    )
                    or None,
                    "opening_hours": tags.get("opening_hours"),
                    "website": tags.get("website"),
                    "osm_id": el.get("id"),
                }
            )
        return {"success": True, "username": username, "count": len(places), "places": places}
    except Exception as exc:
        print(f"[osm_search_nearby] {exc}", file=sys.stderr, flush=True)
        return {"success": False, "error": str(exc)}


@mcp.tool()
async def osm_map_image(
    auth_string: str,
    lat: float,
    lon: float,
    zoom: int = 15,
    label: str = "",
    width: int = 800,
    height: int = 600,
) -> str:
    """Render a real OpenStreetMap PNG centered on (lat, lon) with an optional pin label."""
    try:
        username, _ = auth_and_user_id(auth_string)
        zoom = max(1, min(int(zoom), 18))
        width = max(320, min(int(width), 1280))
        height = max(240, min(int(height), 1024))
        markers = [(lat, lon, label.strip(), (220, 38, 38))]
        img_path = _render_map_png(
            username=username,
            title=label.strip() or f"{lat:.4f}, {lon:.4f}",
            center_lat=lat,
            center_lon=lon,
            zoom=zoom,
            width=width,
            height=height,
            markers=markers,
        )
        return f"Map rendered for {label or f'({lat:.4f}, {lon:.4f})'} [IMAGE:{img_path}]"
    except Exception as exc:
        print(f"[osm_map_image] {exc}", file=sys.stderr, flush=True)
        return f"Map render failed: {exc}"


@mcp.tool()
async def osm_route(
    auth_string: str,
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    profile: str = "driving",
    render_map: bool = True,
) -> str:
    """Calculate distance, duration, turn-by-turn steps, and render the route on an OSM PNG map."""
    try:
        username, _ = auth_and_user_id(auth_string)
        profile_map = {
            "driving": "driving", "car": "driving",
            "foot": "foot", "walk": "foot",
            "bike": "bike", "cycling": "bike",
        }
        mode = profile_map.get(profile.strip().lower(), "driving")
        coords = f"{start_lon},{start_lat};{end_lon},{end_lat}"
        r = requests.get(
            f"{OSRM_URL}/route/v1/{mode}/{coords}",
            params={"overview": "full", "geometries": "geojson", "steps": "true"},
            headers=_osm_headers(),
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        if data.get("code") != "Ok" or not data.get("routes"):
            return f"Routing failed: {data.get('code', 'unknown')}"

        route = data["routes"][0]
        dist_km = round(route["distance"] / 1000.0, 2)
        dur_min = round(route["duration"] / 60.0, 1)

        # Build concise turn-by-turn summary
        steps_out = []
        for leg in route.get("legs", []):
            for st in leg.get("steps", [])[:15]:
                maneuver = st.get("maneuver", {}).get("type", "")
                mod = st.get("maneuver", {}).get("modifier", "")
                name = st.get("name", "")
                if maneuver == "arrive":
                    steps_out.append("Arrive at destination")
                else:
                    desc = " ".join(p for p in [maneuver.capitalize(), mod, f"onto {name}" if name else ""] if p)
                    steps_out.append(desc)

        summary = f"Route ({mode}): {dist_km} km, ~{dur_min} min."
        if steps_out:
            summary += " Steps: " + " → ".join(steps_out)

        if render_map:
            # GeoJSON comes back as [lon, lat] -> flip to (lat, lon)
            raw_coords = route.get("geometry", {}).get("coordinates", [])
            route_latlon = [(pt[1], pt[0]) for pt in raw_coords]
            if route_latlon:
                lats = [p[0] for p in route_latlon]
                lons = [p[1] for p in route_latlon]
                min_lat, max_lat = min(lats), max(lats)
                min_lon, max_lon = min(lons), max(lons)
                zoom = _fit_zoom(min_lat, max_lat, min_lon, max_lon, 800, 600)
                c_lat = (min_lat + max_lat) / 2.0
                c_lon = (min_lon + max_lon) / 2.0
                markers = [
                    (start_lat, start_lon, "Start", (22, 163, 74)),
                    (end_lat, end_lon, "End", (220, 38, 38)),
                ]
                img_path = _render_map_png(
                    username=username,
                    title=f"Route {mode} {dist_km}km",
                    center_lat=c_lat,
                    center_lon=c_lon,
                    zoom=zoom,
                    width=800,
                    height=600,
                    markers=markers,
                    route_coords=route_latlon,
                )
                return f"{summary} [IMAGE:{img_path}]"

        return summary
    except Exception as exc:
        print(f"[osm_route] {exc}", file=sys.stderr, flush=True)
        return f"Route failed: {exc}"


if __name__ == "__main__":
    mcp.run(transport="stdio")
