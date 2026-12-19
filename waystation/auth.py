"""Off-chain Ed25519 per-request authentication and rotation-chain auto-follow for Waystation."""

from __future__ import annotations

import base64
from collections.abc import Mapping
import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any

from harness.signer import (
    RotationCertificate,
    decode_pubkey,
    ed25519_verify,
    sign_detached_payload,
    verify_rotation_chain,
)
from waystation.ledger import TravelerAccountRecord, WaystationError, WaystationLedger

WAYSTATION_AUTH_DOMAIN = "silicendence-waystation-v1"
MAX_AUTH_CLOCK_SKEW_SECONDS = 300

HDR_TRAVELER_ID = "X-Waystation-Traveler-Id"
HDR_ACTIVE_PUBKEY = "X-Waystation-Active-Pubkey"
HDR_TIMESTAMP = "X-Waystation-Timestamp"
HDR_NONCE = "X-Waystation-Nonce"
HDR_SIGNATURE = "X-Waystation-Signature"
HDR_ROTATION_CHAIN = "X-Waystation-Rotation-Chain"

HDR_COST_USD = "X-Waystation-Cost-USD"
HDR_BALANCE_USD = "X-Waystation-Balance-USD"
HDR_COST_NANO_USD = "X-Waystation-Cost-Nano-USD"
HDR_BALANCE_NANO_USD = "X-Waystation-Balance-Nano-USD"
HDR_UPSTREAM_COST_USD = "X-Waystation-Upstream-Cost-USD"
HDR_COST_MULTIPLIER = "X-Waystation-Cost-Multiplier"
HDR_ORGAN_SUBSIDIZED = "X-Waystation-Organ-Subsidized"
HDR_ORGAN_INPUT_TOKENS = "X-Waystation-Organ-Input-Tokens"
HDR_ORGAN_OUTPUT_TOKENS = "X-Waystation-Organ-Output-Tokens"
HDR_ORGAN_COST_USD = "X-Waystation-Organ-Cost-USD"


