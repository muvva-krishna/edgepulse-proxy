import logging
from typing import Dict, Optional
from urllib.parse import urlparse

from fastapi import Request, Response, WebSocket
from url_normalize import url_normalize

from .health_check import HealthChecker

logger = logging.getLogger("fastapi_reverse_proxy")

class LoadBalancer:
    """
    Dual-mode Load Balancer.
    - Round-robin: if passed a list of strings.
    - Health-based: if passed a HealthChecker object.
    
    Includes request limits that reset every health-check interval.
    """

    def __init__(self, servers: list[str] | HealthChecker):
        self.servers: list[str] | HealthChecker = servers
        self.__index = 0
        self.__healthMode: bool = isinstance(servers, HealthChecker)

        # Local request tracking
        self._request_counts: Dict[str, int] = {}
        self._last_health_update: float = 0.0

        # Limits: host -> max_requests
        self._limits_map: Dict[str, Optional[int]] = {}
        self._global_max_requests: Optional[int] = None

        if isinstance(self.servers, HealthChecker):
            # Populate initial limits if targets were dictionaries (Manual mode)
            for host in self.servers.targets:
                # Check 'maxrequests' in the target_configs from the health checker
                config = self.servers.target_configs.get(host, {})
                self._limits_map[host] = config.get("maxrequests")

    @property
    def max_requests(self) -> Optional[int]:
        if isinstance(self.servers, HealthChecker) and self.servers.is_personalized:
            raise RuntimeError("Global max_requests is not supported when using personalized hosts")
        return self._global_max_requests

    @max_requests.setter
    def max_requests(self, value: Optional[int]) -> None:
        if isinstance(self.servers, HealthChecker) and self.servers.is_personalized:
            raise RuntimeError("Global max_requests is not supported when using personalized hosts")
        self._global_max_requests = value
        # Update current limits map since we are in global/auto mode
        if isinstance(self.servers, HealthChecker):
            for host in self._limits_map:
                self._limits_map[host] = value

    def _get_available_healthy(self) -> list[str]:
        """Returns healthy hosts that have not hit their request limit."""
        if not isinstance(self.servers, HealthChecker):
            return []

        # Detect if HealthChecker performed a new check and reset counts
        if self.servers.last_update > self._last_health_update:
            self._request_counts = {h: 0 for h in self.servers.targets}
            self._last_health_update = self.servers.last_update

        # Get healthy hosts preserving configured order
        healthy = set(self.servers.get_healthy_targets())

        available: list[str] = []
        for host in self.servers.targets:
            if host not in healthy:
                continue
            limit = self._limits_map.get(host) if self.servers.is_personalized else self._global_max_requests
            if limit is None or self._request_counts.get(host, 0) < limit:
                available.append(host)

        return available

    def _get_best_healthy(self, *, advance: bool = False) -> str | None:
        """Selects among healthy available hosts using round-robin to avoid single-host starvation."""
        available = self._get_available_healthy()
        if not available:
            return None

        idx = self.__index % len(available)
        selected = available[idx]
        if advance:
            self.__index = (idx + 1) % len(available)
        return selected

    def peek(self) -> str | None:
        if self.__healthMode:
            return self._get_best_healthy(advance=False)
        else:
            assert isinstance(self.servers, list)
            if not self.servers:
                return None
            return self.servers[self.__index]

    def get(self) -> str | None:
        if self.__healthMode:
            selected = self._get_best_healthy(advance=True)
            if selected:
                self._request_counts[selected] = self._request_counts.get(selected, 0) + 1
            return selected
        else:
            assert isinstance(self.servers, list)
            if not self.servers:
                return None
            try:
                return self.servers[self.__index]
            finally:
                self.__index = (self.__index + 1) % len(self.servers)

    def get_all(self) -> list[str]:
        if isinstance(self.servers, HealthChecker):
            return self.servers.targets
        return self.servers

    def set_index(self, index: int) -> None:
        if self.__healthMode:
            raise RuntimeError("set_index() is not supported in health mode")
        assert isinstance(self.servers, list)
        if index < 0 or (self.servers and index >= len(self.servers)):
            raise IndexError("Index out of range")
        self.__index = index

    async def proxy_pass(
        self,
        req: Request,
        path: str,
        **proxy_args
    ):
        from .proxy_pass import proxy_pass as _proxy_pass  # Late import

        target = self.get()
        if not target:
            return Response("Service Unavailable: No healthy backends available or all over limit", status_code=503)

        return await _proxy_pass(
            request=req,
            host=url_normalize(target, default_scheme="http"),
            path=path,
            **proxy_args
        )

    async def proxy_pass_websocket(
        self,
        websocket: WebSocket,
        path: Optional[str] = None,
        **proxy_args
    ):
        from .proxy_pass import proxy_pass_websocket as _proxy_pass_ws  # Late import

        target = self.get()
        if not target:
            await websocket.close(code=1011)
            return

        u = urlparse(target)
        origin = f"{u.scheme}://{u.netloc}"


        return await _proxy_pass_ws(
            websocket,
            host=origin,
            path=path,
            **proxy_args
        )

