import asyncio
import json
import logging
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import websockets
from fastapi.testclient import TestClient

from fastapi_reverse_proxy.config import Settings
from fastapi_reverse_proxy.health_check import HealthChecker
from fastapi_reverse_proxy.load_balance import LoadBalancer
from fastapi_reverse_proxy.logging_config import JsonFormatter
from fastapi_reverse_proxy.metrics import metrics
from fastapi_reverse_proxy.server import create_app


class _EchoHandler(BaseHTTPRequestHandler):
    health_ok = True
    expected_health_path = "/"

    def do_HEAD(self):
        if self.path == self.expected_health_path and self.health_ok:
            self.send_response(200)
        else:
            self.send_response(503)
        self.end_headers()

    def do_GET(self):
        if self.path == "/slow":
            time.sleep(0.5)
            payload = b'{"slow": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        if self.path == "/multi-cookie":
            payload = b'{"cookies": 2}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", "session=abc; Path=/")
            self.send_header("Set-Cookie", "theme=dark; Path=/")
            self.send_header("Connection", "keep-alive, X-Upstream-Hop")
            self.send_header("X-Upstream-Hop", "should-be-stripped")
            self.send_header("X-Keep-Me", "preserved")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        payload = json.dumps({
            "method": "GET",
            "path": self.path,
            "header_x_test": self.headers.get("x-test"),
            "header_x_custom_hop": self.headers.get("x-custom-hop"),
            "x_forwarded_for": self.headers.get("x-forwarded-for"),
            "x_forwarded_proto": self.headers.get("x-forwarded-proto"),
            "x_forwarded_host": self.headers.get("x-forwarded-host"),
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            chunks = []
            while True:
                size_line = self.rfile.readline().strip()
                size = int(size_line, 16)
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            body = b"".join(chunks).decode("utf-8")
        else:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8") if length else ""
        payload = json.dumps({
            "method": "POST",
            "path": self.path,
            "body": body,
        }).encode()
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        return


def _start_echo_server(handler_cls=_EchoHandler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("UPSTREAM_URLS", "http://a:8080, http://b:8080")
    monkeypatch.setenv("PORT", "9000")
    monkeypatch.setenv("HEALTH_CHECK_ENABLED", "true")
    cfg = Settings.from_env()
    assert cfg.upstream_urls == ("http://a:8080", "http://b:8080")
    assert cfg.port == 9000
    assert cfg.health_check_enabled is True


def test_json_formatter_outputs_valid_json():
    formatter = JsonFormatter()
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello",
        args=(),
        exc_info=None,
    )
    record.method = "GET"
    record.status_code = 200
    parsed = json.loads(formatter.format(record))
    assert parsed["level"] == "INFO"
    assert parsed["message"] == "hello"
    assert parsed["method"] == "GET"
    assert parsed["status_code"] == 200


def test_health_and_metrics_without_health_checker():
    metrics.reset()
    cfg = Settings(upstream_urls=("http://127.0.0.1:8080",), health_check_enabled=False)
    app = create_app(cfg)
    with TestClient(app) as client:
        res = client.get("/health")
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "ok"
        assert body["health_check_enabled"] is False

        m_res = client.get("/metrics")
        assert m_res.status_code == 200
        assert "proxy_upstream_healthy" in m_res.text


def test_proxy_forwarding_get_post_and_metrics():
    metrics.reset()
    server, upstream_url = _start_echo_server()
    try:
        cfg = Settings(upstream_urls=(upstream_url,), health_check_enabled=True)
        app = create_app(cfg)
        with TestClient(app) as client:
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            get_res = client.get("/api/items?q=ai", headers={"x-test": "cohort-a"})
            assert get_res.status_code == 200
            body = get_res.json()
            assert body["method"] == "GET"
            assert body["path"] == "/api/items?q=ai"
            assert body["header_x_test"] == "cohort-a"

            post_res = client.post("/api/items", json={"name": "model"})
            assert post_res.status_code == 201
            assert post_res.json()["method"] == "POST"
            assert json.loads(post_res.json()["body"]) == {"name": "model"}

            m_res = client.get("/metrics")
            assert m_res.status_code == 200
            assert 'proxy_requests_total{method="GET",status="200"} 1' in m_res.text
            assert 'proxy_requests_total{method="POST",status="201"} 1' in m_res.text
            assert "proxy_request_duration_seconds_count" in m_res.text
    finally:
        server.shutdown()
        server.server_close()


def test_proxy_bad_gateway_on_unreachable_upstream():
    metrics.reset()
    dead_port = _unused_port()
    cfg = Settings(
        upstream_urls=(f"http://127.0.0.1:{dead_port}",),
        health_check_enabled=False,
        connect_timeout=1.0,
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        res = client.get("/unreachable")
        assert res.status_code == 502
        m_res = client.get("/metrics")
        assert 'proxy_request_errors_total{error_type="http_502",method="GET"} 1' in m_res.text


def test_load_balancer_round_robin():
    lb = LoadBalancer(["http://u1:8000", "http://u2:8000"])
    assert lb.get() == "http://u1:8000"
    assert lb.get() == "http://u2:8000"
    assert lb.get() == "http://u1:8000"


def test_livez_vs_readyz_when_all_upstreams_down():
    metrics.reset()
    dead_port = _unused_port()
    cfg = Settings(
        upstream_urls=(f"http://127.0.0.1:{dead_port}",),
        health_check_enabled=True,
        health_check_interval=10,
        health_check_timeout=1,
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        live = client.get("/livez")
        assert live.status_code == 200
        assert live.json() == {"status": "ok"}

        ready = client.get("/readyz")
        assert ready.status_code == 503
        assert ready.json()["status"] == "degraded"

        health = client.get("/health")
        assert health.status_code == 503


def test_multi_value_set_cookie_and_connection_nominated_headers():
    metrics.reset()
    server, upstream_url = _start_echo_server()
    try:
        cfg = Settings(upstream_urls=(upstream_url,), health_check_enabled=False)
        app = create_app(cfg)
        with TestClient(app) as client:
            res = client.get("/multi-cookie")
            assert res.status_code == 200
            cookies = res.headers.get_list("set-cookie")
            assert cookies == ["session=abc; Path=/", "theme=dark; Path=/"]
            assert "x-upstream-hop" not in {k.lower() for k in res.headers.keys()}
            assert res.headers.get("x-keep-me") == "preserved"

            # Verify Connection-nominated request header is stripped before upstream
            req_res = client.get(
                "/echo",
                headers={
                    "Connection": "keep-alive, X-Custom-Hop",
                    "X-Custom-Hop": "secret-hop",
                    "X-Test": "visible",
                },
            )
            assert req_res.status_code == 200
            data = req_res.json()
            assert data["header_x_custom_hop"] is None
            assert data["header_x_test"] == "visible"
    finally:
        server.shutdown()
        server.server_close()


def test_x_forwarded_headers_injected_and_appended():
    metrics.reset()
    server, upstream_url = _start_echo_server()
    try:
        cfg = Settings(upstream_urls=(upstream_url,), health_check_enabled=False)
        app = create_app(cfg)
        with TestClient(app) as client:
            res = client.get("/fwd", headers={"Host": "edge.example.com"})
            assert res.status_code == 200
            body = res.json()
            assert body["x_forwarded_for"] is not None
            assert body["x_forwarded_proto"] == "http"
            assert body["x_forwarded_host"] == "edge.example.com"

            res2 = client.get(
                "/fwd",
                headers={"X-Forwarded-For": "203.0.113.5", "Host": "edge.example.com"},
            )
            assert res2.status_code == 200
            assert res2.json()["x_forwarded_for"].startswith("203.0.113.5, ")
    finally:
        server.shutdown()
        server.server_close()


def test_health_checker_failure_recovery_and_custom_path():
    class _ToggleHandler(_EchoHandler):
        health_ok = False
        expected_health_path = "/healthz"

    server, upstream_url = _start_echo_server(_ToggleHandler)
    try:
        async def _run():
            checker = HealthChecker(
                [upstream_url],
                interval=1,
                timeout=1,
                ping_path="/healthz",
            )
            async with checker:
                assert checker.is_healthy(upstream_url) is False
                assert checker.get_healthy_targets() == []

                _ToggleHandler.health_ok = True
                await checker.check_all()
                assert checker.is_healthy(upstream_url) is True
                assert checker.get_healthy_targets() == [upstream_url]

        asyncio.run(_run())
    finally:
        server.shutdown()
        server.server_close()


def test_load_balancer_healthy_mode_distributes_without_starvation():
    server1, u1 = _start_echo_server()
    server2, u2 = _start_echo_server()
    try:
        async def _run():
            checker = HealthChecker([u1, u2], interval=10, timeout=1)
            async with checker:
                # Artificially make u1 appear much faster than u2
                checker.status[u1] = 1.0
                checker.status[u2] = 50.0
                lb = LoadBalancer(checker)
                picks = [lb.get() for _ in range(4)]
                assert picks == [u1, u2, u1, u2]

        asyncio.run(_run())
    finally:
        server1.shutdown()
        server1.server_close()
        server2.shutdown()
        server2.server_close()


def test_proxy_gateway_timeout_returns_504():
    metrics.reset()
    server, upstream_url = _start_echo_server()
    try:
        cfg = Settings(
            upstream_urls=(upstream_url,),
            health_check_enabled=False,
            read_timeout=0.1,
        )
        app = create_app(cfg)
        with TestClient(app) as client:
            res = client.get("/slow")
            assert res.status_code == 504
            m_res = client.get("/metrics")
            assert 'proxy_request_errors_total{error_type="http_504",method="GET"} 1' in m_res.text
    finally:
        server.shutdown()
        server.server_close()


def test_websocket_proxying_and_metrics():
    metrics.reset()
    ws_port = _unused_port()
    ready_evt = threading.Event()
    stop_future_holder: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []

    async def _echo_ws(websocket):
        async for message in websocket:
            await websocket.send(f"echo:{message}")

    def _run_ws_server():
        async def _serve():
            loop = asyncio.get_running_loop()
            stop_future: asyncio.Future[None] = loop.create_future()
            stop_future_holder.append((loop, stop_future))
            async with websockets.serve(_echo_ws, "127.0.0.1", ws_port):
                ready_evt.set()
                await stop_future

        asyncio.run(_serve())

    thread = threading.Thread(target=_run_ws_server, daemon=True)
    thread.start()
    assert ready_evt.wait(timeout=5)

    try:
        cfg = Settings(
            upstream_urls=(f"http://127.0.0.1:{ws_port}",),
            health_check_enabled=False,
        )
        app = create_app(cfg)
        with TestClient(app) as client:
            with client.websocket_connect("/ws/chat") as ws:
                ws.send_text("hello-edgepulse")
                assert ws.receive_text() == "echo:hello-edgepulse"

            m_res = client.get("/metrics")
            assert "proxy_websocket_connections_total 1" in m_res.text
            assert "proxy_websocket_active_connections 0" in m_res.text
    finally:
        if stop_future_holder:
            loop, fut = stop_future_holder[0]
            loop.call_soon_threadsafe(fut.set_result, None)
        thread.join(timeout=5)
