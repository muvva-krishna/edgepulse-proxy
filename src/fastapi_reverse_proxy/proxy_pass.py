import asyncio
import inspect
import json
import logging
import warnings
from typing import Any, Optional
from urllib.parse import urlparse

import anyio
import httpx
import websockets
from fastapi import HTTPException, Request, WebSocket, WebSocketException
from fastapi import status as http_codes
from fastapi.responses import StreamingResponse
from fastapi.websockets import WebSocketState
from starlette.background import BackgroundTask
from url_normalize import url_normalize

from .proxy_httpx import get_httpx_client

logger = logging.getLogger("fastapi_reverse_proxy")

# RFC 7230 §6.1 — hop-by-hop headers, strip on every proxied HTTP request/response
EXCLUDED_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade"
}

# WebSocket handshake headers — belong to ONE handshake (client<->you),
# must not be reused for the separate handshake you<->target
WS_HANDSHAKE_HEADERS = {
    "connection", "upgrade", "host", "sec-websocket-key",
    "sec-websocket-version", "sec-websocket-extensions",
    "sec-websocket-protocol"
}

def _extract_connection_headers(values: list[str]) -> set[str]:
    """Parse header names nominated in RFC 7230 §6.1 Connection header(s)."""
    nominated: set[str] = set()
    for val in values:
        for token in val.split(","):
            name = token.strip().lower()
            if name:
                nominated.add(name)
    return nominated


def _find_header_key(headers: dict[str, str], target_lower: str) -> Optional[str]:
    for key in headers:
        if key.lower() == target_lower:
            return key
    return None


def url_normalize_ws(url: str) -> str:
    u = urlparse(url)
    return str(url_normalize(url.replace(u.scheme, "http", 1)).replace("http", u.scheme, 1))

async def handle_proxy_exception(e: Exception):
    """Maps internal exceptions to FastAPI HTTPExceptions for the client."""
    if isinstance(e, (httpx.TimeoutException, TimeoutError)):
        raise HTTPException(status_code=504, detail="Gateway Timeout")
    if isinstance(e, (httpx.ConnectError, httpx.RemoteProtocolError)):
        raise HTTPException(status_code=502, detail="Bad Gateway")
    # Re-raise other exceptions (like CancelledError or internal bugs) to avoid masking
    raise e

