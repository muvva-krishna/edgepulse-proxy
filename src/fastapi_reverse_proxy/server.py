import logging
import time
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.responses import JSONResponse, StreamingResponse

from .config import Settings
from .health_check import HealthChecker
from .load_balance import LoadBalancer
from .logging_config import configure_logging
from .metrics import metrics
from .proxy_httpx import Proxy

logger = logging.getLogger("fastapi_reverse_proxy.server")


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    """Creates the configured FastAPI reverse-proxy application."""
    cfg = settings or Settings.from_env()
    configure_logging(level=cfg.log_level, log_format=cfg.log_format)

    checker: Optional[HealthChecker] = None
    if cfg.health_check_enabled:
        checker = HealthChecker(
            list(cfg.upstream_urls),
            interval=cfg.health_check_interval,
            timeout=cfg.health_check_timeout,
            ping_path=cfg.health_check_path,
        )
        lb = LoadBalancer(checker)
    else:
        lb = LoadBalancer(list(cfg.upstream_urls))
        for upstream in cfg.upstream_urls:
            metrics.set_upstream_health(upstream, True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with Proxy(app):
            if checker is not None:
                async with checker:
                    yield
            else:
                yield

    app = FastAPI(title="FastAPI Reverse Proxy", version="0.4.1", lifespan=lifespan)
    app.state.settings = cfg
    app.state.health_checker = checker
    app.state.load_balancer = lb

    @app.get("/livez", include_in_schema=False)
    async def livez():
        return JSONResponse(status_code=200, content={"status": "ok"})

    async def _readiness_response() -> JSONResponse:
        if checker is None:
            return JSONResponse(
                status_code=200,
                content={
                    "status": "ok",
                    "health_check_enabled": False,
                    "upstreams": {u: "assumed_healthy" for u in cfg.upstream_urls},
                },
            )

        upstreams_status: dict[str, str | float] = {}
        healthy_count = 0
        for upstream, value in checker.status.items():
            is_up = value is not False
            metrics.set_upstream_health(upstream, is_up)
            if is_up:
                healthy_count += 1
                upstreams_status[upstream] = round(float(value), 2)
            else:
                upstreams_status[upstream] = "down"

        overall_ok = healthy_count > 0
        return JSONResponse(
            status_code=200 if overall_ok else 503,
            content={
                "status": "ok" if overall_ok else "degraded",
                "health_check_enabled": True,
                "upstreams": upstreams_status,
            },
        )

    @app.get("/readyz", include_in_schema=False)
    async def readyz():
        return await _readiness_response()

    @app.get("/health", include_in_schema=False)
    async def health():
        return await _readiness_response()

    @app.get("/metrics", include_in_schema=False)
    async def prometheus_metrics():
        if checker is not None:
            for upstream, value in checker.status.items():
                metrics.set_upstream_health(upstream, value is not False)
        return Response(
            content=metrics.render(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.api_route(
        "/{path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    )
    async def gateway(request: Request, path: str):
        start = time.perf_counter()
        target_path = f"/{path}" if path else "/"
        try:
            response = await lb.proxy_pass(
                request,
                path=target_path,
                request_timeout=cfg.request_timeout,
                connect_timeout=cfg.connect_timeout,
                read_timeout=cfg.read_timeout,
            )
            if isinstance(response, StreamingResponse):
                orig_iterator = response.body_iterator

                async def tracked_stream():
                    stream_error: Optional[Exception] = None
                    try:
                        async for chunk in orig_iterator:
                            yield chunk
                    except Exception as exc:
                        stream_error = exc
                        metrics.record_error(request.method, f"stream_{type(exc).__name__}")
                        raise
                    finally:
                        duration = time.perf_counter() - start
                        metrics.record_request(request.method, response.status_code, duration)
                        log_fn = logger.warning if stream_error else logger.info
                        log_fn(
                            "Proxied HTTP stream failed" if stream_error else "Proxied HTTP request",
                            extra={
                                "method": request.method,
                                "path": target_path,
                                "status_code": response.status_code,
                                "duration_ms": round(duration * 1000, 2),
                            },
                        )

                response.body_iterator = tracked_stream()
                return response

            duration = time.perf_counter() - start
            metrics.record_request(request.method, response.status_code, duration)
            if response.status_code >= 500:
                metrics.record_error(request.method, f"http_{response.status_code}")
            logger.info(
                "Proxied HTTP request",
                extra={
                    "method": request.method,
                    "path": target_path,
                    "status_code": response.status_code,
                    "duration_ms": round(duration * 1000, 2),
                },
            )
            return response
        except HTTPException as exc:
            duration = time.perf_counter() - start
            metrics.record_request(request.method, exc.status_code, duration)
            metrics.record_error(request.method, f"http_{exc.status_code}")
            logger.warning(
                "Proxy upstream error",
                extra={
                    "method": request.method,
                    "path": target_path,
                    "status_code": exc.status_code,
                    "duration_ms": round(duration * 1000, 2),
                },
            )
            raise
        except Exception as exc:
            duration = time.perf_counter() - start
            metrics.record_request(request.method, 500, duration)
            metrics.record_error(request.method, type(exc).__name__)
            logger.exception(
                "Unexpected proxy error",
                extra={
                    "method": request.method,
                    "path": target_path,
                    "status_code": 500,
                    "duration_ms": round(duration * 1000, 2),
                },
            )
            raise

    @app.websocket("/{path:path}")
    async def ws_tunnel(websocket: WebSocket, path: str):
        target_path = f"/{path}" if path else "/"
        start = time.perf_counter()
        metrics.record_ws_connect()
        try:
            await lb.proxy_pass_websocket(
                websocket,
                path=target_path,
                timeout=cfg.connect_timeout,
            )
            logger.info(
                "Proxied WebSocket session closed",
                extra={
                    "method": "WS",
                    "path": target_path,
                    "duration_ms": round((time.perf_counter() - start) * 1000, 2),
                },
            )
        except Exception as exc:
            metrics.record_ws_error(type(exc).__name__)
            logger.warning(
                "WebSocket proxy error",
                extra={
                    "method": "WS",
                    "path": target_path,
                    "duration_ms": round((time.perf_counter() - start) * 1000, 2),
                },
            )
            raise
        finally:
            metrics.record_ws_disconnect()

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    settings = Settings.from_env()
    uvicorn.run(
        "fastapi_reverse_proxy.server:app",
        host=settings.host,
        port=settings.port,
        log_config=None,
    )
