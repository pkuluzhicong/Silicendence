"""OpenRouter Organization Management Key per-Traveler child-key lifecycle and tax-multiplier accounting.

OpenRouter Management Keys (`OPENROUTER_WAYSTATION_MANAGEMENT_KEY`) are scoped strictly to `/keys`
management endpoints and cannot directly call `/completions` or `/chat/completions`. This module
provisions, syncs pre-tax credit limits (`total_topped_up / cost_multiplier`), and freezes per-Traveler
child keys on homecoming while ensuring zero raw API key material ever leaks outside `0o600` SQLite.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
import json
import math
import re
from typing import Any
from urllib.parse import quote

import httpx

from waystation.ledger import NANO_USD_PER_USD, WaystationError

DEFAULT_OPENROUTER_MGMT_KEY_ENV = "OPENROUTER_WAYSTATION_MANAGEMENT_KEY"
MIN_COST_MULTIPLIER = 1.0
MAX_COST_MULTIPLIER = 5.0

_DEC_NANO_PER_USD = Decimal(NANO_USD_PER_USD)
_DEC_OPENROUTER_LIMIT_QUANTUM = Decimal("0.000001")

# OpenRouter /keys tag charset constraints:
# - key:   1-32 chars in [A-Za-z0-9 _./-]
# - value: 1-64 chars in [A-Za-z0-9 _./:-] (strictly NO '@')
_OPENROUTER_TAG_KEY_ALLOWED_RE = re.compile(r"^[A-Za-z0-9 _./-]{1,32}$")
_OPENROUTER_TAG_VAL_ALLOWED_RE = re.compile(r"^[A-Za-z0-9 _./:-]{1,64}$")
_OPENROUTER_TAG_VAL_DISALLOWED_RE = re.compile(r"[^A-Za-z0-9 _./:-]+")


class OpenRouterOrgError(WaystationError):
    """Raised when an OpenRouter `/keys` management API request fails."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class OpenRouterChildKeyProvisioned:
    """Result of `POST {openrouter_base_url}/keys` (`child_api_key` hidden from `repr`)."""

    key_hash: str
    child_api_key: str = field(repr=False)
    key_label: str
    limit_usd: float


def scrub_openrouter_secrets(text: str, secrets: Sequence[str]) -> str:
    """Redact any non-empty management or child API key substring from logs/errors."""
    out = str(text or "")
    unique_secrets = sorted({str(s) for s in secrets if s and str(s)}, key=len, reverse=True)
    for sec in unique_secrets:
        if sec in out:
            out = out.replace(sec, "[REDACTED]")
    return out


