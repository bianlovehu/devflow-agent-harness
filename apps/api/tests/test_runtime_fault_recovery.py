# 文件用途：覆盖并发心跳写入、租约续期瞬时故障恢复、失租停写与 MCP 超时重连。
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from devflow.analysis.tool_gateway import ToolGateway
from devflow.code.mcp_client import CodeMCPClient
from devflow.core.config import Settings
from devflow.core.errors import DomainError
from devflow.ops.healthcheck import worker_heartbeat
from devflow.workflows.worker import LeaseLost, Worker
from test_agent import evidence


def test_concurrent_worker_heartbeat_writes_use_unique_temp_files(tmp_path, monkeypatch):
    target = tmp_path / "runtime" / "worker.heartbeat"
    monkeypatch.setenv("DEVFLOW_WORKER_HEARTBEAT", str(target))
    errors = []

    def writer(worker_idx: int):
        for _ in range(25):
            try:
                worker_heartbeat()
            except Exception as exc:  # pragma: no cover - 失败时记录
                errors.append((worker_idx, exc))

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(writer, i) for i in range(6)]
        for fut in futures:
            fut.result()

    assert errors == []
    assert target.exists()
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["pid"] > 0 and payload["at"] > 0
    leftovers = [p.name for p in target.parent.iterdir() if p.name != target.name]
    assert leftovers == []


def test_worker_pulse_retries_transient_db_error_and_isolates_healthcheck(monkeypatch):
    worker = Worker(
        engine=MagicMock(),
        settings=Settings(worker_lease_seconds=30),
        store=MagicMock(),
    )
    run_id, token = uuid4(), uuid4()
    stop = threading.Event()
    calls = {"heartbeat": 0, "health": 0}

    def flaky_heartbeat(rid, tok):
        calls["heartbeat"] += 1
        if calls["heartbeat"] <= 2:
            raise RuntimeError("transient db lock")
        stop.set()
        return datetime.now(UTC) + timedelta(seconds=30)

    def broken_health():
        calls["health"] += 1
        raise OSError("disk busy")

    monkeypatch.setattr(worker, "heartbeat", flaky_heartbeat)
    monkeypatch.setattr("devflow.workflows.worker.worker_heartbeat", broken_health)

    orig_wait = stop.wait
    monkeypatch.setattr(stop, "wait", lambda timeout=None: orig_wait(min(timeout or 0.01, 0.01)))
    worker._pulse(run_id, token, stop)
    assert calls["heartbeat"] == 3
    assert calls["health"] >= 1


def test_worker_pulse_stops_immediately_on_confirmed_lease_lost(monkeypatch):
    worker = Worker(
        engine=MagicMock(),
        settings=Settings(worker_lease_seconds=30),
        store=MagicMock(),
    )
    run_id, token = uuid4(), uuid4()
    stop = threading.Event()
    calls = {"heartbeat": 0, "health": 0}

    def lost_heartbeat(_rid, _tok):
        calls["heartbeat"] += 1
        raise LeaseLost("lease_lost")

    def track_health():
        calls["health"] += 1

    monkeypatch.setattr(worker, "heartbeat", lost_heartbeat)
    monkeypatch.setattr("devflow.workflows.worker.worker_heartbeat", track_health)

    orig_wait = stop.wait
    monkeypatch.setattr(stop, "wait", lambda timeout=None: orig_wait(min(timeout or 0.01, 0.01)))
    worker._pulse(run_id, token, stop)
    assert calls["heartbeat"] == 1
    assert calls["health"] == 0


def test_tool_gateway_applies_code_timeout_to_mcp_code_tools(monkeypatch):
    head = "a" * 40
    item = evidence("line1\nline2", source_type="log", version=head, path="job.log")
    ticks = iter([0.0, 6.5, 6.5, 6.5])

    def slow_code_access(name, args):
        return {
            "path": args.path,
            "start_line": 1,
            "end_line": 1,
            "total_lines": 1,
            "has_more": False,
            "lines": [{"line": 1, "text": "ok"}],
            "evidence_id": str(uuid4()),
            "source_type": "file",
            "version": head,
        }

    monkeypatch.setattr("devflow.analysis.tool_gateway.time.monotonic", lambda: next(ticks))
    gw = ToolGateway(
        "registered",
        [item],
        {"input_version": {"resources": [{"head_sha": head}]}},
        code_timeout_seconds=32.0,
        code_access=slow_code_access,
    )
    payload = json.dumps(
        {"repo_id": "registered", "commit": head, "path": "app.py", "start_line": 1, "limit": 5}
    )
    reply = gw.execute("read_file", payload)
    assert reply["ok"] is True
    assert reply["data"]["lines"][0]["text"] == "ok"


