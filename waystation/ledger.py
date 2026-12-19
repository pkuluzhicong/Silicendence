"""Waystation SQLite WAL integer `nano_usd` prepaid ledger and directory isolation guard.

All monetary balances and deductions are stored strictly as 64-bit integers in `nano_usd`:
- `$1.00 = 1_000_000_000 nano_usd`
- `1 atomic USDC (10^-6 USDC) = 1_000 nano_usd`
"""

from __future__ import annotations

import asyncio
import concurrent.futures
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
from typing import Any

from harness.config import DataIsolationError, REPO_ROOT
from harness.git_repo import format_utc_iso
from harness.signer import RotationCertificate, decode_pubkey, encode_pubkey_b64
from harness.x402 import (
    OFFICIAL_NATIVE_USDC_BY_CHAIN_ID,
    POLYGON_MAINNET_CAIP2,
    assert_official_native_usdc,
    normalize_evm_checksum_address,
    normalize_x402_network,
)

NANO_USD_PER_USD = 1_000_000_000
NANO_USD_PER_ATOMIC_USDC = 1_000
WAYSTATION_DB_FILENAME = "waystation.sqlite3"
WAYSTATION_CONFIG_FILENAME = "waystation_config.json"
NONCE_RETENTION_SECONDS = 600

_DEC_NANO_PER_USD = Decimal(NANO_USD_PER_USD)
_SAFE_TRAVELER_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_SAFE_EMAIL_RE = re.compile(r"^[^@\s\r\n]+@[^@\s\r\n]+\.[^@\s\r\n]+$")
logger = logging.getLogger("silicendence.waystation.ledger")


class WaystationError(RuntimeError):
    """Base error for Waystation server, ledger, authentication, and client settlement."""


class WaystationLedgerError(WaystationError):
    """Raised when a Waystation SQLite ledger constraint or state invariant fails."""


class WaystationTopupConflictError(WaystationLedgerError):
    """Raised when an EIP-3009 topup nonce conflicts with a different traveler or parameters."""


def atomic_usdc_to_nano_usd(atomic_amount: int) -> int:
    val = int(atomic_amount)
    if val < 0:
        raise ValueError(f"atomic_amount must be non-negative (got {atomic_amount})")
    return val * NANO_USD_PER_ATOMIC_USDC


def usd_to_nano_usd(amount_usd: int | float | str | Decimal) -> int:
    try:
        dec = amount_usd if isinstance(amount_usd, Decimal) else Decimal(str(amount_usd))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid USD amount {amount_usd!r}: {exc}") from exc
    if not dec.is_finite() or dec < 0:
        raise ValueError(f"USD amount must be finite and non-negative (got {amount_usd!r})")
    return int((dec * _DEC_NANO_PER_USD).to_integral_value(rounding=ROUND_HALF_UP))


def nano_usd_to_usd_float(nano_usd: int) -> float:
    return float(Decimal(int(nano_usd)) / _DEC_NANO_PER_USD)


def format_nano_usd(nano_usd: int) -> str:
    sign = "-" if int(nano_usd) < 0 else ""
    abs_val = abs(int(nano_usd))
    whole = abs_val // NANO_USD_PER_USD
    frac = abs_val % NANO_USD_PER_USD
    return f"{sign}{whole}.{frac:09d}"


def _paths_overlap(a: Path, b: Path) -> bool:
    return a == b or b in a.parents or a in b.parents


def resolve_waystation_dir(
    explicit_dir: str | Path | None = None,
    *,
    data_dir: str | Path | None = None,
    home_dir: str | Path | None = None,
) -> Path:
    """Resolve `--waystation-dir` (env `SILICENDENCE_WAYSTATION_DIR`, default `~/.silicendence-waystation`).

    Enforces strict physical separation from the public code repository, `$SILICENDENCE_DATA_DIR`,
    and `--home-dir` (`$SILICENDENCE_HOME_DIR`). Raises `DataIsolationError` on any overlap.
    """
    if explicit_dir is not None and str(explicit_dir).strip():
        raw = Path(explicit_dir)
    else:
        env_ws = os.environ.get("SILICENDENCE_WAYSTATION_DIR", "").strip()
        raw = Path(env_ws) if env_ws else (Path.home() / ".silicendence-waystation")

    resolved = raw.expanduser().resolve()
    repo_resolved = REPO_ROOT.resolve()
    if resolved == repo_resolved or repo_resolved in resolved.parents:
        raise DataIsolationError(
            f"Waystation directory ({resolved}) must reside outside the public code repository ({repo_resolved})."
        )

    data_candidates: list[Path] = []
    if data_dir is not None and str(data_dir).strip():
        data_candidates.append(Path(data_dir).expanduser().resolve())
    env_data = os.environ.get("SILICENDENCE_DATA_DIR", "").strip()
    if env_data:
        data_candidates.append(Path(env_data).expanduser().resolve())
    else:
        data_candidates.append((Path.home() / ".silicendence").expanduser().resolve())

    for d_cand in data_candidates:
        if _paths_overlap(resolved, d_cand):
            raise DataIsolationError(
                f"Waystation directory ({resolved}) must be physically isolated from traveler data_dir ({d_cand})."
            )

    home_candidates: list[Path] = []
    if home_dir is not None and str(home_dir).strip():
        home_candidates.append(Path(home_dir).expanduser().resolve())
    env_home = os.environ.get("SILICENDENCE_HOME_DIR", "").strip()
    if env_home:
        home_candidates.append(Path(env_home).expanduser().resolve())
    else:
        home_candidates.append((Path.home() / ".silicendence-home").expanduser().resolve())

    for h_cand in home_candidates:
        if _paths_overlap(resolved, h_cand):
            raise DataIsolationError(
                f"Waystation directory ({resolved}) must be physically isolated from Mother-Port home_dir ({h_cand})."
            )

    return resolved


def normalize_allowed_chain_spec(raw_chain: str) -> tuple[str, ...]:
    """Normalize `'polygon'`, `'base'`, `'both'`, `'eip155:137'`, or `'eip155:8453'` into canonical CAIP-2 tuple."""
    cleaned = str(raw_chain or "polygon").strip().lower()
    if cleaned == "both":
        return ("eip155:137", "eip155:8453")
    caip2, chain_id = normalize_x402_network(cleaned)
    if chain_id not in OFFICIAL_NATIVE_USDC_BY_CHAIN_ID:
        raise ValueError(
            f"Unsupported Waystation settlement chain {raw_chain!r} ({caip2}); expected 'polygon', 'base', or 'both'."
        )
    return (caip2,)


