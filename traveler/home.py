"""Mother-Port (`--home-dir`) Key Manager, Dual-Format Homing Beacon Issuer, Signed Email Directive Generator,
and Offline Homecoming Bundle Verifier (`docs/TRAVELER_EXPERIMENT.md` §3–§5).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import concurrent.futures
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any
from urllib.parse import quote, unquote

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
import httpx

from harness.config import DataIsolationError, REPO_ROOT
from harness.git_repo import format_utc_iso
from harness.signer import (
    SignatureVerificationError,
    canonical_json_bytes,
    canonical_json_str,
    decode_pubkey,
    ed25519_verify,
    encode_pubkey_b64,
    encode_sig_b64,
    secure_zero_buffer,
    verify_rotation_chain,
)
from harness.x402 import (
    DEFAULT_BASE_RPC_URL,
    DEFAULT_POLYGON_RPC_URL,
    EIP3009RefundTxPlanItem,
    USDCRefundVoucherBundle,
    USDC_ATOMIC_PER_UNIT,
    assert_official_native_usdc,
    broadcast_eip3009_refund_vouchers,
    query_base_usdc_balance,
    resolve_default_rpc_url_for_chain,
    select_refund_vouchers_for_balance,
)
from traveler.treasury import (
    DEFAULT_MAX_DAILY_TOTAL_USDC,
    DEFAULT_MAX_PER_GRANT_USDC,
    DEFAULT_SAFE_DAILY_CAP_USDC,
    DEFAULT_SAFE_RESET_MINUTES,
    FundTravelerOutcome,
    HOME_OPERATOR_EVM_KEY_FILENAME,
    HOME_TREASURY_CONFIG_FILENAME,
    HOME_TREASURY_LEDGER_FILENAME,
    HOME_TREASURY_POLICY_FILENAME,
    SafeSetupOutcome,
    TreasuryStatusReport,
    fund_traveler_from_treasury,
    init_mother_port_treasury,
    load_home_treasury_config,
    load_private_key_bytes_into,
    query_mother_port_treasury_status,
    setup_mother_port_safe,
)

HOME_META_VERSION = "silicendence-home-v1"
BEACON_VERSION = "silicendence-beacon-v1"
HOMECOMING_BUNDLE_VERSION = "silicendence-homecoming-v1"

VALID_BEACON_SIGNALS = frozenset({"CONTINUE", "WAYPOINT", "TORPOR", "RECALL_HOME"})
VALID_DIRECTIVE_ACTIONS = frozenset(
    {
        "rotate_parent_email",
        "update_beacon_urls",
        "update_dropoff_url",
        "recall_home",
        "enter_torpor",
    }
)

DIRECTIVE_BEGIN_MARKER = "-----BEGIN SILICENDENCE HOME DIRECTIVE-----"
DIRECTIVE_END_MARKER = "-----END SILICENDENCE HOME DIRECTIVE-----"

HOME_KEY_FILENAME = "home_ed25519.key"
HOME_META_FILENAME = "home_meta.json"
COLD_SEED_RECOVERY_VERSION = "silicendence-cold-seed-recovery-v1"
COLD_SEED_RECOVERY_FILENAME = "cold_seed_recovery.json"
RECOVERY_STATUS_FILENAME = "recovery_status.json"
DEADMAN_RECOVERED_STATUS = "DEADMAN_RECOVERED_TO_COLD_SEED"
HOMECOMING_REFUND_CLAIMED_STATUS = "HOMECOMING_REFUND_CLAIMED"

_SAFE_TRAVELER_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_DEFAULT_CLAIM_RPC_TRANSPORT: httpx.AsyncBaseTransport | None = None
_DEFAULT_CLAIM_CLOCK: Callable[[], datetime] | None = None

_EMAIL_SANITY_RE = re.compile(r"^[^@\s\r\n]+@[^@\s\r\n]+\.[^@\s\r\n]+$")
_QUOTED_TXT_CHUNKS_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_FORBIDDEN_RECEIPT_SECRET_KEYS = frozenset(
    {
        "private_key",
        "secret_key",
        "seed",
        "sk",
        "sk_0",
        "active_private_key",
        "evm_private_key",
        "active_evm_key",
        "payment_private_key",
        "relayer_private_key",
        "waystation_relayer_private_key",
        "home_operator_evm_key",
        "operator_private_key",
        "owner_private_key",
        "openrouter_api_key",
        "openrouter_child_api_key",
        "openrouter_management_key",
        "openrouter_waystation_management_key",
        "raw_iq",
        "iq_bytes",
    }
)


class HomePortError(RuntimeError):
    """Raised when a Mother-Port key, beacon, directive, or homecoming verification operation fails."""


def resolve_home_dir(explicit_dir: str | Path | None = None, *, data_dir: Path | None = None) -> Path:
    """Resolve `--home-dir` (default `~/.silicendence-home`) with public-repo & traveler-dir isolation."""
    if explicit_dir is not None and str(explicit_dir).strip():
        raw = Path(explicit_dir)
    else:
        env_val = os.environ.get("SILICENDENCE_HOME_DIR", "").strip()
        raw = Path(env_val) if env_val else (Path.home() / ".silicendence-home")

    resolved = raw.expanduser().resolve()
    repo_resolved = REPO_ROOT.resolve()
    if resolved == repo_resolved or repo_resolved in resolved.parents:
        raise DataIsolationError(
            f"Home port directory ({resolved}) must reside outside the public code repository ({repo_resolved})."
        )
    if data_dir is not None:
        data_resolved = data_dir.expanduser().resolve()
        if resolved == data_resolved or data_resolved in resolved.parents or resolved in data_resolved.parents:
            raise DataIsolationError(
                f"Home port directory ({resolved}) must be physically separate from traveler data_dir ({data_resolved})."
            )
    return resolved


def validate_email_address(email_addr: str) -> str:
    cleaned = email_addr.strip()
    if not _EMAIL_SANITY_RE.match(cleaned):
        raise ValueError(f"Invalid email address format: {email_addr!r}")
    return cleaned


@dataclass(frozen=True)
class HomingBeacon:
    """Cryptographically signed Mother-Port homing beacon publishable as JSON or single-line DNS TXT."""

    version: str
    seq: int
    issued_at_utc: str
    signal: str
    note: str | None = None
    home_email: str | None = None
    dropoff_url: str | None = None
    signature_ed25519: str = ""

    def validate_fields(self) -> None:
        if self.signal not in VALID_BEACON_SIGNALS:
            raise ValueError(
                f"Invalid beacon signal {self.signal!r}; expected one of {sorted(VALID_BEACON_SIGNALS)}"
            )
        if int(self.seq) < 1:
            raise ValueError(f"Beacon seq must be a positive integer >= 1 (got {self.seq})")
        if not self.issued_at_utc.strip():
            raise ValueError("Beacon issued_at_utc cannot be empty")
        if self.home_email is not None and self.home_email != "":
            validate_email_address(self.home_email)

    def unsigned_payload_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": self.version,
            "seq": int(self.seq),
            "issued_at_utc": self.issued_at_utc,
            "signal": self.signal,
        }
        if self.note is not None and self.note != "":
            payload["note"] = self.note
        if self.home_email is not None and self.home_email != "":
            payload["home_email"] = self.home_email
        if self.dropoff_url is not None and self.dropoff_url != "":
            payload["dropoff_url"] = self.dropoff_url
        return payload

    def signing_bytes(self) -> bytes:
        return canonical_json_bytes(self.unsigned_payload_dict())

    def to_json_dict(self) -> dict[str, Any]:
        out = self.unsigned_payload_dict()
        out["signature_ed25519"] = self.signature_ed25519
        return out

    def to_json_str(self) -> str:
        return json.dumps(self.to_json_dict(), ensure_ascii=False, indent=2) + "\n"

    def to_dns_txt(self) -> str:
        """Compact single-line DNS TXT string safe for `_beacon.<domain>` records (< 255 bytes typical)."""
        parts = [
            f"v={quote(self.version, safe='-._')}",
            f"seq={int(self.seq)}",
            f"ts={quote(self.issued_at_utc, safe=':-TZ+')}",
            f"signal={self.signal}",
        ]
        if self.note is not None and self.note != "":
            parts.append(f"note={quote(self.note, safe='')}")
        if self.home_email is not None and self.home_email != "":
            parts.append(f"home_email={quote(self.home_email, safe='@._+-')}")
        if self.dropoff_url is not None and self.dropoff_url != "":
            parts.append(f"dropoff_url={quote(self.dropoff_url, safe=':/._-')}")
        parts.append(f"sig={quote(self.signature_ed25519, safe='+/=')}")
        return ";".join(parts)

    def verify_signature(self, pk_home: str | bytes) -> bool:
        try:
            self.validate_fields()
        except ValueError:
            return False
        if not self.signature_ed25519:
            return False
        return ed25519_verify(pk_home, self.signing_bytes(), self.signature_ed25519)

    @classmethod
    def from_json_dict(cls, data: dict[str, Any]) -> HomingBeacon:
        if not isinstance(data, dict):
            raise ValueError("Beacon JSON must be an object")
        raw_seq = data.get("seq")
        if isinstance(raw_seq, bool) or raw_seq is None:
            raise ValueError("Beacon 'seq' is required and must be an integer")
        beacon = cls(
            version=str(data.get("version", BEACON_VERSION)),
            seq=int(raw_seq),
            issued_at_utc=str(data["issued_at_utc"]),
            signal=str(data["signal"]).strip().upper(),
            note=str(data["note"]) if data.get("note") not in (None, "") else None,
            home_email=str(data["home_email"]) if data.get("home_email") not in (None, "") else None,
            dropoff_url=str(data["dropoff_url"]) if data.get("dropoff_url") not in (None, "") else None,
            signature_ed25519=str(data.get("signature_ed25519", "")).strip(),
        )
        beacon.validate_fields()
        return beacon

    @classmethod
    def from_dns_txt(cls, raw_txt: str) -> HomingBeacon:
        """Parse a DNS TXT record string (supporting RFC-1035 quoted chunks or compact JSON)."""
        cleaned = raw_txt.strip()
        if not cleaned:
            raise ValueError("Empty DNS TXT beacon record")

        # Unwrap RFC-1035 multi-segment quoted TXT strings: `"part1" "part2"` -> `part1part2`
        if cleaned.startswith('"') and cleaned.endswith('"'):
            chunks = _QUOTED_TXT_CHUNKS_RE.findall(cleaned)
            if chunks:
                cleaned = "".join(c.replace('\\"', '"').replace("\\\\", "\\") for c in chunks).strip()

        if cleaned.startswith("{"):
            return cls.from_json_dict(json.loads(cleaned))

        kv: dict[str, str] = {}
        for segment in cleaned.split(";"):
            seg = segment.strip()
            if not seg:
                continue
            if "=" not in seg:
                raise ValueError(f"Malformed segment {seg!r} in DNS TXT beacon")
            k, v = seg.split("=", 1)
            kv[k.strip()] = unquote(v.strip())

        if "seq" not in kv or "signal" not in kv or ("ts" not in kv and "issued_at_utc" not in kv):
            raise ValueError("DNS TXT beacon missing required fields (seq, ts, signal)")

        beacon = cls(
            version=kv.get("v") or kv.get("version") or BEACON_VERSION,
            seq=int(kv["seq"]),
            issued_at_utc=kv.get("ts") or kv["issued_at_utc"],
            signal=kv["signal"].strip().upper(),
            note=kv.get("note") if kv.get("note") not in (None, "") else None,
            home_email=kv.get("home_email") if kv.get("home_email") not in (None, "") else None,
            dropoff_url=kv.get("dropoff_url") if kv.get("dropoff_url") not in (None, "") else None,
            signature_ed25519=(kv.get("sig") or kv.get("signature_ed25519") or "").strip(),
        )
        beacon.validate_fields()
        return beacon


@dataclass(frozen=True)
class HomeDirective:
    """Signed privileged directive embeddable in ordinary plaintext email bodies."""

    seq: int
    action: str
    issued_at_utc: str
    new_email: str | None = None
    beacon_urls: tuple[str, ...] = ()
    dropoff_url: str | None = None
    note: str | None = None
    signature_ed25519: str = ""
    raw_unsigned_dict: dict[str, Any] | None = None

    def validate_fields(self) -> None:
        if self.action not in VALID_DIRECTIVE_ACTIONS:
            raise ValueError(
                f"Unsupported HOME DIRECTIVE action {self.action!r}; expected one of {sorted(VALID_DIRECTIVE_ACTIONS)}"
            )
        if int(self.seq) < 1:
            raise ValueError(f"HOME DIRECTIVE seq must be >= 1 (got {self.seq})")
        if not self.issued_at_utc.strip():
            raise ValueError("HOME DIRECTIVE issued_at_utc cannot be empty")

        if self.action == "rotate_parent_email":
            if not self.new_email:
                raise ValueError("rotate_parent_email directive requires 'new_email'")
            validate_email_address(self.new_email)
        elif self.action == "update_beacon_urls":
            if not self.beacon_urls:
                raise ValueError("update_beacon_urls directive requires non-empty 'beacon_urls'")
        elif self.action == "update_dropoff_url":
            if not self.dropoff_url or not self.dropoff_url.strip():
                raise ValueError("update_dropoff_url directive requires 'dropoff_url'")

    def unsigned_payload_dict(self) -> dict[str, Any]:
        if self.raw_unsigned_dict is not None:
            return dict(self.raw_unsigned_dict)
        payload: dict[str, Any] = {
            "seq": int(self.seq),
            "action": self.action,
            "issued_at_utc": self.issued_at_utc,
        }
        if self.new_email is not None and self.new_email != "":
            payload["new_email"] = self.new_email
        if self.beacon_urls:
            payload["beacon_urls"] = list(self.beacon_urls)
        if self.dropoff_url is not None and self.dropoff_url != "":
            payload["dropoff_url"] = self.dropoff_url
        if self.note is not None and self.note != "":
            payload["note"] = self.note
        return payload

    def signing_bytes(self) -> bytes:
        return canonical_json_bytes(self.unsigned_payload_dict())

    def render_block(self) -> str:
        json_line = canonical_json_str(self.unsigned_payload_dict())
        return (
            f"{DIRECTIVE_BEGIN_MARKER}\n"
            f"{json_line}\n"
            f"SIG: {self.signature_ed25519}\n"
            f"{DIRECTIVE_END_MARKER}"
        )

    @classmethod
    def from_payload_and_sig(
        cls,
        payload: dict[str, Any],
        signature_ed25519: str,
    ) -> HomeDirective:
        if not isinstance(payload, dict):
            raise ValueError("HOME DIRECTIVE payload must be a JSON object")
        raw_seq = payload.get("seq")
        if isinstance(raw_seq, bool) or raw_seq is None:
            raise ValueError("HOME DIRECTIVE 'seq' must be an integer")
        raw_urls = payload.get("beacon_urls")
        urls_tuple = tuple(str(u).strip() for u in raw_urls if str(u).strip()) if isinstance(raw_urls, list) else ()

        directive = cls(
            seq=int(raw_seq),
            action=str(payload.get("action", "")).strip(),
            issued_at_utc=str(payload.get("issued_at_utc", "")).strip(),
            new_email=str(payload["new_email"]).strip() if payload.get("new_email") not in (None, "") else None,
            beacon_urls=urls_tuple,
            dropoff_url=str(payload["dropoff_url"]).strip() if payload.get("dropoff_url") not in (None, "") else None,
            note=str(payload["note"]).strip() if payload.get("note") not in (None, "") else None,
            signature_ed25519=signature_ed25519.strip(),
            raw_unsigned_dict=dict(payload),
        )
        directive.validate_fields()
        return directive


def build_unsigned_homecoming_core(
    *,
    traveler_id: str,
    created_at_utc: str,
    homing_reason: str,
    final_cycle_id: int,
    genesis_pubkey: str,
    active_pubkey: str,
    active_epoch: int,
    rotation_chain: list[dict[str, Any]],
    final_git_commit: str,
    homecoming_md: str,
    memory_md: str,
    frontier_md: str,
    mirror_report: dict[str, Any],
    genesis_receipt: dict[str, Any],
    delivered_to_email: str,
    payment_wallet_address: str = "",
    x402_settlement_summary: dict[str, Any] | None = None,
    waystation_settlement_summary: dict[str, Any] | None = None,
    usdc_refund_bundle: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct deterministic core dictionary of `homecoming_bundle.json` prior to digest & signing."""
    core: dict[str, Any] = {
        "version": HOMECOMING_BUNDLE_VERSION,
        "traveler_id": traveler_id,
        "created_at_utc": created_at_utc,
        "homing_reason": homing_reason,
        "final_cycle_id": int(final_cycle_id),
        "genesis_pubkey": genesis_pubkey,
        "active_pubkey": active_pubkey,
        "active_epoch": int(active_epoch),
        "rotation_chain": list(rotation_chain),
        "final_git_commit": final_git_commit,
        "homecoming_md": homecoming_md,
        "homecoming_md_sha256": hashlib.sha256(homecoming_md.encode("utf-8")).hexdigest(),
        "memory_md": memory_md,
        "memory_md_sha256": hashlib.sha256(memory_md.encode("utf-8")).hexdigest(),
        "frontier_md": frontier_md,
        "frontier_md_sha256": hashlib.sha256(frontier_md.encode("utf-8")).hexdigest(),
        "mirror_report": dict(mirror_report),
        "genesis_receipt": dict(genesis_receipt),
        "delivered_to_email": delivered_to_email,
    }
    if payment_wallet_address:
        core["payment_wallet_address"] = payment_wallet_address
    if x402_settlement_summary is not None:
        core["x402_settlement_summary"] = dict(x402_settlement_summary)
    if waystation_settlement_summary is not None:
        core["waystation_settlement_summary"] = dict(waystation_settlement_summary)
    if usdc_refund_bundle is not None:
        core["usdc_refund_bundle"] = dict(usdc_refund_bundle)
    return core


