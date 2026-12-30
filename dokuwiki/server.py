#!/usr/bin/env python3
import hashlib
import os
import re
from pathlib import Path
from typing import List, Optional

import mysql.connector
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DOKUWIKI_ROOT = Path(os.environ.get("DOKUWIKI_ROOT", "/var/www/dokuwiki")).resolve()
PAGES_DIR = DOKUWIKI_ROOT / "data" / "pages"
PLUGINS_DIR = DOKUWIKI_ROOT / "lib" / "plugins"
ENV_PATH = BASE_DIR / ".env"

mcp = FastMCP("dokuwiki-mysql-mcp")


def get_db():
    return mysql.connector.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ.get("DB_PORT", 3306)),
        database=os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
    )


def page_id_to_path(page_id: str) -> Path:
    """Convert a DokuWiki page ID (e.g. 'ns:sub:page') to a safe filesystem path."""
    clean_id = re.sub(r"[^a-zA-Z0-9_:.\-]", "", page_id).lower().strip(":")
    rel_path = Path(*clean_id.split(":")).with_suffix(".txt")
    full_path = (PAGES_DIR / rel_path).resolve()
    if PAGES_DIR not in full_path.parents and full_path != PAGES_DIR:
        raise ValueError(f"Invalid page_id path traversal detected: {page_id}")
    return full_path


def extract_title(content: str, fallback: str) -> str:
    """Grab the first DokuWiki heading (====== Title ======) if present."""
    match = re.search(r"^\s*={2,6}\s*(.+?)\s*={2,6}\s*$", content, re.MULTILINE)
    return match.group(1).strip() if match else fallback


