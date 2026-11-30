from collections import defaultdict
from threading import Lock
from typing import Dict, Tuple

_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_labels(labels: Dict[str, str]) -> str:
    if not labels:
        return ""
    parts = [f'{k}="{_escape_label(v)}"' for k, v in sorted(labels.items())]
    return "{" + ",".join(parts) + "}"


class MetricsRegistry:
    """Thread-safe Prometheus text-format (0.0.4) metrics collector."""

    def __init__(self) -> None:
        self._lock = Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._requests_total: Dict[Tuple[str, str], int] = defaultdict(int)
            self._errors_total: Dict[Tuple[str, str], int] = defaultdict(int)
            self._duration_buckets: Dict[str, Dict[float, int]] = defaultdict(
                lambda: {b: 0 for b in _DURATION_BUCKETS}
            )
            self._duration_sum: Dict[str, float] = defaultdict(float)
            self._duration_count: Dict[str, int] = defaultdict(int)
            self._upstream_healthy: Dict[str, int] = {}
            self._ws_connections_total: int = 0
            self._ws_active_connections: int = 0
            self._ws_errors_total: Dict[str, int] = defaultdict(int)

    def record_request(self, method: str, status_code: int, duration_seconds: float) -> None:
        with self._lock:
            self._requests_total[(method, str(status_code))] += 1
            self._duration_sum[method] += duration_seconds
            self._duration_count[method] += 1
            buckets = self._duration_buckets[method]
            for bound in _DURATION_BUCKETS:
                if duration_seconds <= bound:
                    buckets[bound] += 1

    def record_error(self, method: str, error_type: str) -> None:
        with self._lock:
            self._errors_total[(method, error_type)] += 1

    def set_upstream_health(self, upstream: str, healthy: bool) -> None:
        with self._lock:
            self._upstream_healthy[upstream] = 1 if healthy else 0

    def record_ws_connect(self) -> None:
        with self._lock:
            self._ws_connections_total += 1
            self._ws_active_connections += 1

    def record_ws_disconnect(self) -> None:
        with self._lock:
            self._ws_active_connections = max(0, self._ws_active_connections - 1)

    def record_ws_error(self, error_type: str) -> None:
        with self._lock:
            self._ws_errors_total[error_type] += 1

    def render(self) -> str:
        lines: list[str] = []
        with self._lock:
            lines.append("# HELP proxy_requests_total Total HTTP requests processed by the proxy.")
            lines.append("# TYPE proxy_requests_total counter")
            for (method, status), count in sorted(self._requests_total.items()):
                lines.append(
                    f"proxy_requests_total{_format_labels({'method': method, 'status': status})} {count}"
                )

            lines.append("# HELP proxy_request_errors_total Total proxy request errors by type.")
            lines.append("# TYPE proxy_request_errors_total counter")
            for (method, error_type), count in sorted(self._errors_total.items()):
                lines.append(
                    f"proxy_request_errors_total{_format_labels({'method': method, 'error_type': error_type})} {count}"
                )

            lines.append("# HELP proxy_request_duration_seconds HTTP proxy request latency in seconds.")
            lines.append("# TYPE proxy_request_duration_seconds histogram")
            for method in sorted(self._duration_count):
                buckets = self._duration_buckets[method]
                for bound in _DURATION_BUCKETS:
                    labels = _format_labels({"method": method, "le": str(bound)})
                    lines.append(f"proxy_request_duration_seconds_bucket{labels} {buckets[bound]}")
                inf_labels = _format_labels({"method": method, "le": "+Inf"})
                lines.append(f"proxy_request_duration_seconds_bucket{inf_labels} {self._duration_count[method]}")
                m_labels = _format_labels({"method": method})
                lines.append(f"proxy_request_duration_seconds_sum{m_labels} {self._duration_sum[method]:.6f}")
                lines.append(f"proxy_request_duration_seconds_count{m_labels} {self._duration_count[method]}")

            lines.append("# HELP proxy_upstream_healthy Upstream health status (1 = healthy, 0 = unhealthy).")
            lines.append("# TYPE proxy_upstream_healthy gauge")
            for upstream, val in sorted(self._upstream_healthy.items()):
                lines.append(
                    f"proxy_upstream_healthy{_format_labels({'upstream': upstream})} {val}"
                )

            lines.append("# HELP proxy_websocket_connections_total Total WebSocket proxy connections.")
            lines.append("# TYPE proxy_websocket_connections_total counter")
            lines.append(f"proxy_websocket_connections_total {self._ws_connections_total}")

            lines.append("# HELP proxy_websocket_active_connections Currently active WebSocket proxy connections.")
            lines.append("# TYPE proxy_websocket_active_connections gauge")
            lines.append(f"proxy_websocket_active_connections {self._ws_active_connections}")

            lines.append("# HELP proxy_websocket_errors_total Total WebSocket proxy errors by type.")
            lines.append("# TYPE proxy_websocket_errors_total counter")
            for error_type, count in sorted(self._ws_errors_total.items()):
                lines.append(
                    f"proxy_websocket_errors_total{_format_labels({'error_type': error_type})} {count}"
                )

        return "\n".join(lines) + "\n"


metrics = MetricsRegistry()
