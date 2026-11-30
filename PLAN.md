# Re-Engineering Plan: `fastapi-reverse-proxy`

## (a) What It Does
`fastapi-reverse-proxy` (originally by `tfsantos05`, MIT License) is an async, streaming-capable HTTP and WebSocket reverse proxy built on FastAPI, Starlette, HTTPX, and `websockets`. It provides:
- Streaming HTTP request/response proxying (`proxy_pass`) with hop-by-hop header stripping (RFC 7230 §6.1) and phase/total timeouts.
- Bidirectional WebSocket proxying (`proxy_pass_websocket`).
- Connection pool lifecycle management (`Proxy` / `create_httpx_client`).
- Proactive background health checking (`HealthChecker`) and dual-mode (round-robin or latency-based healthy) load balancing (`LoadBalancer`).

## (b) Features / Dead Code to Remove
To transform this from a PyPI library with tutorial examples into a focused, production-ready AI Infrastructure gateway service:
1. **PyPI release workflow** (`.github/workflows/python-publish.yml`): Replace library publishing workflow with a service CI pipeline (`ci.yml`).
2. **Tutorial `examples/` directory** (`01_simple_proxy.py` – `06_health_and_lb.py`): Replace scattered example scripts with a single, environment-configured production entrypoint (`src/fastapi_reverse_proxy/server.py`).
3. **Bloated `requirements.txt` & unused direct deps**: Remove transitive/build-only pins (`build`, `colorama`, `pyproject_hooks`, `packaging`, `annotated-doc`, etc.) from `requirements.txt` and trim unused direct dependencies (`pydantic`, `certifi`, `typing_extensions`) from `pyproject.toml`.
4. **Dead commented-out code**: Clean up commented-out blocks in `load_balance.py` and `proxy_pass.py`.

## (c) Infrastructure Improvements to Add
1. **Gateway Server + Observability (`/health`, `/metrics`)**:
   - Env-configured FastAPI gateway (`server.py`) supporting single upstream or comma-separated `UPSTREAM_URLS` with `HealthChecker` + `LoadBalancer`.
   - `GET /health` (liveness/readiness JSON with upstream health status).
   - `GET /metrics` (Prometheus text exposition format `0.0.4`: `proxy_requests_total`, `proxy_request_errors_total`, `proxy_request_duration_seconds`, `proxy_upstream_healthy`).
2. **Structured JSON Logging & Config (`config.py`, `logging_config.py`, `.env.example`)**:
   - JSON-formatted logs (timestamp, level, logger, message, method, path, status_code, duration_ms) controlled by `LOG_LEVEL` and `LOG_FORMAT`.
   - 12-factor environment configuration with `.env.example`.
3. **Containerization (`Dockerfile`, `docker-compose.yml`, `.dockerignore`)**:
   - Multi-stage non-root `Dockerfile` (Python 3.12-slim, unprivileged `appuser`, `HEALTHCHECK`).
   - `docker-compose.yml` running the proxy alongside a lightweight upstream echo service.
4. **Kubernetes Manifests (`k8s/`)**:
   - `k8s/deployment.yaml` (non-root securityContext, resource requests/limits, liveness/readiness probes on `/health`).
   - `k8s/service.yaml` (ClusterIP Service).
   - `k8s/hpa.yaml` (HorizontalPodAutoscaler).
5. **CI/CD Pipeline (`.github/workflows/ci.yml`)**:
   - Automated `ruff` lint, `pytest` test suite, and Docker image build validation on push/PR.
6. **Developer Workflow (`Makefile`)**:
   - Standard targets: `install`, `run`, `test`, `lint`, `build`.

## (d) Verification Plan
1. **Unit & Integration Tests (`pytest`)**: Test `/health`, `/metrics`, proxy forwarding, error handling (502/504), load balancer + health checker, and JSON logging using `httpx.AsyncClient` / `TestClient` and a local mock upstream.
2. **Linting (`ruff`)**: Verify zero lint errors across `src/` and `tests/`.
3. **Live HTTP Smoke Test**: Start a local Python HTTP upstream server and the FastAPI proxy server in `.venv`, send live requests to `/health`, `/metrics`, and proxied paths, measure response latency and status codes, and cleanly shut down both servers.
4. **Static Validation**: Validate `k8s/*.yaml`, `docker-compose.yml`, and `.github/workflows/ci.yml` with `pyyaml` (`yaml.safe_load_all`), and inspect `Dockerfile` syntax.
5. **Documentation**: Record all exact commands, measured outputs, and CI-verified Docker/K8s notes in `VERIFICATION.md`.
