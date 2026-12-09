import asyncio
import time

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


async def _read_line_with_deadline(
    reader: asyncio.StreamReader,
    deadline: float,
    *,
    overrun_status: int,
    overrun_message: str,
) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise HttpRequestLimitError(408, "Request header timeout")
    try:
        return await asyncio.wait_for(reader.readline(), timeout=remaining)
    except TimeoutError as exc:
        raise HttpRequestLimitError(408, "Request header timeout") from exc
    except ValueError as exc:
        raise HttpRequestLimitError(overrun_status, overrun_message) from exc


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
    """Reads an HTTP/1.1 request with strict cumulative timeout, header, and body bounds."""
    header_deadline = time.monotonic() + max(0.01, float(header_timeout_seconds))
    req_line = await _read_line_with_deadline(
        reader,
        header_deadline,
        overrun_status=414,
        overrun_message="Request line exceeds maximum length",
    )

    if not req_line:
        return None
    if len(req_line) > max_request_line_bytes:
        raise HttpRequestLimitError(414, "Request line exceeds maximum length")

    parts = req_line.decode("latin-1").rstrip("\r\n").split(" ")
    if len(parts) != 3:
        raise HttpRequestLimitError(400, "Malformed HTTP request line")
    method, raw_target, http_version = parts
    if not method.isascii() or not method.isalpha():
        raise HttpRequestLimitError(400, "Malformed HTTP method")
    method = method.upper()
    if http_version not in ("HTTP/1.0", "HTTP/1.1"):
        raise HttpRequestLimitError(400, "Unsupported or malformed HTTP version")

    headers: dict[str, str] = {}
    header_count = 0
    while True:
        line = await _read_line_with_deadline(
            reader,
            header_deadline,
            overrun_status=431,
            overrun_message="HTTP header line exceeds maximum length",
        )
        if not line or line in (b"\r\n", b"\n"):
            break
        header_count += 1
        if header_count > max_header_count:
            raise HttpRequestLimitError(431, "Too many HTTP headers")
        if len(line) > max_header_line_bytes:
            raise HttpRequestLimitError(431, "HTTP header line exceeds maximum length")
        decoded = line.decode("latin-1").rstrip("\r\n")
        if not decoded or decoded[0] in (" ", "\t") or ":" not in decoded:
            raise HttpRequestLimitError(400, "Malformed HTTP header line")
        k, v = decoded.split(":", 1)
        if k != k.strip() or any(ch.isspace() for ch in k):
            raise HttpRequestLimitError(400, "Whitespace in HTTP header field name")
        key = k.lower()
        val = v.strip()
        if not key:
            raise HttpRequestLimitError(400, "Empty HTTP header name")
        if key == "content-length" and "content-length" in headers:
            raise HttpRequestLimitError(400, "Duplicate Content-Length header")
        if key == "transfer-encoding" and "transfer-encoding" in headers:
            raise HttpRequestLimitError(400, "Duplicate Transfer-Encoding header")
        if key == "host" and "host" in headers:
            raise HttpRequestLimitError(400, "Duplicate Host header")
        if key == "cookie" and "cookie" in headers:
            headers[key] = f"{headers[key]}; {val}"
        else:
            headers[key] = val

    if "transfer-encoding" in headers:
        if "content-length" in headers:
            raise HttpRequestLimitError(
                400, "Conflicting Transfer-Encoding and Content-Length headers"
            )
        transfer_encoding = headers["transfer-encoding"].strip().lower()
        if transfer_encoding and transfer_encoding != "identity":
            raise HttpRequestLimitError(
                501, "Transfer-Encoding is not supported; supply Content-Length"
            )

    raw_len = headers.get("content-length", "0").strip() or "0"
    if not raw_len.isascii() or not raw_len.isdigit():
        raise HttpRequestLimitError(400, "Invalid Content-Length header")
    content_length = int(raw_len)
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