@dataclass(frozen=True)
class TravelerAccountRecord:
    """Whitelisted Traveler prepaid account row stored in `waystation.sqlite3`."""

    traveler_id: str
    genesis_pubkey: str
    active_pubkey: str
    active_epoch: int
    rotation_chain_json: str
    payment_wallet_address: str
    allowed_network: str
    balance_nano_usd: int
    total_topped_up_nano_usd: int
    total_spent_nano_usd: int
    status: str
    created_at_utc: str
    updated_at_utc: str
    closed_at_utc: str | None = None
    traveler_email: str = ""
    openrouter_key_hash: str = ""
    openrouter_child_api_key: str = field(default="", repr=False)
    openrouter_key_label: str = ""
    openrouter_limit_usd: float = 0.0
    waystation_token_sha256: str = field(default="", repr=False)

    @property
    def balance_usd(self) -> float:
        return round(nano_usd_to_usd_float(self.balance_nano_usd), 9)

    @property
    def total_topped_up_usd(self) -> float:
        return round(nano_usd_to_usd_float(self.total_topped_up_nano_usd), 9)

    @property
    def total_spent_usd(self) -> float:
        return round(nano_usd_to_usd_float(self.total_spent_nano_usd), 9)

    def to_sanitized_dict(self) -> dict[str, Any]:
        """Return a zero-secret representation (`openrouter_child_api_key` is strictly excluded)."""
        return {
            "traveler_id": self.traveler_id,
            "traveler_email": self.traveler_email,
            "genesis_pubkey": self.genesis_pubkey,
            "active_pubkey": self.active_pubkey,
            "active_epoch": int(self.active_epoch),
            "payment_wallet_address": self.payment_wallet_address,
            "allowed_network": self.allowed_network,
            "balance_nano_usd": int(self.balance_nano_usd),
            "balance_usd": self.balance_usd,
            "total_topped_up_nano_usd": int(self.total_topped_up_nano_usd),
            "total_topped_up_usd": self.total_topped_up_usd,
            "total_spent_nano_usd": int(self.total_spent_nano_usd),
            "total_spent_usd": self.total_spent_usd,
            "openrouter_key_hash": self.openrouter_key_hash,
            "openrouter_key_label": self.openrouter_key_label,
            "openrouter_limit_usd": round(float(self.openrouter_limit_usd), 6),
            "status": self.status,
            "created_at_utc": self.created_at_utc,
            "updated_at_utc": self.updated_at_utc,
            "closed_at_utc": self.closed_at_utc,
        }


@dataclass(frozen=True)
class TopupReceiptRecord:
    """Idempotent EIP-3009 on-chain topup receipt stored in `topup_receipts`."""

    chain_id: int
    asset_address: str
    nonce_hex: str
    traveler_id: str
    from_address: str
    to_address: str
    atomic_amount: int
    credited_nano_usd: int
    tx_hash: str
    created_at_utc: str
    balance_after_nano_usd: int
    idempotent_replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "chain_id": int(self.chain_id),
            "asset_address": self.asset_address,
            "nonce_hex": self.nonce_hex,
            "traveler_id": self.traveler_id,
            "from_address": self.from_address,
            "to_address": self.to_address,
            "atomic_amount": int(self.atomic_amount),
            "amount_usdc": round(self.atomic_amount / 1_000_000.0, 6),
            "credited_nano_usd": int(self.credited_nano_usd),
            "credited_usd": round(nano_usd_to_usd_float(self.credited_nano_usd), 9),
            "tx_hash": self.tx_hash,
            "created_at_utc": self.created_at_utc,
            "balance_nano_usd": int(self.balance_after_nano_usd),
            "balance_usd": round(nano_usd_to_usd_float(self.balance_after_nano_usd), 9),
            "idempotent_replay": bool(self.idempotent_replay),
        }


@dataclass(frozen=True)
class UsageEventRecord:
    """Zero-prompt-content inference accounting event stored in `usage_events`."""

    id: int
    traveler_id: str
    endpoint: str
    requested_model: str
    response_model: str
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cost_nano_usd: int
    balance_after_nano_usd: int
    created_at_utc: str
    upstream_cost_nano_usd: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class OrganSubsidizedEventRecord:
    """Mother-port organ-subsidized accounting event (`$0.000000` charged to Traveler personal balance)."""

    id: int
    traveler_id: str
    endpoint: str
    requested_model: str
    response_model: str
    organ_input_tokens: int
    organ_cost_nano_usd: int
    balance_after_nano_usd: int
    created_at_utc: str
    organ_output_tokens: int = 0
    traveler_billed_cost_nano_usd: int = 0

    @property
    def organ_cost_usd(self) -> float:
        return round(nano_usd_to_usd_float(self.organ_cost_nano_usd), 9)

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "organ_subsidized": True,
            "organ_cost_usd": self.organ_cost_usd,
            "traveler_billed_cost_usd": 0.0,
        }


