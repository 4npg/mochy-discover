"""Local TCP JSON-line client for Mochy Desktop's internal MCP server."""

from __future__ import annotations

import json
import os
import re
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_MAX_BATCH_SIZE = 10
_DEFAULT_BATCH_SIZE = 5
_MAX_QUEUE_LIST_LIMIT = 50


class McpError(Exception):
    """Raised when the Mochy MCP server returns an error or malformed response."""


class McpUnavailableError(McpError):
    """Raised when Mochy's MCP endpoint is missing, invalid, or unreachable."""


@dataclass(slots=True)
class McpEndpoint:
    """Connection metadata read from %LOCALAPPDATA%\\mochy\\mcp-endpoint.json."""

    host: str
    port: int
    token: str
    pid: int


def default_mcp_endpoint_path() -> Path:
    """Resolve the default Mochy Desktop MCP endpoint metadata path on Windows."""
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return Path(local_appdata) / "mochy" / "mcp-endpoint.json"
    return Path.home() / "AppData" / "Local" / "mochy" / "mcp-endpoint.json"


def _is_valid_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_video_ids(video_ids: list[str]) -> list[str]:
    validated: list[str] = []
    for vid in video_ids:
        if not isinstance(vid, str) or _VIDEO_ID_RE.fullmatch(vid) is None:
            raise ValueError(f"Invalid YouTube video_id: {vid!r}")
        validated.append(vid)
    return validated


def _read_json_line(sock: socket.socket) -> str:
    """Read a single newline-terminated UTF-8 line from a connected TCP socket."""
    chunks: list[bytes] = []
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        nl_idx = chunk.find(b"\n")
        if nl_idx != -1:
            chunks.append(chunk[:nl_idx])
            break
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8").strip()


