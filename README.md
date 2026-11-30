# edgepulse-proxy

An async, streaming HTTP and WebSocket reverse proxy service built on FastAPI, Starlette, HTTPX, and `websockets` (extending [`fastapi-reverse-proxy`](https://github.com/tfsantos05/fastapi-reverse-proxy)), with 12-factor configuration, Prometheus metrics, structured JSON logging, Kubernetes manifests, and GitHub Actions CI.

## Architecture

```mermaid
flowchart LR
    Client["Client (HTTP / WS)"] --> Proxy["edgepulse-proxy (:8000)"]
    Proxy --> Livez["GET /livez (Liveness)"]
    Proxy --> Readyz["GET /readyz & /health (Readiness)"]
    Proxy --> Metrics["GET /metrics (Prometheus)"]
    Proxy --> LB["LoadBalancer + HealthChecker"]
    LB --> U1["Upstream 1"]
    LB --> U2["Upstream 2"]
```

### Core Capabilities
- **Streaming HTTP & WebSocket Proxying**: Streams request bodies (`request.stream()`) and upstream responses (`aiter_raw()` + `StreamingResponse`) without full-body buffering; relays bidirectional WebSocket frames with subprotocol negotiation.
- **RFC 7230 §6.1 Header Hygiene**: Strips static hop-by-hop headers as well as headers nominated in `Connection:`, preserves multi-value response headers (e.g., multiple `Set-Cookie`), and injects `X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host`.
- **Health Checking & Load Balancing**: Optional background `HEAD` health checker with configurable `HEALTH_CHECK_PATH`, distributing traffic round-robin across healthy upstreams to avoid single-backend starvation.
- **Kubernetes-Safe Probes & Observability**: Separate `/livez` (process liveness) and `/readyz` (upstream-aware readiness, aliased at `/health`), end-to-end streaming latency histograms and error counters at `/metrics`, and structured JSON logs.

## Architecture & Trade-offs
- **When to use**: Ideal as a programmable Python/ASGI edge gateway when you need custom Python middleware, request inspection, or tight integration with FastAPI ecosystems without introducing a separate language runtime.
- **When to use Envoy / Nginx / Caddy instead**: For raw L7 throughput, TLS termination at scale, HTTP/3, or zero-overhead static routing, native C/C++/Rust proxies outperform Python/ASGI by an order of magnitude.
- **Probe Separation**: `/livez` always returns `200` so an upstream outage marks the pod unready via `/readyz` (`503`) without triggering Kubernetes liveness crash-loops.
- **Autoscaling**: The sample `k8s/hpa.yaml` scales on CPU utilization as a baseline; for I/O-bound workloads with long-lived streams or WebSockets, pair it with custom metrics (e.g., in-flight requests or `proxy_websocket_active_connections`).

## Tech Stack
- **Runtime**: Python 3.12+, FastAPI, Starlette, Uvicorn, HTTPX, `websockets`, `anyio`
- **Observability**: Prometheus text exposition (`/metrics`), liveness (`/livez`), readiness (`/readyz`, `/health`), structured JSON logging
- **Infrastructure**: Multi-stage non-root Docker (UID `10001`), Docker Compose, Kubernetes (`Deployment`, `Service`, `HPA`), GitHub Actions CI
- **Tooling**: `uv`, `Makefile`, `pytest`, `ruff`, `mypy`

## Quickstart

```bash
# 1. Install dependencies in .venv
make install

# 2. Configure environment
cp .env.example .env

# 3. Run lint, typecheck, and tests
make lint
make typecheck
make test

# 4. Start the proxy server (default upstream: http://127.0.0.1:8080)
UPSTREAM_URLS=http://127.0.0.1:8080 make run
```

Verify endpoints:
```bash
curl http://127.0.0.1:8000/livez
curl http://127.0.0.1:8000/readyz
curl http://127.0.0.1:8000/metrics
```
