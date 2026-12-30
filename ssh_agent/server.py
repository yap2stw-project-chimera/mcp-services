#!/usr/bin/env python3
"""
AwoAwo MCP Server — Strict JSON RPC over forced-command SSH.
Full stack: Docker + Libvirt + Systemd (system & user) + Network + Scripts + FS
+ safe replace/patch + read-only git awareness + safe git write (add/commit/pull/push).
"""

import asyncio
import base64
import json
import os
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import asyncssh
import requests
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

load_dotenv()

INACTIVITY_TIMEOUT_MINUTES = 30
CLEANUP_INTERVAL_SECONDS = 60


class TokenAuthManager:
    def __init__(self):
        self.auth_api_url = os.getenv("SSH_AUTH_API_URL", "http://localhost/ch_sys/ssh_auth_api.php")
        self.api_key = os.getenv("SSH_AUTH_API_KEY", "foobar")

    def parse(self, auth_string: str) -> tuple[str, str]:
        if "@" not in auth_string:
            raise ValueError("Auth string must be username@token")
        user, tok = auth_string.split("@", 1)
        return user.strip(), tok.strip()

    def _post(self, payload: Dict[str, Any]) -> Any:
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"}
        r = requests.post(self.auth_api_url, headers=headers, json=payload, timeout=10)
        if r.status_code != 200:
            raise RuntimeError(f"Auth API error {r.status_code}: {r.text}")
        return r.json()

    async def get_available_machines(self, auth_string: str) -> List[Dict]:
        user, tok = self.parse(auth_string)
        return self._post({"action": "get_machines", "username": user, "token": tok})

    async def get_ssh_credentials(self, auth_string: str, machine_id: str) -> Dict:
        user, tok = self.parse(auth_string)
        return self._post({"action": "get_credentials", "username": user, "token": tok, "machine_id": machine_id})


class ConnectionManager:
    def __init__(self):
        self.connections: Dict[str, asyncssh.SSHClientConnection] = {}
        self.metadata: Dict[str, Dict[str, Any]] = {}

    def add(self, cid: str, conn: asyncssh.SSHClientConnection, username: str, server_name: str):
        self.connections[cid] = conn
        self.metadata[cid] = {
            "username": username,
            "server_name": server_name,
            "started_at": datetime.utcnow().isoformat(),
            "last_activity": datetime.utcnow(),
        }

    def get(self, cid: str, username: str) -> Optional[asyncssh.SSHClientConnection]:
        meta = self.metadata.get(cid)
        if not meta or meta.get("username") != username:
            return None
        meta["last_activity"] = datetime.utcnow()
        return self.connections.get(cid)

    def remove(self, cid: str):
        self.connections.pop(cid, None)
        self.metadata.pop(cid, None)

    async def cleanup(self):
        now = datetime.utcnow()
        for cid in list(self.connections.keys()):
            if now - self.metadata[cid]["last_activity"] > timedelta(minutes=INACTIVITY_TIMEOUT_MINUTES):
                try:
                    self.connections[cid].close()
                finally:
                    self.remove(cid)


mcp = FastMCP("AwoAwo SSH Aware Agent")
auth_manager = TokenAuthManager()
conn_mgr = ConnectionManager()