def hash_content(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def markdown_to_dokuwiki(text: str) -> str:
    """Convert common Markdown artifacts to clean DokuWiki markup."""
    lines = text.replace("\r\n", "\n").splitlines()
    out = []

    for line in lines:
        stripped = line.strip()

        # Horizontal rules (em-dash or markdown ---)
        if stripped in ("—", "--", "---", "***"):
            out.append("----")
            continue

        # Headings: # -> ======, ## -> =====, ### -> ====
        h_match = re.match(r"^(#{1,5})\s+(.*?)\s*#*$", line)
        if h_match:
            level = len(h_match.group(1))
            title = h_match.group(2).strip()
            eq = "=" * (7 - level)
            out.append(f"{eq} {title} {eq}")
            continue

        # Unordered list items: * item or - item -> "  * item"
        ul_match = re.match(r"^(\s*)[*-]\s+(.*)$", line)
        if ul_match:
            indent = "  " * (len(ul_match.group(1)) // 2 + 1)
            out.append(f"{indent}* {ul_match.group(2)}")
            continue

        # Ordered list items: 1. item -> "  - item"
        ol_match = re.match(r"^(\s*)\d+\.\s+(.*)$", line)
        if ol_match:
            indent = "  " * (len(ol_match.group(1)) // 2 + 1)
            out.append(f"{indent}- {ol_match.group(2)}")
            continue

        out.append(line)

    result = "\n".join(out)

    # Clean up common inline LaTeX arrows that break in plain DokuWiki
    result = result.replace(r"$\rightarrow$", "->").replace(r"$A \rightarrow B$", "A -> B")
    result = re.sub(r"\$([^$]+)\$", r"\1", result)

    # Convert inline code `foo` to DokuWiki monospace ''foo''
    result = re.sub(r"`([^`]+)`", r"''\1''", result)

    # Ensure blank line before headings and horizontal rules for clean spacing
    result = re.sub(r"([^\n])\n(={2,6} )", r"\1\n\n\2", result)
    result = re.sub(r"([^\n])\n(----)", r"\1\n\n\2", result)

    return result


@mcp.tool()
def read_page(page_id: str) -> str:
    """Read raw DokuWiki markup for a given page_id (e.g. 'start' or 'infra:ldap')."""
    path = page_id_to_path(page_id)
    if not path.exists():
        return f"Error: Page '{page_id}' not found at {path}."
    return path.read_text(encoding="utf-8")


@mcp.tool()
def write_page(
    page_id: str,
    content: str,
    summary: Optional[str] = None,
    tags: Optional[List[str]] = None,
) -> str:
    """Create or update a DokuWiki page and upsert its metadata/summary into MySQL.

    IMPORTANT: Use native DokuWiki syntax, NOT Markdown:
    - Headings: ====== H1 ======, ===== H2 =====, ==== H3 ====
    - Unordered list: two leading spaces + '* '
    - Ordered list: two leading spaces + '- '
    - Horizontal rule: ----
    - Bold: **text**, Italic: //text//, Inline code: ''code''
    - Always put blank lines between headings, paragraphs, and lists.
    """
    content = markdown_to_dokuwiki(content)
    path = page_id_to_path(page_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")

    clean_id = page_id.lower().strip(":")
    title = extract_title(content, clean_id)
    content_hash = hash_content(content)
    if summary is None:
        plain = re.sub(r"[=*#/\[\]{}|]", "", content).strip()
        summary = " ".join(plain.split())[:280]

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO dokuwiki_pages (page_id, title, summary, content_hash)
            VALUES (%s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                title = VALUES(title),
                summary = VALUES(summary),
                content_hash = VALUES(content_hash)
            """,
            (clean_id, title, summary, content_hash),
        )
        if tags is not None:
            cur.execute("DELETE FROM dokuwiki_tags WHERE page_id = %s", (clean_id,))
            for tag in tags:
                clean_tag = tag.strip().lower()
                if clean_tag:
                    cur.execute(
                        "INSERT IGNORE INTO dokuwiki_tags (page_id, tag) VALUES (%s, %s)",
                        (clean_id, clean_tag),
                    )
        conn.commit()
    finally:
        conn.close()

    return f"Saved '{clean_id}' and updated MySQL index."


@mcp.tool()
def index_all_pages() -> str:
    """Scan all .txt files under DOKUWIKI_ROOT/data/pages and sync into MySQL."""
    if not PAGES_DIR.exists():
        return f"Error: Pages directory does not exist: {PAGES_DIR}"

    indexed = 0
    conn = get_db()
    try:
        cur = conn.cursor()
        for txt_file in PAGES_DIR.rglob("*.txt"):
            rel = txt_file.relative_to(PAGES_DIR).with_suffix("")
            page_id = ":".join(rel.parts)
            content = txt_file.read_text(encoding="utf-8", errors="replace")
            content_hash = hash_content(content)

            cur.execute("SELECT content_hash FROM dokuwiki_pages WHERE page_id = %s", (page_id,))
            row = cur.fetchone()
            if row and row[0] == content_hash:
                continue

            title = extract_title(content, page_id)
            plain = re.sub(r"[=*#/\[\]{}|]", "", content).strip()
            auto_summary = " ".join(plain.split())[:280]

            cur.execute(
                """
                INSERT INTO dokuwiki_pages (page_id, title, summary, content_hash)
                VALUES (%s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    title = VALUES(title),
                    summary = COALESCE(summary, VALUES(summary)),
                    content_hash = VALUES(content_hash)
                """,
                (page_id, title, auto_summary, content_hash),
            )
            indexed += 1
        conn.commit()
    finally:
        conn.close()

    return f"Index sync complete. Updated/inserted {indexed} pages."


@mcp.tool()
def search_index(query: str, limit: int = 10) -> List[dict]:
    """Search the summarized MySQL index using FULLTEXT or LIKE fallback."""
    conn = get_db()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """
            SELECT page_id, title, summary, updated_at
            FROM dokuwiki_pages
            WHERE MATCH(page_id, title, summary) AGAINST (%s IN NATURAL LANGUAGE MODE)
               OR page_id LIKE %s
               OR title LIKE %s
            ORDER BY updated_at DESC
            LIMIT %s
            """,
            (query, f"%{query}%", f"%{query}%", limit),
        )
        return cur.fetchall()
    finally:
        conn.close()


@mcp.tool()
def install_plugin() -> str:
    """Install the mysqlindex action plugin into DOKUWIKI_ROOT/lib/plugins/mysqlindex/."""
    plugin_dir = PLUGINS_DIR / "mysqlindex"
    plugin_dir.mkdir(parents=True, exist_ok=True)

    info_txt = """base   mysqlindex
author Bram
date   2026-12-22
name   MySQL Index Sync
desc   Syncs saved DokuWiki pages to dokuwiki_pages MySQL table
url    https://yetanotherprojecttosavetheworld.org
"""

    action_php = f"""<?php
if (!defined('DOKU_INC')) die();

class action_plugin_mysqlindex extends DokuWiki_Action_Plugin {{

    public function register(Doku_Event_Handler $controller) {{
        $controller->register_hook('IO_WIKIPAGE_WRITE', 'AFTER', $this, 'handlePageWrite');
    }}

    public function handlePageWrite(Doku_Event $event, $param) {{
        $pageId  = $event->data[1] . ($event->data[1] ? ':' : '') . $event->data[2];
        $content = $event->data[0][1];
        if (empty(trim($content))) return;

        $envPath = '{ENV_PATH}';
        $env = is_readable($envPath) ? parse_ini_file($envPath) : [];
        if (!$env) return;

        $dsn = sprintf(
            'mysql:host=%s;port=%s;dbname=%s;charset=utf8mb4',
            $env['DB_HOST'] ?? '127.0.0.1',
            $env['DB_PORT'] ?? '3306',
            $env['DB_NAME'] ?? 'dokuwiki'
        );

        try {{
            $pdo = new PDO($dsn, $env['DB_USER'], $env['DB_PASSWORD'], [
                PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION
            ]);

            preg_match('/^\\s*={{2,6}}\\s*(.+?)\\s*={{2,6}}\\s*$/m', $content, $matches);
            $title = !empty($matches[1]) ? trim($matches[1]) : $pageId;
            $hash  = hash('sha256', $content);

            $stmt = $pdo->prepare(
                "INSERT INTO dokuwiki_pages (page_id, title, content_hash)
                 VALUES (:page_id, :title, :hash)
                 ON DUPLICATE KEY UPDATE title = VALUES(title), content_hash = VALUES(content_hash)"
            );
            $stmt->execute([
                ':page_id' => $pageId,
                ':title'   => $title,
                ':hash'    => $hash,
            ]);
        }} catch (PDOException $e) {{
            error_log('mysqlindex plugin error: ' . $e->getMessage());
        }}
    }}
}}
"""
    (plugin_dir / "plugin.info.txt").write_text(info_txt, encoding="utf-8")
    (plugin_dir / "action.php").write_text(action_php, encoding="utf-8")
    return f"Installed mysqlindex plugin to {plugin_dir}"


if __name__ == "__main__":
    mcp.run()
