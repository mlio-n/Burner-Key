"""Offline Ed25519 license verification for Open-Core plans (zero phone-home).

Community edition features remain completely unlocked regardless of license state.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from config import Settings, get_settings

LICENSE_PREFIX = "brk_lic_"
VALID_PLANS = frozenset({"community", "team", "enterprise"})
PLAN_DEFAULT_FEATURES: dict[str, tuple[str, ...]] = {
    "community": (),
    "team": ("audit_log",),
    "enterprise": ("rbac", "sso", "audit_log"),
}

# Placeholder offline verification public key (replace with vendor public key at release time).
# Can be overridden via BURNER_LICENSE_PUBLIC_KEY in environment configuration.
DEFAULT_PUBLIC_KEY_B64 = "U4rQrQpOrzrQfSCpIMejLmHiZOcfAfDaAAJwZPJrON4"


@dataclass(frozen=True)
class LicenseInfo:
    """Resolved plan and feature entitlements for the running instance."""

    plan: str
    valid: bool
    org: str | None = None
    expires_at: str | None = None
    features: tuple[str, ...] = ()
    reason: str | None = None

    def has_feature(self, feature: str) -> bool:
        """Return True if an optional enterprise feature is entitled."""
        return feature in self.features


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(encoded: str) -> bytes:
    cleaned = encoded.strip()
    padding = "=" * (-len(cleaned) % 4)
    return base64.urlsafe_b64decode(cleaned + padding)


def _decode_public_key(public_key_b64: str) -> Ed25519PublicKey:
    raw = _b64url_decode(public_key_b64)
    if len(raw) != 32:
        raise ValueError("Ed25519 public key must be 32 bytes.")
    return Ed25519PublicKey.from_public_bytes(raw)


def sign_license(payload: dict[str, Any], private_key: Ed25519PrivateKey) -> str:
    """Sign a license payload dict with an Ed25519 private key (offline tooling / tests)."""
    plan = str(payload.get("plan") or "community").strip().lower()
    if plan not in VALID_PLANS:
        raise ValueError(f"Unsupported license plan: {plan!r}")
    normalized = dict(payload)
    normalized["plan"] = plan
    payload_bytes = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    signature = private_key.sign(payload_bytes)
    return f"{LICENSE_PREFIX}{_b64url_encode(payload_bytes)}.{_b64url_encode(signature)}"


def verify_license(
    license_key: str | None,
    *,
    public_key_bytes: bytes | None = None,
    public_key_b64: str | None = None,
    now: datetime | None = None,
) -> LicenseInfo:
    """Verify an offline Ed25519 license key; degrades safely to 'community'."""
    cleaned = (license_key or "").strip()
    if not cleaned:
        return LicenseInfo(plan="community", valid=True, reason="no_license")

    if not cleaned.startswith(LICENSE_PREFIX):
        return LicenseInfo(plan="community", valid=False, reason="invalid_format")

    body = cleaned[len(LICENSE_PREFIX) :]
    parts = body.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return LicenseInfo(plan="community", valid=False, reason="invalid_format")

    try:
        payload_bytes = _b64url_decode(parts[0])
        signature = _b64url_decode(parts[1])
    except (ValueError, TypeError):
        return LicenseInfo(plan="community", valid=False, reason="invalid_format")

    try:
        if public_key_bytes is not None:
            public_key = Ed25519PublicKey.from_public_bytes(public_key_bytes)
        else:
            key_str = (public_key_b64 or DEFAULT_PUBLIC_KEY_B64).strip()
            public_key = _decode_public_key(key_str)
    except (ValueError, TypeError):
        return LicenseInfo(plan="community", valid=False, reason="invalid_public_key")

    try:
        public_key.verify(signature, payload_bytes)
    except InvalidSignature:
        return LicenseInfo(plan="community", valid=False, reason="invalid_signature")

    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return LicenseInfo(plan="community", valid=False, reason="invalid_format")

    if not isinstance(payload, dict):
        return LicenseInfo(plan="community", valid=False, reason="invalid_format")

    plan = str(payload.get("plan") or "").strip().lower()
    if plan not in VALID_PLANS:
        return LicenseInfo(plan="community", valid=False, reason="invalid_plan")

    raw_expires = payload.get("expires_at")
    expires_str: str | None = None
    if raw_expires is not None and str(raw_expires).strip():
        expires_str = str(raw_expires).strip()
        try:
            expires_dt = datetime.fromisoformat(expires_str.replace("Z", "+00:00"))  # noqa: FURB162
        except ValueError:
            return LicenseInfo(plan="community", valid=False, reason="invalid_format")
        if expires_dt.tzinfo is None:
            expires_dt = expires_dt.replace(tzinfo=timezone.utc)  # noqa: UP017
        current = now or datetime.now(timezone.utc)  # noqa: UP017
        if current >= expires_dt:
            return LicenseInfo(plan="community", valid=False, reason="expired")

    org_raw = payload.get("org")
    org = str(org_raw).strip() if org_raw is not None and str(org_raw).strip() else None

    raw_features = payload.get("features")
    extra_features: list[str] = []
    if isinstance(raw_features, list):
        extra_features = [str(f).strip() for f in raw_features if str(f).strip()]

    merged_features = tuple(sorted(set(PLAN_DEFAULT_FEATURES[plan]) | set(extra_features)))
    return LicenseInfo(
        plan=plan,
        valid=True,
        org=org,
        expires_at=expires_str,
        features=merged_features,
    )


def get_active_license(settings: Settings | None = None) -> LicenseInfo:
    """Resolve active LicenseInfo from Settings without network calls."""
    resolved = settings or get_settings()
    return verify_license(
        resolved.license_key,
        public_key_b64=resolved.license_public_key or None,
    )
