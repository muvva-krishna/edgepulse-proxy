import os
from dataclasses import dataclass
from typing import Optional


def _parse_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_optional_float(value: Optional[str]) -> Optional[float]:
    if value is None or not value.strip():
        return None
    return float(value)


@dataclass(frozen=True)
class Settings:
    """Environment-driven configuration for the reverse proxy server."""

    upstream_urls: tuple[str, ...]
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"
    log_format: str = "json"
    health_check_enabled: bool = False
    health_check_path: str = "/"
    health_check_interval: int = 10
    health_check_timeout: int = 5
    request_timeout: Optional[float] = None
    connect_timeout: float = 10.0
    read_timeout: float = 60.0

    @classmethod
    def from_env(cls) -> "Settings":
        raw_upstreams = os.getenv("UPSTREAM_URLS", "http://127.0.0.1:8080")
        upstreams = tuple(u.strip() for u in raw_upstreams.split(",") if u.strip())
        if not upstreams:
            raise ValueError("UPSTREAM_URLS must contain at least one URL")

        return cls(
            upstream_urls=upstreams,
            host=os.getenv("HOST", "0.0.0.0"),
            port=int(os.getenv("PORT", "8000")),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            log_format=os.getenv("LOG_FORMAT", "json").lower(),
            health_check_enabled=_parse_bool(os.getenv("HEALTH_CHECK_ENABLED", "false")),
            health_check_path=os.getenv("HEALTH_CHECK_PATH", "/"),
            health_check_interval=int(os.getenv("HEALTH_CHECK_INTERVAL", "10")),
            health_check_timeout=int(os.getenv("HEALTH_CHECK_TIMEOUT", "5")),
            request_timeout=_parse_optional_float(os.getenv("REQUEST_TIMEOUT")),
            connect_timeout=float(os.getenv("CONNECT_TIMEOUT", "10.0")),
            read_timeout=float(os.getenv("READ_TIMEOUT", "60.0")),
        )
