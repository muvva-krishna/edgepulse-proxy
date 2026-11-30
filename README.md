# FastAPI Reverse Proxy Gateway

A production-oriented, async streaming HTTP and WebSocket reverse proxy service built on FastAPI, HTTPX, and `websockets`, re-engineered with 12-factor configuration, structured JSON logging, Prometheus metrics, containerization, Kubernetes manifests, and GitHub Actions CI.

## Architecture

```mermaid
flowchart LR
    Client["Client (HTTP / WS)"] --> Proxy["FastAPI Reverse Proxy (:8000)"]
    Proxy --> Health["GET /health"]
    Proxy --> Metrics["GET /metrics (Prometheus)"]
    Proxy --> LB["LoadBalancer + HealthChecker"]
    LB --> U1["Upstream 1"]
    LB --> U2["Upstream 2"]
```

## Tech Stack
- **Runtime**: Python 3.12+, FastAPI, Starlette, Uvicorn, HTTPX, `websockets`, `anyio`
- **Observability**: Prometheus text exposition (`/metrics`), liveness/readiness (`/health`), structured JSON logging
- **Infrastructure**: Multi-stage non-root Docker, Docker Compose, Kubernetes (`Deployment`, `Service`, `HPA`), GitHub Actions CI
- **Tooling**: `uv`, `Makefile`, `pytest`, `ruff`

## Quickstart (Tested)

```bash
# 1. Install dependencies in .venv
make install

# 2. Configure environment
cp .env.example .env

# 3. Run lint and tests
make lint
make test

# 4. Start the proxy server (default upstream: http://127.0.0.1:8080)
UPSTREAM_URLS=http://127.0.0.1:8080 make run
```

Verify endpoints:
```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/metrics
```

## What I Changed

### Additions
- **Env-configured Gateway Server (`src/fastapi_reverse_proxy/server.py`, `config.py`)**: 12-factor FastAPI entrypoint supporting single or comma-separated `UPSTREAM_URLS`, optional `HealthChecker`, and `LoadBalancer` routing.
- **Observability (`metrics.py`, `logging_config.py`)**: Added `GET /health`, `GET /metrics` (Prometheus `0.0.4` counters, latency histogram, upstream health gauge), and structured JSON logging.
- **Container & Orchestration (`Dockerfile`, `docker-compose.yml`, `k8s/`)**: Multi-stage non-root `Dockerfile`, local Compose stack, and Kubernetes `Deployment`, `Service`, and `HorizontalPodAutoscaler` manifests.
- **CI & Developer Workflow (`.github/workflows/ci.yml`, `Makefile`, `tests/`)**: Added `ruff` linting, `pytest` integration tests, YAML validation, and Docker build CI.

### Removals
- Removed `.github/workflows/python-publish.yml` (PyPI library publishing workflow replaced by service CI).
- Removed tutorial `examples/` scripts in favor of the unified `server.py` entrypoint and `.env.example`.
- Removed bloated transitive pins in `requirements.txt` and unused direct dependencies (`pydantic`, `certifi`, `typing_extensions`) from `pyproject.toml`.
- Cleaned up dead commented-out code in `load_balance.py` and `proxy_pass.py`.

---

Based on https://github.com/tfsantos05/fastapi-reverse-proxy by tfsantos05, MIT License.
