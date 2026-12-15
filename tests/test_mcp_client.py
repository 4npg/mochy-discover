"""Tests for Mochy local TCP MCP client."""

from __future__ import annotations

import json
import socketserver
import threading
from pathlib import Path
from typing import Any

import pytest

from mochy_discover.mcp_client import (
    McpEndpoint,
    McpError,
    McpUnavailableError,
    MochyMcpClient,
)


class _MockMcpState:
    """Thread-safe state and handler controls for the in-process mock MCP server."""

    def __init__(self, expected_token: str) -> None:
        self.expected_token = expected_token
        self.calls: list[dict[str, Any]] = []
        self.tool_errors: dict[str, str] = {}
        self.tool_results: dict[str, Any] = {}
        self.raw_override: bytes | None = None
        self._lock = threading.Lock()

    def fail_tool(self, name: str, message: str) -> None:
        with self._lock:
            self.tool_errors[name] = message

    def set_result(self, name: str, result: Any) -> None:
        with self._lock:
            self.tool_results[name] = result

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        if req.get("token") != self.expected_token:
            return {"error": "unauthorized"}

        name = req.get("name")
        arguments = req.get("arguments") or {}
        with self._lock:
            self.calls.append({"name": name, "arguments": arguments})
            err = self.tool_errors.get(str(name))
            custom = self.tool_results.get(str(name))

        if err is not None:
            return {"error": err}
        if custom is not None:
            return {"result": custom}

        if name == "now_playing":
            return {
                "result": {
                    "status": "playing",
                    "track": {
                        "video_id": "dQw4w9WgXcQ",
                        "title": "Tinh Yeu Vi Mo",
                        "artists": ["Wren Evans"],
                    },
                    "position_seconds": 42,
                    "current_index": 0,
                    "queue_total": 10,
                }
            }
        if name == "queue_list":
            return {
                "result": {
                    "items": [{"video_id": "dQw4w9WgXcQ", "title": "Tinh Yeu Vi Mo"}],
                    "total": 1,
                    "offset": arguments.get("offset", 0),
                    "current_index": 0,
                    "recommendations_start": 1,
                }
            }
        if name == "queue_add":
            return {"result": {"added": len(arguments.get("video_ids", []))}}
        if name == "play_now":
            return {"result": {"playing": arguments.get("video_id")}}
        if name == "queue_clear":
            return {"result": {"cleared": True}}
        return {"error": f"unknown tool: {name}"}


class _ReusableTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class MockMcpServerHandle:
    """Handle passed to tests for inspecting calls and configuring failures."""

    def __init__(self, state: _MockMcpState, endpoint_path: Path, endpoint: McpEndpoint) -> None:
        self._state = state
        self.endpoint_path = endpoint_path
        self.endpoint = endpoint

    @property
    def calls(self) -> list[dict[str, Any]]:
        return self._state.calls

    def fail_tool(self, name: str, message: str) -> None:
        self._state.fail_tool(name, message)

    def set_result(self, name: str, result: Any) -> None:
        self._state.set_result(name, result)

    def set_raw_response(self, raw: bytes) -> None:
        self._state.raw_override = raw