async def proxy_pass(
    request: Request,
    host: str,
    path: Optional[str] = None,
    timeout: Optional[float] = None, # DEPRECATED!
    forward_query: bool = True,
    additional_headers: Optional[dict] = None,
    override_headers: Optional[dict] = None,
    override_body: Optional[bytes | list | dict | str] = None,
    method: Optional[str] = None,
    override_host: Optional[str] = None,
    request_timeout: Optional[float] = None,
    connect_timeout: Optional[float] = 60.0,
    read_timeout: Optional[float] = 60.0,
    write_timeout: Optional[float] = 60.0,
    pool_timeout: Optional[float] = 60.0
):
    """
    Forwards incoming HTTP requests to the target service using streaming.
    - host: The host itself (without ending slash)
    - path: The path w/ beggining slash (by default copies requests's path)
    - forward_query: If True, automatically appends the request's query string.
    - additional_headers: Headers to add to the upstream request.
    - override_headers: Use these headers instead of original request headers.
    - override_body: Use this body instead of streaming the request body.
    - method: HTTP method to use (e.g., 'POST'). Defaults to original request method.
    - request_timeout: Optional hard deadline for the complete request, including response streaming.
    - connect_timeout: Maximum time to establish the upstream connection.
    - read_timeout: Maximum time to wait for upstream response data.
    - write_timeout: Maximum time to send request data to the upstream.
    - pool_timeout: Maximum time to wait for an available connection from the HTTPX pool.
    - timeout: DEPRECATED!  legacy alias for all HTTPX phase timeouts.
    """

    if timeout is not None:
        warnings.warn(
            "'timeout' is deprecated; use 'connect_timeout', "
            "'read_timeout', 'write_timeout' and 'pool_timeout' instead.",
            DeprecationWarning,
            stacklevel=2
        )

    if path is None: path = request.url.path # set to path

    # normalize host + path
    url = url_normalize(host + path, default_scheme="http")

    if forward_query and request.url.query:
        url = f"{url}?{request.url.query}" if "?" not in url else f"{url}&{request.url.query}"

    # normalize again
    url = url_normalize(url ,default_scheme="http")

    # Determine method
    final_method = method or request.method

    # Resolve headers
    if override_headers is not None:
        headers: dict[str, str] = dict(override_headers)
        conn_values = [v for k, v in headers.items() if k.lower() == "connection"]
    else:
        headers = dict(request.headers)
        conn_values = request.headers.getlist("connection")

    # Apply additional headers
    if additional_headers:
        headers.update(additional_headers)
        conn_values.extend(v for k, v in additional_headers.items() if k.lower() == "connection")

    # Preserve original Host before popping for X-Forwarded-Host
    orig_host_key = _find_header_key(headers, "host")
    orig_host = headers.get(orig_host_key) if orig_host_key else request.url.netloc

    # Collect RFC 7230 §6.1 Connection-nominated hop-by-hop headers before removing Connection
    req_excluded = EXCLUDED_HEADERS | _extract_connection_headers(conn_values) | {"content-length"}

    if override_host:
        # use the supplied host header
        if orig_host_key and orig_host_key != "host":
            headers.pop(orig_host_key, None)
        headers["host"] = override_host
    else:
        # Let httpx handle the host header
        if orig_host_key:
            headers.pop(orig_host_key, None)

    # Remove hop-by-hop headers and content-length (HTTPX calculates automatically)
    headers = {k: v for k, v in headers.items() if k.lower() not in req_excluded}

    # Inject standard reverse-proxy forwarding headers
    client_host = request.client.host if request.client else None
    if client_host:
        xff_key = _find_header_key(headers, "x-forwarded-for")
        if xff_key:
            headers[xff_key] = f"{headers[xff_key]}, {client_host}"
        else:
            headers["X-Forwarded-For"] = client_host

    if not _find_header_key(headers, "x-forwarded-proto"):
        headers["X-Forwarded-Proto"] = request.url.scheme

    if orig_host and not _find_header_key(headers, "x-forwarded-host"):
        headers["X-Forwarded-Host"] = orig_host

    phase_timeouts = {
        "connect_timeout": connect_timeout,
        "read_timeout": read_timeout,
        "write_timeout": write_timeout,
        "pool_timeout": pool_timeout,
    }
    for name, value in (
        ("request_timeout", request_timeout),
        ("timeout", timeout),
        *phase_timeouts.items(),
    ):
        if value is not None and value <= 0:
            raise ValueError(f"{name} must be greater than 0 or None")

    # Deprecated legacy timeout: when provided, it overrides phase defaults.
    # Explicit phase-specific values take priority. None leaves phase timeouts unchanged.
    if timeout is not None:
        phase_timeouts = {
            name: (value if value != 60.0 else timeout)
            for name, value in phase_timeouts.items()
        }

    upstream_timeout = httpx.Timeout(
        connect=phase_timeouts["connect_timeout"],
        read=phase_timeouts["read_timeout"],
        write=phase_timeouts["write_timeout"],
        pool=phase_timeouts["pool_timeout"],
    )

    deadline = anyio.current_time() + request_timeout if request_timeout is not None else None

    client = None
    try:
        client = await get_httpx_client(request)
        is_global_client = True
    except Exception:
        # Fallback for testing or standalone usage
        client = httpx.AsyncClient()
        is_global_client = False

    try:
        # Prepare content
        content: Any
        if override_body is not None:
            if isinstance(override_body, (list, dict)):
                # Stringify the JSON and convert to binary
                content = json.dumps(override_body).encode()
                # If no content type is set, set to JSON
                headers.setdefault("content-type","application/json")
            elif isinstance(override_body, str):
                # Convert to binary if it's a string
                content = override_body.encode()
            else:
                content = override_body
        else:
            # Stream the request body to the target (efficient for large uploads)
            async def request_generator():
                async for chunk in request.stream():
                    yield chunk
            content = request_generator() if final_method in ("POST", "PUT", "PATCH", "DELETE") else None

        # Create the upstream request
        rp_req = client.build_request(
            method=final_method,
            url=url,
            headers=headers,
            content=content,
            timeout=upstream_timeout
        )

        # The deadline starts before sending the upstream request and remains
        # active while the response body is streamed to the downstream client.
        if deadline is None:
            rp_resp = await client.send(rp_req, stream=True)
        else:
            with anyio.fail_after(max(0, deadline - anyio.current_time())):
                rp_resp = await client.send(rp_req, stream=True)

        try:
            # Filter response headers while preserving multi-value headers (e.g., Set-Cookie)
            resp_excluded = (
                EXCLUDED_HEADERS
                | _extract_connection_headers(rp_resp.headers.get_list("connection"))
                | {"content-length"}
            )
            resp_headers_list: list[tuple[str, str]] = [
                (k, v)
                for k, v in rp_resp.headers.multi_items()
                if k.lower() not in resp_excluded
            ]

            cleaned_up = False

            async def cleanup():
                nonlocal cleaned_up
                if cleaned_up:
                    return
                cleaned_up = True
                try:
                    await rp_resp.aclose()
                finally:
                    if not is_global_client:
                        await client.aclose()

            async def response_stream():
                try:
                    if deadline is None:
                        async for chunk in rp_resp.aiter_raw():
                            yield chunk
                    else:
                        remaining = deadline - anyio.current_time()
                        with anyio.fail_after(max(0, remaining)):
                            async for chunk in rp_resp.aiter_raw():
                                yield chunk
                except (TimeoutError, httpx.TimeoutException):
                    logger.warning("Upstream response stream timed out")
                    raise
                except Exception:
                    logger.exception("Upstream response stream failed")
                    raise
                finally:
                    # BackgroundTask does not run when streaming raises, so
                    # cleanup must also happen in the iterator itself.
                    with anyio.CancelScope(shield=True):
                        await cleanup()

            streaming_response = StreamingResponse(
                response_stream(),
                status_code=rp_resp.status_code,
                background=BackgroundTask(cleanup),
            )
            for k, v in resp_headers_list:
                streaming_response.headers.append(k, v)
            # Prevents NGINX from buffering
            streaming_response.headers["X-Accel-Buffering"] = "no"
            return streaming_response
        except BaseException as e:
            # If we fail here, the ownership hasn't passed to StreamingResponse yet
            await rp_resp.aclose()
            raise e

    except BaseException as e:
        # Catch EVERY exception (including CancelledError) for local client cleanup
        if not is_global_client and client:
            await client.aclose()

        # Transform httpx errors into proper HTTP responses
        if isinstance(e, Exception):
            await handle_proxy_exception(e)

        raise e


