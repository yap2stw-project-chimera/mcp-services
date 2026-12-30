#!/usr/bin/env python3
"""
Per-user Treblo v3 Song Generator MCP Server (FastMCP).
Looks up the user's Treblo API key in MySQL `user_song_auths` (falls back to TREBLO_API_KEY).
Returns immediately with [SONG_JOB:<task_id>] so HA Assist never times out.

Usage:
  mcp-proxy --host 127.0.0.1 --port 7004 -- python3 /home/sophia/mcp-servers/song_gen/server.py
"""
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

import pymysql
import requests
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from nacl.bindings import crypto_aead_xchacha20poly1305_ietf_decrypt

load_dotenv()

mcp = FastMCP("song_gen")

TREBLO_API_BASE = "https://api.treblo.com/v1"
FALLBACK_TREBLO_KEY = os.getenv("TREBLO_API_KEY", "").strip()

SALT_DAEMON_URL = os.getenv("SALT_DAEMON_URL", "http://127.0.0.1:8765/salt")
SALT_DAEMON_TOKEN = os.getenv("SALT_DAEMON_TOKEN", "").strip()
_cached_salt: str | None = None

SONGS_DIR = Path(os.getenv("SONG_HISTORY_DIR", "/home/sophia/songs"))
SONGS_DIR.mkdir(parents=True, exist_ok=True)
JOBS_FILE = SONGS_DIR / "jobs.json"
_file_lock = threading.Lock()

MYSQL_HOST = os.getenv("MYSQL_HOST")
MYSQL_USER = os.getenv("MYSQL_USER")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD")
MYSQL_DATABASE = os.getenv("MYSQL_DATABASE")


def log(tag: str, msg: str) -> None:
    print(f"[{tag}] {msg}", file=sys.stderr, flush=True)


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


def slugify(text: str, max_len: int = 40, fallback: str = "song") -> str:
    text = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return text[:max_len].strip("-") if text else fallback


def _update_job(job_id: str, updates: dict) -> None:
    with _file_lock:
        data = {}
        if JOBS_FILE.is_file():
            try:
                data = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        job = data.get(job_id, {})
        job.update(updates)
        data[job_id] = job
        JOBS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _get_db_conn():
    if not (MYSQL_HOST and MYSQL_DATABASE):
        return None
    return pymysql.connect(
        host=MYSQL_HOST,
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        database=MYSQL_DATABASE,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


def _ensure_songs_table() -> None:
    try:
        conn = _get_db_conn()
        if not conn:
            return
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS songs (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        task_id VARCHAR(128) NOT NULL UNIQUE,
                        user_id INT NULL,
                        discord_id BIGINT NULL,
                        user_name VARCHAR(255) NULL,
                        provider VARCHAR(32) NOT NULL DEFAULT 'treblo',
                        title VARCHAR(255) NULL,
                        prompt TEXT NULL,
                        style VARCHAR(512) NULL,
                        lyrics MEDIUMTEXT NULL,
                        instrumental TINYINT(1) NOT NULL DEFAULT 0,
                        output_format VARCHAR(16) NOT NULL DEFAULT 'mp3',
                        status VARCHAR(32) NOT NULL DEFAULT 'pending',
                        error_message TEXT NULL,
                        file_path VARCHAR(512) NULL,
                        audio_url TEXT NULL,
                        mime_type VARCHAR(64) NOT NULL DEFAULT 'audio/mpeg',
                        file_size INT NULL,
                        audio_blob LONGBLOB NULL,
                        metadata_json LONGTEXT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        finished_at DATETIME NULL,
                        INDEX idx_songs_discord_id (discord_id),
                        INDEX idx_songs_status (status)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """
                )
        finally:
            conn.close()
    except Exception as e:
        log("db", f"Failed to ensure songs table: {e}")


def _db_insert_song_pending(
    task_id: str,
    discord_id: str,
    user_name: str,
    title: str,
    prompt: str,
    style: str,
    lyrics: str,
    instrumental: bool,
    output_format: str,
    file_path: str,
) -> None:
    try:
        conn = _get_db_conn()
        if not conn:
            return
        did = int(str(discord_id).strip()) if str(discord_id).strip().isdigit() else None
        try:
            with conn.cursor() as cur:
                user_id = None
                if did is not None:
                    cur.execute("SELECT id FROM users WHERE discord_id = %s LIMIT 1", (did,))
                    row = cur.fetchone()
                    user_id = row["id"] if row else None
                if user_id is None and user_name:
                    cur.execute("SELECT id FROM users WHERE name = %s LIMIT 1", (user_name.strip(),))
                    row = cur.fetchone()
                    user_id = row["id"] if row else None

                cur.execute(
                    """
                    INSERT INTO songs
                        (task_id, user_id, discord_id, user_name, title, prompt, style, lyrics,
                         instrumental, output_format, status, file_path)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s)
                    ON DUPLICATE KEY UPDATE
                        title=VALUES(title),
                        prompt=VALUES(prompt),
                        style=VALUES(style),
                        lyrics=VALUES(lyrics),
                        instrumental=VALUES(instrumental),
                        output_format=VALUES(output_format),
                        file_path=VALUES(file_path)
                    """,
                    (
                        task_id,
                        user_id,
                        did,
                        user_name,
                        title,
                        prompt,
                        style,
                        lyrics,
                        int(bool(instrumental)),
                        output_format,
                        file_path,
                    ),
                )
        finally:
            conn.close()
    except Exception as e:
        log("db", f"Failed to insert pending song {task_id}: {e}")


def _db_update_song_done(
    task_id: str,
    file_path: str,
    audio_url: str,
    lyrics: str,
    style: str,
    output_format: str,
    audio_bytes: bytes,
    metadata: dict,
) -> None:
    mime_map = {"mp3": "audio/mpeg", "wav": "audio/wav", "flac": "audio/flac", "ogg": "audio/ogg"}
    mime_type = mime_map.get((output_format or "mp3").lower(), "application/octet-stream")
    try:
        conn = _get_db_conn()
        if not conn:
            return
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE songs
                    SET status='done',
                        file_path=%s,
                        audio_url=%s,
                        lyrics=IF(%s != '', %s, lyrics),
                        style=IF(%s != '', %s, style),
                        mime_type=%s,
                        file_size=%s,
                        audio_blob=%s,
                        metadata_json=%s,
                        finished_at=NOW()
                    WHERE task_id=%s
                    """,
                    (
                        file_path,
                        audio_url,
                        lyrics or "",
                        lyrics or "",
                        style or "",
                        style or "",
                        mime_type,
                        len(audio_bytes),
                        audio_bytes,
                        json.dumps(metadata, ensure_ascii=False),
                        task_id,
                    ),
                )
        finally:
            conn.close()
    except Exception as e:
        log("db", f"Failed to save song blob/metadata for {task_id}: {e}")