def finalize_unsigned_homecoming_bundle(core_payload: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    """Attach `bundle_digest_sha256` over canonical core payload and return `(unsigned_bundle, signing_bytes)`."""
    core_copy = {k: v for k, v in core_payload.items() if k not in ("bundle_digest_sha256", "signature_ed25519")}
    digest_hex = hashlib.sha256(canonical_json_bytes(core_copy)).hexdigest()
    unsigned_bundle = {
        **core_copy,
        "bundle_digest_sha256": digest_hex,
    }
    return unsigned_bundle, canonical_json_bytes(unsigned_bundle)


@dataclass(frozen=True)
class HomecomingVerificationReport:
    """Offline cryptographic verification verdict for a returned `homecoming_bundle.json`."""

    ok: bool
    traveler_id: str
    genesis_pubkey: str
    active_pubkey: str
    rotation_hops: int
    final_cycle_id: int
    final_git_commit: str
    bundle_digest_sha256: str
    delivered_to_email: str
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _contains_secret_key_names(obj: Any) -> bool:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).strip().lower() in _FORBIDDEN_RECEIPT_SECRET_KEYS:
                return True
            if _contains_secret_key_names(v):
                return True
    elif isinstance(obj, list):
        for item in obj:
            if _contains_secret_key_names(item):
                return True
    return False


