"""
RustDeskMCP - FastMCP 3.4+ Server for RustDesk Remote Desktop Management

Provides natural language interface for RustDesk operations through FastMCP protocol.
"""

import asyncio
import logging
import os
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import psutil
from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastmcp import FastMCP
from pydantic import Field

from .api.v1.routes import router as api_v1_router
from .config import get_config
from .services.advanced_control import AdvancedControlService
from .services.rustdesk_service import RustDeskService
from .services.wol_service import WolService
from .tools_module import RustDeskTools
from .transport import run_server
from .web import setup_webapp

logger = logging.getLogger(__name__)
_START_TIME = time.time()

_READ_ONLY = {"readonly": True}
_MUTATING = {}


def _error_response(error: str, error_type: str = "general", **kwargs) -> dict[str, Any]:
    """Auto-logging error response - traceback logged before returning to caller."""
    logger.exception("Tool error: %s [%s]", error, error_type)
    return {"success": False, "error": error, "error_type": error_type, **kwargs}


def _match_excluded(rel_posix: str, patterns: list[str]) -> bool:
    """fnmatch a relative posix path against exclude patterns (any segment or basename)."""
    import fnmatch

    parts = rel_posix.split("/")
    candidates = [rel_posix, *parts]
    return any(fnmatch.fnmatch(c, p) for c in candidates for p in patterns)


def _walk_local_files(root: Path, recursive: bool, exclude: list[str]) -> dict[str, dict[str, Any]]:
    """Map relative-posix-path -> {size, mtime} for local files, honouring excludes."""
    out: dict[str, dict[str, Any]] = {}
    entries = root.rglob("*") if recursive else root.iterdir()
    for entry in entries:
        if not entry.is_file():
            continue
        try:
            rel = entry.relative_to(root).as_posix()
        except ValueError:
            continue
        if exclude and _match_excluded(rel, exclude):
            continue
        try:
            s = entry.stat()
        except OSError:
            continue
        out[rel] = {"size": s.st_size, "mtime": int(s.st_mtime)}
    return out


def _parse_fork_list_line(line: str) -> tuple[str, int, str] | None:
    """Parse one fork --list-dir line like '[FILE] name 123b' -> (name, size, kind)."""
    import re

    m = re.match(r"\[(FILE|DIR)\]\s+(.+?)\s+(\d+)b\s*$", line.strip())
    if not m:
        return None
    return m.group(2), int(m.group(3)), m.group(1).lower()


def _parse_remote_files(items: list[Any], exclude: list[str]) -> dict[str, dict[str, Any]]:
    """Normalise remote listing items (API dicts or fork display strings)."""
    out: dict[str, dict[str, Any]] = {}
    for f in items:
        if isinstance(f, dict):
            name = f.get("name", f.get("filename", ""))
            if not name:
                continue
            if exclude and _match_excluded(name, exclude):
                continue
            out[name] = {
                "size": f.get("size", 0),
                "mtime": f.get("mtime", f.get("modified", 0)),
            }
        elif isinstance(f, str):
            parsed = _parse_fork_list_line(f)
            if parsed is None:
                continue
            name, size, kind = parsed
            if kind == "dir":
                continue
            if exclude and _match_excluded(name, exclude):
                continue
            out[name] = {"size": size, "mtime": 0}
    return out