async def proxy_pass_websocket(
    websocket: WebSocket,
    host: str,
    path: Optional[str] = None,
    subprotocols: Optional[list[str]] = None,
    forward_query: bool = True,
    additional_headers: Optional[dict] = None,
    override_headers: Optional[dict] = None,
    timeout: float = 10.0
):
    """
    Forwards incoming WebSocket connections to the target service.
    - host: The host itself (without ending slash)
    - path: The path with beggining slash (by default copies requests's path)
    - forward_query: If True, automatically appends the request's query string.
    - timeout: Time to wait for the connection handshake (open_timeout).
    """

    if path is None: path = websocket.url.path
    url = url_normalize_ws(host + path)

    if forward_query and websocket.url.query:
        url = f"{url}?{websocket.url.query}" if "?" not in url else f"{url}&{websocket.url.query}"

    # Ensure we use ws:// or wss://
    if url.startswith("http://"):
        url = url.replace("http://", "ws://", 1)
    elif url.startswith("https://"):
        url = url.replace("https://", "wss://", 1)

    # Resolve headers
    if override_headers is not None:
        headers = dict(override_headers)
    else:
        headers = dict(websocket.headers)

    if additional_headers:
        headers.update(additional_headers)

    # Use subprotocols from scope if not provided explicitly (omit empty list)
    supported_subprotocols = subprotocols or websocket.scope.get("subprotocols") or None

    # Strip hop-to-hop headers
    headers = {k: v for k, v in headers.items() if k.lower() not in WS_HANDSHAKE_HEADERS}

    try:
        # Determine the correct header parameter name for this version of websockets
        # Modern (12.0+): additional_headers, Legacy: extra_headers
        _params = inspect.signature(websockets.connect).parameters
        header_param = "additional_headers" if "additional_headers" in _params else "extra_headers"

        connect_kwargs: dict[str, Any] = {
            header_param: headers,
            "subprotocols": supported_subprotocols,
            "open_timeout": timeout
        }

        async with websockets.connect(url, **connect_kwargs) as target_ws:
            # Accept once we know the negotiated subprotocol
            await websocket.accept(subprotocol=target_ws.subprotocol)
            await _handle_ws_bidirectional(websocket, target_ws)

        # Graceful close
        if websocket.client_state == WebSocketState.CONNECTED:
            await websocket.close()

    except websockets.exceptions.InvalidStatus as e:
        status = e.response.status_code
        logger.error(f"WebSocket handshake rejected by upstream: {status}")
        raise WebSocketException(code=http_codes.WS_1008_POLICY_VIOLATION, reason=f"WebSocket handshake rejected by upstream: {status}"[:123])

    except BaseException as e:
        if not isinstance(e, asyncio.CancelledError):
            if websocket.client_state != WebSocketState.CONNECTED: # Roughly checking if handshake finished
                logger.error(f"WebSocket Connection Error: {e}")
                raise WebSocketException(code=http_codes.WS_1011_INTERNAL_ERROR, reason=f"Bad Gateway: {e}"[:123])
            else:
                logger.error(f"WebSocket Proxy Error: {e}")
                raise WebSocketException(code=http_codes.WS_1008_POLICY_VIOLATION, reason=f"WebSocket Proxy Error: {e}"[:123]) # max 123 byte
        else:
            if websocket.client_state == WebSocketState.CONNECTED:
                try:
                    await websocket.close(code=http_codes.WS_1012_SERVICE_RESTART)
                except Exception:
                    pass
            raise e