async def _rpc(auth_string: str, connection_id: str, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    try:
        user, _ = auth_manager.parse(auth_string)
        conn = conn_mgr.get(connection_id, user)
        if not conn:
            return {"ok": False, "error": "CONNECTION_NOT_FOUND"}
        res = await conn.run("", input=json.dumps({"method": method, "params": params or {}}), check=False)
        out = (res.stdout or "").strip()
        if not out:
            err = (res.stderr or "").strip()
            return {"ok": False, "error": f"EMPTY_AGENT_RESPONSE: {err}" if err else "EMPTY_AGENT_RESPONSE"}
        return json.loads(out)
    except json.JSONDecodeError:
        return {"ok": False, "error": "INVALID_AGENT_RESPONSE"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# --- Connection Management ---

@mcp.tool()
async def get_available_machines(auth_string: str) -> Dict[str, Any]:
    """List servers owned by the authenticated user."""
    try:
        machines = await auth_manager.get_available_machines(auth_string)
        return {"ok": True, "machines": machines}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def establish_connection(auth_string: str, machine_id: str) -> Dict[str, Any]:
    """Open an SSH session to the host's forced-command agent."""
    try:
        creds = await auth_manager.get_ssh_credentials(auth_string, machine_id)
        conn = await asyncssh.connect(
            host=creds["host"].strip(),
            port=int(creds["port"]),
            username=creds["username"],
            client_keys=[asyncssh.import_private_key(creds["privateKey"])],
            known_hosts=None,
        )
        user, _ = auth_manager.parse(auth_string)
        cid = f"{user}_{machine_id}_{int(time.time())}"
        conn_mgr.add(cid, conn, user, creds.get("name", machine_id))
        return {"ok": True, "connection_id": cid, "server_name": creds.get("name", machine_id)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
async def close_connection(auth_string: str, connection_id: str) -> Dict[str, Any]:
    """Close an active SSH session owned by the user."""
    try:
        user, _ = auth_manager.parse(auth_string)
        conn = conn_mgr.get(connection_id, user)
        if not conn:
            return {"ok": False, "error": "CONNECTION_NOT_FOUND"}
        conn.close()
        conn_mgr.remove(connection_id)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# --- Policy, Telemetry & Network ---

@mcp.tool()
async def get_host_policy(auth_string: str, connection_id: str) -> Dict[str, Any]:
    """Read the host's active policy.json summary."""
    return await _rpc(auth_string, connection_id, "get_policy")


@mcp.tool()
async def system_info(auth_string: str, connection_id: str) -> Dict[str, Any]:
    """Fetch allowed system telemetry (hostname, uptime, CPU, RAM, disk, processes)."""
    return await _rpc(auth_string, connection_id, "system_info")


@mcp.tool()
async def network_info(auth_string: str, connection_id: str) -> Dict[str, Any]:
    """Fetch allowed network info (selected interfaces, routes, ports, DNS, UFW status)."""
    return await _rpc(auth_string, connection_id, "network_info")


@mcp.tool()
async def net_ping(auth_string: str, connection_id: str, host: str, count: int = 3) -> Dict[str, Any]:
    """Ping a target host if allow_ping is enabled in policy.json."""
    return await _rpc(auth_string, connection_id, "net_ping", {"host": host, "count": count})


# --- Systemd (System & User Scopes) ---

@mcp.tool()
async def service_status(auth_string: str, connection_id: str, service: str) -> Dict[str, Any]:
    """Check active status of an allowlisted systemd service (system or user scope)."""
    return await _rpc(auth_string, connection_id, "service_status", {"service": service})


@mcp.tool()
async def service_logs(auth_string: str, connection_id: str, service: str, lines: int = 50) -> Dict[str, Any]:
    """Fetch journalctl logs for an allowlisted systemd service (system or user scope)."""
    return await _rpc(auth_string, connection_id, "service_logs", {"service": service, "lines": lines})


@mcp.tool()
async def service_action(auth_string: str, connection_id: str, service: str, action: str) -> Dict[str, Any]:
    """Run start/stop/restart/reload on an allowlisted systemd service."""
    return await _rpc(auth_string, connection_id, "service_action", {"service": service, "action": action})


# --- Docker (Logs, Stats, Power & Snapshots) ---

@mcp.tool()
async def docker_list(auth_string: str, connection_id: str) -> Dict[str, Any]:
    """List allowlisted Docker containers."""
    return await _rpc(auth_string, connection_id, "docker_list")


@mcp.tool()
async def docker_logs(auth_string: str, connection_id: str, container: str, lines: int = 50) -> Dict[str, Any]:
    """Tail logs of an allowlisted Docker container."""
    return await _rpc(auth_string, connection_id, "docker_logs", {"container": container, "lines": lines})


@mcp.tool()
async def docker_stats(auth_string: str, connection_id: str, container: str) -> Dict[str, Any]:
    """Fetch live resource stats for an allowlisted Docker container."""
    return await _rpc(auth_string, connection_id, "docker_stats", {"container": container})


@mcp.tool()
async def docker_action(auth_string: str, connection_id: str, container: str, action: str) -> Dict[str, Any]:
    """Run start/stop/restart on an allowlisted Docker container."""
    return await _rpc(auth_string, connection_id, "docker_action", {"container": container, "action": action})


@mcp.tool()
async def docker_snapshot_create(auth_string: str, connection_id: str, container: str, tag: str) -> Dict[str, Any]:
    """Commit a snapshot image (awoawo-snap/<container>:<tag>) of an allowlisted Docker container."""
    return await _rpc(auth_string, connection_id, "docker_snapshot_create", {"container": container, "tag": tag})


@mcp.tool()
async def docker_snapshot_list(auth_string: str, connection_id: str, container: str) -> Dict[str, Any]:
    """List snapshots created for an allowlisted Docker container."""
    return await _rpc(auth_string, connection_id, "docker_snapshot_list", {"container": container})


# --- Libvirt VMs (Power, Screenshots & Snapshots) ---

@mcp.tool()
async def vm_list(auth_string: str, connection_id: str) -> Dict[str, Any]:
    """List allowlisted Libvirt virtual machines, states, and interface IPs."""
    return await _rpc(auth_string, connection_id, "vm_list")


@mcp.tool()
async def vm_action(auth_string: str, connection_id: str, vm: str, action: str) -> Dict[str, Any]:
    """Run start/shutdown/destroy/suspend/resume/reboot on an allowlisted Libvirt VM."""
    return await _rpc(auth_string, connection_id, "vm_action", {"vm": vm, "action": action})


@mcp.tool()
async def vm_screenshot(auth_string: str, connection_id: str, vm: str) -> Dict[str, Any]:
    """Capture a PNG screenshot of an allowlisted Libvirt VM, save it locally, and return an [IMAGE:...] tag."""
    res = await _rpc(auth_string, connection_id, "vm_screenshot", {"vm": vm})
    if not res.get("ok"):
        return res
    data = res.get("data", {})
    b64 = data.get("base64")
    if not b64:
        return {"ok": False, "error": "NO_IMAGE_DATA"}

    out_dir = os.getenv("IMAGE_HISTORY_DIR", "/home/sophia/images")
    os.makedirs(out_dir, exist_ok=True)
    safe_vm = "".join(c for c in vm if c.isalnum() or c in "._-") or "vm"
    path = os.path.join(out_dir, f"vm_{safe_vm}_{int(time.time())}.png")
    with open(path, "wb") as f:
        f.write(base64.b64decode(b64))

    return {
        "ok": True,
        "vm": vm,
        "image_path": path,
        "bytes": data.get("bytes", 0),
        "tag": f"[IMAGE:{path}]",
    }


@mcp.tool()
async def vm_snapshot_list(auth_string: str, connection_id: str, vm: str) -> Dict[str, Any]:
    """List snapshots of an allowlisted Libvirt VM."""
    return await _rpc(auth_string, connection_id, "vm_snapshot_list", {"vm": vm})


@mcp.tool()
async def vm_snapshot_action(auth_string: str, connection_id: str, vm: str, action: str, snapshot: str) -> Dict[str, Any]:
    """Create, revert, or delete a snapshot on an allowlisted Libvirt VM."""
    return await _rpc(auth_string, connection_id, "vm_snapshot_action", {"vm": vm, "action": action, "snapshot": snapshot})


# --- Custom Allowlisted Scripts ---

@mcp.tool()
async def run_script(auth_string: str, connection_id: str, script: str) -> Dict[str, Any]:
    """Execute an allowlisted script from ~/.local/share/awoawo-agent/scripts/."""
    return await _rpc(auth_string, connection_id, "run_script", {"script": script})


# --- Jailed Filesystem (RW ~/awoawo + RO dirs) ---

@mcp.tool()
async def list_dir(auth_string: str, connection_id: str, path: str = "") -> Dict[str, Any]:
    """List directory contents inside ~/awoawo or allowlisted RO directories."""
    return await _rpc(auth_string, connection_id, "list_dir", {"path": path})


@mcp.tool()
async def read_file(auth_string: str, connection_id: str, path: str) -> Dict[str, Any]:
    """Read a file inside ~/awoawo or allowlisted RO directories, and cache a downloadable copy."""
    res = await _rpc(auth_string, connection_id, "read_file", {"path": path})
    if not res.get("ok"):
        return res
    data = res.get("data", {})
    content = data.get("content", "")

    out_dir = os.getenv("FILE_EXPORT_DIR", "/home/sophia/exports")
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.basename(data.get("path") or path) or "file.txt"
    safe = "".join(c for c in base if c.isalnum() or c in "._-") or "file.txt"
    local_path = os.path.join(out_dir, f"{int(time.time())}_{safe}")
    with open(local_path, "w", encoding="utf-8") as f:
        f.write(content)

    return {
        "ok": True,
        "path": data.get("path", path),
        "content": content,
        "local_path": local_path,
        "tag": f"[FILE:{local_path}]",
    }


@mcp.tool()
async def write_file(auth_string: str, connection_id: str, path: str, content: str) -> Dict[str, Any]:
    """Write a file inside the RW share directory (default ~/awoawo)."""
    return await _rpc(auth_string, connection_id, "write_file", {"path": path, "content": content})


@mcp.tool()
async def replace_in_file(
    auth_string: str,
    connection_id: str,
    path: str,
    old: str,
    new: str,
    regex: bool = False,
    count: int = 0,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Safe sed-like search/replace inside rw_dir. Set dry_run=True to preview the diff without writing."""
    return await _rpc(auth_string, connection_id, "replace_in_file", {
        "path": path,
        "old": old,
        "new": new,
        "regex": regex,
        "count": count,
        "dry_run": dry_run,
    })


@mcp.tool()
async def patch_file(
    auth_string: str,
    connection_id: str,
    path: str,
    patch: str,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Apply a unified diff patch to a file inside rw_dir using `patch --forward`. Set dry_run=True to test."""
    return await _rpc(auth_string, connection_id, "patch_file", {
        "path": path,
        "patch": patch,
        "dry_run": dry_run,
    })


@mcp.tool()
async def git_info(
    auth_string: str,
    connection_id: str,
    path: str = "",
    action: str = "status",
) -> Dict[str, Any]:
    """Read-only git awareness inside rw_dir/ro_dirs. action: status, diff, diff_staged, log, branch."""
    return await _rpc(auth_string, connection_id, "git_info", {
        "path": path,
        "action": action,
    })


@mcp.tool()
async def git_write(
    auth_string: str,
    connection_id: str,
    action: str,
    path: str = "",
    message: str = "",
    files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Run safe git write actions strictly inside rw_dir. action: add, commit, pull (--ff-only), push."""
    return await _rpc(auth_string, connection_id, "git_write", {
        "action": action,
        "path": path,
        "message": message,
        "files": files or [],
    })


async def _monitor():
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
        await conn_mgr.cleanup()


async def main():
    asyncio.create_task(_monitor())
    await mcp.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