def mask_openrouter_key_label(raw_key: str) -> str:
    """Produce a non-reversible masked display label (e.g. `sk-or-v1-abc...123`) from a child API key."""
    cleaned = str(raw_key or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return "***"
    if len(cleaned) <= 18:
        return f"{cleaned[:4]}...{cleaned[-2:]}"
    return f"{cleaned[:12]}...{cleaned[-3:]}"


def validate_cost_multiplier(raw_multiplier: float | int | str | Decimal) -> float:
    """Validate `1.0 <= cost_multiplier <= 5.0`."""
    if isinstance(raw_multiplier, bool):
        raise ValueError(f"cost_multiplier cannot be boolean (got {raw_multiplier!r})")
    try:
        dec = raw_multiplier if isinstance(raw_multiplier, Decimal) else Decimal(str(raw_multiplier))
        val = float(dec)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid cost_multiplier {raw_multiplier!r}: {exc}") from exc
    if not math.isfinite(val) or dec < Decimal("1.0") or dec > Decimal("5.0"):
        raise ValueError(
            f"Waystation cost_multiplier must satisfy {MIN_COST_MULTIPLIER:.1f} <= cost_multiplier <= "
            f"{MAX_COST_MULTIPLIER:.1f} (got {raw_multiplier!r})."
        )
    return val


def compute_billed_cost_nano_usd(
    upstream_cost_nano_usd: int,
    cost_multiplier: float | str | Decimal = 1.0,
) -> int:
    """Convert pre-tax `upstream_cost_nano_usd` into tax-inclusive billed `nano_usd` via `ROUND_HALF_UP`."""
    clean_upstream = max(0, int(upstream_cost_nano_usd))
    dec_mult = cost_multiplier if isinstance(cost_multiplier, Decimal) else Decimal(str(cost_multiplier))
    billed = (Decimal(clean_upstream) * dec_mult).to_integral_value(rounding=ROUND_HALF_UP)
    return max(0, int(billed))


def compute_openrouter_pretax_limit_usd(
    total_topped_up_nano_usd: int,
    cost_multiplier: float | str | Decimal = 1.0,
) -> float:
    """Compute cumulative pre-tax OpenRouter child-key USD credit limit (`0.0` or `>= 0.000001`, `ROUND_DOWN`)."""
    clean_topped = max(0, int(total_topped_up_nano_usd))
    if clean_topped <= 0:
        return 0.0
    dec_mult = cost_multiplier if isinstance(cost_multiplier, Decimal) else Decimal(str(cost_multiplier))
    if dec_mult <= 0:
        raise ValueError(f"cost_multiplier must be positive (got {cost_multiplier!r})")
    quantized = (
        Decimal(clean_topped) / _DEC_NANO_PER_USD / dec_mult
    ).quantize(_DEC_OPENROUTER_LIMIT_QUANTUM, rounding=ROUND_DOWN)
    if quantized < _DEC_OPENROUTER_LIMIT_QUANTUM:
        return 0.0
    return float(quantized)


def build_openrouter_child_key_name(traveler_id: str, traveler_email: str = "") -> str:
    """Format child-key display name (`<= 256` chars): `silicendence:<id> <<email>>` or `silicendence:<id>`."""
    clean_tid = str(traveler_id or "").strip()
    clean_email = str(traveler_email or "").strip()
    if clean_email:
        name = f"silicendence:{clean_tid} <{clean_email}>"
    else:
        name = f"silicendence:{clean_tid}"
    return name[:256]


def build_openrouter_child_key_tags(traveler_id: str, traveler_email: str = "") -> list[dict[str, str]]:
    """Build OpenRouter-compliant `/keys` attribution tags (`@` replaced with `_at_`, illegal chars stripped)."""
    clean_tid = str(traveler_id or "").strip()
    safe_tid = _OPENROUTER_TAG_VAL_DISALLOWED_RE.sub("", clean_tid).strip()[:64] or "unknown"
    tags: list[dict[str, str]] = [
        {"key": "project", "value": "silicendence"},
        {"key": "traveler_id", "value": safe_tid},
    ]
    clean_email = str(traveler_email or "").strip()
    if clean_email:
        replaced_email = clean_email.replace("@", "_at_")
        safe_email = _OPENROUTER_TAG_VAL_DISALLOWED_RE.sub("", replaced_email).strip()[:64]
        if safe_email:
            tags.append({"key": "email", "value": safe_email})

    for tag in tags:
        if not _OPENROUTER_TAG_KEY_ALLOWED_RE.match(tag["key"]):
            raise ValueError(f"Invalid OpenRouter tag key: {tag['key']!r}")
        if "@" in tag["value"] or not _OPENROUTER_TAG_VAL_ALLOWED_RE.match(tag["value"]):
            raise ValueError(f"Invalid OpenRouter tag value: {tag['value']!r}")
    return tags


async def create_openrouter_child_key(
    *,
    base_url: str,
    management_key: str,
    traveler_id: str,
    traveler_email: str = "",
    limit_usd: float,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = 20.0,
) -> OpenRouterChildKeyProvisioned:
    """Call `POST {base_url}/keys` with the Organization Management Key to mint a per-Traveler child key."""
    mgmt = str(management_key or "").strip()
    if not mgmt:
        raise OpenRouterOrgError("OpenRouter Management Key is empty.")

    url = f"{str(base_url).rstrip('/')}/keys"
    payload: dict[str, Any] = {
        "name": build_openrouter_child_key_name(traveler_id, traveler_email),
        "limit": float(limit_usd),
        "limit_reset": None,
        "include_byok_in_limit": True,
        "tags": build_openrouter_child_key_tags(traveler_id, traveler_email),
    }
    headers = {
        "Authorization": f"Bearer {mgmt}",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if (
                resp.status_code == 400
                and "tag" in resp.text.lower()
                and len(payload.get("tags") or []) > 1
            ):
                fallback_payload = dict(payload)
                fallback_payload["tags"] = [{"key": "project", "value": "silicendence"}]
                resp = await client.post(url, headers=headers, json=fallback_payload)
    except httpx.HTTPError as exc:
        raise OpenRouterOrgError(
            scrub_openrouter_secrets(f"OpenRouter POST /keys transport error: {exc}", (mgmt,))
        ) from exc

    if resp.status_code >= 400:
        safe_body = scrub_openrouter_secrets(resp.text[:800], (mgmt,))
        raise OpenRouterOrgError(
            f"OpenRouter POST /keys failed with HTTP {resp.status_code}: {safe_body}",
            status_code=resp.status_code,
        )

    try:
        raw_obj = resp.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise OpenRouterOrgError("OpenRouter POST /keys returned malformed JSON.") from exc

    if not isinstance(raw_obj, dict):
        raise OpenRouterOrgError("OpenRouter POST /keys returned non-object JSON.")

    raw_child_key = str(raw_obj.get("key") or "").strip()
    data_obj = raw_obj.get("data") if isinstance(raw_obj.get("data"), dict) else {}
    key_hash = str(data_obj.get("hash") or raw_obj.get("hash") or "").strip()
    if not raw_child_key or not key_hash:
        raise OpenRouterOrgError(
            "OpenRouter POST /keys response missing required 'key' or 'data.hash' fields."
        )

    return OpenRouterChildKeyProvisioned(
        key_hash=key_hash,
        child_api_key=raw_child_key,
        key_label=mask_openrouter_key_label(raw_child_key),
        limit_usd=float(limit_usd),
    )


async def update_openrouter_child_key(
    *,
    base_url: str,
    management_key: str,
    key_hash: str,
    traveler_id: str,
    traveler_email: str = "",
    limit_usd: float,
    disabled: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Call `PATCH {base_url}/keys/{hash}` to update cumulative pre-tax credit limit on a Traveler child key."""
    mgmt = str(management_key or "").strip()
    clean_hash = str(key_hash or "").strip()
    if not mgmt or not clean_hash:
        raise OpenRouterOrgError("OpenRouter Management Key and key_hash are required for PATCH /keys/{hash}.")

    encoded_hash = quote(clean_hash, safe="")
    url = f"{str(base_url).rstrip('/')}/keys/{encoded_hash}"
    payload: dict[str, Any] = {
        "name": build_openrouter_child_key_name(traveler_id, traveler_email),
        "limit": float(limit_usd),
        "limit_reset": None,
        "include_byok_in_limit": True,
        "disabled": bool(disabled),
    }
    headers = {
        "Authorization": f"Bearer {mgmt}",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            resp = await client.patch(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise OpenRouterOrgError(
            scrub_openrouter_secrets(f"OpenRouter PATCH /keys/{{hash}} transport error: {exc}", (mgmt,))
        ) from exc

    if resp.status_code >= 400:
        safe_body = scrub_openrouter_secrets(resp.text[:800], (mgmt,))
        raise OpenRouterOrgError(
            f"OpenRouter PATCH /keys/{{hash}} failed with HTTP {resp.status_code}: {safe_body}",
            status_code=resp.status_code,
        )

    try:
        raw_obj = resp.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise OpenRouterOrgError("OpenRouter PATCH /keys/{hash} returned malformed JSON.") from exc

    data_obj = raw_obj.get("data") if isinstance(raw_obj, dict) and isinstance(raw_obj.get("data"), dict) else {}
    return {
        "hash": str(data_obj.get("hash") or clean_hash),
        "limit": float(data_obj.get("limit", limit_usd)),
        "disabled": bool(data_obj.get("disabled", disabled)),
    }


async def disable_openrouter_child_key(
    *,
    base_url: str,
    management_key: str,
    key_hash: str,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Call `PATCH {base_url}/keys/{hash}` with `{"disabled": True}` to freeze a Traveler's child key on homecoming."""
    mgmt = str(management_key or "").strip()
    clean_hash = str(key_hash or "").strip()
    if not mgmt or not clean_hash:
        raise OpenRouterOrgError("OpenRouter Management Key and key_hash are required to disable child key.")

    encoded_hash = quote(clean_hash, safe="")
    url = f"{str(base_url).rstrip('/')}/keys/{encoded_hash}"
    headers = {
        "Authorization": f"Bearer {mgmt}",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            resp = await client.patch(url, headers=headers, json={"disabled": True})
    except httpx.HTTPError as exc:
        raise OpenRouterOrgError(
            scrub_openrouter_secrets(f"OpenRouter disable PATCH /keys/{{hash}} transport error: {exc}", (mgmt,))
        ) from exc

    if resp.status_code >= 400:
        safe_body = scrub_openrouter_secrets(resp.text[:800], (mgmt,))
        raise OpenRouterOrgError(
            f"OpenRouter disable PATCH /keys/{{hash}} failed with HTTP {resp.status_code}: {safe_body}",
            status_code=resp.status_code,
        )

    return {"hash": clean_hash, "disabled": True}


async def unfreeze_openrouter_child_key(
    *,
    base_url: str,
    management_key: str,
    key_hash: str,
    limit_usd: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Call `PATCH {base_url}/keys/{hash}` with `{"disabled": False}` (and optional `limit`) to unfreeze a child key."""
    mgmt = str(management_key or "").strip()
    clean_hash = str(key_hash or "").strip()
    if not mgmt or not clean_hash:
        raise OpenRouterOrgError("OpenRouter Management Key and key_hash are required to unfreeze child key.")

    encoded_hash = quote(clean_hash, safe="")
    url = f"{str(base_url).rstrip('/')}/keys/{encoded_hash}"
    payload: dict[str, Any] = {"disabled": False}
    if limit_usd is not None:
        payload["limit"] = float(limit_usd)
    headers = {
        "Authorization": f"Bearer {mgmt}",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            resp = await client.patch(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise OpenRouterOrgError(
            scrub_openrouter_secrets(f"OpenRouter unfreeze PATCH /keys/{{hash}} transport error: {exc}", (mgmt,))
        ) from exc

    if resp.status_code >= 400:
        safe_body = scrub_openrouter_secrets(resp.text[:800], (mgmt,))
        raise OpenRouterOrgError(
            f"OpenRouter unfreeze PATCH /keys/{{hash}} failed with HTTP {resp.status_code}: {safe_body}",
            status_code=resp.status_code,
        )

    data_obj: dict[str, Any] = {}
    if resp.content:
        try:
            raw_obj = resp.json()
            if isinstance(raw_obj, dict) and isinstance(raw_obj.get("data"), dict):
                data_obj = raw_obj["data"]
        except (json.JSONDecodeError, ValueError):
            data_obj = {}

    result: dict[str, Any] = {
        "hash": str(data_obj.get("hash") or clean_hash),
        "disabled": bool(data_obj.get("disabled", False)),
    }
    if limit_usd is not None or "limit" in data_obj:
        result["limit"] = float(data_obj.get("limit", limit_usd or 0.0))
    return result


class OpenRouterOrgKeyManager:
    """Lifecycle manager for per-Traveler OpenRouter child keys using `OPENROUTER_WAYSTATION_MANAGEMENT_KEY`."""

    def __init__(
        self,
        *,
        management_key: str,
        base_url: str = "https://openrouter.ai/api/v1",
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self.management_key = str(management_key or "").strip()
        self.base_url = str(base_url or "https://openrouter.ai/api/v1").rstrip("/")
        self.transport = transport
        self.timeout_s = float(timeout_s)

    async def create_child_key(
        self,
        *,
        traveler_id: str,
        traveler_email: str = "",
        limit_usd: float,
    ) -> OpenRouterChildKeyProvisioned:
        return await create_openrouter_child_key(
            base_url=self.base_url,
            management_key=self.management_key,
            traveler_id=traveler_id,
            traveler_email=traveler_email,
            limit_usd=limit_usd,
            transport=self.transport,
            timeout_s=self.timeout_s,
        )

    async def update_child_key(
        self,
        key_hash: str,
        *,
        traveler_id: str,
        traveler_email: str = "",
        limit_usd: float,
        disabled: bool = False,
    ) -> dict[str, Any]:
        return await update_openrouter_child_key(
            base_url=self.base_url,
            management_key=self.management_key,
            key_hash=key_hash,
            traveler_id=traveler_id,
            traveler_email=traveler_email,
            limit_usd=limit_usd,
            disabled=disabled,
            transport=self.transport,
            timeout_s=self.timeout_s,
        )

    async def freeze_child_key(self, key_hash: str) -> dict[str, Any]:
        return await disable_openrouter_child_key(
            base_url=self.base_url,
            management_key=self.management_key,
            key_hash=key_hash,
            transport=self.transport,
            timeout_s=self.timeout_s,
        )

    async def unfreeze_child_key(
        self,
        key_hash: str,
        *,
        limit_usd: float | None = None,
    ) -> dict[str, Any]:
        return await unfreeze_openrouter_child_key(
            base_url=self.base_url,
            management_key=self.management_key,
            key_hash=key_hash,
            limit_usd=limit_usd,
            transport=self.transport,
            timeout_s=self.timeout_s,
        )