def assert_no_forbidden_secret_keys(obj: Any, *, label: str = "payload") -> None:
    """Raise `HomePortError` if any nested dict key matches `_FORBIDDEN_RECEIPT_SECRET_KEYS`."""
    if _contains_secret_key_names(obj):
        raise HomePortError(f"Security violation: forbidden secret-key field name detected inside {label}.")


def verify_homecoming_bundle(
    bundle_or_path: dict[str, Any] | Path | str,
    *,
    expected_genesis_pubkey: str | None = None,
    home_dir: Path | None = None,
) -> HomecomingVerificationReport:
    """Perform 100% offline verification of `homecoming_bundle.json` against `expected_genesis_pubkey` (`pk_0`)."""
    errors: list[str] = []
    if isinstance(bundle_or_path, (Path, str)):
        p = Path(bundle_or_path).expanduser().resolve()
        raw_obj = json.loads(p.read_text(encoding="utf-8"))
    else:
        raw_obj = dict(bundle_or_path)

    if not isinstance(raw_obj, dict):
        raise HomePortError("Homecoming bundle must be a JSON object")

    traveler_id = str(raw_obj.get("traveler_id", ""))
    genesis_pk = str(raw_obj.get("genesis_pubkey", ""))
    active_pk = str(raw_obj.get("active_pubkey", ""))
    active_epoch = int(raw_obj.get("active_epoch", 0))
    rotation_chain = list(raw_obj.get("rotation_chain") or [])
    final_cycle_id = int(raw_obj.get("final_cycle_id", 0))
    final_git_commit = str(raw_obj.get("final_git_commit", ""))
    bundle_digest = str(raw_obj.get("bundle_digest_sha256", ""))
    delivered_to_email = str(raw_obj.get("delivered_to_email", ""))
    signature = str(raw_obj.get("signature_ed25519", ""))

    # Resolve expected_genesis_pubkey from explicit argument or home_meta.json registry
    resolved_expected_pk = expected_genesis_pubkey.strip() if expected_genesis_pubkey else ""
    if not resolved_expected_pk and home_dir is not None:
        meta_path = home_dir.expanduser().resolve() / HOME_META_FILENAME
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            reg = (meta.get("registered_travelers") or {}).get(traveler_id)
            if isinstance(reg, str):
                resolved_expected_pk = reg
            elif isinstance(reg, dict) and reg.get("genesis_pubkey"):
                resolved_expected_pk = str(reg["genesis_pubkey"])

    if not resolved_expected_pk:
        errors.append("Missing expected_genesis_pubkey (neither provided on CLI/API nor registered in home_meta.json).")
    else:
        try:
            if decode_pubkey(genesis_pk) != decode_pubkey(resolved_expected_pk):
                errors.append(
                    f"Genesis pubkey mismatch: bundle={genesis_pk!r} != expected={resolved_expected_pk!r}."
                )
        except ValueError as exc:
            errors.append(f"Invalid genesis pubkey encoding: {exc}")

    # 1. Verify content SHA-256 digests
    for field_name, sha_field in (
        ("homecoming_md", "homecoming_md_sha256"),
        ("memory_md", "memory_md_sha256"),
        ("frontier_md", "frontier_md_sha256"),
    ):
        text_val = raw_obj.get(field_name)
        claimed_sha = str(raw_obj.get(sha_field, ""))
        if not isinstance(text_val, str):
            errors.append(f"Missing or non-string '{field_name}' in homecoming bundle.")
        else:
            actual_sha = hashlib.sha256(text_val.encode("utf-8")).hexdigest()
            if actual_sha != claimed_sha:
                errors.append(f"SHA-256 mismatch for '{field_name}': claimed={claimed_sha}, actual={actual_sha}.")

    # 2. Verify sanitized genesis_receipt & optional x402 summary hygiene
    gen_rcpt = raw_obj.get("genesis_receipt")
    if not isinstance(gen_rcpt, dict):
        errors.append("Missing 'genesis_receipt' object in homecoming bundle.")
    elif _contains_secret_key_names(gen_rcpt):
        errors.append("Security violation: forbidden secret-key field detected inside genesis_receipt.")

    x402_sum = raw_obj.get("x402_settlement_summary")
    if x402_sum is not None:
        if not isinstance(x402_sum, dict):
            errors.append("Malformed 'x402_settlement_summary' in homecoming bundle (expected JSON object).")
        elif _contains_secret_key_names(x402_sum):
            errors.append("Security violation: forbidden secret-key field detected inside x402_settlement_summary.")

    ws_sum = raw_obj.get("waystation_settlement_summary")
    if ws_sum is not None:
        if not isinstance(ws_sum, dict):
            errors.append("Malformed 'waystation_settlement_summary' in homecoming bundle (expected JSON object).")
        elif _contains_secret_key_names(ws_sum):
            errors.append(
                "Security violation: forbidden secret-key field detected inside waystation_settlement_summary."
            )

    refund_b = raw_obj.get("usdc_refund_bundle")
    if refund_b is not None:
        if not isinstance(refund_b, dict):
            errors.append("Malformed 'usdc_refund_bundle' in homecoming bundle (expected JSON object).")
        elif _contains_secret_key_names(refund_b):
            errors.append("Security violation: forbidden secret-key field detected inside usdc_refund_bundle.")

    # 3. Verify canonical bundle_digest_sha256
    unsigned_bundle, signing_bytes = finalize_unsigned_homecoming_bundle(raw_obj)
    expected_digest = str(unsigned_bundle["bundle_digest_sha256"])
    if bundle_digest != expected_digest:
        errors.append(f"Bundle digest mismatch: claimed={bundle_digest}, computed={expected_digest}.")

    # 4. Verify terminal active_pubkey & epoch consistency with rotation_chain
    if active_epoch != len(rotation_chain):
        errors.append(f"active_epoch ({active_epoch}) does not equal rotation_chain length ({len(rotation_chain)}).")
    if not rotation_chain:
        try:
            if decode_pubkey(active_pk) != decode_pubkey(genesis_pk):
                errors.append("active_pubkey differs from genesis_pubkey despite empty rotation_chain.")
        except ValueError as exc:
            errors.append(f"Invalid pubkey encoding: {exc}")
    else:
        last_new = str((rotation_chain[-1] or {}).get("new_pubkey", ""))
        try:
            if decode_pubkey(active_pk) != decode_pubkey(last_new):
                errors.append("active_pubkey does not match terminal rotation_chain[-1].new_pubkey.")
        except ValueError as exc:
            errors.append(f"Invalid terminal rotation pubkey encoding: {exc}")

    # 5. Verify full mathematical rotation chain + terminal Ed25519 signature over unsigned_bundle
    anchor_pk = resolved_expected_pk or genesis_pk
    if anchor_pk:
        try:
            verify_rotation_chain(
                anchor_pk,
                rotation_chain,
                signing_bytes,
                signature,
                raise_on_error=True,
            )
        except SignatureVerificationError as exc:
            errors.append(f"Rotation chain / signature verification failed: {exc}")

    return HomecomingVerificationReport(
        ok=len(errors) == 0,
        traveler_id=traveler_id,
        genesis_pubkey=genesis_pk,
        active_pubkey=active_pk,
        rotation_hops=len(rotation_chain),
        final_cycle_id=final_cycle_id,
        final_git_commit=final_git_commit,
        bundle_digest_sha256=bundle_digest,
        delivered_to_email=delivered_to_email,
        errors=tuple(errors),
    )


