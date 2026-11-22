import base64
import hashlib
import hmac
import json
import time
from typing import Literal

from pydantic import BaseModel


class ReviewerClaims(BaseModel):
    sub: str
    role: Literal["admin", "reviewer", "operator"] = "reviewer"
    iat: int
    exp: int


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


class ReviewerTokenManager:
    """Zero-dependency HMAC-SHA256 signed reviewer tokens (`btk.<payload_b64>.<sig_b64>`)."""

    PREFIX = "btk."

    def __init__(self, signing_secret: str) -> None:
        if not signing_secret:
            raise ValueError("signing_secret must be non-empty.")
        self.signing_secret = signing_secret

    def _sign(self, payload_b64: str) -> str:
        digest = hmac.new(
            self.signing_secret.encode("utf-8"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        return _b64url_encode(digest)

    def issue_token(
        self,
        reviewer_identity: str,
        role: Literal["admin", "reviewer", "operator"] = "reviewer",
        ttl_seconds: int = 86400,
    ) -> str:
        sub = reviewer_identity.strip()
        if not sub:
            raise ValueError("reviewer_identity must be non-empty.")
        now = int(time.time())
        claims = ReviewerClaims(sub=sub, role=role, iat=now, exp=now + max(1, int(ttl_seconds)))
        payload_bytes = json.dumps(
            claims.model_dump(), separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        payload_b64 = _b64url_encode(payload_bytes)
        sig_b64 = self._sign(payload_b64)
        return f"{self.PREFIX}{payload_b64}.{sig_b64}"

    def verify_token(self, token: str, now_ts: int | None = None) -> ReviewerClaims:
        if not token.startswith(self.PREFIX):
            raise PermissionError("Token does not have expected btk. prefix.")
        body = token[len(self.PREFIX) :]
        parts = body.split(".")
        if len(parts) != 2:
            raise PermissionError("Malformed signed reviewer token.")
        payload_b64, supplied_sig = parts
        expected_sig = self._sign(payload_b64)
        if not hmac.compare_digest(supplied_sig, expected_sig):
            raise PermissionError("Invalid reviewer token signature.")

        try:
            payload_raw = _b64url_decode(payload_b64)
            claims = ReviewerClaims(**json.loads(payload_raw.decode("utf-8")))
        except Exception as exc:
            raise PermissionError(f"Invalid reviewer token payload: {exc}") from exc

        current_ts = int(time.time()) if now_ts is None else int(now_ts)
        if claims.exp <= current_ts:
            raise PermissionError("Reviewer token has expired.")
        return claims