async def _handle_ws_bidirectional(websocket: WebSocket, target_ws):
    """Internal helper to manage bidirectional WS traffic with clean cancellation."""
    async def client_to_target():
        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.receive":
                    if "text" in message:
                        await target_ws.send(message["text"])
                    elif "bytes" in message:
                        await target_ws.send(message["bytes"])
                elif message["type"] == "websocket.disconnect":
                    break
        # Exit the loop on error or in cancellation
        except asyncio.CancelledError: pass  # Just cancelled, no error
        except Exception as e:
            # Log on Debug level
            logger.debug(f"WS relay (client→target) ended: {e}")


    async def target_to_client():
        try:
            while True:
                message = await target_ws.recv()
                if isinstance(message, str):
                    await websocket.send_text(message)
                else:
                    await websocket.send_bytes(message)
        except (asyncio.CancelledError, websockets.ConnectionClosed): pass # cancelled or close -> no error
        except Exception as e:
            # Log on Debug Level
            logger.debug(f"WS relay (target→client) ended: {e}")

    # Wrap in tasks for cancellation
    tasks = [
        asyncio.create_task(client_to_target()),
        asyncio.create_task(target_to_client())
    ]

    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        # Ensure all tasks are gathered and exceptions (including CancelledError) are handled
        await asyncio.gather(*tasks, return_exceptions=True)