def _diff_file_maps(local_files: dict[str, dict[str, Any]], remote_files: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Diff two {name: {size, mtime}} maps. Pure function, unit-tested."""
    only_local = sorted(set(local_files) - set(remote_files))
    only_remote = sorted(set(remote_files) - set(local_files))
    common = set(local_files) & set(remote_files)

    size_mismatch: list[dict[str, Any]] = []
    newer_local: list[str] = []
    newer_remote: list[str] = []
    identical: list[str] = []
    for f in sorted(common):
        lf = local_files[f]
        rf = remote_files[f]
        if lf["size"] != rf["size"]:
            size_mismatch.append({"file": f, "local_size": lf["size"], "remote_size": rf["size"]})
        elif lf["mtime"] > rf["mtime"]:
            newer_local.append(f)
        elif rf["mtime"] > lf["mtime"]:
            newer_remote.append(f)
        else:
            identical.append(f)
    return {
        "only_local": only_local,
        "only_remote": only_remote,
        "size_mismatch": size_mismatch,
        "newer_local": newer_local,
        "newer_remote": newer_remote,
        "identical": identical,
    }


def _sha256_file(path: Path) -> str:
    """SHA-256 hex digest of a file, streamed in 1MB chunks."""
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# Store the service instances. Lifespan/init_for_stdio always populate these
# before any tool runs; the ignore documents that invariant for the checker
# (tools cannot execute before registration + init complete).
rustdesk_service: RustDeskService = None  # type: ignore[assignment]
rustdesk_tools: RustDeskTools = None  # type: ignore[assignment]
wol_service: WolService | None = None
advanced_control: AdvancedControlService | None = None

# FastAPI Bridge - Unified with Alexa/Bookmark pattern
web_app = FastAPI(title="Remote Desktop Web Bridge")
app = web_app  # Alias for exception handlers and __init__ export

# Fleet CORS standard - webapp REST routes must allow the browser origin
# (dev Vite 10804 + Tauri WebView). Without this the frontend fetch fails
# with "Failed to fetch" while curl/PowerShell still works.
web_app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:10804",
        "http://127.0.0.1:10804",
        "tauri://localhost",
        "http://tauri.localhost",
        "https://tauri.localhost",
    ],
    allow_origin_regex=(
        r"https?://(?:[a-zA-Z0-9-]+\.ts\.net|.*?\.tail-[a-f0-9]+\.ts\.net|"
        r"tauri\.localhost|localhost|127\.0\.0\.1|192\.168\.\d{1,3}\.\d{1,3}|"
        r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}|100\.\d{1,3}\.\d{1,3}\.\d{1,3})(?::\d+)?$|^tauri://localhost$"
    ),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@web_app.middleware("http")
async def fleet_public_health(request: Request, call_next):
    """Unauthenticated health for fleet probes (HTTPBasic on other routes)."""
    if request.url.path.rstrip("/") == "/health":
        return JSONResponse(
            {
                "status": "ok",
                "rustdesk_available": rustdesk_service is not None and not rustdesk_service.mock_mode,
                "mock_mode": rustdesk_service.mock_mode if rustdesk_service else True,
                "version": "0.1.0",
            }
        )
    return await call_next(request)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Handle application startup and shutdown."""
    global rustdesk_service, rustdesk_tools, wol_service, advanced_control

    # Startup
    try:
        logger.info("Initializing RustDesk MCP Server...")

        # Get configuration
        config = get_config()
        logger.info(f"Configuration loaded: {config.host}:{config.port}")

        # Initialize services
        rustdesk_service = RustDeskService(config.rustdesk_path, config.rustdesk_config_dir)
        rustdesk_tools = RustDeskTools(rustdesk_service)
        wol_service = WolService()
        advanced_control = AdvancedControlService()

        if rustdesk_service.mock_mode:
            logger.warning("RustDesk service initialized in mock mode - install RustDesk for full functionality")
        else:
            logger.info("RustDesk service initialized successfully")

        # Register tools with MCP
        await register_tools()

        logger.info("RustDesk MCP Server startup complete")

    except Exception:
        logger.exception("Failed to initialize RustDesk MCP Server")
        raise

    yield

    # Shutdown
    logger.info("Shutting down RustDesk MCP Server")


# Initialize FastMCP
mcp = FastMCP(
    name=os.getenv("MCP_SERVER_NAME", "RustDesk MCP Server"),
    version="0.1.0",
)

# Route registration order matters: the SPA catch-all (/{full_path:path},
# registered inside setup_webapp) matches every GET path, so all API + health
# routes must be registered BEFORE it or they serve index.html in production.
app.include_router(api_v1_router)


# Setup webapp bridge (static SPA handler LAST so API routes match first)
setup_webapp(web_app, mcp_app=mcp)


async def init_for_stdio() -> None:
    """Initialize service and register tools for STDIO mode (called before run_server)."""
    global rustdesk_service, rustdesk_tools, wol_service, advanced_control
    config = get_config()
    rustdesk_service = RustDeskService(config.rustdesk_path, config.rustdesk_config_dir)
    rustdesk_tools = RustDeskTools(rustdesk_service)
    wol_service = WolService()
    advanced_control = AdvancedControlService()
    if rustdesk_service.mock_mode:
        logger.warning("RustDesk service initialized in mock mode - install RustDesk for full functionality")
    await register_tools()


async def register_tools():
    """Register tools with the MCP server."""
    if not rustdesk_service or not rustdesk_tools:
        raise RuntimeError("RustDesk service or tools not initialized")

    # Register Prefab UI cards
    from .tools.prefab_cards import register_prefab_cards

    register_prefab_cards(mcp, rustdesk_service)

    # Register status tools
    @mcp.tool(annotations=_READ_ONLY)
    async def get_rustdesk_status() -> dict[str, Any]:
        """Get comprehensive status information about the RustDesk service and current connections.

        ## Return Format
        {"success": bool, "service_status": str, "connections": int, "installed": bool, "mock_mode": bool, "version": str}

        ## Examples
        await get_rustdesk_status()
        """
        return await rustdesk_service.get_status()

    @mcp.tool(annotations=_READ_ONLY)
    async def get_detailed_rustdesk_status() -> dict[str, Any]:
        """Get detailed RustDesk status including local ID, active sessions, and address book.

        ## Return Format
        {"success": bool, "local_id": str, "active_sessions": list, "address_book": list, "network_info": dict, "performance": dict}

        ## Examples
        await get_detailed_rustdesk_status()

        Notes:
         - Local ID is required for other machines to connect
         - Active sessions show current remote connections
        """
        return await rustdesk_service.get_detailed_status()

    @mcp.tool(annotations=_READ_ONLY)
    async def check_rustdesk_installation() -> dict[str, Any]:
        """Check if RustDesk is properly installed and running on the system.

        ## Return Format
        {"success": bool, "installed": bool, "running": bool, "executable_path": str | None, "config_dir": str | None, "mock_mode": bool}

        ## Examples
        await check_rustdesk_installation()
        """
        return {
            "installed": rustdesk_service.is_installed(),
            "running": rustdesk_service.is_running(),
            "executable_path": str(rustdesk_service.rustdesk_path) if rustdesk_service.rustdesk_path else None,
            "config_dir": str(rustdesk_service.config_dir) if rustdesk_service.config_dir else None,
            "mock_mode": rustdesk_service.mock_mode,
        }

    @mcp.tool(annotations=_READ_ONLY)
    async def get_rustdesk_id() -> dict[str, Any]:
        """Retrieve the local RustDesk ID required for remote connections.

        ## Return Format
        {"success": bool, "id": str, "valid": bool, "network_reachable": bool}

        ## Examples
        await get_rustdesk_id()

        Notes:
         - This ID is what other machines need to connect to this computer
         - ID is typically a 9-10 digit number
        """
        return await rustdesk_service.get_rustdesk_id()

    @mcp.tool(annotations=_READ_ONLY)
    async def list_active_sessions() -> dict[str, Any]:
        """List all currently active RustDesk remote desktop sessions.

        Uses socket communication (primary), REST API (fallback), session manager (final).

        ## Return Format
        {"success": bool, "sessions": list, "count": int, "methods_used": list}

        ## Examples
        await list_active_sessions()
        """
        base_result = await rustdesk_service.list_active_sessions()
        base_result = await rustdesk_service.list_active_sessions()

        # If we have real sessions from session manager, return those
        if base_result.get("sessions") and any(
            s.get("connection_type") == "tracked_session" for s in base_result["sessions"]
        ):
            return base_result

        # Otherwise, enhance with additional detection methods
        sessions = []

        try:
            # Check for established network connections on RustDesk ports
            rustdesk_ports = [21116, 21117, 21118, 21119]
            network_sessions = []

            for conn in psutil.net_connections(kind="inet"):
                if conn.status == "ESTABLISHED" and conn.laddr and conn.raddr:
                    local_port = conn.laddr.port
                    remote_ip = conn.raddr.ip
                    remote_port = conn.raddr.port

                    if local_port in rustdesk_ports or remote_port in rustdesk_ports:
                        network_sessions.append(
                            {
                                "session_id": f"net_{abs(hash(f'{remote_ip}:{remote_port}')) % 10000}",
                                "remote_ip": remote_ip,
                                "remote_port": remote_port,
                                "local_port": local_port,
                                "status": "established",
                                "connection_type": "network_detected",
                                "detected_at": datetime.utcnow().isoformat(),
                                "source": "network_scan",
                            }
                        )

            # Add network sessions to results
            sessions.extend(network_sessions)

            # Parse recent connection manager logs
            try:
                config = get_config()
                if config.rustdesk_config_dir:
                    log_dir = Path(config.rustdesk_config_dir) / "log" / "cm"
                    if log_dir.exists():
                        current_log = log_dir / "RustDesk_rCURRENT.log"
                        if current_log.exists():
                            with open(current_log, encoding="utf-8", errors="ignore") as f:
                                lines = f.readlines()[-5:]  # Last 5 lines

                            for line in reversed(lines):
                                if "conn_id:" in line and ("clipboard" in line or "established" in line):
                                    try:
                                        parts = line.split()
                                        timestamp = f"{parts[0]} {parts[1]}"
                                        conn_id_part = [p for p in parts if "conn_id:" in p]
                                        if conn_id_part:
                                            conn_id = conn_id_part[0].split("conn_id:")[1].rstrip(",")

                                            # Don't duplicate network sessions
                                            if not any(s.get("connection_id") == conn_id for s in sessions):
                                                sessions.append(
                                                    {
                                                        "session_id": f"conn_{conn_id}",
                                                        "connection_id": conn_id,
                                                        "status": "recent_activity",
                                                        "connection_type": "log_detected",
                                                        "detected_at": timestamp,
                                                        "source": "connection_manager_log",
                                                    }
                                                )
                                    except (IndexError, ValueError, AttributeError):
                                        continue
                                    break  # Only get the most recent
            except Exception as e:
                logger.debug(f"Log parsing failed: {e!s}")

        except Exception as e:
            logger.debug(f"Enhanced session detection failed: {e!s}")

        # If no sessions found through enhanced methods, fall back to process info
        if not sessions:
            for proc in psutil.process_iter(["name", "pid", "cmdline"]):
                if proc.info["name"] and "rustdesk" in proc.info["name"].lower():
                    sessions.append(
                        {
                            "pid": proc.info["pid"],
                            "name": proc.info["name"],
                            "cmdline": proc.info["cmdline"],
                            "status": "running",
                            "connection_type": "process_only",
                            "note": "No active remote sessions detected, showing running processes",
                        }
                    )

        return {
            "success": True,
            "sessions": sessions,
            "count": len(sessions),
            "methods_used": ["session_manager", "network_scan", "log_parsing"],
            "note": "Enhanced session detection: 'tracked_session'=managed, 'network_detected'=active connections, 'log_detected'=recent activity, 'process_only'=running processes",
        }

    @mcp.tool(annotations=_READ_ONLY)
    async def get_address_book() -> dict[str, Any]:
        """Retrieve the RustDesk address book containing saved peer connections.

        ## Return Format
        {"success": bool, "entries": list, "count": int}

        ## Examples
        await get_address_book()

        Notes:
         - Contains frequently accessed remote machines
         - Aliases make it easier to identify peers
        """
        return await rustdesk_service.get_address_book()

    @mcp.tool(annotations=_MUTATING)
    async def add_address_book_entry(
        peer_id: Annotated[str, Field(description="RustDesk ID of the peer to add.")],
        alias: Annotated[str | None, Field(description="Optional display alias.")] = None,
        note: Annotated[str | None, Field(description="Optional note.")] = None,
        tags: Annotated[list[str] | None, Field(description="Optional tags.")] = None,
    ) -> dict[str, Any]:
        """Add a peer to the RustDesk address book.

        ## Return Format
        {"success": bool, "message": str}

        ## Examples
        await add_address_book_entry(peer_id="123456789", alias="Office PC")
        """
        return await rustdesk_service.add_address_book_entry(peer_id, alias or "", note or "", tags)

    @mcp.tool(annotations=_MUTATING)
    async def update_address_book_entry(
        peer_id: Annotated[str, Field(description="RustDesk ID of the peer to update.")],
        alias: Annotated[str | None, Field(description="New alias (omit to keep current).")] = None,
        note: Annotated[str | None, Field(description="New note (omit to keep current).")] = None,
        tags: Annotated[list[str] | None, Field(description="New tags (omit to keep current).")] = None,
    ) -> dict[str, Any]:
        """Update a peer in the RustDesk address book.

        ## Return Format
        {"success": bool, "message": str}

        ## Examples
        await update_address_book_entry(peer_id="123456789", alias="Home PC")
        """
        return await rustdesk_service.update_address_book_entry(peer_id, alias, note, tags)

    @mcp.tool(annotations=_MUTATING)
    async def remove_address_book_entry(
        peer_id: Annotated[str, Field(description="RustDesk ID of the peer to remove.")],
    ) -> dict[str, Any]:
        """Remove a peer from the RustDesk address book.

        ## Return Format
        {"success": bool, "message": str}

        ## Examples
        await remove_address_book_entry(peer_id="123456789")
        """
        return await rustdesk_service.remove_address_book_entry(peer_id)

    # Register connection tools
    @mcp.tool(annotations=_MUTATING)
    async def connect_to_peer(
        peer_id: Annotated[str, Field(description="The RustDesk ID of the remote machine (9-10 digit number).")],
        password: Annotated[str, Field(description="The password set on the remote machine for this connection.")],
        session_id: Annotated[str | None, Field(description="Optional custom session identifier for tracking.")] = None,
    ) -> dict[str, Any]:
        """Establish a remote desktop connection to a RustDesk peer.

        ## Return Format
        {"success": bool, "session_id": str, "message": str, "peer_info": dict}

        ## Examples
        await connect_to_peer(peer_id="123456789", password="mypassword")
        await connect_to_peer(peer_id="123456789", password="mypassword", session_id="work-session-1")

        Notes:
         - Connection may take several seconds to establish
         - Session ID helps track multiple concurrent connections
         - Connection remains active until explicitly disconnected
        """
        from .tools_module import ConnectionRequest

        request = ConnectionRequest(peer_id=peer_id, password=password, session_id=session_id)
        return await rustdesk_tools.connect_to_peer(request)

    @mcp.tool(annotations=_MUTATING)
    async def disconnect_peer(
        session_id: Annotated[str | None, Field(description="Session to disconnect. Omit to disconnect all.")] = None,
    ) -> dict[str, Any]:
        """Disconnect from active RustDesk remote desktop sessions.

        ## Return Format
        {"success": bool, "disconnected_sessions": list, "remaining_sessions": int, "message": str}

        ## Examples
        await disconnect_peer()
        await disconnect_peer(session_id="session-123")
        """
        return await rustdesk_tools.disconnect_peer(session_id)

    # File transfer tools
    @mcp.tool(annotations=_MUTATING)
    async def transfer_file(
        local_path: Annotated[str, Field(description="Path to the local file for transfer.")],
        remote_path: Annotated[str, Field(description="Destination path on the remote machine.")],
        direction: Annotated[
            str, Field(description="'upload' (local to remote) or 'download' (remote to local).")
        ] = "upload",
        session_id: Annotated[
            str | None, Field(description="Session identifier for targeting specific connection.")
        ] = None,
        peer_id: Annotated[
            str | None, Field(description="RustDesk peer ID (9-10 digit). Required for fork CLI transfer.")
        ] = None,
    ) -> dict[str, Any]:
        """Transfer files between local and remote RustDesk-connected machines.

        Tries fork API server first, then fork CLI --send-file/--recv-file,
        then CLI --file-transfer, then returns actionable suggestions.

        ## Return Format
        {"success": bool, "message": str, "data": dict, "error_type": str, "suggestions": list}

        ## Examples
        await transfer_file(local_path="/local/docs/report.pdf", remote_path="/remote/documents/", direction="upload", peer_id="254504451")
        await transfer_file(local_path="/local/downloads/", remote_path="/remote/backup.zip", direction="download")

        Errors:
         - Returns error_type="not_implemented" with SCP/SFTP suggestions when RustDesk CLI lacks --file-transfer
        """
        from .tools_module import FileTransferRequest

        request = FileTransferRequest(
            local_path=local_path,
            remote_path=remote_path,
            direction=direction,
            session_id=session_id,
            peer_id=peer_id,
        )
        return await rustdesk_tools.transfer_file(request)

    @mcp.tool(annotations=_READ_ONLY)
    async def list_remote_files(
        remote_path: Annotated[str, Field(description="Remote directory path to list.")] = "/",
        session_id: Annotated[str | None, Field(description="Session identifier.")] = None,
        peer_id: Annotated[str | None, Field(description="RustDesk peer ID (enables fork --list-dir).")] = None,
    ) -> dict[str, Any]:
        """List files in a remote directory.

        ## Return Format
        {"success": bool, "data": dict, "method": str, "error_type": str, "suggestions": list}

        ## Examples
        await list_remote_files(remote_path="/home/user/documents")
        await list_remote_files(remote_path="/home/user/documents", peer_id="123456789")

        Errors:
         - Returns error_type="not_implemented" when neither API server nor fork peer_id is available
        """
        return await rustdesk_tools.list_remote_files(remote_path, session_id, peer_id)

    @mcp.tool(annotations=_READ_ONLY)
    async def compare_folders(
        local_dir: Annotated[str, Field(description="Local directory path to compare.")],
        remote_dir: Annotated[str, Field(description="Remote directory path to compare.")],
        session_id: Annotated[str | None, Field(description="Optional session identifier.")] = None,
        peer_id: Annotated[str | None, Field(description="RustDesk peer ID (enables fork --list-dir).")] = None,
        exclude: Annotated[
            list[str] | None,
            Field(description="fnmatch excludes, e.g. ['*.pyc', '__pycache__', '.git']."),
        ] = None,
        recursive: Annotated[bool, Field(description="Descend into subdirectories.")] = False,
    ) -> dict[str, Any]:
        """Compare a local directory against a remote directory.

        Lists files on both sides and reports differences: files only in local,
        only in remote, size mismatches, and newer/older files by modification time.

        ## Return Format
        {"success": bool, "local_dir": str, "remote_dir": str, "only_local": [str], "only_remote": [str],
         "size_mismatch": [{"file": str, "local_size": int, "remote_size": int}],
         "newer_local": [str], "newer_remote": [str], "identical": [str]}

        ## Examples
        compare_folders(local_dir="/local/configs", remote_dir="/etc/configs")
        compare_folders(local_dir="./data", remote_dir="/home/user/data", peer_id="123456789")
        compare_folders(local_dir="./src", remote_dir="/remote/src", exclude=["*.pyc"], recursive=True)

        Notes:
         - Without peer_id the remote side needs RUSTDESK_API_URL; fork --list-dir
           output carries name+size only (no remote mtime), so newer_* only apply
           when the API provides mtimes.
        """
        from pathlib import Path as _Path

        patterns = exclude or []
        lp = _Path(local_dir).expanduser().resolve()
        if not lp.is_dir():
            return {"success": False, "error": f"Local directory not found: {lp}"}

        try:
            local_files = _walk_local_files(lp, recursive, patterns)
        except Exception as e:
            return {"success": False, "error": f"Failed to read local directory: {e}"}

        remote_result = await rustdesk_tools.list_remote_files(remote_dir, session_id, peer_id)
        if not remote_result.get("success"):
            return {
                "success": False,
                "error": f"Failed to list remote directory: {remote_result.get('error', 'unknown')}",
                "remote_result": remote_result,
            }

        remote_data = remote_result.get("data", {})
        remote_items = remote_data.get("files", remote_data.get("items", remote_data.get("entries", [])))
        remote_files = _parse_remote_files(remote_items, patterns)
        diff = _diff_file_maps(local_files, remote_files)

        return {
            "success": True,
            "local_dir": str(lp),
            "remote_dir": remote_dir,
            "local_count": len(local_files),
            "remote_count": len(remote_files),
            "recursive": recursive,
            "exclude": patterns,
            **diff,
        }

    @mcp.tool(annotations=_MUTATING)
    async def sync_folder(
        local_dir: Annotated[str, Field(description="Local directory to sync.")],
        remote_dir: Annotated[str, Field(description="Remote directory to sync.")],
        direction: Annotated[
            str, Field(description="'to_remote' (push local changes) or 'to_local' (pull remote changes).")
        ] = "to_remote",
        dry_run: Annotated[bool, Field(description="If True, only report what would be transferred.")] = True,
        session_id: Annotated[str | None, Field(description="Optional session identifier.")] = None,
        peer_id: Annotated[str | None, Field(description="RustDesk peer ID for transfer.")] = None,
        exclude: Annotated[
            list[str] | None,
            Field(description="fnmatch excludes, e.g. ['*.pyc', '__pycache__', '.git']."),
        ] = None,
        recursive: Annotated[bool, Field(description="Descend into subdirectories.")] = False,
        verify: Annotated[
            bool,
            Field(description="Record local SHA-256 per transferred file for later verify_file_integrity."),
        ] = False,
    ) -> dict[str, Any]:
        """Synchronize a local directory with a remote directory.

        Runs a comparison first, then transfers files that are missing, newer,
        or size-diverged in the source directory to the destination.
        Supports dry-run to preview.

        ## Return Format
        {"success": bool, "direction": str, "dry_run": bool, "transferred": [str], "skipped": [str],
         "errors": [str], "hashes": {file: sha256}, "total": int}

        ## Examples
        sync_folder(local_dir="./configs", remote_dir="/etc/configs", dry_run=True)
        sync_folder(local_dir="./data", remote_dir="/home/user/data", direction="to_remote", dry_run=False)
        sync_folder(local_dir="./src", remote_dir="/remote/src", peer_id="123456789",
                    exclude=["*.pyc"], recursive=True, verify=True, dry_run=False)
        """
        compare = await compare_folders(local_dir, remote_dir, session_id, peer_id, exclude, recursive)
        if not compare.get("success"):
            return {"success": False, "error": compare.get("error", "compare failed")}

        # Size-diverged files must be re-transferred too (old code dropped them).
        diverged = [e["file"] for e in compare.get("size_mismatch", [])]
        if direction == "to_remote":
            to_transfer = (
                compare.get("only_local", [])
                + compare.get("newer_local", [])
                + [f for f in diverged if f not in compare.get("only_local", [])]
            )
        else:
            to_transfer = (
                compare.get("only_remote", [])
                + compare.get("newer_remote", [])
                + [f for f in diverged if f not in compare.get("only_remote", [])]
            )

        from pathlib import Path as _Path

        base = _Path(local_dir).expanduser().resolve()
        transferred = []
        skipped = []
        errors = []
        hashes: dict[str, str] = {}
        for fname in to_transfer:
            local_path = str(base / fname)
            remote_path = f"{remote_dir.rstrip('/')}/{fname}"
            if dry_run:
                skipped.append(fname)
                continue
            if verify and direction == "to_remote":
                try:
                    hashes[fname] = _sha256_file(_Path(local_path))
                except OSError as e:
                    errors.append(f"{fname}: cannot hash local file: {e}")
                    continue
            try:
                from .tools_module import FileTransferRequest as _FTR

                req = _FTR(
                    local_path=local_path,
                    remote_path=remote_path,
                    direction="upload" if direction == "to_remote" else "download",
                    session_id=session_id,
                    peer_id=peer_id,
                )
                result = await rustdesk_tools.transfer_file(req)
                if result.get("success"):
                    transferred.append(fname)
                    if verify and direction == "to_local":
                        try:
                            hashes[fname] = _sha256_file(_Path(local_path))
                        except OSError as e:
                            errors.append(f"{fname}: transferred but cannot hash: {e}")
                else:
                    errors.append(f"{fname}: {result.get('error', 'transfer failed')}")
            except Exception as e:
                errors.append(f"{fname}: {e}")

        return {
            "success": len(errors) == 0,
            "direction": direction,
            "dry_run": dry_run,
            "transferred": transferred,
            "skipped": skipped,
            "errors": errors,
            "hashes": hashes,
            "total": len(to_transfer),
        }

    @mcp.tool(annotations=_READ_ONLY)
    async def verify_file_integrity(
        local_path: Annotated[str, Field(description="Local file to hash and check.")],
        remote_dir: Annotated[
            str | None,
            Field(description="Remote directory containing the counterpart (size cross-check)."),
        ] = None,
        peer_id: Annotated[str | None, Field(description="RustDesk peer ID (enables fork --list-dir).")] = None,
        session_id: Annotated[str | None, Field(description="Optional session identifier.")] = None,
    ) -> dict[str, Any]:
        """Verify a transferred file without pulling the whole payload back.

        Always returns the local SHA-256 + size. When remote_dir (+peer_id or API)
        is given, cross-checks the remote size. Honest limit: the rustdesk++
        fork exposes name+size only (no remote hash primitive), so a matching
        size is consistency evidence, not a cryptographic guarantee. A future
        fork `--hash-file` flag would close this gap.

        ## Return Format
        {"success": bool, "local_path": str, "sha256": str, "local_size": int,
         "remote_size": int | None, "size_match": bool | None, "note": str}

        ## Examples
        verify_file_integrity(local_path="./data/report.csv")
        verify_file_integrity(local_path="./data/report.csv", remote_dir="/home/user/data",
                              peer_id="123456789")
        """
        from pathlib import Path as _Path

        lp = _Path(local_path).expanduser().resolve()
        if not lp.is_file():
            return {"success": False, "error": f"Local file not found: {lp}"}
        try:
            digest = _sha256_file(lp)
            size = lp.stat().st_size
        except OSError as e:
            return {"success": False, "error": f"Cannot read local file: {e}"}

        if not remote_dir:
            return {
                "success": True,
                "local_path": str(lp),
                "sha256": digest,
                "local_size": size,
                "remote_size": None,
                "size_match": None,
                "note": "Local hash only; pass remote_dir for a remote size cross-check.",
            }

        remote_result = await rustdesk_tools.list_remote_files(remote_dir, session_id, peer_id)
        if not remote_result.get("success"):
            return {
                "success": False,
                "local_path": str(lp),
                "sha256": digest,
                "local_size": size,
                "error": f"Remote listing failed: {remote_result.get('error', 'unknown')}",
            }
        remote_data = remote_result.get("data", {})
        remote_items = remote_data.get("files", remote_data.get("items", remote_data.get("entries", [])))
        remote_files = _parse_remote_files(remote_items, [])
        entry = remote_files.get(lp.name)
        if entry is None:
            return {
                "success": False,
                "local_path": str(lp),
                "sha256": digest,
                "local_size": size,
                "error": f"No remote counterpart named '{lp.name}' in {remote_dir}",
            }
        match = entry["size"] == size
        return {
            "success": match,
            "local_path": str(lp),
            "sha256": digest,
            "local_size": size,
            "remote_size": entry["size"],
            "size_match": match,
            "note": "Size cross-check only: fork exposes name+size, no remote hash primitive yet.",
        }

    # Screen capture tools
    @mcp.tool(annotations=_MUTATING)
    async def take_screenshot(
        save_path: Annotated[
            str | None, Field(description="Path to save the screenshot. Auto-named if omitted.")
        ] = None,
        session_id: Annotated[str | None, Field(description="Session identifier.")] = None,
    ) -> dict[str, Any]:
        """Capture a screenshot of the remote desktop session.

        Requires RustDesk CLI v1.2.0+ or an API server.

        ## Return Format
        {"success": bool, "message": str, "data": dict, "error_type": str, "suggestions": list}

        ## Examples
        await take_screenshot()
        await take_screenshot(save_path="/path/to/screenshot.png")

        Errors:
         - Returns error_type="not_implemented" when CLI lacks screenshot support
        """
        from .tools_module import ScreenshotRequest

        request = ScreenshotRequest(save_path=save_path, session_id=session_id)
        return await rustdesk_tools.take_screenshot(request)

    @mcp.tool(annotations=_MUTATING)
    async def start_recording(
        save_path: Annotated[str | None, Field(description="Path to save the recording.")] = None,
        session_id: Annotated[str | None, Field(description="Session identifier.")] = None,
    ) -> dict[str, Any]:
        """Start recording the remote desktop session.

        Screen recording is not supported via RustDesk CLI. Use the RustDesk GUI.

        ## Return Format
        {"success": bool, "error": str, "error_type": str, "suggestions": list}
        """
        from .tools_module import RecordingRequest

        request = RecordingRequest(save_path=save_path, session_id=session_id)
        return await rustdesk_tools.start_recording(request)

    @mcp.tool(annotations=_MUTATING)
    async def stop_recording(
        session_id: Annotated[str | None, Field(description="Session identifier.")] = None,
    ) -> dict[str, Any]:
        """Stop the current screen recording.

        ## Return Format
        {"success": bool, "error": str, "error_type": str, "suggestions": list}
        """
        return await rustdesk_tools.stop_recording(session_id)

    # Monitoring tools
    @mcp.tool(annotations=_READ_ONLY)
    async def monitor_resources(
        duration_seconds: Annotated[int, Field(description="Total monitoring duration in seconds (max 3600).")] = 60,
        interval: Annotated[float, Field(description="Time between measurements in seconds (0.5-60).")] = 5.0,
        session_id: Annotated[str | None, Field(description="Session identifier.")] = None,
    ) -> dict[str, Any]:
        """Monitor system resource usage over time.

        Samples CPU, memory, disk, and network at regular intervals.

        ## Return Format
        {"success": bool, "measurements": list, "summary": dict, "duration_seconds": int, "samples": int}

        ## Examples
        await monitor_resources(duration_seconds=30, interval=2.0)

        Notes:
         - duration_seconds is capped at 3600 (1 hour)
         - interval is clamped to 0.5-60s
        """
        from .tools_module import MonitoringRequest

        request = MonitoringRequest(duration_seconds=duration_seconds, interval=interval, session_id=session_id)
        return await rustdesk_tools.monitor_resources(request)

    @mcp.tool(annotations=_READ_ONLY)
    async def get_connection_quality(
        session_id: Annotated[str | None, Field(description="Session identifier.")] = None,
    ) -> dict[str, Any]:
        """Get system-level network connection quality metrics.

        Returns real psutil network I/O counters (not RustDesk per-connection stats).

        ## Return Format
        {"success": bool, "data": dict, "note": str, "method": str}

        ## Examples
        await get_connection_quality()

        Notes:
         - Uses psutil system-wide counters, not RustDesk internal quality metrics
         - Returns bytes sent/recv, packets, errors, drops
        """
        return await rustdesk_tools.get_connection_quality(session_id)

    # Wake-on-LAN tool
    @mcp.tool(annotations=_MUTATING)
    async def wake_on_lan(
        mac_address: str,
        broadcast_ip: str = "255.255.255.255",
        port: int = 9,
        hostname: str | None = None,
    ) -> dict[str, Any]:
        """
        Send a Wake-on-LAN magic packet to wake a sleeping machine on the local network.

        Requires the liaison (always-on mini PC) to be on the same LAN as the target.
        Goliath must have WOL enabled in BIOS/UEFI and the network driver must allow
        magic packets to wake the system.

        ## Return Format
        {"success": bool, "message": str, "mac_address": str}

        ## Examples
        await wake_on_lan(mac_address="aa:bb:cc:dd:ee:ff", hostname="goliath")
        await wake_on_lan(mac_address="AA-BB-CC-DD-EE-FF", broadcast_ip="192.168.1.255", port=7)

        Notes:
            - Default port is 9 (UDP discard). Port 7 (echo) also works on many NICs.
            - broadcast_ip defaults to 255.255.255.255 (limited broadcast). For
              cross-subnet, use the specific subnet broadcast (e.g. 192.168.1.255).
            - MAC address formats: aa:bb:cc:dd:ee:ff, AA-BB-CC-DD-EE-FF, aabb.ccdd.eeff
            - After sending the packet, wait 30-60s for the target to boot, then
              use connect_to_peer to establish the RustDesk session.
        """
        if not wol_service:
            return {"success": False, "message": "WOL service not initialized"}
        result = await wol_service.send_magic_packet(mac_address, broadcast_ip, port)
        if hostname:
            result["hostname"] = hostname
        return result

    # Remote input tools (local GUI session window control)
    @mcp.tool(annotations=_MUTATING)
    async def remote_click(
        x: Annotated[int, Field(description="Absolute X screen coordinate to click.")],
        y: Annotated[int, Field(description="Absolute Y screen coordinate to click.")],
        button: Annotated[str, Field(description="'left', 'right', or 'middle' mouse button.")] = "left",
        double: Annotated[bool, Field(description="Double-click instead of single click.")] = False,
    ) -> dict[str, Any]:
        """Click inside the active RustDesk remote-session window.

        Coordinates must fall within the RustDesk window bounds, otherwise the
        call fails safely. Actions are rate-limited (500ms) and audit-logged.

        ## Return Format
        {"success": bool, "message": str, "error": str}

        ## Examples
        await remote_click(x=640, y=480)
        await remote_click(x=100, y=200, button="right")
        await remote_click(x=300, y=300, double=True)

        Notes:
         - Finds the first RustDesk window whose title contains an ID dash
         - Disabled when RUSTDESK_CONTROL_ENABLED=false
        """
        if advanced_control is None:
            return _error_response("Control service not initialized", "not_initialized")
        return await advanced_control.remote_click(x, y, button, double)

    @mcp.tool(annotations=_MUTATING)
    async def remote_type(
        text: Annotated[str, Field(description="Text to type into the remote session (max 1000 chars).")],
    ) -> dict[str, Any]:
        """Type text into the active RustDesk remote-session window.

        ## Return Format
        {"success": bool, "message": str, "error": str}

        ## Examples
        await remote_type(text="hello world")
        """
        if advanced_control is None:
            return _error_response("Control service not initialized", "not_initialized")
        return await advanced_control.remote_type(text)

    @mcp.tool(annotations=_MUTATING)
    async def send_remote_keys(
        keys: Annotated[str, Field(description="Key chord, e.g. 'ctrl+c', 'alt+F4', 'super+d'.")] = "ctrl+c",
    ) -> dict[str, Any]:
        """Send a shortcut chord to the active RustDesk remote-session window.

        Modifiers: ctrl, alt, shift, super/win. Joined with '+'.

        ## Return Format
        {"success": bool, "message": str, "error": str}

        ## Examples
        await send_remote_keys(keys="ctrl+c")
        await send_remote_keys(keys="alt+F4")

        Notes:
         - Single letters pass through; named keys are wrapped ({F4}, {DELETE})
        """
        if advanced_control is None:
            return _error_response("Control service not initialized", "not_initialized")
        return await advanced_control.send_remote_keys(keys)

    @mcp.tool(annotations=_MUTATING)
    async def rustdesk_shutdown(
        confirm: Annotated[
            bool, Field(description="Must be true — acknowledges the server process will exit.")
        ] = False,
    ) -> dict[str, Any]:
        """Gracefully shut down the RustDesk MCP server process.

        Responds immediately, then exits ~500 ms later so in-flight responses
        flush (same contract as POST /api/shutdown, used by the fleet launcher
        before NSSM restarts).

        ## Return Format
        {"success": bool, "message": str}

        ## Examples
        await rustdesk_shutdown(confirm=True)
        """
        if not confirm:
            return {"success": False, "message": "Pass confirm=True to shut down."}
        import threading

        def _exit():
            import time as _t

            _t.sleep(0.5)
            os._exit(0)

        threading.Thread(target=_exit, daemon=True).start()
        return {"success": True, "message": "rustdesk-mcp shutting down in ~500 ms"}


# Exception handlers (API + health routes were registered above, before the
# SPA catch-all inside setup_webapp, so they match first).
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Handle request validation errors."""
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": exc.errors(), "body": exc.body},
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Handle global exceptions."""
    logger.exception("Unhandled exception occurred")
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": str(exc)},
    )


# Main entry point
def main():
    """Main entry point with unified transport handling (FastMCP 2.14.4+)."""
    # HTTP mode triggers: explicit MCP_TRANSPORT, --http argv, OR Tauri spawn
    # (backend.rs sets RUSTDESK_MCP_TAURI=1 + PORT=10805). The frozen exe has no
    # --http in argv, so without this check it silently runs stdio and never
    # opens the port the webview polls.
    if os.getenv("MCP_TRANSPORT") == "http" or "--http" in sys.argv or os.getenv("RUSTDESK_MCP_TAURI") == "1":
        port = int(os.getenv("PORT") or os.getenv("MCP_PORT") or "10805")
        logger.info("Starting Remote Desktop Web Bridge on port %s...", port)
        import uvicorn

        host = os.getenv("HOST") or os.getenv("MCP_HOST") or "127.0.0.1"
        uvicorn.run(web_app, host=host, port=port)
    else:
        asyncio.run(init_for_stdio())
        run_server(mcp, server_name="rustdesk-mcp")


if __name__ == "__main__":
    main()