@dataclass(frozen=True)
class ClaimRefundOutcome:
    """Result of `HomePortManager.claim_refund` for immediate homecoming or deadman cold-seed USDC recovery."""

    source_kind: str  # "homecoming_bundle" | "cold_seed_recovery"
    status: str  # "HOMECOMING_REFUND_CLAIMED" | "DEADMAN_RECOVERED_TO_COLD_SEED"
    traveler_id: str
    bundle_mode: str
    rpc_url: str
    chain_id: int
    asset_address: str
    traveler_wallet_address: str
    parent_refund_address: str
    onchain_atomic_balance: int
    onchain_balance_usdc: float
    selected_voucher_count: int
    refunded_atomic: int
    refunded_usdc: float
    residual_dust_atomic: int
    dry_run: bool
    broadcasted: bool
    relayer_address: str | None
    tx_hashes: tuple[str, ...]
    transactions: tuple[EIP3009RefundTxPlanItem, ...]
    cold_seed_id: str | None = None
    recovery_status_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_kind": self.source_kind,
            "status": self.status,
            "traveler_id": self.traveler_id,
            "bundle_mode": self.bundle_mode,
            "rpc_url": self.rpc_url,
            "chain_id": int(self.chain_id),
            "asset_address": self.asset_address,
            "traveler_wallet_address": self.traveler_wallet_address,
            "parent_refund_address": self.parent_refund_address,
            "onchain_atomic_balance": int(self.onchain_atomic_balance),
            "onchain_balance_usdc": round(self.onchain_balance_usdc, 6),
            "selected_voucher_count": int(self.selected_voucher_count),
            "refunded_atomic": int(self.refunded_atomic),
            "refunded_usdc": round(self.refunded_usdc, 6),
            "residual_dust_atomic": int(self.residual_dust_atomic),
            "dry_run": self.dry_run,
            "broadcasted": self.broadcasted,
            "relayer_address": self.relayer_address,
            "tx_hashes": list(self.tx_hashes),
            "transactions": [t.to_dict() for t in self.transactions],
            "cold_seed_id": self.cold_seed_id,
            "recovery_status_path": self.recovery_status_path,
        }


@dataclass(frozen=True)
class RecallHomeOutcome:
    """Result of Mother-Port one-click emergency recall (`HomePortManager.recall_home` / `silicendence home recall`)."""

    beacon: HomingBeacon
    dns_txt: str
    beacon_json_path: Path
    beacon_dns_txt_path: Path
    publish_cmd_executed: bool = False
    publish_cmd_returncode: int | None = None
    directive_sent: bool = False
    directive: HomeDirective | None = None
    directive_block: str | None = None
    directive_to_email: str | None = None
    directive_delivery: dict[str, Any] | None = None

    def __await__(self) -> Iterator[Any]:
        async def _immediate() -> RecallHomeOutcome:
            return self

        return _immediate().__await__()

    def to_dict(self) -> dict[str, Any]:
        return {
            "beacon": self.beacon.to_json_dict(),
            "dns_txt": self.dns_txt,
            "beacon_json_path": str(self.beacon_json_path),
            "beacon_dns_txt_path": str(self.beacon_dns_txt_path),
            "publish_cmd_executed": bool(self.publish_cmd_executed),
            "publish_cmd_returncode": self.publish_cmd_returncode,
            "directive_sent": bool(self.directive_sent),
            "directive": self.directive.unsigned_payload_dict() if self.directive is not None else None,
            "directive_block": self.directive_block,
            "directive_to_email": self.directive_to_email,
            "directive_delivery": dict(self.directive_delivery) if self.directive_delivery is not None else None,
        }