@pytest.fixture
def mock_mcp_server(tmp_path: Path):
    """Start an in-process local TCP JSON-line server mirroring serve_ipc_conn."""
    token = "a" * 64
    state = _MockMcpState(expected_token=token)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            line = self.rfile.readline(1024 * 1024)
            if not line:
                return
            if state.raw_override is not None:
                self.wfile.write(state.raw_override)
                self.wfile.flush()
                return
            try:
                req = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                resp = {"error": f"invalid json: {exc}"}
            else:
                if not isinstance(req, dict):
                    resp = {"error": "request must be a JSON object"}
                else:
                    resp = state.handle_request(req)
            self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
            self.wfile.flush()

    server = _ReusableTCPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    ep_path = tmp_path / "mochy" / "mcp-endpoint.json"
    ep_path.parent.mkdir(parents=True, exist_ok=True)
    ep_data = {"host": "127.0.0.1", "port": port, "token": token, "pid": 4242}
    ep_path.write_text(json.dumps(ep_data), encoding="utf-8")

    handle = MockMcpServerHandle(
        state=state,
        endpoint_path=ep_path,
        endpoint=McpEndpoint(host="127.0.0.1", port=port, token=token, pid=4242),
    )
    try:
        yield handle
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_queue_add_next_submits_batches_of_5_in_reverse_chunk_order(
    mock_mcp_server: MockMcpServerHandle,
) -> None:
    client = MochyMcpClient(endpoint_path=mock_mcp_server.endpoint_path)
    ids = [f"vid000000{i:02d}" for i in range(1, 13)]  # 12 tracks -> [1..5], [6..10], [11..12]
    results = client.queue_add_batch(ids, position="next")
    calls = [c["arguments"]["video_ids"] for c in mock_mcp_server.calls]
    assert calls == [ids[10:12], ids[5:10], ids[0:5]]
    assert all(c["arguments"]["position"] == "next" for c in mock_mcp_server.calls)
    assert len(results) == 3


def test_queue_add_end_preserves_forward_order_and_caps_batch_size_at_10(
    mock_mcp_server: MockMcpServerHandle,
) -> None:
    client = MochyMcpClient(endpoint_path=mock_mcp_server.endpoint_path)
    ids = [f"vid000000{i:02d}" for i in range(1, 16)]  # 15 tracks
    client.queue_add_batch(ids, position="end", batch_size=25)
    calls = [c["arguments"]["video_ids"] for c in mock_mcp_server.calls]
    assert calls == [ids[0:10], ids[10:15]]
    assert all(c["arguments"]["position"] == "end" for c in mock_mcp_server.calls)


def test_queue_add_batch_empty_returns_empty_without_network_call(
    mock_mcp_server: MockMcpServerHandle,
) -> None:
    client = MochyMcpClient(endpoint_path=mock_mcp_server.endpoint_path)
    assert client.queue_add_batch([], position="next") == []
    assert mock_mcp_server.calls == []


def test_play_tracks_replace_calls_play_now_then_queue_clear_then_end_batches(
    mock_mcp_server: MockMcpServerHandle,
) -> None:
    client = MochyMcpClient(endpoint_path=mock_mcp_server.endpoint_path)
    ids = [f"vid000000{i:02d}" for i in range(1, 8)]
    summary = client.play_tracks(ids, replace=True)
    assert [c["name"] for c in mock_mcp_server.calls] == [
        "play_now",
        "queue_clear",
        "queue_add",
        "queue_add",
    ]
    assert mock_mcp_server.calls[0]["arguments"] == {"video_id": ids[0]}
    assert mock_mcp_server.calls[1]["arguments"] == {"confirm": True}
    assert mock_mcp_server.calls[2]["arguments"] == {"video_ids": ids[1:6], "position": "end"}
    assert mock_mcp_server.calls[3]["arguments"] == {"video_ids": ids[6:7], "position": "end"}
    assert summary["queued"] == 6


def test_play_tracks_non_replace_queues_next_in_reverse_batches(
    mock_mcp_server: MockMcpServerHandle,
) -> None:
    client = MochyMcpClient(endpoint_path=mock_mcp_server.endpoint_path)
    ids = [f"vid000000{i:02d}" for i in range(1, 8)]
    summary = client.play_tracks(ids, replace=False)
    assert [c["name"] for c in mock_mcp_server.calls] == ["queue_add", "queue_add"]
    assert [c["arguments"]["video_ids"] for c in mock_mcp_server.calls] == [ids[5:7], ids[0:5]]
    assert summary["queued"] == 7


