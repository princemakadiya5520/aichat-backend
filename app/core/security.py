import base64
import hashlib
import hmac
import secrets
import time
from urllib.parse import urlparse


API_KEY_PREFIX_LENGTH = 12  # e.g. "sk_live_a1b2"


def generate_api_key(prefix_tag: str = "live") -> tuple[str, str]:
    """Generate a raw API key and its indexed lookup prefix.

    Returns (raw_key, key_prefix). Store only the hash of raw_key in DB.
    """
    public_part = secrets.token_hex(6)  # 12 hex chars
    secret_part = secrets.token_urlsafe(32)
    raw_key = f"sk_{prefix_tag}_{public_part}_{secret_part}"
    key_prefix = raw_key[:API_KEY_PREFIX_LENGTH + len(prefix_tag) + 4]
    return raw_key, key_prefix


def hash_api_key(raw_key: str, pepper: str) -> str:
    """Compute a keyed HMAC-SHA256 digest using server-side pepper."""
    return hmac.new(
        pepper.encode("utf-8"),
        raw_key.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_api_key(raw_key: str, expected_hash: str, pepper: str) -> bool:
    """Constant-time verification of a raw API key against its stored hash."""
    computed = hash_api_key(raw_key, pepper)
    return hmac.compare_digest(computed, expected_hash)


def extract_key_prefix(raw_key: str) -> str:
    """Extract the indexed lookup prefix from a raw API key."""
    parts = raw_key.split("_", 3)
    if len(parts) >= 3 and parts[0] == "sk":
        return f"{parts[0]}_{parts[1]}_{parts[2]}"
    return raw_key[:API_KEY_PREFIX_LENGTH]


def normalize_origin(origin: str) -> str | None:
    """Normalize an Origin or Referer URL to 'scheme://hostname[:port]' lowercase."""
    raw = origin.strip()
    if not raw:
        return None
    if raw == "*":
        return "*"
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    if not parsed.scheme or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    scheme = parsed.scheme.lower()
    if parsed.port and not (
        (scheme == "https" and parsed.port == 443)
        or (scheme == "http" and parsed.port == 80)
    ):
        return f"{scheme}://{host}:{parsed.port}"
    return f"{scheme}://{host}"


def is_origin_allowed(
    origin_header: str | None,
    allowed_origins: list[str],
    allow_missing: bool = False,
) -> bool:
    """Validate an embed widget Origin/Referer header against tenant allowlist.

    Supports exact origins (https://app.example.com) and wildcard subdomains
    (https://*.example.com). Fails closed if the allowlist is empty.
    """
    if not origin_header:
        return allow_missing

    if not allowed_origins:
        return False

    normalized = normalize_origin(origin_header)
    if not normalized:
        return False

    parsed_req = urlparse(normalized)
    req_scheme = parsed_req.scheme
    req_host = (parsed_req.hostname or "").lower()
    req_port = parsed_req.port

    for entry in allowed_origins:
        entry_clean = entry.strip().lower()
        if not entry_clean:
            continue
        if entry_clean == "*":
            return True

        # Wildcard subdomain pattern: https://*.example.com
        if "://*." in entry_clean:
            p_scheme, rest = entry_clean.split("://*.", 1)
            base_host, _, port_str = rest.partition(":")
            base_host = base_host.rstrip("/")
            if req_scheme != p_scheme:
                continue
            if port_str and str(req_port or "") != port_str:
                continue
            if req_host == base_host or req_host.endswith(f".{base_host}"):
                return True
            continue

        normalized_entry = normalize_origin(entry_clean)
        if normalized_entry and hmac.compare_digest(normalized, normalized_entry):
            return True

    return False


def compute_webhook_signature(
    payload_bytes: bytes,
    secret: str,
    timestamp: str | None = None,
) -> str:
    """Compute HMAC-SHA256 webhook signature over raw body (and optional timestamp)."""
    signed_payload = (
        f"{timestamp}.".encode("utf-8") + payload_bytes
        if timestamp is not None
        else payload_bytes
    )
    return hmac.new(
        secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()


_PLACEHOLDER_SECRETS = frozenset(
    {
        "",
        "replace-with-webhook-hmac-sha256-secret",
        "replace-with-strong-admin-api-key",
        "replace-with-64-char-random-hex-pepper",
        "changeme",
    }
)


def verify_webhook_signature(
    payload_bytes: bytes,
    signature_header: str | None,
    secret: str,
    timestamp_header: str | None = None,
    max_skew_seconds: int = 300,
) -> bool:
    """Verify HMAC-SHA256 webhook signature with optional replay timestamp check.

    Accepts either raw hex digest or 'sha256=<hex>'. Fails closed on empty or
    placeholder secrets.
    """
    cleaned_secret = (secret or "").strip()
    if not signature_header or cleaned_secret in _PLACEHOLDER_SECRETS:
        return False

    provided = signature_header.strip()
    if provided.lower().startswith("sha256="):
        provided = provided[7:].strip()

    if timestamp_header is not None:
        try:
            ts_int = int(timestamp_header.strip())
        except ValueError:
            return False
        if abs(time.time() - ts_int) > max_skew_seconds:
            return False
        expected = compute_webhook_signature(payload_bytes, cleaned_secret, timestamp_header.strip())
        return hmac.compare_digest(provided.lower(), expected.lower())

    expected = compute_webhook_signature(payload_bytes, cleaned_secret)
    return hmac.compare_digest(provided.lower(), expected.lower())


def _decode_standard_webhook_secret(secret: str) -> bytes | None:
    cleaned = (secret or "").strip()
    if cleaned in _PLACEHOLDER_SECRETS:
        return None
    if cleaned.startswith("whsec_"):
        raw_b64 = cleaned[6:]
        try:
            return base64.b64decode(raw_b64, validate=True)
        except Exception:
            return None
    return cleaned.encode("utf-8")


def compute_standard_webhook_signature(
    payload_bytes: bytes,
    secret: str,
    webhook_id: str,
    webhook_timestamp: str,
) -> str:
    """Compute Standard Webhooks (Dodo Payments / Svix) v1 HMAC-SHA256 signature."""
    key = _decode_standard_webhook_secret(secret)
    if not key:
        raise ValueError("Invalid or placeholder webhook secret.")
    signed = f"{webhook_id}.{webhook_timestamp}.".encode("utf-8") + payload_bytes
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    return f"v1,{base64.b64encode(digest).decode('ascii')}"


def verify_standard_webhook_signature(
    payload_bytes: bytes,
    secret: str,
    webhook_id: str | None,
    webhook_timestamp: str | None,
    signature_header: str | None,
    max_skew_seconds: int = 300,
) -> bool:
    """Verify Standard Webhooks headers (`webhook-id`, `webhook-timestamp`, `webhook-signature`).

    Supports space-separated rotated signatures (e.g. `v1,<old> v1,<new>`) and enforces
    timestamp replay protection with constant-time comparison.
    """
    if not webhook_id or not webhook_timestamp or not signature_header:
        return False
    key = _decode_standard_webhook_secret(secret)
    if not key:
        return False
    try:
        ts_int = int(webhook_timestamp.strip())
    except ValueError:
        return False
    if abs(time.time() - ts_int) > max_skew_seconds:
        return False

    signed = f"{webhook_id.strip()}.{webhook_timestamp.strip()}.".encode("utf-8") + payload_bytes
    expected_b64 = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode("ascii")

    for part in signature_header.strip().split():
        version, sep, sig_value = part.partition(",")
        if sep == "," and version == "v1" and hmac.compare_digest(sig_value.strip(), expected_b64):
            return True
    return False