def _db_update_song_failed(task_id: str, error_message: str) -> None:
    try:
        conn = _get_db_conn()
        if not conn:
            return
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE songs
                    SET status='failed',
                        error_message=%s,
                        finished_at=NOW()
                    WHERE task_id=%s
                    """,
                    (error_message[:2000], task_id),
                )
        finally:
            conn.close()
    except Exception as e:
        log("db", f"Failed to update failed song {task_id}: {e}")


_ensure_songs_table()


def _get_user_treblo_auth(discord_id: str = "", user_name: str = "") -> tuple[str | None, str, bool]:
    """
    Returns (api_key, output_format, default_instrumental) for the user.
    Looks up `user_song_auths` by discord_id first, then by users.name.
    """
    if MYSQL_HOST and MYSQL_DATABASE:
        try:
            conn = pymysql.connect(
                host=MYSQL_HOST,
                user=MYSQL_USER,
                password=MYSQL_PASSWORD,
                database=MYSQL_DATABASE,
                cursorclass=pymysql.cursors.DictCursor,
                autocommit=True,
            )
            try:
                with conn.cursor() as cur:
                    if discord_id and str(discord_id).strip().isdigit():
                        cur.execute(
                            """
                            SELECT a.api_key, a.output_format, a.default_instrumental
                            FROM user_song_auths a
                            JOIN users u ON u.id = a.user_id
                            WHERE u.discord_id = %s AND a.provider = 'treblo'
                            LIMIT 1
                            """,
                            (int(str(discord_id).strip()),),
                        )
                        row = cur.fetchone()
                        if row and row.get("api_key"):
                            return (
                                salt_decrypt(row["api_key"].strip()),
                                (row.get("output_format") or "mp3").lower(),
                                bool(row.get("default_instrumental")),
                            )

                    if user_name and user_name.strip():
                        cur.execute(
                            """
                            SELECT a.api_key, a.output_format, a.default_instrumental
                            FROM user_song_auths a
                            JOIN users u ON u.id = a.user_id
                            WHERE u.name = %s AND a.provider = 'treblo'
                            LIMIT 1
                            """,
                            (user_name.strip(),),
                        )
                        row = cur.fetchone()
                        if row and row.get("api_key"):
                            return (
                                salt_decrypt(row["api_key"].strip()),
                                (row.get("output_format") or "mp3").lower(),
                                bool(row.get("default_instrumental")),
                            )
            finally:
                conn.close()
        except Exception as e:
            log("db", f"Failed to look up Treblo auth: {e}")

    if FALLBACK_TREBLO_KEY:
        return FALLBACK_TREBLO_KEY, "mp3", False
    return None, "mp3", False


def _poll_and_download(task_id: str, api_key: str, out_path: Path, timeout: int = 300) -> None:
    headers = {"Authorization": f"Bearer {api_key}"}
    deadline = time.time() + timeout
    try:
        log("song_gen", f"Polling Treblo task {task_id} -> {out_path}")
        status = ""
        while time.time() < deadline:
            r = requests.get(
                f"{TREBLO_API_BASE}/generations/status/{task_id}",
                headers=headers,
                params={"wait": 30},
                timeout=45,
            )
            r.raise_for_status()
            status = r.json()
            if status in ("SUCCESS", "FAILURE"):
                break

        if status != "SUCCESS":
            err_msg = f"Treblo task ended with status={status}"
            if status == "FAILURE":
                try:
                    info = requests.get(
                        f"{TREBLO_API_BASE}/generations/{task_id}",
                        headers=headers,
                        timeout=30,
                    ).json()
                    err_msg = info.get("error_message") or err_msg
                except Exception:
                    pass
            _db_update_song_failed(task_id, err_msg)
            _update_job(task_id, {
                "status": "failed",
                "error": err_msg,
                "finished_at": datetime.now().isoformat(),
            })
            return

        song_data = requests.get(
            f"{TREBLO_API_BASE}/generations/{task_id}",
            headers=headers,
            timeout=30,
        ).json()
        song_paths = song_data.get("song_paths") or []
        if not song_paths:
            raise RuntimeError("Treblo returned SUCCESS but song_paths was empty.")

        audio_url = song_paths[0]
        audio_chunks = []
        with requests.get(audio_url, stream=True, timeout=120) as audio:
            audio.raise_for_status()
            with open(out_path, "wb") as f:
                for chunk in audio.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
                        audio_chunks.append(chunk)
        audio_bytes = b"".join(audio_chunks)

        resolved_style = str(song_data.get("style") or song_data.get("tags") or "")
        _db_update_song_done(
            task_id=task_id,
            file_path=str(out_path),
            audio_url=audio_url,
            lyrics=song_data.get("lyrics", ""),
            style=resolved_style,
            output_format=out_path.suffix.lstrip("."),
            audio_bytes=audio_bytes,
            metadata=song_data,
        )

        _update_job(task_id, {
            "status": "done",
            "file_path": str(out_path),
            "lyrics": song_data.get("lyrics", ""),
            "finished_at": datetime.now().isoformat(),
        })
        log("song_gen", f"Downloaded Treblo song {task_id} -> {out_path}")
    except Exception as e:
        log("song_gen", f"Task {task_id} failed: {e}")
        _db_update_song_failed(task_id, str(e))
        _update_job(task_id, {
            "status": "failed",
            "error": str(e),
            "finished_at": datetime.now().isoformat(),
        })


@mcp.tool()
def generate_song(
    prompt: str,
    user: str = "unknown",
    discord_id: str = "",
    title: str = "untitled",
    lyrics: str = "",
    style: str = "",
    instrumental: bool | None = None,
) -> str:
    """Start a Treblo v3 song generation in the background using the user's saved API key.

    Returns immediately with [SONG_JOB:<task_id>] so Discord can deliver the MP3 when ready.

    Args:
        prompt: Description of the song (mood, genre, theme).
        user: Discord display name of the user requesting the song.
        discord_id: Discord user ID of the requester (for looking up their Treblo API key).
        title: Short title for the song (used in the saved filename).
        lyrics: Optional custom lyrics (leave empty to let Treblo's Polly write them for free).
        instrumental: Set True for no vocals (cannot be combined with lyrics).
    """
    api_key, output_format, default_instrumental = _get_user_treblo_auth(discord_id, user)
    if not api_key:
        return (
            "No Treblo API key is configured for your account yet. "
            "Please save your key on the Aurum Song Auth web page and try again."
        )

    use_instrumental = default_instrumental if instrumental is None else bool(instrumental)
    payload: dict = {
        "prompt": prompt,
        "output_format": output_format or "mp3",
    }
    if lyrics and lyrics.strip() and not use_instrumental:
        payload["lyrics"] = lyrics.strip()
    elif use_instrumental:
        payload["instrumental"] = True

    try:
        resp = requests.post(
            f"{TREBLO_API_BASE}/generations/v3",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=30,
        )
        resp.raise_for_status()
        task_id = resp.json()["task_id"]
    except Exception as e:
        return f"Failed to start Treblo generation: {e}"

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_user = slugify(user, max_len=24, fallback="unknown")
    safe_title = slugify(title, max_len=40, fallback="song")
    ext = output_format or "mp3"
    out_path = SONGS_DIR / f"{timestamp}-{safe_user}-{safe_title}.{ext}"

    _db_insert_song_pending(
        task_id=task_id,
        discord_id=discord_id,
        user_name=user,
        title=title,
        prompt=prompt,
        style=style,
        lyrics=lyrics,
        instrumental=use_instrumental,
        output_format=ext,
        file_path=str(out_path),
    )

    _update_job(task_id, {
        "job_id": task_id,
        "status": "pending",
        "user": user,
        "title": title,
        "prompt": prompt,
        "style": style,
        "file_path": str(out_path),
        "created_at": datetime.now().isoformat(),
    })

    t = threading.Thread(
        target=_poll_and_download,
        args=(task_id, api_key, out_path),
        daemon=True,
    )
    t.start()

    return (
        f"Song '{title}' is now being generated in the background. "
        f"Include the exact tag [SONG_JOB:{task_id}] in your reply so Discord delivers the {ext.upper()} when ready."
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