def test_code_mcp_client_reconnects_up_to_limit_after_timeout(tmp_path, monkeypatch):
    head = "a" * 40
    worker = SimpleNamespace(
        settings=Settings(mcp_startup_timeout_seconds=1, mcp_tool_timeout_seconds=0.1),
        store=SimpleNamespace(root=tmp_path),
        guard=lambda *_: None,
    )
    client = CodeMCPClient(worker, uuid4(), uuid4(), max_reconnects=2)
    state = {"starts": 0, "calls": 0}

    class FakePortal:
        def call(self, fn, payload):
            _tool_name, _args, _timeout, future = payload
            state["calls"] += 1
            # 第 1、3、5 次不完成 future，触发真实 mcp_timeout；第 2、4 次重连后立即返回。
            if state["calls"] not in {1, 3, 5}:
                future.set_result({"ok": True, "call": state["calls"]})

    def fake_start():
        if client._owner_future is not None:
            return
        state["starts"] += 1
        client._failure = None
        client._portal = FakePortal()
        client._send = SimpleNamespace(send=lambda *_args: None)
        client._owner_future = SimpleNamespace(done=lambda: False, cancel=lambda: True)
        client.deadline = time.monotonic() + 10
        client.info["status"] = "connected"
        client.info["error_code"] = None
        client.info["error_message"] = None

    monkeypatch.setattr(client, "start", fake_start)
    monkeypatch.setattr(client, "close", lambda: None)

    def req(path):
        return {"repo_id": "repo-taskboard", "commit": head, "path": path}

    with pytest.raises(DomainError) as e1:
        client.call("read_file", req("a.py"))
    assert e1.value.code == "mcp_timeout"
    assert client._reconnects == 0

    r2 = client.call("read_file", req("b.py"))
    assert r2["ok"] is True
    assert client._reconnects == 1

    with pytest.raises(DomainError) as e3:
        client.call("read_file", req("c.py"))
    assert e3.value.code == "mcp_timeout"

    r4 = client.call("read_file", req("d.py"))
    assert r4["ok"] is True
    assert client._reconnects == 2

    with pytest.raises(DomainError) as e5:
        client.call("read_file", req("e.py"))
    assert e5.value.code == "mcp_timeout"

    starts_before = state["starts"]
    with pytest.raises(DomainError) as e6:
        client.call("read_file", req("f.py"))
    assert e6.value.code == "mcp_timeout"
    assert state["starts"] == starts_before


def test_code_mcp_client_does_not_reconnect_on_contract_mismatch(tmp_path, monkeypatch):
    head = "a" * 40
    worker = SimpleNamespace(
        settings=Settings(mcp_startup_timeout_seconds=1, mcp_tool_timeout_seconds=1),
        store=SimpleNamespace(root=tmp_path),
        guard=lambda *_: None,
    )
    client = CodeMCPClient(worker, uuid4(), uuid4(), max_reconnects=2)
    client._started = True
    client._failure = DomainError(502, "mcp_contract_mismatch", "契约不匹配")
    starts = {"count": 0}
    monkeypatch.setattr(client, "start", lambda: starts.__setitem__("count", starts["count"] + 1))

    with pytest.raises(DomainError) as err:
        client.call("read_file", {"repo_id": "repo-taskboard", "commit": head, "path": "a.py"})
    assert err.value.code == "mcp_contract_mismatch"
    assert client._reconnects == 0
    assert client._started is True


def test_code_mcp_client_allows_read_file_after_search_code_timeouts(tmp_path, monkeypatch):
    head = "a" * 40
    worker = SimpleNamespace(
        settings=Settings(mcp_startup_timeout_seconds=1, mcp_tool_timeout_seconds=0.1),
        store=SimpleNamespace(root=tmp_path),
        guard=lambda *_: None,
    )
    client = CodeMCPClient(worker, uuid4(), uuid4(), max_reconnects=2)

    class FakePortal:
        def call(self, fn, payload):
            tool_name, _args, _timeout, future = payload
            if tool_name == "repo_read":
                future.set_result({"ok": True, "tool": "repo_read"})

    def fake_start():
        if client._owner_future is not None:
            return
        client._failure = None
        client._portal = FakePortal()
        client._send = SimpleNamespace(send=lambda *_args: None)
        client._owner_future = SimpleNamespace(done=lambda: False, cancel=lambda: True)
        client.deadline = time.monotonic() + 10
        client.info["status"] = "connected"
        client.info["error_code"] = None
        client.info["error_message"] = None

    monkeypatch.setattr(client, "start", fake_start)
    monkeypatch.setattr(client, "close", lambda: None)

    for _ in range(3):
        with pytest.raises(DomainError) as err:
            client.call(
                "search_code",
                {"repo_id": "repo-taskboard", "commit": head, "query": "needle", "mode": "paths"},
            )
        assert err.value.code == "mcp_timeout"

    # search_code 耗尽重连后，read_file 仍可独立重连并成功读取。
    reply = client.call("read_file", {"repo_id": "repo-taskboard", "commit": head, "path": "a.py"})
    assert reply == {"ok": True, "tool": "repo_read"}