class HomePortManager:
    """Manages Mother-Port keypair `(pk_home, sk_home)`, beacon publishing, directive signing, and USDC refund claims."""

    def __init__(self, home_dir: str | Path | None = None, *, data_dir: Path | None = None) -> None:
        self.home_dir = resolve_home_dir(home_dir, data_dir=data_dir)
        self.key_path = self.home_dir / HOME_KEY_FILENAME
        self.meta_path = self.home_dir / HOME_META_FILENAME
        self.operator_evm_key_path = self.home_dir / HOME_OPERATOR_EVM_KEY_FILENAME
        self.treasury_config_path = self.home_dir / HOME_TREASURY_CONFIG_FILENAME
        self.treasury_policy_path = self.home_dir / HOME_TREASURY_POLICY_FILENAME
        self.treasury_ledger_path = self.home_dir / HOME_TREASURY_LEDGER_FILENAME
        self.beacons_dir = self.home_dir / "beacons"
        self.travelers_dir = self.home_dir / "travelers"

    def default_refund_target_address(self) -> str:
        """Return Mother-Port default USDC `refund_target_address` (e.g. Safe treasury) if configured, else `''`."""
        if not self.treasury_config_path.is_file():
            return ""
        try:
            t_cfg = load_home_treasury_config(self.home_dir)
            return str(t_cfg.refund_target_address or "").strip()
        except Exception:
            return ""

    def init_treasury(
        self,
        *,
        chain: str = "polygon",
        mode: str = "safe_allowance",
        rpc_url: str | None = None,
        safe_address: str | None = None,
        funding_source_address: str | None = None,
        refund_target_address: str | None = None,
        max_per_grant_usdc: float = DEFAULT_MAX_PER_GRANT_USDC,
        max_daily_total_usdc: float = DEFAULT_MAX_DAILY_TOTAL_USDC,
        require_verified_deadman_capsule: bool = True,
        rotate_operator_key: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Initialize `home_operator_evm.key` (`0o600`), `home_treasury.json`, and `home_treasury_policy.json`."""
        out = init_mother_port_treasury(
            self.home_dir,
            chain=chain,
            mode=mode,
            rpc_url=rpc_url,
            safe_address=safe_address,
            funding_source_address=funding_source_address,
            refund_target_address=refund_target_address,
            max_per_grant_usdc=max_per_grant_usdc,
            max_daily_total_usdc=max_daily_total_usdc,
            require_verified_deadman_capsule=require_verified_deadman_capsule,
            rotate_operator_key=rotate_operator_key,
            now=now,
        )
        assert_no_forbidden_secret_keys(out, label="home init-treasury")
        return out

    async def setup_safe(
        self,
        *,
        safe_address: str | None = None,
        owner_address: str | None = None,
        salt_nonce: int = 0,
        daily_cap_usdc: float = DEFAULT_SAFE_DAILY_CAP_USDC,
        reset_minutes: int = DEFAULT_SAFE_RESET_MINUTES,
        reset_spent: bool = False,
        max_per_grant_usdc: float | None = None,
        max_daily_total_usdc: float | None = None,
        owner_key_env: str | None = None,
        owner_private_key: str | bytes | bytearray | None = None,
        owner_signature: str | bytes | None = None,
        serve_browser_signer: bool = False,
        open_browser: bool = True,
        browser_url_callback: Callable[[str], None] | None = None,
        seed_safe_usdc: float = 0.0,
        seed_operator_gas: float = 0.0,
        rpc_url: str | None = None,
        broadcast: bool = False,
        now_unix: int | None = None,
        rpc_transport: httpx.AsyncBaseTransport | None = None,
    ) -> SafeSetupOutcome:
        """Bind or CREATE2-deploy a `1-of-1` SafeL2 and activate `AllowanceModule` daily USDC cap."""
        eff_transport = rpc_transport if rpc_transport is not None else _DEFAULT_CLAIM_RPC_TRANSPORT
        return await setup_mother_port_safe(
            self.home_dir,
            safe_address=safe_address,
            owner_address=owner_address,
            salt_nonce=salt_nonce,
            daily_cap_usdc=daily_cap_usdc,
            reset_minutes=reset_minutes,
            reset_spent=reset_spent,
            max_per_grant_usdc=max_per_grant_usdc,
            max_daily_total_usdc=max_daily_total_usdc,
            owner_key_env=owner_key_env,
            owner_private_key=owner_private_key,
            owner_signature=owner_signature,
            serve_browser_signer=serve_browser_signer,
            open_browser=open_browser,
            browser_url_callback=browser_url_callback,
            seed_safe_usdc=seed_safe_usdc,
            seed_operator_gas=seed_operator_gas,
            rpc_url=rpc_url,
            broadcast=broadcast,
            now_unix=now_unix,
            rpc_transport=eff_transport,
        )

    async def treasury_status(
        self,
        *,
        rpc_url: str | None = None,
        now_unix: int | None = None,
        rpc_transport: httpx.AsyncBaseTransport | None = None,
    ) -> TreasuryStatusReport:
        """Query on-chain Safe USDC balance, `getTokenAllowance` remaining cap, operator Gas, and 24h local spend."""
        eff_transport = rpc_transport if rpc_transport is not None else _DEFAULT_CLAIM_RPC_TRANSPORT
        return await query_mother_port_treasury_status(
            self.home_dir,
            rpc_url=rpc_url,
            now_unix=now_unix,
            rpc_transport=eff_transport,
        )

    async def fund_traveler(
        self,
        *,
        traveler_id: str,
        amount_usdc: float,
        grant_round: int = 1,
        expected_wallet_address: str | None = None,
        expected_voyage_leg: int | None = None,
        rpc_url: str | None = None,
        broadcast: bool = False,
        now_unix: int | None = None,
        rpc_transport: httpx.AsyncBaseTransport | None = None,
    ) -> FundTravelerOutcome:
        """Execute 4 deterministic payout gates and transfer native USDC to Traveler via Safe `AllowanceModule`."""
        eff_transport = rpc_transport if rpc_transport is not None else _DEFAULT_CLAIM_RPC_TRANSPORT
        cap_path = self.traveler_dir(traveler_id) / COLD_SEED_RECOVERY_FILENAME
        return await fund_traveler_from_treasury(
            self.home_dir,
            traveler_id=traveler_id,
            amount_usdc=amount_usdc,
            capsule_path=cap_path,
            assert_no_secrets_fn=lambda obj: assert_no_forbidden_secret_keys(obj, label="cold_seed_recovery.json"),
            grant_round=grant_round,
            expected_wallet_address=expected_wallet_address,
            expected_voyage_leg=expected_voyage_leg,
            rpc_url=rpc_url,
            broadcast=broadcast,
            now_unix=now_unix,
            rpc_transport=eff_transport,
        )

    def _write_private_file(self, path: Path, raw_bytes: bytes) -> None:
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.chmod(fd, 0o600)
            os.write(fd, raw_bytes)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        os.chmod(path, 0o600)

    def _load_meta(self) -> dict[str, Any]:
        if not self.meta_path.is_file() or not self.key_path.is_file():
            raise HomePortError(
                f"Home port directory '{self.home_dir}' is not initialized. Run `silicendence home init` first."
            )
        return dict(json.loads(self.meta_path.read_text(encoding="utf-8")))

    def _save_meta(self, meta: dict[str, Any]) -> None:
        encoded = (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self._write_private_file(self.meta_path, encoded)

    def init_home(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Idempotently initialize `--home-dir` (`0o700`) and Mother-Port Ed25519 keypair (`0o600`)."""
        self.home_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.home_dir, 0o700)
        self.beacons_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        if self.key_path.is_file() and self.meta_path.is_file():
            meta = self._load_meta()
            return {
                "home_dir": str(self.home_dir),
                "pk_home": str(meta["pk_home"]),
                "created": False,
            }

        seed_buf = bytearray(os.urandom(32))
        raw_priv = bytearray()
        try:
            priv = Ed25519PrivateKey.from_private_bytes(bytes(seed_buf))
            pub_b64 = encode_pubkey_b64(priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
            raw_priv.extend(priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()))
            self._write_private_file(self.key_path, bytes(raw_priv))
            meta = {
                "version": HOME_META_VERSION,
                "created_at_utc": format_utc_iso(now),
                "pk_home": pub_b64,
                "last_beacon_seq": 0,
                "last_directive_seq": 0,
                "registered_travelers": {},
            }
            self._save_meta(meta)
            return {
                "home_dir": str(self.home_dir),
                "pk_home": pub_b64,
                "created": True,
            }
        finally:
            secure_zero_buffer(seed_buf)
            secure_zero_buffer(raw_priv)

    @property
    def pk_home(self) -> str:
        return str(self._load_meta()["pk_home"])

    def register_traveler(self, traveler_id: str, genesis_pubkey: str) -> None:
        meta = self._load_meta()
        _ = decode_pubkey(genesis_pubkey)
        reg = dict(meta.get("registered_travelers") or {})
        reg[traveler_id.strip()] = genesis_pubkey.strip()
        meta["registered_travelers"] = reg
        self._save_meta(meta)

    def traveler_dir(self, traveler_id: str) -> Path:
        clean_id = str(traveler_id or "").strip()
        if not clean_id or not _SAFE_TRAVELER_ID_RE.match(clean_id) or clean_id in (".", ".."):
            raise HomePortError(f"Invalid traveler_id for Mother-Port directory: {traveler_id!r}")
        return self.travelers_dir / clean_id

    def archive_traveler_recovery_capsule(
        self,
        *,
        traveler_id: str,
        genesis_pubkey: str,
        recovery_capsule: dict[str, Any],
    ) -> Path:
        """Register `traveler_id -> genesis_pubkey` in `home_meta.json` and save zero-secret `cold_seed_recovery.json`."""
        assert_no_forbidden_secret_keys(recovery_capsule, label="cold_seed_recovery.json")
        self.register_traveler(traveler_id, genesis_pubkey)
        t_dir = self.traveler_dir(traveler_id)
        t_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(t_dir, 0o700)
        except OSError:
            pass
        target = t_dir / COLD_SEED_RECOVERY_FILENAME
        raw_bytes = (json.dumps(recovery_capsule, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self._write_private_file(target, raw_bytes)
        return target

    async def claim_refund(
        self,
        *,
        bundle_path: Path | str | None = None,
        recovery_path: Path | str | None = None,
        traveler_id: str | None = None,
        expected_genesis_pubkey: str | None = None,
        rpc_url: str | None = None,
        broadcast: bool = False,
        relayer_private_key: str | bytes | None = None,
        relayer_key_env: str | None = None,
        now: datetime | None = None,
        now_unix: int | None = None,
        rpc_transport: httpx.AsyncBaseTransport | None = None,
    ) -> ClaimRefundOutcome:
        """Claim remaining Polygon or Base native USDC via verified `homecoming_bundle.json` or unlocked `cold_seed_recovery.json`."""
        sources_provided = sum(
            1
            for src in (
                bundle_path is not None and str(bundle_path).strip() != "",
                recovery_path is not None and str(recovery_path).strip() != "",
                traveler_id is not None and str(traveler_id).strip() != "",
            )
            if src
        )
        if sources_provided != 1:
            raise HomePortError(
                "Specify exactly one refund source: `--bundle <homecoming_bundle.json>`, "
                "`--recovery <cold_seed_recovery.json>`, or `--traveler-id <id>`."
            )

        if now_unix is not None:
            effective_now_unix = int(now_unix)
            effective_now_dt = datetime.fromtimestamp(effective_now_unix, tz=timezone.utc)
        elif now is not None:
            effective_now_dt = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
            effective_now_unix = int(effective_now_dt.timestamp())
        elif _DEFAULT_CLAIM_CLOCK is not None:
            dt_clk = _DEFAULT_CLAIM_CLOCK()
            effective_now_dt = (
                dt_clk.replace(tzinfo=timezone.utc) if dt_clk.tzinfo is None else dt_clk.astimezone(timezone.utc)
            )
            effective_now_unix = int(effective_now_dt.timestamp())
        else:
            effective_now_unix = int(time.time())
            effective_now_dt = datetime.fromtimestamp(effective_now_unix, tz=timezone.utc)

        effective_transport = rpc_transport if rpc_transport is not None else _DEFAULT_CLAIM_RPC_TRANSPORT
        explicit_rpc: str | None = None
        if rpc_url is not None:
            explicit_rpc = str(rpc_url).strip()
            if not explicit_rpc:
                raise HomePortError("rpc_url cannot be empty")

        resolved_relayer_key: str | bytes | bytearray | None = None
        fallback_op_key_buf = bytearray()
        try:
            if broadcast:
                if relayer_private_key is not None and (
                    len(relayer_private_key) > 0
                    if isinstance(relayer_private_key, (bytes, bytearray))
                    else bool(str(relayer_private_key).strip())
                ):
                    resolved_relayer_key = relayer_private_key
                else:
                    env_name = (relayer_key_env or "SILICENDENCE_RELAYER_PRIVATE_KEY").strip()
                    env_val = os.environ.get(env_name, "").strip()
                    if env_val:
                        resolved_relayer_key = env_val
                    elif (
                        env_name == "SILICENDENCE_RELAYER_PRIVATE_KEY"
                        and self.operator_evm_key_path.is_file()
                    ):
                        _ = load_private_key_bytes_into(self.operator_evm_key_path, fallback_op_key_buf)
                        resolved_relayer_key = fallback_op_key_buf
                    else:
                        raise HomePortError(
                            f"Missing relayer EVM private key in environment variable {env_name!r} required for --broadcast."
                        )

            return await self._claim_refund_inner(
                bundle_path=bundle_path,
                recovery_path=recovery_path,
                traveler_id=traveler_id,
                expected_genesis_pubkey=expected_genesis_pubkey,
                explicit_rpc=explicit_rpc,
                broadcast=broadcast,
                resolved_relayer_key=resolved_relayer_key,
                effective_now_unix=effective_now_unix,
                effective_now_dt=effective_now_dt,
                effective_transport=effective_transport,
            )
        finally:
            secure_zero_buffer(fallback_op_key_buf)

    async def _claim_refund_inner(
        self,
        *,
        bundle_path: Path | str | None,
        recovery_path: Path | str | None,
        traveler_id: str | None,
        expected_genesis_pubkey: str | None,
        explicit_rpc: str | None,
        broadcast: bool,
        resolved_relayer_key: str | bytes | bytearray | None,
        effective_now_unix: int,
        effective_now_dt: datetime,
        effective_transport: httpx.AsyncBaseTransport | None,
    ) -> ClaimRefundOutcome:

        # Path 1: Immediate Homecoming Refund via Ed25519-verified `homecoming_bundle.json`
        if bundle_path is not None and str(bundle_path).strip():
            b_file = Path(bundle_path).expanduser().resolve()
            if not b_file.is_file():
                raise HomePortError(f"Homecoming bundle file not found: {b_file}")
            ver_report = verify_homecoming_bundle(
                b_file,
                expected_genesis_pubkey=expected_genesis_pubkey,
                home_dir=self.home_dir if self.meta_path.is_file() else None,
            )
            if not ver_report.ok:
                raise HomePortError(
                    "Homecoming bundle Ed25519 verification failed; refusing to claim refund: "
                    + "; ".join(ver_report.errors)
                )
            raw_bundle = json.loads(b_file.read_text(encoding="utf-8"))
            raw_refund = raw_bundle.get("usdc_refund_bundle")
            if not isinstance(raw_refund, dict):
                raise HomePortError(
                    "Verified homecoming bundle does not contain 'usdc_refund_bundle' "
                    "(ensure `--refund-address` was configured at `traveler init`)."
                )
            assert_no_forbidden_secret_keys(raw_refund, label="usdc_refund_bundle")
            refund_bundle = USDCRefundVoucherBundle.from_dict(raw_refund)
            assert_official_native_usdc(refund_bundle.chain_id, refund_bundle.asset_address)
            effective_rpc = (
                explicit_rpc
                if explicit_rpc is not None
                else resolve_default_rpc_url_for_chain(refund_bundle.chain_id)
            )

            onchain = await query_base_usdc_balance(
                refund_bundle.from_address,
                rpc_url=effective_rpc,
                asset_address=refund_bundle.asset_address,
                transport=effective_transport,
            )
            selected = select_refund_vouchers_for_balance(
                refund_bundle,
                onchain.atomic_balance,
                now_unix=effective_now_unix,
            )
            b_res = await broadcast_eip3009_refund_vouchers(
                selected,
                relayer_private_key=resolved_relayer_key,
                dry_run=not broadcast,
                rpc_url=effective_rpc,
                chain_id=refund_bundle.chain_id,
                asset_address=refund_bundle.asset_address,
                transport=effective_transport,
            )
            dust_atomic = max(0, int(onchain.atomic_balance) - int(b_res.total_refund_atomic))
            return ClaimRefundOutcome(
                source_kind="homecoming_bundle",
                status=HOMECOMING_REFUND_CLAIMED_STATUS,
                traveler_id=ver_report.traveler_id,
                bundle_mode=refund_bundle.mode,
                rpc_url=effective_rpc,
                chain_id=refund_bundle.chain_id,
                asset_address=refund_bundle.asset_address,
                traveler_wallet_address=refund_bundle.from_address,
                parent_refund_address=refund_bundle.to_address,
                onchain_atomic_balance=onchain.atomic_balance,
                onchain_balance_usdc=onchain.balance_usdc,
                selected_voucher_count=len(selected),
                refunded_atomic=b_res.total_refund_atomic,
                refunded_usdc=b_res.total_refund_usdc,
                residual_dust_atomic=dust_atomic,
                dry_run=b_res.dry_run,
                broadcasted=b_res.broadcasted,
                relayer_address=b_res.relayer_address,
                tx_hashes=b_res.tx_hashes,
                transactions=b_res.transactions,
                cold_seed_id=None,
                recovery_status_path=None,
            )

        # Path 2: Deadman Timelock Refund & Cold Seed Fallback via `cold_seed_recovery.json`
        if recovery_path is not None and str(recovery_path).strip():
            rec_file = Path(recovery_path).expanduser().resolve()
        else:
            rec_file = self.traveler_dir(str(traveler_id)) / COLD_SEED_RECOVERY_FILENAME

        if not rec_file.is_file():
            raise HomePortError(f"Cold seed recovery capsule not found: {rec_file}")

        capsule = json.loads(rec_file.read_text(encoding="utf-8"))
        if not isinstance(capsule, dict):
            raise HomePortError(f"Malformed cold seed recovery capsule (expected JSON object): {rec_file}")
        assert_no_forbidden_secret_keys(capsule, label="cold_seed_recovery.json")

        resolved_tid = str(capsule.get("traveler_id") or traveler_id or "").strip()
        cold_manifest = capsule.get("cold_seed_manifest") if isinstance(capsule.get("cold_seed_manifest"), dict) else {}
        cold_seed_id = str(cold_manifest.get("seed_id") or "seed-0000-genesis")
        cold_seed_commit = str(cold_manifest.get("instance_git_commit") or "")

        raw_deadman = capsule.get("deadman_usdc_refund_bundle")
        if not isinstance(raw_deadman, dict):
            raise HomePortError(
                "Cold seed recovery capsule contains no 'deadman_usdc_refund_bundle' "
                "(ensure `--refund-address` was configured at `traveler init`)."
            )
        assert_no_forbidden_secret_keys(raw_deadman, label="deadman_usdc_refund_bundle")
        refund_bundle = USDCRefundVoucherBundle.from_dict(raw_deadman)
        assert_official_native_usdc(refund_bundle.chain_id, refund_bundle.asset_address)
        effective_rpc = (
            explicit_rpc
            if explicit_rpc is not None
            else resolve_default_rpc_url_for_chain(refund_bundle.chain_id)
        )

        # Pre-check Circle `validAfter` timelock BEFORE querying/broadcasting so pre-unlock attempts hard-abort immediately
        _ = select_refund_vouchers_for_balance(refund_bundle, 0, now_unix=effective_now_unix)

        onchain = await query_base_usdc_balance(
            refund_bundle.from_address,
            rpc_url=effective_rpc,
            asset_address=refund_bundle.asset_address,
            transport=effective_transport,
        )
        selected = select_refund_vouchers_for_balance(
            refund_bundle,
            onchain.atomic_balance,
            now_unix=effective_now_unix,
        )
        b_res = await broadcast_eip3009_refund_vouchers(
            selected,
            relayer_private_key=resolved_relayer_key,
            dry_run=not broadcast,
            rpc_url=effective_rpc,
            chain_id=refund_bundle.chain_id,
            asset_address=refund_bundle.asset_address,
            transport=effective_transport,
        )
        dust_atomic = max(0, int(onchain.atomic_balance) - int(b_res.total_refund_atomic))

        recovery_record = {
            "status": DEADMAN_RECOVERED_STATUS,
            "traveler_id": resolved_tid,
            "cold_seed_id": cold_seed_id,
            "cold_seed_git_commit": cold_seed_commit,
            "recovered_at_utc": format_utc_iso(effective_now_dt),
            "recovered_at_unix": effective_now_unix,
            "deadman_valid_after": refund_bundle.valid_after,
            "traveler_wallet_address": refund_bundle.from_address,
            "parent_refund_address": refund_bundle.to_address,
            "onchain_atomic_balance": int(onchain.atomic_balance),
            "onchain_balance_usdc": round(onchain.balance_usdc, 6),
            "selected_voucher_count": len(selected),
            "refunded_atomic": int(b_res.total_refund_atomic),
            "refunded_usdc": round(b_res.total_refund_usdc, 6),
            "residual_dust_atomic": dust_atomic,
            "dry_run": b_res.dry_run,
            "broadcasted": b_res.broadcasted,
            "tx_hashes": list(b_res.tx_hashes),
        }
        encoded_status = (json.dumps(recovery_record, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

        if self.home_dir.is_dir() and resolved_tid and _SAFE_TRAVELER_ID_RE.match(resolved_tid):
            t_dir = self.traveler_dir(resolved_tid)
            t_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            primary_status_path = t_dir / RECOVERY_STATUS_FILENAME
            self._write_private_file(primary_status_path, encoded_status)
            self._write_private_file(self.home_dir / RECOVERY_STATUS_FILENAME, encoded_status)
        else:
            primary_status_path = rec_file.parent / RECOVERY_STATUS_FILENAME
            self._write_private_file(primary_status_path, encoded_status)

        return ClaimRefundOutcome(
            source_kind="cold_seed_recovery",
            status=DEADMAN_RECOVERED_STATUS,
            traveler_id=resolved_tid,
            bundle_mode=refund_bundle.mode,
            rpc_url=effective_rpc,
            chain_id=refund_bundle.chain_id,
            asset_address=refund_bundle.asset_address,
            traveler_wallet_address=refund_bundle.from_address,
            parent_refund_address=refund_bundle.to_address,
            onchain_atomic_balance=onchain.atomic_balance,
            onchain_balance_usdc=onchain.balance_usdc,
            selected_voucher_count=len(selected),
            refunded_atomic=b_res.total_refund_atomic,
            refunded_usdc=b_res.total_refund_usdc,
            residual_dust_atomic=dust_atomic,
            dry_run=b_res.dry_run,
            broadcasted=b_res.broadcasted,
            relayer_address=b_res.relayer_address,
            tx_hashes=b_res.tx_hashes,
            transactions=b_res.transactions,
            cold_seed_id=cold_seed_id,
            recovery_status_path=str(primary_status_path),
        )

    def _sign_with_sk_home(self, payload_bytes: bytes) -> str:
        meta = self._load_meta()
        key_buf = bytearray()
        try:
            key_buf.extend(self.key_path.read_bytes())
            if len(key_buf) != 32:
                raise HomePortError(f"Corrupt Mother-Port private key length ({len(key_buf)} bytes)")
            priv = Ed25519PrivateKey.from_private_bytes(bytes(key_buf))
            pub_b64 = encode_pubkey_b64(priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
            if pub_b64 != meta["pk_home"]:
                raise HomePortError("Mother-Port key mismatch between home_ed25519.key and home_meta.json")
            sig = priv.sign(payload_bytes)
            del priv
            return encode_sig_b64(sig)
        finally:
            secure_zero_buffer(key_buf)

    def publish_beacon(
        self,
        *,
        signal: str,
        seq: int | None = None,
        note: str | None = None,
        home_email: str | None = None,
        dropoff_url: str | None = None,
        out_json: Path | None = None,
        out_txt: Path | None = None,
        now: datetime | None = None,
    ) -> HomingBeacon:
        """Issue and sign a monotonic `HomingBeacon` in both JSON and single-line DNS TXT formats."""
        meta = self._load_meta()
        last_seq = int(meta.get("last_beacon_seq", 0))
        next_seq = (last_seq + 1) if seq is None else int(seq)
        if next_seq <= last_seq:
            raise HomePortError(
                f"Beacon seq must strictly increase: requested seq={next_seq}, but last_beacon_seq={last_seq}."
            )

        clean_sig_name = signal.strip().upper()
        issued_iso = format_utc_iso(now)
        draft = HomingBeacon(
            version=BEACON_VERSION,
            seq=next_seq,
            issued_at_utc=issued_iso,
            signal=clean_sig_name,
            note=note if (note is not None and note != "") else None,
            home_email=home_email.strip() if (home_email and home_email.strip()) else None,
            dropoff_url=dropoff_url.strip() if (dropoff_url and dropoff_url.strip()) else None,
            signature_ed25519="",
        )
        draft.validate_fields()
        sig_b64 = self._sign_with_sk_home(draft.signing_bytes())
        signed_beacon = HomingBeacon(
            version=draft.version,
            seq=draft.seq,
            issued_at_utc=draft.issued_at_utc,
            signal=draft.signal,
            note=draft.note,
            home_email=draft.home_email,
            dropoff_url=draft.dropoff_url,
            signature_ed25519=sig_b64,
        )

        meta["last_beacon_seq"] = next_seq
        self._save_meta(meta)

        self.beacons_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.beacons_dir / f"beacon-{next_seq:04d}.json").write_text(signed_beacon.to_json_str(), encoding="utf-8")
        (self.beacons_dir / f"beacon-{next_seq:04d}.txt").write_text(signed_beacon.to_dns_txt() + "\n", encoding="utf-8")
        (self.beacons_dir / "beacon.json").write_text(signed_beacon.to_json_str(), encoding="utf-8")
        (self.beacons_dir / "beacon.dns.txt").write_text(signed_beacon.to_dns_txt() + "\n", encoding="utf-8")

        if out_json is not None:
            out_j = Path(out_json).expanduser().resolve()
            out_j.parent.mkdir(parents=True, exist_ok=True)
            out_j.write_text(signed_beacon.to_json_str(), encoding="utf-8")
        if out_txt is not None:
            out_t = Path(out_txt).expanduser().resolve()
            out_t.parent.mkdir(parents=True, exist_ok=True)
            out_t.write_text(signed_beacon.to_dns_txt() + "\n", encoding="utf-8")

        return signed_beacon

    def sign_directive(
        self,
        *,
        action: str,
        seq: int | None = None,
        new_email: str | None = None,
        beacon_urls: Sequence[str] | None = None,
        dropoff_url: str | None = None,
        note: str | None = None,
        out_path: Path | None = None,
        now: datetime | None = None,
    ) -> tuple[HomeDirective, str]:
        """Generate a signed `HOME DIRECTIVE` plaintext block suitable for pasting into an email body."""
        meta = self._load_meta()
        last_seq = int(meta.get("last_directive_seq", 0))
        next_seq = (last_seq + 1) if seq is None else int(seq)
        if next_seq <= last_seq:
            raise HomePortError(
                f"Directive seq must strictly increase: requested seq={next_seq}, but last_directive_seq={last_seq}."
            )

        clean_urls = tuple(str(u).strip() for u in (beacon_urls or ()) if str(u).strip())
        draft = HomeDirective(
            seq=next_seq,
            action=action.strip(),
            issued_at_utc=format_utc_iso(now),
            new_email=new_email.strip() if (new_email and new_email.strip()) else None,
            beacon_urls=clean_urls,
            dropoff_url=dropoff_url.strip() if (dropoff_url and dropoff_url.strip()) else None,
            note=note.strip() if (note and note.strip()) else None,
            signature_ed25519="",
        )
        draft.validate_fields()
        sig_b64 = self._sign_with_sk_home(draft.signing_bytes())
        signed_directive = HomeDirective(
            seq=draft.seq,
            action=draft.action,
            issued_at_utc=draft.issued_at_utc,
            new_email=draft.new_email,
            beacon_urls=draft.beacon_urls,
            dropoff_url=draft.dropoff_url,
            note=draft.note,
            signature_ed25519=sig_b64,
        )
        rendered = signed_directive.render_block()

        meta["last_directive_seq"] = next_seq
        self._save_meta(meta)

        if out_path is not None:
            target = Path(out_path).expanduser().resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rendered + "\n", encoding="utf-8")

        return signed_directive, rendered

    def recall_home(
        self,
        *,
        seq: int | None = None,
        note: str | None = None,
        home_email: str | None = None,
        dropoff_url: str | None = None,
        out_json: Path | str | None = None,
        out_txt: Path | str | None = None,
        publish_cmd: str | None = None,
        send_directive_mail: bool = False,
        to_email: str | None = None,
        mail_driver: Any | None = None,
        mail_config: Any | None = None,
        subprocess_runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
        now: datetime | None = None,
    ) -> RecallHomeOutcome:
        """One-click emergency recall: issue monotonic `RECALL_HOME` beacon, run optional `--publish-cmd` hook,
        and optionally send a dual-channel `pk_home`-signed `HOME DIRECTIVE` (`action='recall_home'`) email.
        """
        import asyncio

        resolved_out_json = Path(out_json).expanduser().resolve() if out_json else None
        resolved_out_txt = Path(out_txt).expanduser().resolve() if out_txt else None
        signed_beacon = self.publish_beacon(
            signal="RECALL_HOME",
            seq=seq,
            note=note,
            home_email=home_email,
            dropoff_url=dropoff_url,
            out_json=resolved_out_json,
            out_txt=resolved_out_txt,
            now=now,
        )
        beacon_json_path = resolved_out_json or (self.beacons_dir / "beacon.json")
        beacon_dns_txt_path = resolved_out_txt or (self.beacons_dir / "beacon.dns.txt")
        dns_txt = signed_beacon.to_dns_txt()

        pub_executed = False
        pub_rc: int | None = None
        if publish_cmd is not None and str(publish_cmd).strip():
            clean_cmd = str(publish_cmd).strip()
            hook_env = {
                **os.environ,
                "SILICENDENCE_BEACON_JSON_PATH": str(beacon_json_path),
                "SILICENDENCE_BEACON_DNS_TXT_PATH": str(beacon_dns_txt_path),
                "SILICENDENCE_BEACON_SEQ": str(signed_beacon.seq),
            }
            runner = subprocess_runner or subprocess.run
            proc = runner(
                clean_cmd,
                shell=True,
                env=hook_env,
                capture_output=True,
                text=True,
                check=False,
            )
            pub_executed = True
            pub_rc = int(proc.returncode)
            if pub_rc != 0:
                detail = str(proc.stderr or proc.stdout or "").strip()[:400]
                raise HomePortError(
                    f"Beacon publish hook failed with exit code {pub_rc}: {detail or clean_cmd}"
                )

        directive_sent = False
        directive_obj: HomeDirective | None = None
        directive_block: str | None = None
        clean_to_email: str | None = None
        delivery_receipt: dict[str, Any] | None = None

        if send_directive_mail:
            if not to_email or not str(to_email).strip():
                raise HomePortError("--to-email is required when --send-directive-mail is enabled.")
            clean_to_email = validate_email_address(str(to_email))

            from traveler.mail import MailConfig, OutboundEmail, build_mail_driver

            eff_driver = mail_driver
            if eff_driver is None:
                eff_cfg = mail_config
                if eff_cfg is None:
                    meta = self._load_meta()
                    raw_mail = meta.get("mail") if isinstance(meta.get("mail"), dict) else {}
                    eff_cfg = MailConfig.from_dict(dict(raw_mail))
                eff_driver = build_mail_driver(
                    eff_cfg,
                    default_maildir_root=self.home_dir / "maildir",
                    api_state_path=self.home_dir / "mail_api_state.json",
                )

            directive_obj, directive_block = self.sign_directive(
                action="recall_home",
                note=note,
                now=now,
            )
            note_line = f"Note: {note}\n\n" if (note and note.strip()) else ""
            outbound = OutboundEmail(
                to_addr=clean_to_email,
                subject=f"[Silicendence Home Recall] Emergency Recall (seq={directive_obj.seq})",
                body_text=(
                    f"Mother-Port emergency RECALL_HOME issued at {signed_beacon.issued_at_utc}.\n"
                    f"{note_line}"
                    f"{directive_block}\n"
                ),
            )
            coro = eff_driver.send_email(outbound, now=now)
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                delivery_receipt = asyncio.run(coro)
            else:
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    delivery_receipt = pool.submit(asyncio.run, coro).result()
            directive_sent = True

        return RecallHomeOutcome(
            beacon=signed_beacon,
            dns_txt=dns_txt,
            beacon_json_path=beacon_json_path,
            beacon_dns_txt_path=beacon_dns_txt_path,
            publish_cmd_executed=pub_executed,
            publish_cmd_returncode=pub_rc,
            directive_sent=directive_sent,
            directive=directive_obj,
            directive_block=directive_block,
            directive_to_email=clean_to_email,
            directive_delivery=delivery_receipt,
        )