class MochyMcpClient:
    """Synchronous TCP JSON-line client for Mochy Desktop's local MCP server."""

    def __init__(
        self,
        endpoint_path: Path | None = None,
        timeout_secs: float = 30.0,
    ) -> None:
        if timeout_secs <= 0:
            raise ValueError("timeout_secs must be positive")
        self.endpoint_path = (
            Path(endpoint_path) if endpoint_path is not None else default_mcp_endpoint_path()
        )
        self.timeout_secs = float(timeout_secs)

    def _load_endpoint(self) -> McpEndpoint:
        """Load and validate host/port/token/pid from mcp-endpoint.json."""
        if not self.endpoint_path.exists():
            raise McpUnavailableError(
                f"Mochy MCP endpoint not found at {self.endpoint_path}. "
                "Enable Settings -> Integrations -> MCP in Mochy Desktop."
            )

        try:
            raw_text = self.endpoint_path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise McpUnavailableError(
                f"Failed to read Mochy MCP endpoint {self.endpoint_path}: {exc}"
            ) from exc

        if not isinstance(data, dict):
            raise McpUnavailableError(
                f"Invalid Mochy MCP endpoint format in {self.endpoint_path}: expected JSON object."
            )

        host = data.get("host")
        port = data.get("port")
        token = data.get("token")
        pid = data.get("pid", 0)

        if not isinstance(host, str) or not host.strip():
            raise McpUnavailableError("Invalid MCP endpoint: 'host' must be a non-empty string.")
        if not _is_valid_int(port) or not (1 <= port <= 65535):
            raise McpUnavailableError("Invalid MCP endpoint: 'port' must be an integer in 1..65535.")
        if not isinstance(token, str) or not token:
            raise McpUnavailableError("Invalid MCP endpoint: 'token' must be a non-empty string.")
        if pid is not None and (not _is_valid_int(pid) or pid < 0):
            raise McpUnavailableError("Invalid MCP endpoint: 'pid' must be a non-negative integer.")

        return McpEndpoint(
            host=host.strip(),
            port=port,
            token=token,
            pid=pid if pid is not None else 0,
        )

    def is_available(self) -> bool:
        """Return True if mcp-endpoint.json is valid and the TCP port accepts connections."""
        try:
            ep = self._load_endpoint()
        except McpUnavailableError:
            return False

        probe_timeout = min(self.timeout_secs, 1.0)
        try:
            with socket.create_connection((ep.host, ep.port), timeout=probe_timeout):
                return True
        except OSError:
            return False

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute one MCP tool call over a fresh TCP connection and return its result."""
        ep = self._load_endpoint()
        request_payload = json.dumps(
            {
                "name": name,
                "arguments": arguments or {},
                "token": ep.token,
            },
            ensure_ascii=False,
        )
        request_bytes = (request_payload + "\n").encode("utf-8")

        try:
            sock = socket.create_connection((ep.host, ep.port), timeout=self.timeout_secs)
        except OSError as exc:
            raise McpUnavailableError(
                f"Unable to connect to Mochy MCP server at {ep.host}:{ep.port}: {exc}"
            ) from exc

        try:
            with sock:
                sock.settimeout(self.timeout_secs)
                sock.sendall(request_bytes)
                raw_line = _read_json_line(sock)
        except TimeoutError as exc:
            raise McpError(
                f"Mochy MCP call '{name}' timed out after {self.timeout_secs:.1f}s"
            ) from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise McpError(f"Mochy MCP transport error during '{name}': {exc}") from exc

        if not raw_line:
            raise McpError(f"Mochy MCP server closed connection without a response for '{name}'")

        try:
            response = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise McpError(f"Invalid JSON response from Mochy MCP server: {exc}") from exc

        if not isinstance(response, dict):
            raise McpError("Invalid response from Mochy MCP server: expected JSON object")

        if "error" in response and response["error"] is not None:
            err = response["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise McpError(msg or f"Mochy MCP error during '{name}'")

        result = response.get("result")
        if result is None:
            return {}
        if isinstance(result, dict):
            return result
        return {"value": result}

    def now_playing(self) -> dict[str, Any]:
        """Query current Mochy playback state."""
        return self.call("now_playing", {})

    def queue_list(self, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """Fetch a page of the current Mochy playback queue."""
        clamped_offset = max(0, int(offset))
        clamped_limit = max(1, min(int(limit), _MAX_QUEUE_LIST_LIMIT))
        return self.call("queue_list", {"offset": clamped_offset, "limit": clamped_limit})

    def queue_add_batch(
        self,
        video_ids: list[str],
        position: Literal["next", "end"] = "next",
        batch_size: int = _DEFAULT_BATCH_SIZE,
    ) -> list[dict[str, Any]]:
        """Queue validated video IDs in bounded chunks, reversing chunk order for 'next'."""
        if position not in ("next", "end"):
            raise ValueError(f"Invalid queue position: {position!r}")
        if not _is_valid_int(batch_size) or batch_size < 1:
            raise ValueError("batch_size must be a positive integer")

        validated = _validate_video_ids(video_ids)
        if not validated:
            return []

        effective_batch = min(batch_size, _MAX_BATCH_SIZE)
        chunks = [
            validated[i : i + effective_batch]
            for i in range(0, len(validated), effective_batch)
        ]
        # shell/mcp.rs inserts each `position="next"` call right after the current track,
        # so subsequent calls prepend ahead of earlier ones; send chunks in reverse order.
        if position == "next":
            chunks.reverse()

        return [
            self.call("queue_add", {"video_ids": chunk, "position": position})
            for chunk in chunks
        ]

    def play_tracks(self, video_ids: list[str], replace: bool = False) -> dict[str, Any]:
        """Play tracks immediately (replace=True) or enqueue them next (replace=False)."""
        validated = _validate_video_ids(video_ids)
        if not validated:
            raise ValueError("video_ids must not be empty")

        if replace:
            play_res = self.call("play_now", {"video_id": validated[0]})
            clear_res = self.call("queue_clear", {"confirm": True})
            batches = self.queue_add_batch(validated[1:], position="end")
            return {
                "mode": "replace",
                "played": validated[0],
                "play_now": play_res,
                "queue_clear": clear_res,
                "queued": len(validated) - 1,
                "batches": batches,
            }

        batches = self.queue_add_batch(validated, position="next")
        return {
            "mode": "next",
            "queued": len(validated),
            "batches": batches,
        }
