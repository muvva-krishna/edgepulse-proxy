import json
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient

from fastapi_reverse_proxy.config import Settings
from fastapi_reverse_proxy.load_balance import LoadBalancer
from fastapi_reverse_proxy.logging_config import JsonFormatter
from fastapi_reverse_proxy.metrics import metrics
from fastapi_reverse_proxy.server import create_app


class _EchoHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        payload = json.dumps({
            "method": "GET",
            "path": self.path,
            "header_x_test": self.headers.get("x-test"),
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


def _start_echo_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _EchoHandler)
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
            assert get_res.json() == {
                "method": "GET",
                "path": "/api/items?q=ai",
                "header_x_test": "cohort-a",
            }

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
