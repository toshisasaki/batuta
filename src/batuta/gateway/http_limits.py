import asyncio

DEFAULT_HEADER_TIMEOUT_SECONDS: float = 15.0
DEFAULT_BODY_TIMEOUT_SECONDS: float = 30.0
DEFAULT_MAX_REQUEST_LINE_BYTES: int = 8192
DEFAULT_MAX_HEADER_COUNT: int = 64
DEFAULT_MAX_HEADER_LINE_BYTES: int = 8192
DEFAULT_MAX_BODY_BYTES: int = 10 * 1024 * 1024  # 10 MiB


class HttpRequestLimitError(Exception):
    """Raised when an inbound HTTP/1.1 request violates size, header, or timeout guards."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(message)


async def read_bounded_http_request(
    reader: asyncio.StreamReader,
    *,
    header_timeout_seconds: float = DEFAULT_HEADER_TIMEOUT_SECONDS,
    body_timeout_seconds: float = DEFAULT_BODY_TIMEOUT_SECONDS,
    max_request_line_bytes: int = DEFAULT_MAX_REQUEST_LINE_BYTES,
    max_header_count: int = DEFAULT_MAX_HEADER_COUNT,
    max_header_line_bytes: int = DEFAULT_MAX_HEADER_LINE_BYTES,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
) -> tuple[str, str, dict[str, str], bytes] | None:
    """Reads an HTTP/1.1 request with strict timeout, header count/size, and body caps."""
    try:
        req_line = await asyncio.wait_for(reader.readline(), timeout=header_timeout_seconds)
    except TimeoutError as exc:
        raise HttpRequestLimitError(408, "Request header timeout") from exc

    if not req_line:
        return None
    if len(req_line) > max_request_line_bytes:
        raise HttpRequestLimitError(414, "Request line exceeds maximum length")

    parts = req_line.decode("latin-1").strip().split(" ")
    if len(parts) < 2:
        raise HttpRequestLimitError(400, "Malformed HTTP request line")
    method = parts[0].upper()
    raw_target = parts[1]

    headers: dict[str, str] = {}
    header_count = 0
    while True:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=header_timeout_seconds)
        except TimeoutError as exc:
            raise HttpRequestLimitError(408, "Request header timeout") from exc
        if not line or line in (b"\r\n", b"\n"):
            break
        header_count += 1
        if header_count > max_header_count:
            raise HttpRequestLimitError(431, "Too many HTTP headers")
        if len(line) > max_header_line_bytes:
            raise HttpRequestLimitError(431, "HTTP header line exceeds maximum length")
        decoded = line.decode("latin-1").strip()
        if ":" in decoded:
            k, v = decoded.split(":", 1)
            headers[k.strip().lower()] = v.strip()

    raw_len = headers.get("content-length", "0").strip() or "0"
    try:
        content_length = int(raw_len)
    except ValueError as exc:
        raise HttpRequestLimitError(400, "Invalid Content-Length header") from exc
    if content_length < 0:
        raise HttpRequestLimitError(400, "Negative Content-Length header")
    if content_length > max_body_bytes:
        raise HttpRequestLimitError(
            413, f"Request body exceeds maximum allowed size ({max_body_bytes} bytes)"
        )

    if content_length > 0:
        try:
            body_bytes = await asyncio.wait_for(
                reader.readexactly(content_length), timeout=body_timeout_seconds
            )
        except TimeoutError as exc:
            raise HttpRequestLimitError(408, "Request body timeout") from exc
        except asyncio.IncompleteReadError as exc:
            raise HttpRequestLimitError(400, "Incomplete HTTP request body") from exc
    else:
        body_bytes = b""

    return method, raw_target, headers, body_bytes