def test_remote_phone_queue_clear_error_raises_clear_mcp_error(
    mock_mcp_server: MockMcpServerHandle,
) -> None:
    client = MochyMcpClient(endpoint_path=mock_mcp_server.endpoint_path)
    mock_mcp_server.fail_tool("queue_clear", "cannot clear a remote phone queue")
    with pytest.raises(McpError, match="cannot clear a remote phone queue"):
        client.play_tracks(["vid00000001", "vid00000002"], replace=True)


def test_missing_endpoint_file_raises_mcp_unavailable(tmp_path: Path) -> None:
    client = MochyMcpClient(endpoint_path=tmp_path / "missing.json")
    assert client.is_available() is False
    with pytest.raises(McpUnavailableError):
        client.now_playing()


def test_invalid_and_unreachable_endpoints_raise_mcp_unavailable(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    c_bad = MochyMcpClient(endpoint_path=bad_json)
    assert c_bad.is_available() is False
    with pytest.raises(McpUnavailableError):
        c_bad.now_playing()

    bool_port = tmp_path / "bool-port.json"
    bool_port.write_text(
        json.dumps({"host": "127.0.0.1", "port": True, "token": "abc", "pid": 1}),
        encoding="utf-8",
    )
    c_bool = MochyMcpClient(endpoint_path=bool_port)
    assert c_bool.is_available() is False
    with pytest.raises(McpUnavailableError):
        c_bool.now_playing()

    # Bind and close an ephemeral port so connection is guaranteed refused.
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]

    stale_ep = tmp_path / "stale.json"
    stale_ep.write_text(
        json.dumps({"host": "127.0.0.1", "port": dead_port, "token": "abc", "pid": 99999}),
        encoding="utf-8",
    )
    c_stale = MochyMcpClient(endpoint_path=stale_ep, timeout_secs=1.0)
    assert c_stale.is_available() is False
    with pytest.raises(McpUnavailableError):
        c_stale.now_playing()


def test_invalid_video_id_rejected_before_sending(mock_mcp_server: MockMcpServerHandle) -> None:
    client = MochyMcpClient(endpoint_path=mock_mcp_server.endpoint_path)
    for bad_id in ["short", "toolong12345", "bad!char123", "abc1234567\n", ""]:
        with pytest.raises(ValueError, match="video_id"):
            client.queue_add_batch(["dQw4w9WgXcQ", bad_id], position="next")
        with pytest.raises(ValueError, match="video_id"):
            client.play_tracks(["dQw4w9WgXcQ", bad_id], replace=True)
    assert mock_mcp_server.calls == []


def test_unauthorized_token_and_server_errors_raise_mcp_error(
    mock_mcp_server: MockMcpServerHandle,
) -> None:
    ep_data = json.loads(mock_mcp_server.endpoint_path.read_text(encoding="utf-8"))
    ep_data["token"] = "wrong-token"
    bad_tok_path = mock_mcp_server.endpoint_path.parent / "bad-token.json"
    bad_tok_path.write_text(json.dumps(ep_data), encoding="utf-8")

    bad_client = MochyMcpClient(endpoint_path=bad_tok_path)
    with pytest.raises(McpError, match="unauthorized"):
        bad_client.now_playing()

    good_client = MochyMcpClient(endpoint_path=mock_mcp_server.endpoint_path)
    mock_mcp_server.set_raw_response(b"not-valid-json\n")
    with pytest.raises(McpError):
        good_client.now_playing()


def test_now_playing_and_queue_list_round_trip(mock_mcp_server: MockMcpServerHandle) -> None:
    client = MochyMcpClient(endpoint_path=mock_mcp_server.endpoint_path)
    assert client.is_available() is True

    np = client.now_playing()
    assert np["status"] == "playing"
    assert np["track"]["video_id"] == "dQw4w9WgXcQ"

    ql = client.queue_list(offset=5, limit=200)
    assert ql["offset"] == 5
    assert mock_mcp_server.calls[-1]["arguments"] == {"offset": 5, "limit": 50}