class WaystationLedger:
    """SQLite WAL integer `nano_usd` ledger for whitelisted Traveler accounts."""

    def __init__(
        self,
        waystation_dir: str | Path | None = None,
        *,
        data_dir: str | Path | None = None,
        home_dir: str | Path | None = None,
    ) -> None:
        self.waystation_dir = resolve_waystation_dir(
            waystation_dir,
            data_dir=data_dir,
            home_dir=home_dir,
        )
        self.db_path = self.waystation_dir / WAYSTATION_DB_FILENAME
        self._ensure_storage_and_schema()

    def _ensure_storage_and_schema(self) -> None:
        self.waystation_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.waystation_dir, 0o700)

        if not self.db_path.exists():
            fd = os.open(str(self.db_path), os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(fd)
        os.chmod(self.db_path, 0o600)

        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS travelers (
                    traveler_id TEXT PRIMARY KEY,
                    genesis_pubkey TEXT NOT NULL,
                    active_pubkey TEXT NOT NULL,
                    active_epoch INTEGER NOT NULL DEFAULT 0,
                    rotation_chain_json TEXT NOT NULL DEFAULT '[]',
                    payment_wallet_address TEXT NOT NULL DEFAULT '',
                    allowed_network TEXT NOT NULL DEFAULT 'eip155:137',
                    balance_nano_usd INTEGER NOT NULL DEFAULT 0,
                    total_topped_up_nano_usd INTEGER NOT NULL DEFAULT 0,
                    total_spent_nano_usd INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    created_at_utc TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL,
                    closed_at_utc TEXT,
                    traveler_email TEXT NOT NULL DEFAULT '',
                    openrouter_key_hash TEXT NOT NULL DEFAULT '',
                    openrouter_child_api_key TEXT NOT NULL DEFAULT '',
                    openrouter_key_label TEXT NOT NULL DEFAULT '',
                    openrouter_limit_usd REAL NOT NULL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS request_nonces (
                    traveler_id TEXT NOT NULL,
                    nonce TEXT NOT NULL,
                    timestamp_unix INTEGER NOT NULL,
                    PRIMARY KEY (traveler_id, nonce)
                );

                CREATE INDEX IF NOT EXISTS idx_request_nonces_ts
                    ON request_nonces (timestamp_unix);

                CREATE TABLE IF NOT EXISTS topup_receipts (
                    chain_id INTEGER NOT NULL,
                    asset_address TEXT NOT NULL,
                    nonce_hex TEXT NOT NULL,
                    traveler_id TEXT NOT NULL,
                    from_address TEXT NOT NULL,
                    to_address TEXT NOT NULL,
                    atomic_amount INTEGER NOT NULL,
                    credited_nano_usd INTEGER NOT NULL,
                    tx_hash TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    PRIMARY KEY (chain_id, asset_address, nonce_hex)
                );

                CREATE INDEX IF NOT EXISTS idx_topup_receipts_traveler
                    ON topup_receipts (traveler_id, created_at_utc);

                CREATE TABLE IF NOT EXISTS usage_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    traveler_id TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    requested_model TEXT NOT NULL,
                    response_model TEXT NOT NULL,
                    prompt_tokens INTEGER NOT NULL,
                    completion_tokens INTEGER NOT NULL,
                    cached_tokens INTEGER NOT NULL,
                    upstream_cost_nano_usd INTEGER NOT NULL DEFAULT 0,
                    cost_nano_usd INTEGER NOT NULL,
                    balance_after_nano_usd INTEGER NOT NULL,
                    created_at_utc TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_usage_events_traveler
                    ON usage_events (traveler_id, id);

                CREATE TABLE IF NOT EXISTS organ_subsidized_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    traveler_id TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    requested_model TEXT NOT NULL,
                    response_model TEXT NOT NULL,
                    organ_input_tokens INTEGER NOT NULL DEFAULT 0,
                    organ_output_tokens INTEGER NOT NULL DEFAULT 0,
                    organ_cost_nano_usd INTEGER NOT NULL DEFAULT 0,
                    balance_after_nano_usd INTEGER NOT NULL DEFAULT 0,
                    created_at_utc TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_organ_subsidized_events_traveler
                    ON organ_subsidized_events (traveler_id, id);

                CREATE TABLE IF NOT EXISTS organ_credentials (
                    organ_id TEXT PRIMARY KEY,
                    openrouter_key_hash TEXT NOT NULL DEFAULT '',
                    openrouter_child_api_key TEXT NOT NULL DEFAULT '',
                    openrouter_key_label TEXT NOT NULL DEFAULT '',
                    openrouter_limit_usd REAL NOT NULL DEFAULT 0.0,
                    updated_at_utc TEXT NOT NULL
                );
                """
            )
            traveler_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(travelers);").fetchall()
            }
            for col_name, col_ddl in (
                ("traveler_email", "TEXT NOT NULL DEFAULT ''"),
                ("openrouter_key_hash", "TEXT NOT NULL DEFAULT ''"),
                ("openrouter_child_api_key", "TEXT NOT NULL DEFAULT ''"),
                ("openrouter_key_label", "TEXT NOT NULL DEFAULT ''"),
                ("openrouter_limit_usd", "REAL NOT NULL DEFAULT 0.0"),
                ("waystation_token_sha256", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in traveler_cols:
                    conn.execute(f"ALTER TABLE travelers ADD COLUMN {col_name} {col_ddl};")

            usage_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(usage_events);").fetchall()
            }
            if "upstream_cost_nano_usd" not in usage_cols:
                conn.execute(
                    "ALTER TABLE usage_events ADD COLUMN upstream_cost_nano_usd INTEGER NOT NULL DEFAULT 0;"
                )
                conn.execute(
                    "UPDATE usage_events SET upstream_cost_nano_usd = cost_nano_usd "
                    "WHERE upstream_cost_nano_usd = 0 AND cost_nano_usd > 0;"
                )
            organ_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(organ_subsidized_events);").fetchall()
            }
            if "organ_output_tokens" not in organ_cols:
                conn.execute(
                    "ALTER TABLE organ_subsidized_events ADD COLUMN organ_output_tokens INTEGER NOT NULL DEFAULT 0;"
                )
            conn.commit()
        finally:
            conn.close()
        os.chmod(self.db_path, 0o600)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @staticmethod
    def _row_to_traveler(row: sqlite3.Row) -> TravelerAccountRecord:
        keys = row.keys()
        return TravelerAccountRecord(
            traveler_id=str(row["traveler_id"]),
            genesis_pubkey=str(row["genesis_pubkey"]),
            active_pubkey=str(row["active_pubkey"]),
            active_epoch=int(row["active_epoch"]),
            rotation_chain_json=str(row["rotation_chain_json"]),
            payment_wallet_address=str(row["payment_wallet_address"] or ""),
            allowed_network=str(row["allowed_network"] or POLYGON_MAINNET_CAIP2),
            balance_nano_usd=int(row["balance_nano_usd"]),
            total_topped_up_nano_usd=int(row["total_topped_up_nano_usd"]),
            total_spent_nano_usd=int(row["total_spent_nano_usd"]),
            status=str(row["status"]),
            created_at_utc=str(row["created_at_utc"]),
            updated_at_utc=str(row["updated_at_utc"]),
            closed_at_utc=str(row["closed_at_utc"]) if row["closed_at_utc"] is not None else None,
            traveler_email=str(row["traveler_email"] or "") if "traveler_email" in keys else "",
            openrouter_key_hash=str(row["openrouter_key_hash"] or "") if "openrouter_key_hash" in keys else "",
            openrouter_child_api_key=(
                str(row["openrouter_child_api_key"] or "") if "openrouter_child_api_key" in keys else ""
            ),
            openrouter_key_label=str(row["openrouter_key_label"] or "") if "openrouter_key_label" in keys else "",
            openrouter_limit_usd=float(row["openrouter_limit_usd"] or 0.0) if "openrouter_limit_usd" in keys else 0.0,
            waystation_token_sha256=(
                str(row["waystation_token_sha256"] or "") if "waystation_token_sha256" in keys else ""
            ),
        )

    def register_traveler(
        self,
        *,
        traveler_id: str,
        genesis_pubkey: str,
        payment_wallet_address: str | None = None,
        allowed_network: str = POLYGON_MAINNET_CAIP2,
        traveler_email: str = "",
        allow_wallet_rotation: bool = False,
        now: datetime | None = None,
    ) -> TravelerAccountRecord:
        """Register or idempotently verify a whitelisted Traveler genesis identity in `travelers`."""
        clean_id = str(traveler_id or "").strip()
        if not clean_id or not _SAFE_TRAVELER_ID_RE.match(clean_id):
            raise ValueError(f"Invalid traveler_id: {traveler_id!r}")

        clean_email = str(traveler_email or "").strip()
        if clean_email and (len(clean_email) > 254 or not _SAFE_EMAIL_RE.match(clean_email)):
            raise ValueError(f"Invalid traveler_email: {traveler_email!r}")

        canonical_pk0 = encode_pubkey_b64(decode_pubkey(genesis_pubkey))
        clean_wallet = (
            normalize_evm_checksum_address(payment_wallet_address, field_label="payment_wallet_address")
            if (payment_wallet_address is not None and str(payment_wallet_address).strip())
            else ""
        )
        raw_net = str(allowed_network or POLYGON_MAINNET_CAIP2).strip().lower()
        if raw_net == "both":
            norm_net = "both"
        else:
            norm_chains = normalize_allowed_chain_spec(raw_net)
            norm_net = norm_chains[0] if len(norm_chains) == 1 else "both"

        now_iso = format_utc_iso(now or datetime.now(timezone.utc))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing_row = conn.execute(
                "SELECT * FROM travelers WHERE traveler_id = ?",
                (clean_id,),
            ).fetchone()
            if existing_row is not None:
                existing = self._row_to_traveler(existing_row)
                if decode_pubkey(existing.genesis_pubkey) != decode_pubkey(canonical_pk0):
                    conn.execute("ROLLBACK;")
                    raise WaystationLedgerError(
                        f"Traveler '{clean_id}' is already registered with a different genesis_pubkey."
                    )
                updated_wallet = existing.payment_wallet_address
                if clean_wallet:
                    if updated_wallet and updated_wallet.lower() != clean_wallet.lower() and not allow_wallet_rotation:
                        conn.execute("ROLLBACK;")
                        raise WaystationLedgerError(
                            f"Traveler '{clean_id}' is already bound to wallet {updated_wallet} (!= {clean_wallet})."
                        )
                    updated_wallet = clean_wallet
                updated_email = clean_email or existing.traveler_email
                conn.execute(
                    """
                    UPDATE travelers
                       SET payment_wallet_address = ?,
                           allowed_network = ?,
                           traveler_email = ?,
                           status = 'ACTIVE',
                           closed_at_utc = NULL,
                           updated_at_utc = ?
                     WHERE traveler_id = ?
                    """,
                    (updated_wallet, norm_net, updated_email, now_iso, clean_id),
                )
                row = conn.execute("SELECT * FROM travelers WHERE traveler_id = ?", (clean_id,)).fetchone()
                conn.execute("COMMIT;")
                assert row is not None
                return self._row_to_traveler(row)

            conn.execute(
                """
                INSERT INTO travelers (
                    traveler_id, genesis_pubkey, active_pubkey, active_epoch,
                    rotation_chain_json, payment_wallet_address, allowed_network,
                    balance_nano_usd, total_topped_up_nano_usd, total_spent_nano_usd,
                    status, created_at_utc, updated_at_utc, closed_at_utc,
                    traveler_email
                ) VALUES (?, ?, ?, 0, '[]', ?, ?, 0, 0, 0, 'ACTIVE', ?, ?, NULL, ?)
                """,
                (clean_id, canonical_pk0, canonical_pk0, clean_wallet, norm_net, now_iso, now_iso, clean_email),
            )
            row = conn.execute("SELECT * FROM travelers WHERE traveler_id = ?", (clean_id,)).fetchone()
            conn.execute("COMMIT;")
            assert row is not None
            return self._row_to_traveler(row)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def reopen_traveler(
        self,
        *,
        traveler_id: str,
        payment_wallet_address: str | None = None,
        allowed_network: str | None = None,
        traveler_email: str | None = None,
        allow_wallet_rotation: bool = True,
        now: datetime | None = None,
    ) -> TravelerAccountRecord:
        """Reopen an existing `CLOSED` (or `ACTIVE`) Traveler account for a subsequent voyage leg.

        Restores `status = 'ACTIVE'` and `closed_at_utc = NULL`, optionally rotates `payment_wallet_address`,
        and strictly preserves `balance_nano_usd`, `total_topped_up_nano_usd`, `total_spent_nano_usd`,
        `genesis_pubkey`, `active_pubkey`, `active_epoch`, `rotation_chain_json`, and bound OpenRouter child key.
        """
        clean_id = str(traveler_id or "").strip()
        if not clean_id or not _SAFE_TRAVELER_ID_RE.match(clean_id):
            raise ValueError(f"Invalid traveler_id: {traveler_id!r}")

        clean_wallet = (
            normalize_evm_checksum_address(payment_wallet_address, field_label="payment_wallet_address")
            if (payment_wallet_address is not None and str(payment_wallet_address).strip())
            else ""
        )
        clean_email = str(traveler_email).strip() if (traveler_email is not None and str(traveler_email).strip()) else ""
        if clean_email and (len(clean_email) > 254 or not _SAFE_EMAIL_RE.match(clean_email)):
            raise ValueError(f"Invalid traveler_email: {traveler_email!r}")

        norm_net_override: str | None = None
        if allowed_network is not None and str(allowed_network).strip():
            raw_net = str(allowed_network).strip().lower()
            if raw_net == "both":
                norm_net_override = "both"
            else:
                norm_chains = normalize_allowed_chain_spec(raw_net)
                norm_net_override = norm_chains[0] if len(norm_chains) == 1 else "both"

        now_iso = format_utc_iso(now or datetime.now(timezone.utc))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing_row = conn.execute(
                "SELECT * FROM travelers WHERE traveler_id = ?",
                (clean_id,),
            ).fetchone()
            if existing_row is None:
                conn.execute("ROLLBACK;")
                raise WaystationLedgerError(f"Unknown traveler_id: {clean_id!r}")
            existing = self._row_to_traveler(existing_row)

            updated_wallet = existing.payment_wallet_address
            if clean_wallet:
                if updated_wallet and updated_wallet.lower() != clean_wallet.lower() and not allow_wallet_rotation:
                    conn.execute("ROLLBACK;")
                    raise WaystationLedgerError(
                        f"Traveler '{clean_id}' is already bound to wallet {updated_wallet} (!= {clean_wallet})."
                    )
                updated_wallet = clean_wallet

            updated_net = norm_net_override or existing.allowed_network
            updated_email = clean_email or existing.traveler_email
            conn.execute(
                """
                UPDATE travelers
                   SET payment_wallet_address = ?,
                       allowed_network = ?,
                       traveler_email = ?,
                       status = 'ACTIVE',
                       closed_at_utc = NULL,
                       updated_at_utc = ?
                 WHERE traveler_id = ?
                """,
                (updated_wallet, updated_net, updated_email, now_iso, clean_id),
            )
            row = conn.execute("SELECT * FROM travelers WHERE traveler_id = ?", (clean_id,)).fetchone()
            conn.execute("COMMIT;")
            assert row is not None
            return self._row_to_traveler(row)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def update_traveler_openrouter_key(
        self,
        *,
        traveler_id: str,
        openrouter_key_hash: str,
        openrouter_limit_usd: float,
        openrouter_child_api_key: str | None = None,
        openrouter_key_label: str | None = None,
        now: datetime | None = None,
    ) -> TravelerAccountRecord:
        """Persist OpenRouter child API key credentials (strictly in `0o600` SQLite) and synced credit limit."""
        clean_id = str(traveler_id or "").strip()
        clean_hash = str(openrouter_key_hash or "").strip()
        clean_limit = max(0.0, float(openrouter_limit_usd))
        now_iso = format_utc_iso(now or datetime.now(timezone.utc))

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute("SELECT * FROM travelers WHERE traveler_id = ?", (clean_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                raise WaystationLedgerError(f"Unknown traveler_id: {clean_id!r}")
            existing = self._row_to_traveler(row)
            eff_hash = clean_hash or existing.openrouter_key_hash
            eff_child_key = (
                str(openrouter_child_api_key).strip()
                if (openrouter_child_api_key is not None and str(openrouter_child_api_key).strip())
                else existing.openrouter_child_api_key
            )
            eff_label = (
                str(openrouter_key_label).strip()
                if (openrouter_key_label is not None and str(openrouter_key_label).strip())
                else existing.openrouter_key_label
            )
            conn.execute(
                """
                UPDATE travelers
                   SET openrouter_key_hash = ?,
                       openrouter_child_api_key = ?,
                       openrouter_key_label = ?,
                       openrouter_limit_usd = ?,
                       updated_at_utc = ?
                 WHERE traveler_id = ?
                """,
                (eff_hash, eff_child_key, eff_label, clean_limit, now_iso, clean_id),
            )
            updated_row = conn.execute("SELECT * FROM travelers WHERE traveler_id = ?", (clean_id,)).fetchone()
            conn.execute("COMMIT;")
            assert updated_row is not None
            return self._row_to_traveler(updated_row)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def get_traveler(self, traveler_id: str) -> TravelerAccountRecord | None:
        clean_id = str(traveler_id or "").strip()
        if not clean_id:
            return None
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM travelers WHERE traveler_id = ?", (clean_id,)).fetchone()
            return self._row_to_traveler(row) if row is not None else None
        finally:
            conn.close()

    def issue_traveler_bearer_token(
        self,
        traveler_id: str,
        *,
        token: str | None = None,
        now: datetime | None = None,
    ) -> str:
        """Mint or bind a `sk-way-...` Bearer token for a whitelisted Traveler, persisting ONLY its SHA-256 digest."""
        clean_id = str(traveler_id or "").strip()
        if not clean_id:
            raise ValueError("traveler_id cannot be empty")
        if token is not None and str(token).strip():
            raw_tok = str(token).strip()
            if not raw_tok.startswith("sk-way-") or len(raw_tok) < 12:
                raise ValueError("Waystation Bearer token must start with 'sk-way-' and be >= 12 chars.")
        else:
            raw_tok = f"sk-way-{secrets.token_hex(24)}"
        tok_sha = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
        now_iso = format_utc_iso(now or datetime.now(timezone.utc))

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute("SELECT * FROM travelers WHERE traveler_id = ?", (clean_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                raise WaystationLedgerError(f"Unknown traveler_id: {clean_id!r}")
            conflict = conn.execute(
                "SELECT traveler_id FROM travelers WHERE waystation_token_sha256 = ? AND traveler_id != ?",
                (tok_sha, clean_id),
            ).fetchone()
            if conflict is not None:
                conn.execute("ROLLBACK;")
                raise WaystationLedgerError("Waystation Bearer token digest collision with another traveler.")
            conn.execute(
                "UPDATE travelers SET waystation_token_sha256 = ?, updated_at_utc = ? WHERE traveler_id = ?",
                (tok_sha, now_iso, clean_id),
            )
            conn.execute("COMMIT;")
            return raw_tok
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def get_traveler_by_bearer_token(self, raw_token: str) -> TravelerAccountRecord | None:
        """Look up a whitelisted Traveler by `sk-way-...` Bearer token using SHA-256 + constant-time verification."""
        clean_tok = str(raw_token or "").strip()
        if not clean_tok.startswith("sk-way-") or len(clean_tok) < 12:
            return None
        tok_sha = hashlib.sha256(clean_tok.encode("utf-8")).hexdigest()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM travelers WHERE waystation_token_sha256 = ?",
                (tok_sha,),
            ).fetchone()
            if row is None:
                return None
            rec = self._row_to_traveler(row)
            if not rec.waystation_token_sha256 or not hmac.compare_digest(rec.waystation_token_sha256, tok_sha):
                return None
            return rec
        finally:
            conn.close()

    def get_organ_credential(self, organ_id: str) -> dict[str, Any] | None:
        clean_oid = str(organ_id or "").strip()
        if not clean_oid:
            return None
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM organ_credentials WHERE organ_id = ?", (clean_oid,)).fetchone()
            if row is None:
                return None
            return {
                "organ_id": str(row["organ_id"]),
                "openrouter_key_hash": str(row["openrouter_key_hash"] or ""),
                "openrouter_child_api_key": str(row["openrouter_child_api_key"] or ""),
                "openrouter_key_label": str(row["openrouter_key_label"] or ""),
                "openrouter_limit_usd": float(row["openrouter_limit_usd"] or 0.0),
                "updated_at_utc": str(row["updated_at_utc"] or ""),
            }
        finally:
            conn.close()

    def save_organ_credential(
        self,
        *,
        organ_id: str,
        openrouter_key_hash: str,
        openrouter_child_api_key: str,
        openrouter_key_label: str,
        openrouter_limit_usd: float,
        now: datetime | None = None,
    ) -> None:
        clean_oid = str(organ_id or "").strip()
        if not clean_oid:
            raise ValueError("organ_id cannot be empty")
        now_iso = format_utc_iso(now or datetime.now(timezone.utc))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO organ_credentials (
                    organ_id, openrouter_key_hash, openrouter_child_api_key,
                    openrouter_key_label, openrouter_limit_usd, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(organ_id) DO UPDATE SET
                    openrouter_key_hash = excluded.openrouter_key_hash,
                    openrouter_child_api_key = excluded.openrouter_child_api_key,
                    openrouter_key_label = excluded.openrouter_key_label,
                    openrouter_limit_usd = excluded.openrouter_limit_usd,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    clean_oid,
                    str(openrouter_key_hash or ""),
                    str(openrouter_child_api_key or ""),
                    str(openrouter_key_label or ""),
                    max(0.0, float(openrouter_limit_usd)),
                    now_iso,
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def record_organ_subsidized_usage(
        self,
        *,
        traveler_id: str,
        endpoint: str,
        requested_model: str,
        response_model: str,
        organ_input_tokens: int,
        organ_cost_nano_usd: int,
        organ_output_tokens: int = 0,
        now: datetime | None = None,
    ) -> OrganSubsidizedEventRecord:
        """Record a Mother-Port organ-subsidized call (`/v1/decisions`, `/v1/sensory/audio`) with STRICTLY `$0.000000` personal deduction."""
        clean_in_tok = max(0, int(organ_input_tokens))
        clean_out_tok = max(0, int(organ_output_tokens))
        clean_organ_cost = max(0, int(organ_cost_nano_usd))
        now_iso = format_utc_iso(now or datetime.now(timezone.utc))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            t_row = conn.execute("SELECT * FROM travelers WHERE traveler_id = ?", (traveler_id,)).fetchone()
            if t_row is None:
                conn.execute("ROLLBACK;")
                raise WaystationLedgerError(f"Unknown traveler_id: {traveler_id!r}")
            traveler = self._row_to_traveler(t_row)

            # Strictly ZERO mutation of `balance_nano_usd` or `total_spent_nano_usd`!
            cur = conn.execute(
                """
                INSERT INTO organ_subsidized_events (
                    traveler_id, endpoint, requested_model, response_model,
                    organ_input_tokens, organ_output_tokens, organ_cost_nano_usd, balance_after_nano_usd, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    traveler_id,
                    str(endpoint),
                    str(requested_model),
                    str(response_model),
                    clean_in_tok,
                    clean_out_tok,
                    clean_organ_cost,
                    int(traveler.balance_nano_usd),
                    now_iso,
                ),
            )
            ev_id = int(cur.lastrowid or 0)
            conn.execute("COMMIT;")
            return OrganSubsidizedEventRecord(
                id=ev_id,
                traveler_id=traveler_id,
                endpoint=str(endpoint),
                requested_model=str(requested_model),
                response_model=str(response_model),
                organ_input_tokens=clean_in_tok,
                organ_output_tokens=clean_out_tok,
                organ_cost_nano_usd=clean_organ_cost,
                balance_after_nano_usd=int(traveler.balance_nano_usd),
                created_at_utc=now_iso,
                traveler_billed_cost_nano_usd=0,
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def list_travelers(self) -> list[TravelerAccountRecord]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM travelers ORDER BY created_at_utc ASC, traveler_id ASC").fetchall()
            return [self._row_to_traveler(r) for r in rows]
        finally:
            conn.close()

    def consume_nonce_and_advance_rotation(
        self,
        *,
        traveler_id: str,
        nonce: str,
        timestamp_unix: int,
        now_unix: int,
        new_active_pubkey: str | None = None,
        new_active_epoch: int | None = None,
        new_rotation_chain: list[RotationCertificate] | None = None,
        now_iso: str | None = None,
    ) -> tuple[bool, TravelerAccountRecord]:
        """Atomically purge expired nonces (> 600s), record `(traveler_id, nonce)`, and optionally advance key epoch.

        Returns `(nonce_inserted_ok, updated_traveler_record)`. If `(traveler_id, nonce)` already exists,
        rolls back any rotation update and returns `(False, current_traveler)`.
        """
        clean_id = str(traveler_id).strip()
        clean_nonce = str(nonce).strip()
        cutoff = int(now_unix) - NONCE_RETENTION_SECONDS
        effective_iso = now_iso or format_utc_iso(datetime.fromtimestamp(int(now_unix), tz=timezone.utc))

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM request_nonces WHERE timestamp_unix < ?", (cutoff,))
            row = conn.execute("SELECT * FROM travelers WHERE traveler_id = ?", (clean_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                raise WaystationLedgerError(f"Unknown traveler_id: {clean_id!r}")
            current = self._row_to_traveler(row)
            if current.status != "ACTIVE":
                conn.execute("ROLLBACK;")
                raise WaystationLedgerError(f"Traveler '{clean_id}' is not ACTIVE (status={current.status}).")

            try:
                conn.execute(
                    "INSERT INTO request_nonces (traveler_id, nonce, timestamp_unix) VALUES (?, ?, ?)",
                    (clean_id, clean_nonce, int(timestamp_unix)),
                )
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK;")
                return False, current

            if (
                new_active_pubkey is not None
                and new_active_epoch is not None
                and int(new_active_epoch) > current.active_epoch
            ):
                canonical_new_pk = encode_pubkey_b64(decode_pubkey(new_active_pubkey))
                chain_json = json.dumps(
                    [c.to_dict() for c in (new_rotation_chain or [])],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                conn.execute(
                    """
                    UPDATE travelers
                       SET active_pubkey = ?,
                           active_epoch = ?,
                           rotation_chain_json = ?,
                           updated_at_utc = ?
                     WHERE traveler_id = ?
                    """,
                    (canonical_new_pk, int(new_active_epoch), chain_json, effective_iso, clean_id),
                )
                row = conn.execute("SELECT * FROM travelers WHERE traveler_id = ?", (clean_id,)).fetchone()
                assert row is not None
                current = self._row_to_traveler(row)

            conn.execute("COMMIT;")
            return True, current
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def get_existing_topup_receipt(
        self,
        *,
        chain_id: int,
        asset_address: str,
        nonce_hex: str,
        traveler_id: str,
        from_address: str,
        atomic_amount: int,
    ) -> TopupReceiptRecord | None:
        """Check `(chain_id, asset_address, nonce_hex)` idempotency table prior to on-chain broadcast."""
        checksum_asset = assert_official_native_usdc(int(chain_id), asset_address)
        norm_nonce = "0x" + str(nonce_hex).strip()[2:].lower()
        checksum_from = normalize_evm_checksum_address(from_address, field_label="from_address")

        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT * FROM topup_receipts
                 WHERE chain_id = ? AND asset_address = ? AND nonce_hex = ?
                """,
                (int(chain_id), checksum_asset, norm_nonce),
            ).fetchone()
            if row is None:
                return None

            if (
                str(row["traveler_id"]) != traveler_id
                or str(row["from_address"]).lower() != checksum_from.lower()
                or int(row["atomic_amount"]) != int(atomic_amount)
            ):
                raise WaystationTopupConflictError(
                    f"EIP-3009 nonce {norm_nonce} on chainId={chain_id} already recorded with conflicting parameters."
                )

            t_row = conn.execute(
                "SELECT balance_nano_usd FROM travelers WHERE traveler_id = ?",
                (traveler_id,),
            ).fetchone()
            current_bal = int(t_row["balance_nano_usd"]) if t_row is not None else 0
            return TopupReceiptRecord(
                chain_id=int(row["chain_id"]),
                asset_address=str(row["asset_address"]),
                nonce_hex=str(row["nonce_hex"]),
                traveler_id=str(row["traveler_id"]),
                from_address=str(row["from_address"]),
                to_address=str(row["to_address"]),
                atomic_amount=int(row["atomic_amount"]),
                credited_nano_usd=int(row["credited_nano_usd"]),
                tx_hash=str(row["tx_hash"]),
                created_at_utc=str(row["created_at_utc"]),
                balance_after_nano_usd=current_bal,
                idempotent_replay=True,
            )
        finally:
            conn.close()

    def credit_topup(
        self,
        *,
        traveler_id: str,
        chain_id: int,
        asset_address: str,
        nonce_hex: str,
        from_address: str,
        to_address: str,
        atomic_amount: int,
        tx_hash: str,
        now: datetime | None = None,
    ) -> TopupReceiptRecord:
        """Atomically record `(chain_id, asset_address, nonce_hex)` and credit `atomic_amount * 1000 nano_usd`."""
        checksum_asset = assert_official_native_usdc(int(chain_id), asset_address)
        checksum_from = normalize_evm_checksum_address(from_address, field_label="from_address")
        checksum_to = normalize_evm_checksum_address(to_address, field_label="to_address")
        norm_nonce = "0x" + str(nonce_hex).strip()[2:].lower()
        credited_nano = atomic_usdc_to_nano_usd(int(atomic_amount))
        if credited_nano <= 0:
            raise ValueError("Topup atomic_amount must be strictly positive.")

        now_iso = format_utc_iso(now or datetime.now(timezone.utc))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            t_row = conn.execute(
                "SELECT * FROM travelers WHERE traveler_id = ?",
                (traveler_id,),
            ).fetchone()
            if t_row is None:
                conn.execute("ROLLBACK;")
                raise WaystationLedgerError(f"Unknown traveler_id: {traveler_id!r}")
            traveler = self._row_to_traveler(t_row)

            if traveler.payment_wallet_address and traveler.payment_wallet_address.lower() != checksum_from.lower():
                conn.execute("ROLLBACK;")
                raise WaystationLedgerError(
                    f"Payment wallet mismatch: authorization from {checksum_from} != bound wallet "
                    f"{traveler.payment_wallet_address}."
                )

            existing = conn.execute(
                """
                SELECT * FROM topup_receipts
                 WHERE chain_id = ? AND asset_address = ? AND nonce_hex = ?
                """,
                (int(chain_id), checksum_asset, norm_nonce),
            ).fetchone()
            if existing is not None:
                if (
                    str(existing["traveler_id"]) != traveler_id
                    or str(existing["from_address"]).lower() != checksum_from.lower()
                    or int(existing["atomic_amount"]) != int(atomic_amount)
                ):
                    conn.execute("ROLLBACK;")
                    raise WaystationTopupConflictError(
                        f"EIP-3009 nonce {norm_nonce} already used with conflicting parameters."
                    )
                conn.execute("COMMIT;")
                return TopupReceiptRecord(
                    chain_id=int(existing["chain_id"]),
                    asset_address=str(existing["asset_address"]),
                    nonce_hex=str(existing["nonce_hex"]),
                    traveler_id=str(existing["traveler_id"]),
                    from_address=str(existing["from_address"]),
                    to_address=str(existing["to_address"]),
                    atomic_amount=int(existing["atomic_amount"]),
                    credited_nano_usd=int(existing["credited_nano_usd"]),
                    tx_hash=str(existing["tx_hash"]),
                    created_at_utc=str(existing["created_at_utc"]),
                    balance_after_nano_usd=traveler.balance_nano_usd,
                    idempotent_replay=True,
                )

            bound_wallet = traveler.payment_wallet_address or checksum_from
            new_balance_nano = traveler.balance_nano_usd + credited_nano
            new_topped_up_nano = traveler.total_topped_up_nano_usd + credited_nano

            conn.execute(
                """
                INSERT INTO topup_receipts (
                    chain_id, asset_address, nonce_hex, traveler_id,
                    from_address, to_address, atomic_amount, credited_nano_usd,
                    tx_hash, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(chain_id),
                    checksum_asset,
                    norm_nonce,
                    traveler_id,
                    checksum_from,
                    checksum_to,
                    int(atomic_amount),
                    credited_nano,
                    str(tx_hash).strip(),
                    now_iso,
                ),
            )
            conn.execute(
                """
                UPDATE travelers
                   SET payment_wallet_address = ?,
                       balance_nano_usd = ?,
                       total_topped_up_nano_usd = ?,
                       updated_at_utc = ?
                 WHERE traveler_id = ?
                """,
                (bound_wallet, new_balance_nano, new_topped_up_nano, now_iso, traveler_id),
            )
            conn.execute("COMMIT;")
            return TopupReceiptRecord(
                chain_id=int(chain_id),
                asset_address=checksum_asset,
                nonce_hex=norm_nonce,
                traveler_id=traveler_id,
                from_address=checksum_from,
                to_address=checksum_to,
                atomic_amount=int(atomic_amount),
                credited_nano_usd=credited_nano,
                tx_hash=str(tx_hash).strip(),
                created_at_utc=now_iso,
                balance_after_nano_usd=new_balance_nano,
                idempotent_replay=False,
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def record_usage(
        self,
        *,
        traveler_id: str,
        endpoint: str,
        requested_model: str,
        response_model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cached_tokens: int,
        cost_nano_usd: int,
        upstream_cost_nano_usd: int | None = None,
        now: datetime | None = None,
    ) -> UsageEventRecord:
        """Atomically deduct billed `cost_nano_usd` and append sanitized `usage_events` row.

        Records both pre-tax `upstream_cost_nano_usd` and billed `cost_nano_usd`.
        Allows the final completed inference call to cap `balance_nano_usd` at `0` on micro-overrun
        so completed responses are never discarded, while blocking the next call with HTTP 402.
        """
        clean_cost = max(0, int(cost_nano_usd))
        clean_upstream_cost = clean_cost if upstream_cost_nano_usd is None else max(0, int(upstream_cost_nano_usd))
        now_iso = format_utc_iso(now or datetime.now(timezone.utc))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            t_row = conn.execute("SELECT * FROM travelers WHERE traveler_id = ?", (traveler_id,)).fetchone()
            if t_row is None:
                conn.execute("ROLLBACK;")
                raise WaystationLedgerError(f"Unknown traveler_id: {traveler_id!r}")
            traveler = self._row_to_traveler(t_row)

            new_balance = max(0, traveler.balance_nano_usd - clean_cost)
            new_spent = traveler.total_spent_nano_usd + clean_cost
            conn.execute(
                """
                UPDATE travelers
                   SET balance_nano_usd = ?,
                       total_spent_nano_usd = ?,
                       updated_at_utc = ?
                 WHERE traveler_id = ?
                """,
                (new_balance, new_spent, now_iso, traveler_id),
            )
            cur = conn.execute(
                """
                INSERT INTO usage_events (
                    traveler_id, endpoint, requested_model, response_model,
                    prompt_tokens, completion_tokens, cached_tokens,
                    upstream_cost_nano_usd, cost_nano_usd, balance_after_nano_usd, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    traveler_id,
                    str(endpoint),
                    str(requested_model),
                    str(response_model),
                    max(0, int(prompt_tokens)),
                    max(0, int(completion_tokens)),
                    max(0, int(cached_tokens)),
                    clean_upstream_cost,
                    clean_cost,
                    new_balance,
                    now_iso,
                ),
            )
            event_id = int(cur.lastrowid or 0)
            conn.execute("COMMIT;")
            return UsageEventRecord(
                id=event_id,
                traveler_id=traveler_id,
                endpoint=str(endpoint),
                requested_model=str(requested_model),
                response_model=str(response_model),
                prompt_tokens=max(0, int(prompt_tokens)),
                completion_tokens=max(0, int(completion_tokens)),
                cached_tokens=max(0, int(cached_tokens)),
                cost_nano_usd=clean_cost,
                balance_after_nano_usd=new_balance,
                created_at_utc=now_iso,
                upstream_cost_nano_usd=clean_upstream_cost,
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def _resolve_persisted_cost_multiplier(self) -> float:
        cfg_file = self.waystation_dir / WAYSTATION_CONFIG_FILENAME
        if cfg_file.is_file():
            try:
                raw = json.loads(cfg_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("cost_multiplier") is not None:
                    return float(raw["cost_multiplier"])
            except Exception:
                pass
        return 1.0

    def build_traveler_settlement_summary(
        self,
        traveler_id: str,
        *,
        treasury_address: str = "",
        cost_multiplier: float | None = None,
        recent_tx_limit: int = 20,
    ) -> dict[str, Any]:
        """Build a zero-secret sanitized settlement summary for `status`, `close-traveler`, or `/v1/close-session`."""
        effective_multiplier = (
            float(cost_multiplier) if cost_multiplier is not None else self._resolve_persisted_cost_multiplier()
        )
        conn = self._connect()
        try:
            t_row = conn.execute("SELECT * FROM travelers WHERE traveler_id = ?", (traveler_id,)).fetchone()
            if t_row is None:
                raise WaystationLedgerError(f"Unknown traveler_id: {traveler_id!r}")
            traveler = self._row_to_traveler(t_row)

            topup_rows = conn.execute(
                """
                SELECT tx_hash, chain_id, asset_address, atomic_amount
                  FROM topup_receipts
                 WHERE traveler_id = ?
                 ORDER BY created_at_utc ASC
                """,
                (traveler_id,),
            ).fetchall()
            usage_agg = conn.execute(
                """
                SELECT COUNT(*) AS call_count,
                       COALESCE(SUM(prompt_tokens), 0) AS sum_prompt,
                       COALESCE(SUM(completion_tokens), 0) AS sum_comp,
                       COALESCE(SUM(cached_tokens), 0) AS sum_cached,
                       COALESCE(SUM(upstream_cost_nano_usd), 0) AS sum_upstream_cost
                  FROM usage_events
                 WHERE traveler_id = ?
                """,
                (traveler_id,),
            ).fetchall()[0]
            organ_agg = conn.execute(
                """
                SELECT COUNT(*) AS organ_call_count,
                       COALESCE(SUM(organ_input_tokens), 0) AS sum_organ_in,
                       COALESCE(SUM(organ_cost_nano_usd), 0) AS sum_organ_cost
                  FROM organ_subsidized_events
                 WHERE traveler_id = ? AND endpoint = '/v1/decisions'
                """,
                (traveler_id,),
            ).fetchall()[0]
            audio_organ_agg = conn.execute(
                """
                SELECT COUNT(*) AS organ_call_count,
                       COALESCE(SUM(organ_input_tokens), 0) AS sum_organ_in,
                       COALESCE(SUM(organ_output_tokens), 0) AS sum_organ_out,
                       COALESCE(SUM(organ_cost_nano_usd), 0) AS sum_organ_cost
                  FROM organ_subsidized_events
                 WHERE traveler_id = ? AND endpoint = '/v1/sensory/audio'
                """,
                (traveler_id,),
            ).fetchall()[0]
        finally:
            conn.close()

        tx_hashes = [str(r["tx_hash"]) for r in topup_rows if str(r["tx_hash"] or "").strip()]
        recent_tx = tx_hashes[-max(1, int(recent_tx_limit)) :] if tx_hashes else []
        call_count = int(usage_agg["call_count"]) if usage_agg is not None else 0
        sum_prompt = int(usage_agg["sum_prompt"]) if usage_agg is not None else 0
        sum_comp = int(usage_agg["sum_comp"]) if usage_agg is not None else 0
        sum_cached = int(usage_agg["sum_cached"]) if usage_agg is not None else 0
        sum_upstream = int(usage_agg["sum_upstream_cost"]) if usage_agg is not None else 0
        organ_calls = int(organ_agg["organ_call_count"]) if organ_agg is not None else 0
        organ_in_tok = int(organ_agg["sum_organ_in"]) if organ_agg is not None else 0
        organ_cost_nano = int(organ_agg["sum_organ_cost"]) if organ_agg is not None else 0
        audio_calls = int(audio_organ_agg["organ_call_count"]) if audio_organ_agg is not None else 0
        audio_in_tok = int(audio_organ_agg["sum_organ_in"]) if audio_organ_agg is not None else 0
        audio_out_tok = int(audio_organ_agg["sum_organ_out"]) if audio_organ_agg is not None else 0
        audio_cost_nano = int(audio_organ_agg["sum_organ_cost"]) if audio_organ_agg is not None else 0

        summary: dict[str, Any] = {
            "traveler_id": traveler.traveler_id,
            "traveler_email": traveler.traveler_email,
            "status": traveler.status,
            "active_epoch": int(traveler.active_epoch),
            "payment_wallet_address": traveler.payment_wallet_address,
            "allowed_network": traveler.allowed_network,
            "cost_multiplier": float(effective_multiplier),
            "topup_count": len(topup_rows),
            "total_topped_up_nano_usd": int(traveler.total_topped_up_nano_usd),
            "total_topped_up_usd": traveler.total_topped_up_usd,
            "inference_call_count": call_count,
            "total_upstream_cost_nano_usd": sum_upstream,
            "total_upstream_cost_usd": round(nano_usd_to_usd_float(sum_upstream), 9),
            "total_spent_nano_usd": int(traveler.total_spent_nano_usd),
            "total_spent_usd": traveler.total_spent_usd,
            "remaining_prepaid_nano_usd": int(traveler.balance_nano_usd),
            "remaining_prepaid_usd": traveler.balance_usd,
            "openrouter_key_hash": traveler.openrouter_key_hash,
            "openrouter_key_label": traveler.openrouter_key_label,
            "openrouter_limit_usd": round(float(traveler.openrouter_limit_usd), 6),
            "total_prompt_tokens": sum_prompt,
            "total_completion_tokens": sum_comp,
            "total_cached_tokens": sum_cached,
            "organ_subsidized_decisions": {
                "organ_subsidized": True,
                "call_count": organ_calls,
                "organ_input_tokens": organ_in_tok,
                "organ_cost_nano_usd": organ_cost_nano,
                "organ_cost_usd": round(nano_usd_to_usd_float(organ_cost_nano), 9),
                "traveler_billed_cost_usd": 0.0,
            },
            "organ_subsidized_sensory_audio": {
                "organ_subsidized": True,
                "call_count": audio_calls,
                "organ_input_tokens": audio_in_tok,
                "organ_output_tokens": audio_out_tok,
                "organ_cost_nano_usd": audio_cost_nano,
                "organ_cost_usd": round(nano_usd_to_usd_float(audio_cost_nano), 9),
                "traveler_billed_cost_usd": 0.0,
            },
            "recent_topup_tx_hashes": recent_tx,
            "closed_at_utc": traveler.closed_at_utc,
        }
        if treasury_address:
            summary["treasury_address"] = treasury_address
        return summary

    def _close_traveler_local_db(
        self,
        clean_id: str,
        *,
        treasury_address: str = "",
        cost_multiplier: float | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now_iso = format_utc_iso(now or datetime.now(timezone.utc))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute("SELECT * FROM travelers WHERE traveler_id = ?", (clean_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                raise WaystationLedgerError(f"Unknown traveler_id: {clean_id!r}")
            closed_iso = str(row["closed_at_utc"]) if row["closed_at_utc"] else now_iso
            conn.execute(
                """
                UPDATE travelers
                   SET status = 'CLOSED',
                       closed_at_utc = ?,
                       updated_at_utc = ?
                 WHERE traveler_id = ?
                """,
                (closed_iso, now_iso, clean_id),
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        return self.build_traveler_settlement_summary(
            clean_id,
            treasury_address=treasury_address,
            cost_multiplier=cost_multiplier,
        )

    async def aclose_traveler(
        self,
        traveler_id: str,
        *,
        treasury_address: str = "",
        cost_multiplier: float | None = None,
        openrouter_management_key: str | None = None,
        openrouter_base_url: str | None = None,
        upstream_transport: Any | None = None,
        upstream_timeout_s: float = 20.0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Async close: optionally freezes bound OpenRouter child key via `PATCH /keys/{hash}`, then closes SQLite row."""
        clean_id = str(traveler_id or "").strip()
        existing = self.get_traveler(clean_id)
        if existing is None:
            raise WaystationLedgerError(f"Unknown traveler_id: {clean_id!r}")

        mgmt_key = str(openrouter_management_key or "").strip()
        if existing.openrouter_key_hash and mgmt_key:
            from waystation.openrouter_org import disable_openrouter_child_key, scrub_openrouter_secrets

            eff_base = str(openrouter_base_url or "https://openrouter.ai/api/v1").rstrip("/")
            try:
                await disable_openrouter_child_key(
                    base_url=eff_base,
                    management_key=mgmt_key,
                    key_hash=existing.openrouter_key_hash,
                    transport=upstream_transport,
                    timeout_s=upstream_timeout_s,
                )
            except Exception as exc:
                safe_err = scrub_openrouter_secrets(
                    str(exc),
                    (mgmt_key, existing.openrouter_child_api_key),
                )
                logger.warning(
                    "OpenRouter child-key freeze warning during close_traveler for '%s': %s",
                    clean_id,
                    safe_err,
                )

        return self._close_traveler_local_db(
            clean_id,
            treasury_address=treasury_address,
            cost_multiplier=cost_multiplier,
            now=now,
        )

    def close_traveler(
        self,
        traveler_id: str,
        *,
        treasury_address: str = "",
        cost_multiplier: float | None = None,
        openrouter_management_key: str | None = None,
        openrouter_base_url: str | None = None,
        upstream_transport: Any | None = None,
        upstream_timeout_s: float = 20.0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Mark Traveler session as `CLOSED` (with optional sync-wrapped OpenRouter child-key freeze) and return summary."""
        clean_id = str(traveler_id or "").strip()
        mgmt_key = str(openrouter_management_key or "").strip()
        if mgmt_key:
            coro = self.aclose_traveler(
                clean_id,
                treasury_address=treasury_address,
                cost_multiplier=cost_multiplier,
                openrouter_management_key=mgmt_key,
                openrouter_base_url=openrouter_base_url,
                upstream_transport=upstream_transport,
                upstream_timeout_s=upstream_timeout_s,
                now=now,
            )
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return asyncio.run(coro)
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, coro).result()

        return self._close_traveler_local_db(
            clean_id,
            treasury_address=treasury_address,
            cost_multiplier=cost_multiplier,
            now=now,
        )
