import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel


class ReviewerClaims(BaseModel):
    sub: str
    role: Literal["admin", "reviewer", "operator"] = "reviewer"
    iat: int
    exp: int
    jti: str = ""
    kid: str = "default"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


class ReviewerTokenManager:
    """Zero-dependency HMAC-SHA256 signed reviewer tokens (`btk.<payload_b64>.<sig_b64>`)."""

    PREFIX = "btk."

    def __init__(
        self,
        signing_secret: str,
        *,
        key_id: str = "default",
        previous_secrets: list[str] | None = None,
    ) -> None:
        if not signing_secret:
            raise ValueError("signing_secret must be non-empty.")
        self.signing_secret = signing_secret
        self.key_id = key_id
        self.previous_secrets: list[str] = [s for s in (previous_secrets or []) if s]

    @staticmethod
    def _sign_with_secret(secret: str, payload_b64: str) -> str:
        try:
            payload_ascii = payload_b64.encode("ascii")
        except UnicodeEncodeError as exc:
            raise PermissionError("Malformed signed reviewer token.") from exc
        digest = hmac.new(
            secret.encode("utf-8"),
            payload_ascii,
            hashlib.sha256,
        ).digest()
        return _b64url_encode(digest)

    def _sign(self, payload_b64: str) -> str:
        return self._sign_with_secret(self.signing_secret, payload_b64)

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
        claims = ReviewerClaims(
            sub=sub,
            role=role,
            iat=now,
            exp=now + max(1, int(ttl_seconds)),
            jti=f"jti-{secrets.token_hex(16)}",
            kid=self.key_id,
        )
        payload_bytes = json.dumps(
            claims.model_dump(), separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        payload_b64 = _b64url_encode(payload_bytes)
        sig_b64 = self._sign(payload_b64)
        return f"{self.PREFIX}{payload_b64}.{sig_b64}"

    def verify_token(
        self,
        token: str,
        now_ts: int | None = None,
        *,
        revoked_check: Callable[[str], bool] | None = None,
    ) -> ReviewerClaims:
        if not token.startswith(self.PREFIX):
            raise PermissionError("Token does not have expected btk. prefix.")
        body = token[len(self.PREFIX) :]
        parts = body.split(".")
        if len(parts) != 2:
            raise PermissionError("Malformed signed reviewer token.")
        payload_b64, supplied_sig = parts
        candidate_secrets = [self.signing_secret, *self.previous_secrets]
        # Evaluate all candidate secrets without short-circuiting to avoid timing leakage
        matched = False
        for sec in candidate_secrets:
            if hmac.compare_digest(supplied_sig, self._sign_with_secret(sec, payload_b64)):
                matched = True
        if not matched:
            raise PermissionError("Invalid reviewer token signature.")

        try:
            payload_raw = _b64url_decode(payload_b64)
            claims = ReviewerClaims(**json.loads(payload_raw.decode("utf-8")))
        except Exception as exc:
            raise PermissionError(f"Invalid reviewer token payload: {exc}") from exc

        if not claims.sub.strip():
            raise PermissionError("Reviewer token has empty subject claim.")

        current_ts = int(time.time()) if now_ts is None else int(now_ts)
        if claims.iat > current_ts + 60 or claims.iat > claims.exp:
            raise PermissionError("Reviewer token has invalid iat claim.")
        if claims.exp <= current_ts:
            raise PermissionError("Reviewer token has expired.")
        if revoked_check is not None:
            if not claims.jti.strip():
                raise PermissionError("Reviewer token is missing required jti claim.")
            if revoked_check(claims.jti.strip()):
                raise PermissionError("Reviewer token has been revoked.")
        return claims