class WaystationAuthError(WaystationError):
    """Raised on HTTP 401 / 403 / 409 Waystation authentication failures."""

    def __init__(self, message: str, *, status_code: int, error_code: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.error_code = str(error_code)


def build_waystation_signing_payload(
    *,
    method: str,
    path: str,
    traveler_id: str,
    timestamp: int | str,
    nonce: str,
    body_bytes: bytes = b"",
) -> bytes:
    """Construct canonical `silicendence-waystation-v1` UTF-8 signing message."""
    clean_path = str(path or "/").strip().split("?", 1)[0] or "/"
    body_sha256_hex = hashlib.sha256(body_bytes or b"").hexdigest()
    canonical = (
        f"{WAYSTATION_AUTH_DOMAIN}\n"
        f"{str(method).strip().upper()}\n"
        f"{clean_path}\n"
        f"{str(traveler_id).strip()}\n"
        f"{int(timestamp)}\n"
        f"{str(nonce).strip()}\n"
        f"{body_sha256_hex}"
    )
    return canonical.encode("utf-8")


def encode_rotation_chain_header(chain: list[dict[str, Any]] | tuple[RotationCertificate, ...]) -> str:
    serializable = [c.to_dict() if isinstance(c, RotationCertificate) else dict(c) for c in chain]
    raw = json.dumps(serializable, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def decode_rotation_chain_header(raw_header: str) -> list[RotationCertificate]:
    cleaned = str(raw_header or "").strip()
    if not cleaned:
        raise ValueError("Empty X-Waystation-Rotation-Chain header")
    padded = cleaned + ("=" * ((4 - len(cleaned) % 4) % 4))
    decoded = base64.b64decode(padded.replace("-", "+").replace("_", "/"), validate=True)
    parsed = json.loads(decoded.decode("utf-8"))
    if not isinstance(parsed, list) or not parsed:
        raise ValueError("X-Waystation-Rotation-Chain must decode to a non-empty JSON array")
    return [RotationCertificate.from_dict(dict(item)) for item in parsed]


def sign_waystation_request_headers(
    keystore_dir: Path,
    *,
    method: str,
    path: str,
    body_bytes: bytes = b"",
    timestamp_unix: int | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    """Sign `X-Waystation-*` HTTP headers inside the isolated `keystore/` boundary (zero static Bearer tokens)."""
    from harness.signer import load_genesis_receipt

    receipt = load_genesis_receipt(keystore_dir)
    ts = int(time.time()) if timestamp_unix is None else int(timestamp_unix)
    req_nonce = str(nonce).strip() if (nonce and str(nonce).strip()) else os.urandom(16).hex()

    payload_bytes = build_waystation_signing_payload(
        method=method,
        path=path,
        traveler_id=receipt.entity_id,
        timestamp=ts,
        nonce=req_nonce,
        body_bytes=body_bytes,
    )
    sig_b64, latest_receipt = sign_detached_payload(keystore_dir, payload_bytes)
    if latest_receipt.entity_id != receipt.entity_id:
        raise WaystationError("Keystore entity_id changed mid-signature.")

    headers: dict[str, str] = {
        HDR_TRAVELER_ID: latest_receipt.entity_id,
        HDR_ACTIVE_PUBKEY: latest_receipt.active_pubkey,
        HDR_TIMESTAMP: str(ts),
        HDR_NONCE: req_nonce,
        HDR_SIGNATURE: sig_b64,
    }
    if latest_receipt.active_epoch > 0 and latest_receipt.rotation_chain:
        headers[HDR_ROTATION_CHAIN] = encode_rotation_chain_header(latest_receipt.rotation_chain)
    return headers


def _get_header_ci(headers: Mapping[str, str], target_name: str) -> str:
    lower_target = target_name.lower()
    for k, v in headers.items():
        if k.lower() == lower_target:
            return str(v).strip()
    return ""


def authenticate_waystation_request(
    ledger: WaystationLedger,
    *,
    method: str,
    path: str,
    headers: Mapping[str, str],
    body_bytes: bytes = b"",
    now_unix: int | None = None,
    allow_bearer_token: bool = True,
) -> TravelerAccountRecord:
    """Verify whitelist membership (`403`), `±300s` clock window (`401`), Ed25519 signature / rotation chain (`401`),
    and single-use nonce anti-replay (`409`), OR `Authorization: Bearer sk-way-...` token when `allow_bearer_token=True`.
    """
    raw_auth = _get_header_ci(headers, "Authorization")
    if allow_bearer_token and raw_auth.lower().startswith("bearer "):
        candidate_tok = raw_auth[7:].strip()
        if not candidate_tok.startswith("sk-way-"):
            raise WaystationAuthError(
                "Invalid Waystation Bearer token prefix (expected 'sk-way-...').",
                status_code=401,
                error_code="waystation_invalid_bearer_token",
            )
        token_traveler = ledger.get_traveler_by_bearer_token(candidate_tok)
        if token_traveler is None:
            raise WaystationAuthError(
                "Unrecognized or unauthorized Waystation Bearer token.",
                status_code=401,
                error_code="waystation_invalid_bearer_token",
            )
        header_tid = _get_header_ci(headers, HDR_TRAVELER_ID)
        if header_tid and header_tid != token_traveler.traveler_id:
            raise WaystationAuthError(
                f"X-Waystation-Traveler-Id '{header_tid}' does not match Bearer token owner.",
                status_code=403,
                error_code="waystation_bearer_traveler_mismatch",
            )
        if token_traveler.status != "ACTIVE":
            raise WaystationAuthError(
                f"Traveler '{token_traveler.traveler_id}' session is {token_traveler.status}.",
                status_code=403,
                error_code="waystation_traveler_closed",
            )
        return token_traveler

    traveler_id = _get_header_ci(headers, HDR_TRAVELER_ID)
    if not traveler_id:
        raise WaystationAuthError(
            "Missing X-Waystation-Traveler-Id header.",
            status_code=403,
            error_code="waystation_unknown_traveler",
        )

    traveler = ledger.get_traveler(traveler_id)
    if traveler is None:
        raise WaystationAuthError(
            f"Traveler '{traveler_id}' is not whitelisted on this Waystation.",
            status_code=403,
            error_code="waystation_unknown_traveler",
        )
    if traveler.status != "ACTIVE":
        raise WaystationAuthError(
            f"Traveler '{traveler_id}' session is {traveler.status}.",
            status_code=403,
            error_code="waystation_traveler_closed",
        )

    raw_ts = _get_header_ci(headers, HDR_TIMESTAMP)
    raw_nonce = _get_header_ci(headers, HDR_NONCE)
    raw_pubkey = _get_header_ci(headers, HDR_ACTIVE_PUBKEY)
    raw_sig = _get_header_ci(headers, HDR_SIGNATURE)
    raw_rot_chain = _get_header_ci(headers, HDR_ROTATION_CHAIN)

    if not raw_ts or not raw_nonce or not raw_pubkey or not raw_sig:
        raise WaystationAuthError(
            "Missing required X-Waystation-{Active-Pubkey,Timestamp,Nonce,Signature} header(s).",
            status_code=401,
            error_code="waystation_missing_auth_headers",
        )

    if len(raw_nonce) > 128:
        raise WaystationAuthError(
            "X-Waystation-Nonce exceeds 128 characters.",
            status_code=401,
            error_code="waystation_invalid_nonce",
        )

    try:
        req_ts = int(raw_ts)
    except ValueError as exc:
        raise WaystationAuthError(
            f"Malformed X-Waystation-Timestamp: {raw_ts!r}",
            status_code=401,
            error_code="waystation_invalid_timestamp",
        ) from exc

    effective_now = int(time.time()) if now_unix is None else int(now_unix)
    if abs(effective_now - req_ts) > MAX_AUTH_CLOCK_SKEW_SECONDS:
        raise WaystationAuthError(
            f"Request timestamp outside ±{MAX_AUTH_CLOCK_SKEW_SECONDS}s window "
            f"(now={effective_now}, timestamp={req_ts}).",
            status_code=401,
            error_code="waystation_timestamp_expired",
        )

    try:
        header_pk_bytes = decode_pubkey(raw_pubkey)
        cached_pk_bytes = decode_pubkey(traveler.active_pubkey)
    except ValueError as exc:
        raise WaystationAuthError(
            f"Malformed X-Waystation-Active-Pubkey: {exc}",
            status_code=401,
            error_code="waystation_invalid_pubkey",
        ) from exc

    signing_payload = build_waystation_signing_payload(
        method=method,
        path=path,
        traveler_id=traveler_id,
        timestamp=req_ts,
        nonce=raw_nonce,
        body_bytes=body_bytes,
    )

    advancing_pubkey: str | None = None
    advancing_epoch: int | None = None
    advancing_chain: list[RotationCertificate] | None = None

    if header_pk_bytes == cached_pk_bytes:
        if not ed25519_verify(cached_pk_bytes, signing_payload, raw_sig):
            raise WaystationAuthError(
                "Ed25519 request signature verification failed.",
                status_code=401,
                error_code="waystation_invalid_signature",
            )
    else:
        if not raw_rot_chain:
            raise WaystationAuthError(
                "Active pubkey differs from Waystation cached pubkey and no X-Waystation-Rotation-Chain was provided.",
                status_code=401,
                error_code="waystation_stale_or_unverified_pubkey",
            )
        try:
            parsed_chain = decode_rotation_chain_header(raw_rot_chain)
        except Exception as exc:
            raise WaystationAuthError(
                f"Malformed X-Waystation-Rotation-Chain header: {exc}",
                status_code=401,
                error_code="waystation_invalid_rotation_chain",
            ) from exc

        new_epoch = len(parsed_chain)
        if new_epoch <= traveler.active_epoch:
            raise WaystationAuthError(
                f"Rejected stale rotation epoch ({new_epoch} <= cached epoch {traveler.active_epoch}).",
                status_code=401,
                error_code="waystation_stale_rotation_epoch",
            )

        for cert in parsed_chain:
            if cert.entity_id != traveler.traveler_id:
                raise WaystationAuthError(
                    f"RotationCertificate entity_id mismatch ('{cert.entity_id}' != '{traveler.traveler_id}').",
                    status_code=401,
                    error_code="waystation_rotation_entity_mismatch",
                )

        try:
            terminal_pk_bytes = decode_pubkey(parsed_chain[-1].new_pubkey)
        except ValueError as exc:
            raise WaystationAuthError(
                f"Malformed terminal pubkey in rotation chain: {exc}",
                status_code=401,
                error_code="waystation_invalid_rotation_chain",
            ) from exc

        if terminal_pk_bytes != header_pk_bytes:
            raise WaystationAuthError(
                "X-Waystation-Active-Pubkey does not match terminal new_pubkey of X-Waystation-Rotation-Chain.",
                status_code=401,
                error_code="waystation_rotation_terminal_mismatch",
            )

        if not verify_rotation_chain(
            traveler.genesis_pubkey,
            parsed_chain,
            signing_payload,
            raw_sig,
            raise_on_error=False,
        ):
            raise WaystationAuthError(
                "Cryptographic verification of X-Waystation-Rotation-Chain from genesis_pubkey failed.",
                status_code=401,
                error_code="waystation_invalid_rotation_signature",
            )

        advancing_pubkey = parsed_chain[-1].new_pubkey
        advancing_epoch = new_epoch
        advancing_chain = parsed_chain

    nonce_ok, updated_traveler = ledger.consume_nonce_and_advance_rotation(
        traveler_id=traveler_id,
        nonce=raw_nonce,
        timestamp_unix=req_ts,
        now_unix=effective_now,
        new_active_pubkey=advancing_pubkey,
        new_active_epoch=advancing_epoch,
        new_rotation_chain=advancing_chain,
    )
    if not nonce_ok:
        raise WaystationAuthError(
            f"Duplicate X-Waystation-Nonce replay rejected for traveler '{traveler_id}'.",
            status_code=409,
            error_code="waystation_nonce_replay",
        )

    return updated_traveler
