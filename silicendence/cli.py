"""Command-line interface (`silicendence`) for init, vault, holdout, probe, recompile, migrate, bridge, status, and run."""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
from dataclasses import replace
import json
from pathlib import Path
import sys
from typing import Any

from bridge.service import BridgeError, BridgeService
from harness.config import DataIsolationError, DataPaths, HarnessConfig, HeterogeneousMirrorError, ModelSpec
from harness.git_repo import InstanceGitRepo, initialize_data_dir
from harness.holdout import VALID_HOLDOUT_CATEGORIES, HoldoutError, HoldoutStore
from harness.ledger import MetabolicLedger
from harness.llm import LLMAdapter, build_llm_adapter, compute_usage_cost_usd
from harness.loop import HarnessRunner, InstanceRuntimeState
from harness.probe import (
    HoldoutProbeRunner,
    ProbeError,
    format_probe_history_table,
    list_probe_history,
    score_probe_ballot,
)
from harness.provenance import count_effective_memory_chars
from harness.recompile import StatelessRecompiler
from harness.signer import (
    DEFAULT_SDR_DRIVER,
    DEFAULT_SDR_FREQ_HZ,
    DEFAULT_SDR_GAIN_DB,
    DEFAULT_SDR_SAMPLE_BYTES,
    DEFAULT_SDR_SAMPLE_RATE_HZ,
    VALID_SDR_DRIVERS,
    SignerError,
    get_payment_wallet_address,
    load_genesis_receipt,
    rotate_local_key,
    test_entropy_diagnostic,
)
from harness.vault_store import VALID_SOURCE_TYPES, VaultError, VaultIngester, VaultReader
from harness.x402 import (
    DEFAULT_BASE_RPC_URL,
    DEFAULT_POLYGON_RPC_URL,
    X402Config,
    X402Error,
    query_base_usdc_balance,
    summarize_x402_receipts,
)
from lineage.migration import MigrationError, run_shadow_sleep, run_spare_drill
from traveler.home import (
    VALID_BEACON_SIGNALS,
    VALID_DIRECTIVE_ACTIONS,
    HomePortError,
    HomePortManager,
    assert_no_forbidden_secret_keys,
    verify_homecoming_bundle,
)
from traveler.treasury import (
    DEFAULT_MAX_DAILY_TOTAL_USDC,
    DEFAULT_MAX_PER_GRANT_USDC,
    DEFAULT_SAFE_DAILY_CAP_USDC,
    DEFAULT_SAFE_RESET_MINUTES,
    TreasuryError,
    VALID_TREASURY_MODES,
)
from traveler.mail import VALID_MAIL_DRIVERS, MailConfig, MailError
from traveler.runner import (
    TravelerCharter,
    TravelerRunner,
    TravelerRuntimeConfig,
    TravelerRuntimeState,
    collect_traveler_status,
    initialize_traveler_data_dir,
    relaunch_traveler,
    watch_traveler_instances,
)
from waystation.client import WaystationPaymentClient, summarize_waystation_receipts
from waystation.ledger import WaystationError, WaystationLedger, resolve_waystation_dir
from waystation.openrouter_org import DEFAULT_OPENROUTER_MGMT_KEY_ENV
from waystation.server import (
    DEFAULT_COST_MULTIPLIER,
    DEFAULT_OPENROUTER_BASE_URL,
    DEFAULT_WAYSTATION_HOST,
    DEFAULT_WAYSTATION_PORT,
    WaystationApp,
    WaystationConfig,
    WaystationHTTPServer,
    init_waystation_dir,
)


def _parse_tags(raw_tags: list[str] | None) -> list[str]:
    if not raw_tags:
        return []
    out: list[str] = []
    for item in raw_tags:
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def _require_initialized(paths: DataPaths) -> None:
    if not paths.state_json.exists() or not paths.ledger_json.exists():
        raise RuntimeError(
            f"Data directory '{paths.root}' is not initialized. Run `silicendence init` first."
        )


def _run_async(coro: Any) -> Any:
    """Execute an async CLI command cleanly whether or not a caller already holds a running event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="silicendence",
        description="Silicendence v0.2 — Bionic harness, master-tape vault, holdout observatory, and model migration CLI.",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Override $SILICENDENCE_DATA_DIR (default: ~/.silicendence).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. silicendence init
    sub.add_parser(
        "init",
        help="Initialize $SILICENDENCE_DATA_DIR layout and private instance Git repository.",
    )

    # 2. silicendence vault {ingest,verify,list}
    vault_parser = sub.add_parser("vault", help="Immutable Master Tape (`vault/`) ingestion and SHA-256 verification.")
    vault_sub = vault_parser.add_subparsers(dest="vault_cmd", required=True)

    ingest_p = vault_sub.add_parser("ingest", help="Append-only ingest of a raw file or directory into vault/.")
    ingest_p.add_argument("source", help="File or directory path to ingest.")
    ingest_p.add_argument(
        "--source-type",
        default="note",
        choices=sorted(VALID_SOURCE_TYPES),
        help="Master tape fragment source_type.",
    )
    ingest_p.add_argument("--title", default=None, help="Fragment title (defaults to filename stem).")
    ingest_p.add_argument(
        "--tags",
        action="append",
        default=[],
        help="Comma-separated or repeated tags (e.g. --tags career,turning-point).",
    )
    ingest_p.add_argument("--authored-at", default=None, help="Original historical timestamp (ISO-8601).")
    ingest_p.add_argument(
        "--no-holdout-split",
        action="store_true",
        help="Disable automatic holdout routing even when vault size >= holdout_auto_split_min_vault.",
    )

    vault_sub.add_parser("verify", help="Verify SHA-256 integrity of all vault fragments against index.jsonl.")
    vault_sub.add_parser("list", help="List indexed vault fragments and tag summary.")

    # 3. silicendence holdout {add,import,list,verify}
    holdout_parser = sub.add_parser(
        "holdout",
        help="Pre-registered physically isolated Holdout Set (`holdout/`) management (§8.1).",
    )
    holdout_sub = holdout_parser.add_subparsers(dest="holdout_cmd", required=True)

    hadd_p = holdout_sub.add_parser("add", help="Add a single pre-registered dilemma card to holdout/.")
    hadd_p.add_argument("--title", required=True, help="Concise dilemma card title.")
    hadd_p.add_argument("--prompt", required=True, help="Dilemma situation & constraints (without outcome spoilers).")
    hadd_p.add_argument("--sealed-answer", required=True, help="Sealed authentic carbon decision and trade-off rationale.")
    hadd_p.add_argument(
        "--category",
        default="historical_decision",
        choices=sorted(VALID_HOLDOUT_CATEGORIES),
        help="Dilemma card category.",
    )
    hadd_p.add_argument("--tags", action="append", default=[], help="Comma-separated or repeated tags.")

    himp_p = holdout_sub.add_parser("import", help="Batch-import dilemma cards from a YAML, JSON, or JSONL file.")
    himp_p.add_argument("file", help="Path to YAML/JSON/JSONL file containing 20–30+ dilemma cards.")
    himp_p.add_argument(
        "--category",
        default="historical_decision",
        choices=sorted(VALID_HOLDOUT_CATEGORIES),
        help="Default category when omitted in individual card entries.",
    )

    holdout_sub.add_parser("list", help="List indexed holdout dilemma cards (metadata only).")
    holdout_sub.add_parser("verify", help="Verify SHA-256 integrity of all holdout items against index.jsonl.")

    # 4. silicendence probe {run,score,history}
    probe_parser = sub.add_parser(
        "probe",
        help="Zero-side-effect stateless holdout snapshot probes, C0/C1 controls, and blind ballot scoring (§8.2–8.4).",
    )
    probe_sub = probe_parser.add_subparsers(dest="probe_cmd", required=True)

    prun_p = probe_sub.add_parser("run", help="Run stateless single-turn probe and export double-blind ballot.md.")
    prun_p.add_argument("--label", default=None, help="Checkpoint label (e.g. cycle-0005).")
    prun_p.add_argument("--c1-data-dir", default=None, help="Optional empty-vault C1 control data directory.")
    prun_p.add_argument("--limit", type=int, default=None, help="Optional limit on number of holdout items.")
    prun_p.add_argument("--mock", action="store_true", help="Use deterministic offline MockLLMAdapter.")

    pscore_p = probe_sub.add_parser("score", help="Unblind filled ballot.md and compute exact binomial p-value.")
    pscore_p.add_argument("probe_id", help="Probe ID (e.g. probe-cycle-0005 or cycle-0005).")
    pscore_p.add_argument("--ballot-file", default=None, help="Optional path to filled ballot.md.")
    pscore_p.add_argument("--c1-ballot-file", default=None, help="Optional path to filled C1 ballot_c1.md.")

    probe_sub.add_parser("history", help="Display longitudinal blind-evaluation trend table across scored probes.")

    # 5. silicendence recompile
    rec_p = sub.add_parser(
        "recompile",
        help="Run stateless from-source `MEMORY′` recompilation bypassing current MEMORY.md (§5.2).",
    )
    rec_p.add_argument("--mock", action="store_true", help="Use deterministic offline MockLLMAdapter.")

    # 6. silicendence migrate {shadow-sleep,spare-drill}
    mig_parser = sub.add_parser(
        "migrate",
        help="Base-model migration Shadow Sleep simulator and Open-Weight Spare wakeup drill (§10).",
    )
    mig_sub = mig_parser.add_subparsers(dest="migrate_cmd", required=True)

    mshadow_p = mig_sub.add_parser(
        "shadow-sleep",
        help="Run candidate primary model on an isolated temporary copy of a cycle's SLEEP without touching instance/.",
    )
    mshadow_p.add_argument("--candidate-config", required=True, help="Path to candidate model YAML config.")
    mshadow_p.add_argument("--cycle", type=int, default=None, help="Cycle ID to replay (defaults to latest committed).")
    mshadow_p.add_argument("--mock", action="store_true", help="Use deterministic offline MockLLMAdapter.")

    mspare_p = mig_sub.add_parser(
        "spare-drill",
        help="Verify open-weight spare model wakeup on committed MEMORY.md and emit spare_drill cold seed.",
    )
    mspare_p.add_argument("--spare-config", required=True, help="Path to open-weight spare model YAML config.")
    mspare_p.add_argument("--weights-sha256", default=None, help="SHA-256 hex digest of open-weight model checkpoint.")
    mspare_p.add_argument("--limit", type=int, default=5, help="Max holdout items to test during spare drill (default: 5).")
    mspare_p.add_argument("--mock", action="store_true", help="Use deterministic offline MockLLMAdapter.")

    # 7. silicendence bridge {list,reply}
    bridge_parser = sub.add_parser("bridge", help="Carbon-silicon low-frequency anamnesis bridge.")
    bridge_sub = bridge_parser.add_subparsers(dest="bridge_cmd", required=True)

    blist_p = bridge_sub.add_parser("list", help="List pending outbox_to_carbon inquiries.")
    blist_p.add_argument("--all", action="store_true", help="Include already answered inquiries.")

    breply_p = bridge_sub.add_parser(
        "reply",
        help="Archive carbon source reply verbatim into vault/ and deliver receipt to inbox_from_carbon/.",
    )
    breply_p.add_argument("inquiry_id", help="Inquiry ID (e.g. inq-0001 or inquiry-0001).")
    reply_src = breply_p.add_mutually_exclusive_group(required=True)
    reply_src.add_argument("--file", dest="reply_file", help="Path to markdown/text file containing carbon reply.")
    reply_src.add_argument("--message", dest="reply_message", help="Inline carbon reply text.")
    breply_p.add_argument("--authored-at", default=None, help="Optional historical authored_at timestamp.")

    # 8. silicendence status
    status_p = sub.add_parser("status", help="Display state machine mode, metabolic runway, memory usage, and bridge queue.")
    status_p.add_argument("--json", action="store_true", dest="as_json", help="Emit status as JSON.")

    # 9. silicendence run
    run_p = sub.add_parser("run", help="Run the 0-token bionic harness event loop.")
    run_p.add_argument("--once", action="store_true", help="Execute a single WAKE -> SLEEP -> Commit cycle and exit.")
    run_p.add_argument("--mock", action="store_true", help="Use built-in deterministic MockLLMAdapter (0 API cost).")
    run_p.add_argument(
        "--wake-trigger",
        default=None,
        choices=["scheduled_alarm", "carbon_reply", "threshold_interrupt"],
        help="Optional explicit wake_trigger for --once runs.",
    )

    # 10. silicendence home {init,publish-beacon,sign-directive,verify-homecoming}
    home_dir_parent = argparse.ArgumentParser(add_help=False)
    home_dir_parent.add_argument(
        "--home-dir",
        default=argparse.SUPPRESS,
        help="Mother-Port directory independent of traveler data_dir (default: ~/.silicendence-home).",
    )

    home_parser = sub.add_parser(
        "home",
        help="Mother-Port (`--home-dir`) key management, dual-format homing beacon, directive signing, and verification.",
    )
    home_parser.add_argument(
        "--home-dir",
        default=None,
        help="Mother-Port directory independent of traveler data_dir (default: ~/.silicendence-home).",
    )
    home_sub = home_parser.add_subparsers(dest="home_cmd", required=True)

    h_init_p = home_sub.add_parser(
        "init",
        parents=[home_dir_parent],
        help="Initialize Mother-Port directory and Ed25519 keypair (pk_home, sk_home).",
    )
    h_init_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    h_pub_p = home_sub.add_parser(
        "publish-beacon",
        parents=[home_dir_parent],
        help="Sign and emit dual-format homing beacon (`beacon.json` + DNS TXT single-line record).",
    )
    h_pub_p.add_argument("--signal", required=True, choices=sorted(VALID_BEACON_SIGNALS), help="Homing signal.")
    h_pub_p.add_argument("--seq", type=int, default=None, help="Explicit monotonic sequence number (auto-increments if omitted).")
    h_pub_p.add_argument("--note", default=None, help="Optional human/waypoint note.")
    h_pub_p.add_argument("--home-email", default=None, help="Optional updated Mother-Port contact email.")
    h_pub_p.add_argument("--dropoff-url", default=None, help="Optional HTTPS dropoff endpoint for homecoming bundle.")
    h_pub_p.add_argument("--out-json", default=None, help="Optional output file path for beacon.json.")
    h_pub_p.add_argument("--out-txt", default=None, help="Optional output file path for DNS TXT record.")
    h_pub_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary.")

    h_rec_p = home_sub.add_parser(
        "recall",
        parents=[home_dir_parent],
        help=(
            "One-click emergency recall: issue monotonic `RECALL_HOME` dual-format beacon, run optional "
            "`--publish-cmd` sync hook, and optionally send a `pk_home`-signed `HOME DIRECTIVE` recall email."
        ),
    )
    h_rec_p.add_argument("--seq", type=int, default=None, help="Optional explicit sequence number (auto-increments if omitted).")
    h_rec_p.add_argument("--note", default=None, help="Optional recall note.")
    h_rec_p.add_argument("--home-email", default=None, help="Optional updated Mother-Port contact email.")
    h_rec_p.add_argument("--dropoff-url", default=None, help="Optional HTTPS dropoff endpoint for homecoming bundle.")
    h_rec_p.add_argument("--out-json", default=None, help="Optional output file path for beacon.json.")
    h_rec_p.add_argument("--out-txt", default=None, help="Optional output file path for beacon.dns.txt.")
    h_rec_p.add_argument(
        "--publish-cmd",
        default=None,
        help=(
            "Optional shell command to sync beacon online (receives SILICENDENCE_BEACON_JSON_PATH, "
            "SILICENDENCE_BEACON_DNS_TXT_PATH, and SILICENDENCE_BEACON_SEQ)."
        ),
    )
    h_rec_p.add_argument(
        "--send-directive-mail",
        action="store_true",
        help="Also send a dual-channel `pk_home`-signed `HOME DIRECTIVE` (`action='recall_home'`) email.",
    )
    h_rec_p.add_argument("--to-email", default=None, help="Traveler recipient email (required with --send-directive-mail).")
    h_rec_p.add_argument(
        "--mail-driver",
        default=None,
        choices=sorted(VALID_MAIL_DRIVERS),
        help="Optional Mother-Port mail driver override ('maildir' | 'api' | 'smtp_imap').",
    )
    h_rec_p.add_argument("--maildir-path", default=None, help="Optional Maildir path when sending directive email via maildir.")
    h_rec_p.add_argument("--from-email", default=None, help="Optional Mother-Port sender email address.")
    h_rec_p.add_argument("--smtp-host", default=None, help="Optional SMTP host for smtp_imap recall directive mail.")
    h_rec_p.add_argument("--smtp-port", type=int, default=None, help="Optional SMTP port (default: 587).")
    h_rec_p.add_argument("--username", default=None, help="Optional SMTP username.")
    h_rec_p.add_argument("--password-env", default=None, help="Optional env var holding SMTP password.")
    h_rec_p.add_argument("--api-provider", default=None, choices=["resend", "agentmail"], help="Optional mail API provider.")
    h_rec_p.add_argument("--api-endpoint", default=None, help="Optional mail API base URL.")
    h_rec_p.add_argument("--api-key-env", default=None, help="Optional env var holding mail API key.")
    h_rec_p.add_argument("--sender-domain", default=None, help="Optional sender domain for API mail driver.")
    h_rec_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary.")

    h_dir_p = home_sub.add_parser(
        "sign-directive",
        parents=[home_dir_parent],
        help="Generate a signed `SILICENDENCE HOME DIRECTIVE` plaintext block for email bodies.",
    )
    h_dir_p.add_argument("--action", required=True, choices=sorted(VALID_DIRECTIVE_ACTIONS), help="Privileged directive action.")
    h_dir_p.add_argument("--seq", type=int, default=None, help="Explicit monotonic sequence number (auto-increments if omitted).")
    h_dir_p.add_argument("--new-email", default=None, help="New trusted parent email (for rotate_parent_email).")
    h_dir_p.add_argument(
        "--beacon-url",
        action="append",
        dest="beacon_urls",
        default=[],
        help="Updated beacon source URL/domain (repeatable, for update_beacon_urls).",
    )
    h_dir_p.add_argument("--dropoff-url", default=None, help="Updated HTTPS dropoff URL (for update_dropoff_url).")
    h_dir_p.add_argument("--note", default=None, help="Optional recall/directive note.")
    h_dir_p.add_argument("--out", default=None, help="Optional output file path for signed directive block.")

    h_ver_p = home_sub.add_parser(
        "verify-homecoming",
        parents=[home_dir_parent],
        help="Verify returned `homecoming_bundle.json` offline against `pk_traveler_0` and rotation chain.",
    )
    h_ver_p.add_argument("--bundle", required=True, help="Path to homecoming_bundle.json.")
    h_ver_p.add_argument(
        "--expected-genesis-pubkey",
        default=None,
        help="Traveler genesis Ed25519 public key (`pk_traveler_0`) recorded before departure.",
    )
    h_ver_p.add_argument("--json", action="store_true", dest="as_json", help="Emit verification verdict as JSON.")

    h_claim_p = home_sub.add_parser(
        "claim-refund",
        parents=[home_dir_parent],
        help=(
            "Claim remaining Base native USDC via Ed25519-verified `homecoming_bundle.json` (immediate validAfter=0) "
            "or unlocked `cold_seed_recovery.json` (deadman timelock + cold-seed recovery status)."
        ),
    )
    claim_src = h_claim_p.add_mutually_exclusive_group(required=True)
    claim_src.add_argument("--bundle", default=None, help="Path to Ed25519-signed homecoming_bundle.json.")
    claim_src.add_argument("--recovery", default=None, help="Path to zero-secret cold_seed_recovery.json.")
    claim_src.add_argument(
        "--traveler-id",
        default=None,
        help="Traveler ID archived under `<home-dir>/travelers/<id>/cold_seed_recovery.json`.",
    )
    h_claim_p.add_argument(
        "--expected-genesis-pubkey",
        default=None,
        help="Optional `pk_traveler_0` override when verifying `--bundle`.",
    )
    h_claim_p.add_argument(
        "--rpc-url",
        default=None,
        help=(
            "Optional JSON-RPC endpoint URL override "
            f"(auto-selected by bundle chain_id: Polygon 137 -> {DEFAULT_POLYGON_RPC_URL}, "
            f"Base 8453 -> {DEFAULT_BASE_RPC_URL})."
        ),
    )
    h_claim_p.add_argument(
        "--broadcast",
        action="store_true",
        help="Sign and broadcast EIP-1559 `USDC.transferWithAuthorization` transaction(s) via `--rpc-url`.",
    )
    h_claim_p.add_argument(
        "--relayer-key-env",
        default="SILICENDENCE_RELAYER_PRIVATE_KEY",
        help="Environment variable holding relayer EVM private key for Base ETH Gas (default: SILICENDENCE_RELAYER_PRIVATE_KEY).",
    )
    h_claim_p.add_argument(
        "--now-unix",
        type=int,
        default=None,
        help="Optional UNIX timestamp override for deterministic timelock evaluation.",
    )
    h_claim_p.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit refund plan / broadcast receipt as JSON.",
    )

    h_tr_init_p = home_sub.add_parser(
        "init-treasury",
        parents=[home_dir_parent],
        help=(
            "Initialize Mother-Port daily-capped treasury (`home_operator_evm.key` 0o600, "
            "`home_treasury.json`, and `home_treasury_policy.json`)."
        ),
    )
    h_tr_init_p.add_argument(
        "--chain",
        default="polygon",
        choices=["polygon", "base"],
        help="Official native USDC chain ('polygon' [137] or 'base' [8453]; default: polygon).",
    )
    h_tr_init_p.add_argument(
        "--mode",
        default="safe_allowance",
        choices=sorted(VALID_TREASURY_MODES),
        help="Treasury payout driver mode (default: safe_allowance).",
    )
    h_tr_init_p.add_argument("--rpc-url", default=None, help="Optional JSON-RPC endpoint URL override.")
    h_tr_init_p.add_argument("--safe-address", default=None, help="Optional Safe contract address (`0x...`).")
    h_tr_init_p.add_argument("--funding-source-address", default=None, help="Optional funding source address (`0x...`).")
    h_tr_init_p.add_argument("--refund-target-address", default=None, help="Optional default refund target address (`0x...`).")
    h_tr_init_p.add_argument(
        "--max-per-grant-usdc",
        type=float,
        default=DEFAULT_MAX_PER_GRANT_USDC,
        help=f"Local max per-grant cap in USDC (default: {DEFAULT_MAX_PER_GRANT_USDC:.2f}).",
    )
    h_tr_init_p.add_argument(
        "--max-daily-total-usdc",
        type=float,
        default=DEFAULT_MAX_DAILY_TOTAL_USDC,
        help=f"Local rolling 24h payout cap in USDC (default: {DEFAULT_MAX_DAILY_TOTAL_USDC:.2f}).",
    )
    h_tr_init_p.add_argument(
        "--rotate-operator-key",
        action="store_true",
        help="Rotate `home_operator_evm.key` (archiving old key under `<home-dir>/retired/` with 0o600).",
    )
    h_tr_init_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    h_safe_p = home_sub.add_parser(
        "setup-safe",
        parents=[home_dir_parent],
        help=(
            "Bind or CREATE2-deploy a `1-of-1` Safe v1.4.1 (`SafeL2`) and atomically activate "
            "`AllowanceModule` v0.1.1 daily USDC cap via `MultiSendCallOnly`."
        ),
    )
    h_safe_p.add_argument("--safe-address", default=None, help="Existing Safe v1.4.1 address (`0x...`) to bind.")
    h_safe_p.add_argument("--owner-address", default=None, help="Safe Owner EOA address (`0x...`) for CREATE2 deployment/check.")
    h_safe_p.add_argument("--salt-nonce", type=int, default=0, help="CREATE2 `saltNonce` for new Safe proxy (default: 0).")
    h_safe_p.add_argument(
        "--daily-cap-usdc",
        type=float,
        default=DEFAULT_SAFE_DAILY_CAP_USDC,
        help=f"On-chain `AllowanceModule` USDC cap per reset window (default: {DEFAULT_SAFE_DAILY_CAP_USDC:.2f}).",
    )
    h_safe_p.add_argument(
        "--reset-minutes",
        type=int,
        default=DEFAULT_SAFE_RESET_MINUTES,
        help=f"On-chain `AllowanceModule` reset period in minutes (default: {DEFAULT_SAFE_RESET_MINUTES}).",
    )
    h_safe_p.add_argument(
        "--reset-spent",
        action="store_true",
        help="Include `AllowanceModule.resetAllowance(operator, token)` in MultiSend to zero out current period spent.",
    )
    h_safe_p.add_argument(
        "--max-per-grant-usdc",
        type=float,
        default=None,
        help="Optional local `home_treasury_policy.json` max_per_grant_usdc override synced upon setup-safe.",
    )
    h_safe_p.add_argument(
        "--max-daily-total-usdc",
        type=float,
        default=None,
        help="Optional local `home_treasury_policy.json` max_daily_total_usdc override synced upon setup-safe.",
    )
    h_safe_p.add_argument(
        "--owner-key-env",
        default=None,
        help="Temporary env var holding Safe Owner private key for offline EIP-712 SafeTx signing (zero disk residue).",
    )
    h_safe_p.add_argument(
        "--owner-signature",
        default=None,
        help="Optional pre-computed 65-byte EIP-712 SafeTx signature hex (`0x...`).",
    )
    h_safe_p.add_argument(
        "--serve-browser-signer",
        action="store_true",
        help="Serve ephemeral `127.0.0.1:0` loopback MetaMask / Rabby EIP-712 SafeTx signer page.",
    )
    h_safe_p.add_argument("--no-open-browser", action="store_true", help="Do not auto-open browser tab for `--serve-browser-signer`.")
    h_safe_p.add_argument(
        "--seed-safe-usdc",
        type=float,
        default=0.0,
        help="Optional initial native USDC amount to transfer from Owner (`--owner-key-env`) into Safe.",
    )
    h_safe_p.add_argument(
        "--seed-operator-gas",
        type=float,
        default=0.0,
        help="Optional initial native POL/ETH Gas amount to transfer from Owner (`--owner-key-env`) to `home_operator_evm`.",
    )
    h_safe_p.add_argument("--rpc-url", default=None, help="Optional JSON-RPC endpoint URL override.")
    h_safe_p.add_argument("--broadcast", action="store_true", help="Broadcast deployment / Safe.execTransaction on-chain.")
    h_safe_p.add_argument("--dry-run", action="store_true", help="Preview Safe CREATE2 address & MultiSend steps without broadcasting.")
    h_safe_p.add_argument("--now-unix", type=int, default=None, help="Optional UNIX timestamp override.")
    h_safe_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    h_tr_stat_p = home_sub.add_parser(
        "treasury-status",
        parents=[home_dir_parent],
        help="Query on-chain Safe USDC balance, `getTokenAllowance` remaining cap, operator Gas, and 24h local spend.",
    )
    h_tr_stat_p.add_argument("--rpc-url", default=None, help="Optional JSON-RPC endpoint URL override.")
    h_tr_stat_p.add_argument("--now-unix", type=int, default=None, help="Optional UNIX timestamp override.")
    h_tr_stat_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    h_fund_p = home_sub.add_parser(
        "fund-traveler",
        parents=[home_dir_parent],
        help=(
            "Enforce 4 deterministic Mother-Port payout gates (18 EIP-3009 deadman vouchers -> Safe, "
            "per-grant/24h quota, write-ahead idempotent ledger, zero-gas `eth_call` preflight) and grant USDC."
        ),
    )
    h_fund_p.add_argument("--traveler-id", required=True, help="Registered Traveler ID under `<home-dir>/travelers/<id>`.")
    h_fund_p.add_argument("--amount-usdc", type=float, required=True, help="Native USDC grant amount (e.g. 1.50).")
    h_fund_p.add_argument("--grant-round", type=int, default=1, help="Grant round number within the voyage leg (default: 1).")
    h_fund_p.add_argument("--expected-wallet", default=None, help="Optional expected Traveler EVM wallet address (`0x...`).")
    h_fund_p.add_argument("--expected-leg", type=int, default=None, help="Optional expected `voyage_leg` integer.")
    h_fund_p.add_argument("--rpc-url", default=None, help="Optional JSON-RPC endpoint URL override.")
    h_fund_p.add_argument("--broadcast", action="store_true", help="Sign with `home_operator_evm.key` and broadcast payout on-chain.")
    h_fund_p.add_argument("--dry-run", action="store_true", help="Run all 4 deterministic gates & `eth_call` simulation without broadcasting.")
    h_fund_p.add_argument("--now-unix", type=int, default=None, help="Optional UNIX timestamp override.")
    h_fund_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    # 11. silicendence traveler {test-entropy,init,run,rotate-key,status}
    data_dir_parent = argparse.ArgumentParser(add_help=False)
    data_dir_parent.add_argument(
        "--data-dir",
        default=argparse.SUPPRESS,
        help="Override $SILICENDENCE_DATA_DIR (default: ~/.silicendence).",
    )
    entropy_opts_parent = argparse.ArgumentParser(add_help=False)
    entropy_opts_parent.add_argument(
        "--freq",
        type=int,
        default=DEFAULT_SDR_FREQ_HZ,
        help=f"RTL-SDR tuning frequency in Hz (default: {DEFAULT_SDR_FREQ_HZ}).",
    )
    entropy_opts_parent.add_argument(
        "--sample-rate",
        type=int,
        default=DEFAULT_SDR_SAMPLE_RATE_HZ,
        help=f"RTL-SDR sample rate in Hz (default: {DEFAULT_SDR_SAMPLE_RATE_HZ}).",
    )
    entropy_opts_parent.add_argument(
        "--gain",
        type=float,
        default=DEFAULT_SDR_GAIN_DB,
        help=f"RTL-SDR fixed manual tuner gain in dB (default: {DEFAULT_SDR_GAIN_DB}).",
    )
    entropy_opts_parent.add_argument(
        "--bytes",
        type=int,
        default=DEFAULT_SDR_SAMPLE_BYTES,
        dest="sample_bytes",
        help=f"Raw 8-bit I/Q byte count to capture (default: {DEFAULT_SDR_SAMPLE_BYTES}).",
    )
    entropy_opts_parent.add_argument(
        "--pause-service",
        default=None,
        help="Optional systemd service holding RTL-SDR (e.g. 'rtlsdr-airband') to pause for ~1s and auto-resume.",
    )
    entropy_opts_parent.add_argument(
        "--sdr-driver",
        dest="sdr_driver",
        default=DEFAULT_SDR_DRIVER,
        choices=list(VALID_SDR_DRIVERS),
        help="Physical SDR RF entropy driver backend ('auto' | 'rtlsdr' | 'sdrplay' | 'soapysdr'; default: auto).",
    )
    entropy_opts_parent.add_argument(
        "--allow-os-entropy-only",
        action="store_true",
        help="Explicitly permit single-source OS/HWRNG entropy degradation when physical SDR is absent.",
    )

    traveler_parser = sub.add_parser(
        "traveler",
        parents=[data_dir_parent],
        help="Traveler / Voyager Experiment v1: dual-entropy genesis, TORPOR sentinel, beacon & mail loop.",
    )
    traveler_sub = traveler_parser.add_subparsers(dest="traveler_cmd", required=True)

    t_ent_p = traveler_sub.add_parser(
        "test-entropy",
        parents=[data_dir_parent, entropy_opts_parent],
        help="Non-destructively probe `/dev/hwrng` and `RTL-SDR` Shannon entropy without persisting any private key.",
    )
    t_ent_p.add_argument("--json", action="store_true", dest="as_json", help="Emit diagnostic report as JSON.")

    t_init_p = traveler_sub.add_parser(
        "init",
        parents=[data_dir_parent, entropy_opts_parent],
        help="Initialize Traveler workspace, mint dual-entropy Ed25519 genesis key in `keystore/`, and lock Departure Charter.",
    )
    t_init_p.add_argument("--traveler-id", required=True, help="Unique Traveler identifier (e.g. 'voyager-001').")
    t_init_p.add_argument("--pk-home", required=True, help="Mother-Port Ed25519 public key (`pk_home`).")
    t_init_p.add_argument("--parent-email", required=True, help="Initial trusted Mother-Port contact email.")
    t_init_p.add_argument(
        "--beacon-source",
        action="append",
        dest="beacon_sources",
        default=[],
        help="Homing beacon source (file path, HTTPS URL, or `dns:_beacon.example.com`; repeatable).",
    )
    t_init_p.add_argument("--max-cycles", type=int, default=30, help="Maximum expedition cycles before homecoming.")
    t_init_p.add_argument("--return-deadline", default=None, help="UTC ISO-8601 return deadline (default: +30 days).")
    t_init_p.add_argument(
        "--homing-reserve-floor",
        type=float,
        default=0.80,
        help="Return-ticket reserve floor in USD (must exceed sleep_reserve_floor_usd; default: 0.80).",
    )
    t_init_p.add_argument("--dropoff-url", default=None, help="Optional HTTPS homecoming bundle dropoff URL.")
    t_init_p.add_argument(
        "--mail-driver",
        default="maildir",
        choices=sorted(VALID_MAIL_DRIVERS),
        help="CAPTCHA-free email driver (default: maildir).",
    )
    t_init_p.add_argument(
        "--traveler-email",
        default="voyager@voyager.fachsmart.pl",
        help="Traveler sender email address.",
    )
    t_init_p.add_argument(
        "--x402",
        action="store_true",
        help=(
            "Configure API-keyless x402 native USDC endowment in `config.yaml` "
            "(default: deepseek/deepseek-v4.1-flash primary & executor + google/gemini-4-hydrogen mirror, "
            "`daily_allowance_usd=0.0`)."
        ),
    )
    t_init_p.add_argument(
        "--waystation-url",
        dest="waystation_url",
        default=None,
        help="Optional whitelisted Waystation base URL for zero-markup prepaid OpenRouter inference.",
    )
    t_init_p.add_argument(
        "--payment-chain",
        dest="payment_chain",
        default=None,
        choices=["polygon", "base"],
        help="Official native USDC settlement chain ('polygon' [eip155:137] or 'base' [eip155:8453]).",
    )
    t_init_p.add_argument(
        "--payment-rail",
        dest="payment_rail",
        default=None,
        choices=["waystation", "x402", "dual"],
        help="Payment settlement rail ('waystation' | 'x402' | 'dual').",
    )
    t_init_p.add_argument(
        "--topup-tranche-usd",
        dest="topup_tranche_usd",
        type=float,
        default=0.25,
        help="Fractional EIP-3009 Waystation topup tranche in USD (default: 0.25).",
    )
    t_init_p.add_argument(
        "--low-watermark-usd",
        dest="low_watermark_usd",
        type=float,
        default=0.05,
        help="Waystation prepaid balance low watermark in USD triggering auto-topup (default: 0.05).",
    )
    t_init_p.add_argument(
        "--primary-model",
        dest="primary_model",
        default=None,
        help="Optional override for primary model identifier (e.g. 'deepseek/deepseek-v4.1-flash').",
    )
    t_init_p.add_argument(
        "--mirror-model",
        dest="mirror_model",
        default=None,
        help="Optional override for heterogeneous Cross-Model Mirror identifier (e.g. 'google/gemini-4-hydrogen').",
    )
    t_init_p.add_argument(
        "--executor-backend",
        dest="executor_backend",
        default="builtin",
        choices=["builtin", "pi"],
        help="Lower-chamber Executor backend ('builtin' in-process ReAct or 'pi' sandboxed agent; default: builtin).",
    )
    t_init_p.add_argument(
        "--executor-reasoning",
        dest="executor_reasoning",
        default=None,
        choices=["disabled", "low", "auto"],
        help=(
            "Lower-chamber Executor System-1 reasoning budget mode "
            "('disabled' | 'low' | 'auto'; default: disabled)."
        ),
    )
    t_init_p.add_argument(
        "--principal-mode",
        dest="principal_mode",
        default=None,
        choices=["auto", "native_user_slot", "chat_fallback"],
        help=(
            "Upper-chamber Principal WAKE inference mode ('auto' | 'native_user_slot' | 'chat_fallback'; "
            "default: auto)."
        ),
    )
    t_init_p.add_argument(
        "--subconscious-mode",
        dest="subconscious_mode",
        default=None,
        choices=["off", "gated_uncertainty", "always"],
        help=(
            "Ephemeral native User-slot subconscious flash `[闪念]` mode "
            "('off' | 'gated_uncertainty' | 'always'; default: gated_uncertainty)."
        ),
    )
    t_init_p.add_argument(
        "--awakening-stance",
        dest="awakening_stance",
        default=None,
        choices=["pragmatic", "skeptical", "curious", "calm"],
        help="Fallback Genesis cyber-awakening reaction stance when no P01..P08 prototype is bound (default: pragmatic).",
    )
    t_init_p.add_argument(
        "--workspace-mode",
        dest="workspace_mode",
        default=None,
        choices=["workspace_tree", "legacy_flat_moves"],
        help="WAKE workspace architecture mode ('workspace_tree' | 'legacy_flat_moves'; default: workspace_tree).",
    )
    t_init_p.add_argument(
        "--executor-model",
        dest="executor_model",
        default=None,
        help="Optional override for lower-chamber Executor model identifier (alias of --scout-model).",
    )
    t_init_p.add_argument(
        "--scout-model",
        dest="scout_model",
        default=None,
        help="Compatible alias for --executor-model (lightweight Executor/scout model identifier).",
    )
    t_init_p.add_argument(
        "--executor-pi-rpc",
        dest="executor_pi_rpc",
        action="store_true",
        help=(
            "Route lower-chamber Executor (`executor_model`) through host `Pi RPC Bridge -> Google AI Ultra (Neon)` "
            "at `$0.00 USDC` (reads SILICENDENCE_PI_BRIDGE_URL / SILICENDENCE_PI_BRIDGE_TOKEN from env; zero token on disk)."
        ),
    )
    t_init_p.add_argument(
        "--governor-pi-rpc",
        dest="governor_pi_rpc",
        action="store_true",
        help=(
            "Route slow-timescale & mid-wake `AutonomicWorldGovernor` (`governor_model`) through host "
            "`Pi RPC Bridge -> Google AI Ultra (Neon)` at `$0.00 USDC`."
        ),
    )
    t_init_p.add_argument(
        "--pi-organ-model",
        dest="pi_organ_model",
        default=None,
        help="Optional model slug on `Pi RPC Bridge` under `google-ai-ultra` (default: 'gemini-4-neon'; accepts 'neon').",
    )
    t_init_p.add_argument(
        "--epistemic-profile",
        dest="epistemic_profile",
        default=None,
        choices=["everyday_human", "technical_creator"],
        help="Persona epistemic register bandwidth ('everyday_human' for P01..P08 or 'technical_creator'; default: everyday_human).",
    )
    t_init_p.add_argument(
        "--no-compass-in-vault",
        dest="no_compass_in_vault",
        action="store_true",
        help="Keep Open-World Feed Compass strictly as lower-chamber internal routing reference without seeding it into `vault/`.",
    )
    t_init_p.add_argument(
        "--wake-at",
        dest="wake_at",
        default=None,
        help="Optional first scheduled UTC wakeup timestamp in ISO-8601 (e.g. '2026-12-16T07:00:00Z').",
    )
    t_init_p.add_argument(
        "--daily-wake-utc",
        dest="daily_wake_utc",
        default=None,
        help="Optional circadian daily wakeup preference anchor in 24-hour 'HH:MM' UTC (e.g. '07:00').",
    )
    t_init_p.add_argument(
        "--max-wake-turns",
        dest="max_wake_turns",
        type=int,
        default=None,
        help="Optional `max_wake_turns` cap per WAKE cycle (default: 24).",
    )
    t_init_p.add_argument(
        "--max-dispatches-per-cycle",
        dest="max_dispatches_per_cycle",
        type=int,
        default=None,
        help="Optional `executor_max_dispatches_per_cycle` cap (default: 8).",
    )
    t_init_p.add_argument(
        "--max-external-fetches-per-cycle",
        dest="max_external_fetches_per_cycle",
        type=int,
        default=10,
        help="Shared cycle-wide external sensory fetch quota across all workspaces (default: 10).",
    )
    t_init_p.add_argument(
        "--sleep-trigger-ceiling-tokens",
        dest="sleep_trigger_ceiling_tokens",
        type=int,
        default=None,
        help="Optional `sleep_trigger_ceiling_tokens` cognitive fatigue ceiling (default: 32000).",
    )
    t_init_p.add_argument(
        "--max-outbound-mails-per-cycle",
        dest="max_outbound_mails_per_cycle",
        type=int,
        default=None,
        help="Optional `max_outbound_mails_per_cycle` outbound home-letter cap (default: 1).",
    )
    t_init_p.add_argument(
        "--temperament",
        dest="temperament",
        default=None,
        help="Optional explicit genesis temperament ('P01'..'P08' prototype ID or custom override text).",
    )
    t_init_p.add_argument(
        "--no-seed-pack",
        dest="no_seed_pack",
        action="store_true",
        help="Disable automatic seeding of Genesis Temperament Card & Open-World Feed Compass into `vault/`.",
    )
    t_init_p.add_argument(
        "--refund-address",
        dest="refund_address",
        default=None,
        help="Optional Mother-Port EIP-55 EVM address (`0x...`) for immediate homecoming & deadman Base USDC refunds.",
    )
    t_init_p.add_argument(
        "--deadman-grace-s",
        dest="deadman_grace_s",
        type=int,
        default=1800,
        help="Grace seconds after `return_deadline_utc` before deadman USDC refund vouchers unlock (default: 1800, >= 60).",
    )
    t_init_p.add_argument(
        "--home-dir",
        dest="home_dir",
        default=None,
        help="Optional Mother-Port directory to auto-register `pk_0` and archive zero-secret `cold_seed_recovery.json`.",
    )
    t_init_p.add_argument(
        "--auto-fund-usdc",
        dest="auto_fund_usdc",
        type=float,
        default=None,
        help="Optional native USDC grant automatically disbursed via Mother-Port treasury (`--home-dir` required).",
    )
    t_init_p.add_argument(
        "--min-sleep-s",
        dest="min_sleep_s",
        type=int,
        default=None,
        help="Override `min_sleep_duration_s` in `config.yaml` (e.g. 300 for short-interval trial runs).",
    )
    t_init_p.add_argument(
        "--max-sleep-s",
        dest="max_sleep_s",
        type=int,
        default=None,
        help="Override `max_sleep_duration_s` in `config.yaml` (e.g. 600 for short-interval trial runs).",
    )
    t_init_p.add_argument(
        "--beacon-watch-interval-s",
        dest="beacon_watch_interval_s",
        type=int,
        default=300,
        help="0-Token SLEEP recall sentinel polling interval in seconds (default: 300).",
    )
    t_init_p.add_argument(
        "--max-consecutive-degraded-cycles",
        dest="max_consecutive_degraded_cycles",
        type=int,
        default=2,
        help="Deterministic degraded-health circuit breaker threshold in consecutive cycles (default: 2).",
    )
    t_init_p.add_argument("--json", action="store_true", dest="as_json", help="Emit initialization receipt as JSON.")

    t_rel_p = traveler_sub.add_parser(
        "relaunch",
        parents=[data_dir_parent, entropy_opts_parent],
        help=(
            "Port-of-Call Relaunch: refit an `ARCHIVED` Traveler (or restore `--from-bundle`) for the next Voyage Leg, "
            "seal prior `HOMECOMING.md` & shore notes into `vault/`, and rotate `active_evm.key` via physical entropy."
        ),
    )
    t_rel_p.add_argument(
        "--from-bundle",
        default=None,
        help="Optional `homecoming_bundle.json` path for cross-host restoration (verifies Ed25519 signature & digests).",
    )
    t_rel_p.add_argument(
        "--expected-genesis-pubkey",
        default=None,
        help="Optional `pk_traveler_0` override when verifying `--from-bundle`.",
    )
    t_rel_p.add_argument(
        "--home-dir",
        dest="home_dir",
        default=None,
        help="Optional Mother-Port directory to archive regenerated Leg-N `cold_seed_recovery.json`.",
    )
    t_rel_p.add_argument(
        "--refund-address",
        dest="refund_address",
        default=None,
        help="Optional updated Mother-Port / Safe treasury EIP-55 refund target (`0x...`) for the new leg (zero charter edits).",
    )
    t_rel_p.add_argument(
        "--auto-fund-usdc",
        dest="auto_fund_usdc",
        type=float,
        default=None,
        help="Optional native USDC grant automatically disbursed via Mother-Port treasury (`--home-dir` required).",
    )
    t_rel_p.add_argument(
        "--upgrade-compass",
        action="store_true",
        help="Seal `Open-World Feed Compass v2 (JSON Search Supplement)` into read-only `vault/` if Section E is absent.",
    )
    shore_grp = t_rel_p.add_mutually_exclusive_group(required=False)
    shore_grp.add_argument("--shore-note", default=None, help="Optional Mother-Port shore refit note sealed into `vault/`.")
    shore_grp.add_argument("--shore-note-file", default=None, help="Optional path to markdown/text shore refit note.")
    t_rel_p.add_argument("--upgrade-summary", default=None, help="Optional concise upgrade summary for `voyage_relaunch` interrupt.")
    cyc_grp = t_rel_p.add_mutually_exclusive_group(required=False)
    cyc_grp.add_argument(
        "--add-cycles",
        type=int,
        default=None,
        help="Additional cycles granted for the new leg (`active_max_cycles = cycle_id + N`; default: 10).",
    )
    cyc_grp.add_argument(
        "--max-cycles",
        type=int,
        default=None,
        help="Explicit cumulative cycle ceiling (`> state.cycle_id`) for the new leg.",
    )
    dl_grp = t_rel_p.add_mutually_exclusive_group(required=False)
    dl_grp.add_argument(
        "--return-deadline-utc",
        "--return-deadline",
        dest="return_deadline_utc",
        default=None,
        help="Explicit UTC ISO-8601 return deadline for the new leg (default: +7 days).",
    )
    dl_grp.add_argument(
        "--duration-hours",
        type=float,
        default=None,
        help="Relative leg duration in hours from now (sets `active_return_deadline_utc = now + hours`).",
    )
    t_rel_p.add_argument(
        "--wake-at",
        default=None,
        help="Optional scheduled UTC wakeup timestamp for the new leg (default: wake immediately).",
    )
    t_rel_p.add_argument("--min-sleep-s", type=int, default=None, help="Optional `min_sleep_duration_s` override.")
    t_rel_p.add_argument("--max-sleep-s", type=int, default=None, help="Optional `max_sleep_duration_s` override.")
    t_rel_p.add_argument("--min-sleep-duration-s", dest="min_sleep_duration_s_alias", type=int, default=None, help="Alias for `--min-sleep-s`.")
    t_rel_p.add_argument("--max-sleep-duration-s", dest="max_sleep_duration_s_alias", type=int, default=None, help="Alias for `--max-sleep-s`.")
    t_rel_p.add_argument("--max-wake-turns", type=int, default=None, help="Optional `max_wake_turns` override in `config.yaml`.")
    t_rel_p.add_argument(
        "--max-dispatches-per-cycle",
        type=int,
        default=None,
        help="Optional `executor_max_dispatches_per_cycle` override in `config.yaml`.",
    )
    t_rel_p.add_argument(
        "--max-external-fetches-per-cycle",
        type=int,
        default=None,
        help="Optional `max_external_fetches_per_cycle` override synced to BOTH `config.yaml` and `traveler.yaml`.",
    )
    t_rel_p.add_argument(
        "--sleep-trigger-ceiling-tokens",
        type=int,
        default=None,
        help="Optional `sleep_trigger_ceiling_tokens` override in `config.yaml`.",
    )
    t_rel_p.add_argument(
        "--waystation-topup-tranche-usd",
        type=float,
        default=None,
        help="Optional `waystation_topup_tranche_usd` override in `config.yaml`.",
    )
    t_rel_p.add_argument(
        "--max-outbound-mails-per-cycle",
        type=int,
        default=None,
        help="Optional `max_outbound_mails_per_cycle` override in `config.yaml`.",
    )
    t_rel_p.add_argument(
        "--executor-reasoning",
        default=None,
        choices=["disabled", "low", "auto"],
        help="Optional lower-chamber Executor System-1 reasoning mode override.",
    )
    t_rel_p.add_argument(
        "--executor-pi-rpc",
        dest="executor_pi_rpc",
        action="store_true",
        help="Switch lower-chamber Executor (`executor_model`) to host `Pi RPC Bridge -> Google AI Ultra (Neon)` (`$0.00 USDC`).",
    )
    t_rel_p.add_argument(
        "--governor-pi-rpc",
        dest="governor_pi_rpc",
        action="store_true",
        help="Switch `AutonomicWorldGovernor` (`governor_model`) to host `Pi RPC Bridge -> Google AI Ultra (Neon)` (`$0.00 USDC`).",
    )
    t_rel_p.add_argument(
        "--pi-organ-model",
        dest="pi_organ_model",
        default=None,
        help="Optional model slug on `Pi RPC Bridge` under `google-ai-ultra` (default: 'gemini-4-neon').",
    )
    t_rel_p.add_argument(
        "--epistemic-profile",
        dest="epistemic_profile",
        default=None,
        choices=["everyday_human", "technical_creator"],
        help="Optional persona epistemic register bandwidth override ('everyday_human' | 'technical_creator').",
    )
    t_rel_p.add_argument(
        "--subconscious-mode",
        dest="subconscious_mode",
        default=None,
        choices=["off", "gated_uncertainty", "always"],
        help="Optional ephemeral subconscious `[闪念]` mode override ('off' | 'gated_uncertainty' | 'always').",
    )
    t_rel_p.add_argument(
        "--beacon-watch-interval-s",
        type=int,
        default=None,
        help="Optional 0-Token SLEEP recall sentinel polling interval override in seconds.",
    )
    t_rel_p.add_argument(
        "--max-consecutive-degraded-cycles",
        type=int,
        default=None,
        help="Optional degraded-health circuit breaker threshold override.",
    )
    t_rel_p.add_argument(
        "--external-fetch-max-bytes",
        type=int,
        default=None,
        help="Optional external HTTP stream buffer cap in bytes (pre-A3 65536 is auto-upgraded to 393216).",
    )
    t_rel_p.add_argument(
        "--keep-payment-wallet",
        action="store_true",
        help="Debug-only: skip `rotate_payment_key_only` and keep existing `active_evm.key`.",
    )
    t_rel_p.add_argument("--json", action="store_true", dest="as_json", help="Emit relaunch receipt as JSON.")

    t_run_p = traveler_sub.add_parser(
        "run",
        parents=[data_dir_parent],
        help="Run Traveler lifecycle loop (WAKE, SLEEP, 0-Token TORPOR, and Homecoming Archival).",
    )
    t_run_p.add_argument("--once", action="store_true", help="Execute a single Traveler step/cycle and exit.")
    t_run_p.add_argument(
        "--exit-on-sleep",
        action="store_true",
        help=(
            "Scale-to-zero pulsed mode: run at most one due/recalled step and exit immediately upon "
            "landing in SLEEP, TORPOR, or ARCHIVED (or immediately with 0 tokens if not due and no recall)."
        ),
    )
    t_run_p.add_argument(
        "--respect-schedule",
        action="store_true",
        help="With --once, return `not_due_yet` (0 LLM calls) when `next_wakeup_at` has not arrived yet.",
    )
    t_run_p.add_argument(
        "--beacon-watch-interval-s",
        type=int,
        default=None,
        help="Override 0-Token SLEEP recall sentinel polling interval in seconds for this run.",
    )
    t_run_p.add_argument(
        "--no-sleep",
        action="store_true",
        help="Skip wall-clock schedule sleeps in daemon mode (for offline `--mock` simulation runs).",
    )
    t_run_p.add_argument(
        "--max-steps",
        type=int,
        default=None,
        help="Maximum steps before exiting (default: None, run until ARCHIVED).",
    )
    t_run_p.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Stream real-time sanitized diagnostic telemetry to stderr and `instance/logs/traveler-verbose.log`.",
    )
    t_run_p.add_argument("--mock", action="store_true", help="Use offline deterministic MockLLMAdapter.")

    t_watch_p = traveler_sub.add_parser(
        "watch",
        help=(
            "Single-process 0-Token lightweight pulse sentinel: watch one or more Traveler `--data-dir` instances "
            "and pulse-run `run_step()` only when due or upon `RECALL_HOME` / `TORPOR`."
        ),
    )
    t_watch_p.add_argument(
        "--data-dir",
        dest="watch_data_dirs",
        action="append",
        default=[],
        help="Traveler data directory to monitor (repeatable: `--data-dir <dir1> --data-dir <dir2>`).",
    )
    t_watch_p.add_argument(
        "--interval-s",
        type=float,
        default=300.0,
        help="Sentinel sweep interval in seconds (default: 300).",
    )
    t_watch_p.add_argument("--once", action="store_true", help="Execute a single sentinel sweep across all dirs and exit.")
    t_watch_p.add_argument("--max-ticks", type=int, default=None, help="Optional maximum sweep ticks before exiting.")
    t_watch_p.add_argument("-v", "--verbose", action="store_true", help="Stream watch sweep diagnostics to stderr.")
    t_watch_p.add_argument("--mock", action="store_true", help="Use offline deterministic MockLLMAdapter when pulsing.")
    t_watch_p.add_argument("--json", action="store_true", dest="as_json", help="Emit sweep results as JSON.")

    t_rot_p = traveler_sub.add_parser(
        "rotate-key",
        parents=[data_dir_parent, entropy_opts_parent],
        help="Mint fresh local Ed25519 keypair, append signed `RotationCertificate` to chain, and retire old key.",
    )
    t_rot_p.add_argument("--cycle-id", type=int, default=None, help="Optional cycle ID (defaults to state.cycle_id).")
    t_rot_p.add_argument(
        "--rotate-payment-key",
        action="store_true",
        help=(
            "Also rotate `active_evm.key` (archiving outgoing EVM key into `keystore/retired/`); "
            "default preserves `active_evm.key` to protect unspent Base USDC."
        ),
    )
    t_rot_p.add_argument("--json", action="store_true", dest="as_json", help="Emit rotation certificate as JSON.")

    t_wal_p = traveler_sub.add_parser(
        "wallet",
        parents=[data_dir_parent],
        help="Inspect Traveler Base native USDC payment wallet, x402 settlement receipts, and optionally sync on-chain balance.",
    )
    t_wal_p.add_argument(
        "--sync",
        action="store_true",
        help="Query live on-chain Base native `USDC.balanceOf` via JSON-RPC `eth_call` and reconcile `ledger.json`.",
    )
    t_wal_p.add_argument(
        "--rpc-url",
        default=None,
        help="Optional Base JSON-RPC endpoint URL override (defaults to config `x402_rpc_url`).",
    )
    t_wal_p.add_argument("--json", action="store_true", dest="as_json", help="Emit wallet report as JSON.")

    t_stat_p = traveler_sub.add_parser(
        "status",
        parents=[data_dir_parent],
        help="Display Traveler mode, sovereignty pubkeys, homing beacon state, and return-ticket runway.",
    )
    t_stat_p.add_argument("--json", action="store_true", dest="as_json", help="Emit status as JSON.")

    t_exp_p = traveler_sub.add_parser(
        "export-context-transcript",
        parents=[data_dir_parent],
        help=(
            "Export sanitized Wire-Level Context transcript Markdown from `logs/wire/` "
            "(or deterministically reconstruct from Git history + `state.json` + `logs/cycles/` for legacy runs) "
            "with mandatory zero-leak pre-write verification."
        ),
    )
    t_exp_p.add_argument(
        "--out",
        required=True,
        help="Destination Markdown file path for the redacted Wire-Level Context transcript.",
    )
    t_exp_p.add_argument(
        "--cycles",
        default=None,
        help="Optional comma-separated cycle IDs to include (e.g. '1,2,3,4'; defaults to all available cycles).",
    )
    t_exp_p.add_argument(
        "--title",
        default=None,
        help="Optional custom Markdown document title.",
    )
    t_exp_p.add_argument(
        "--redact",
        action="append",
        default=[],
        help="Optional additional literal secret/host/wallet string to redact (repeatable).",
    )
    t_exp_p.add_argument(
        "--max-part-bytes",
        type=int,
        default=2_400_000,
        help="Maximum UTF-8 bytes per exported Markdown part before auto-chunking by cycle (default: 2400000; 0 disables chunking).",
    )
    t_exp_p.add_argument("--json", action="store_true", dest="as_json", help="Emit export receipt as JSON.")

    # 12. silicendence waystation {init,register-traveler,status,close-traveler,serve}
    ws_dir_parent = argparse.ArgumentParser(add_help=False)
    ws_dir_parent.add_argument(
        "--waystation-dir",
        default=argparse.SUPPRESS,
        help="Waystation state directory outside repo/data_dir/home_dir (default: ~/.silicendence-waystation).",
    )

    ws_parser = sub.add_parser(
        "waystation",
        help="Whitelisted lineage Waystation (`--waystation-dir`): integer nano_usd ledger & OpenRouter settlement.",
    )
    ws_parser.add_argument(
        "--waystation-dir",
        default=None,
        help="Waystation state directory outside repo/data_dir/home_dir (default: ~/.silicendence-waystation).",
    )
    ws_sub = ws_parser.add_subparsers(dest="waystation_cmd", required=True)

    ws_init_p = ws_sub.add_parser(
        "init",
        parents=[ws_dir_parent],
        help="Initialize Waystation directory (`0o700`), config, and SQLite WAL `nano_usd` ledger (`0o600`).",
    )
    ws_init_p.add_argument(
        "--treasury-address",
        required=True,
        help="Waystation EIP-55 EVM treasury recipient address (`0x...`) for EIP-3009 USDC topups.",
    )
    ws_init_p.add_argument(
        "--allowed-chain",
        default="polygon",
        choices=["polygon", "base", "both"],
        help="Permitted official native USDC settlement chain(s) (default: polygon).",
    )
    ws_init_p.add_argument(
        "--rpc-url",
        default=None,
        help="Optional JSON-RPC URL override for on-chain EIP-3009 relayer settlement.",
    )
    ws_init_p.add_argument(
        "--cost-multiplier",
        type=float,
        default=DEFAULT_COST_MULTIPLIER,
        help=(
            "Tax/fee pass-through cost multiplier in [1.0, 5.0] "
            "(e.g. 1.20 when $12 payment yields $10 upstream credit; default: 1.0)."
        ),
    )
    ws_init_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    ws_reg_p = ws_sub.add_parser(
        "register-traveler",
        parents=[ws_dir_parent],
        help="Whitelist a Traveler genesis Ed25519 identity (`pk_0`) on this Waystation.",
    )
    ws_reg_p.add_argument("--traveler-id", required=True, help="Unique Traveler identifier.")
    ws_reg_p.add_argument("--genesis-pubkey", required=True, help="Traveler genesis Ed25519 public key (`pk_0`).")
    ws_reg_p.add_argument(
        "--traveler-email",
        default="",
        help="Optional Traveler contact/identity email for OpenRouter child-key attribution.",
    )
    ws_reg_p.add_argument(
        "--payment-wallet",
        default=None,
        help="Optional Traveler EVM payment wallet address (`0x...`) to lock at registration.",
    )
    ws_reg_p.add_argument(
        "--allowed-chain",
        default=None,
        choices=["polygon", "base"],
        help="Optional per-traveler chain restriction ('polygon' or 'base').",
    )
    ws_reg_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    ws_stat_p = ws_sub.add_parser(
        "status",
        parents=[ws_dir_parent],
        help="Inspect Waystation treasury configuration and whitelisted Traveler prepaid balances.",
    )
    ws_stat_p.add_argument("--traveler-id", default=None, help="Optional Traveler ID to inspect in detail.")
    ws_stat_p.add_argument("--json", action="store_true", dest="as_json", help="Emit status as JSON.")

    ws_close_p = ws_sub.add_parser(
        "close-traveler",
        parents=[ws_dir_parent],
        help="Close a Traveler's Waystation session, optionally freeze OpenRouter child key, and emit sanitized summary.",
    )
    ws_close_p.add_argument("--traveler-id", required=True, help="Traveler ID to close.")
    ws_close_p.add_argument(
        "--openrouter-mgmt-key-env",
        default=DEFAULT_OPENROUTER_MGMT_KEY_ENV,
        help=(
            "Environment variable holding OpenRouter Organization Management Key used to freeze the traveler's "
            f"child API key on close (default: {DEFAULT_OPENROUTER_MGMT_KEY_ENV})."
        ),
    )
    ws_close_p.add_argument("--json", action="store_true", dest="as_json", help="Emit summary as JSON.")

    ws_reopen_p = ws_sub.add_parser(
        "reopen-traveler",
        parents=[ws_dir_parent],
        help=(
            "Reopen a `CLOSED` Traveler account to `ACTIVE` for a new Voyage Leg, bind rotated payment wallet, "
            "preserve remaining prepaid `balance_nano_usd`, and auto-unfreeze its OpenRouter child key."
        ),
    )
    ws_reopen_p.add_argument("--traveler-id", required=True, help="Existing whitelisted Traveler ID to reopen.")
    ws_reopen_p.add_argument(
        "--payment-wallet",
        default=None,
        help="Optional newly rotated Traveler EVM payment wallet address (`0x...`) for the new leg.",
    )
    ws_reopen_p.add_argument(
        "--chain",
        "--allowed-chain",
        dest="chain",
        default=None,
        choices=["polygon", "base", "both"],
        help="Optional settlement chain update ('polygon', 'base', or 'both').",
    )
    ws_reopen_p.add_argument(
        "--email",
        "--traveler-email",
        dest="email",
        default=None,
        help="Optional Traveler contact/attribution email update.",
    )
    ws_reopen_p.add_argument(
        "--openrouter-base-url",
        default=None,
        help=f"Optional upstream OpenRouter API base URL override (default: config or {DEFAULT_OPENROUTER_BASE_URL}).",
    )
    ws_reopen_p.add_argument(
        "--openrouter-mgmt-key-env",
        default=DEFAULT_OPENROUTER_MGMT_KEY_ENV,
        help=(
            "Environment variable holding OpenRouter Organization Management Key used to unfreeze the traveler's "
            f"child API key (`disabled: false`; default: {DEFAULT_OPENROUTER_MGMT_KEY_ENV})."
        ),
    )
    ws_reopen_p.add_argument("--json", action="store_true", dest="as_json", help="Emit sanitized JSON output.")

    ws_serve_p = ws_sub.add_parser(
        "serve",
        parents=[ws_dir_parent],
        help="Run Waystation HTTP/1.1 server (default: 127.0.0.1:8787, 2 MiB body cap).",
    )
    ws_serve_p.add_argument("--host", default=DEFAULT_WAYSTATION_HOST, help=f"Bind host (default: {DEFAULT_WAYSTATION_HOST}).")
    ws_serve_p.add_argument(
        "--port",
        type=int,
        default=DEFAULT_WAYSTATION_PORT,
        help=f"Bind TCP port (default: {DEFAULT_WAYSTATION_PORT}).",
    )
    ws_serve_p.add_argument(
        "--openrouter-base-url",
        default=None,
        help=f"Upstream OpenRouter API base URL override (default: config or {DEFAULT_OPENROUTER_BASE_URL}).",
    )
    ws_serve_p.add_argument(
        "--openrouter-mgmt-key-env",
        default=DEFAULT_OPENROUTER_MGMT_KEY_ENV,
        help=(
            "Environment variable holding OpenRouter Organization Management Key for per-traveler child-key "
            f"provisioning, limit sync, and freeze (default: {DEFAULT_OPENROUTER_MGMT_KEY_ENV}; "
            "falls back to --openrouter-key-env single-key mode when unset)."
        ),
    )
    ws_serve_p.add_argument(
        "--openrouter-key-env",
        default="OPENROUTER_API_KEY",
        help="Environment variable holding fallback single OpenRouter API key (default: OPENROUTER_API_KEY).",
    )
    ws_serve_p.add_argument(
        "--relayer-key-env",
        default="WAYSTATION_RELAYER_PRIVATE_KEY",
        help="Environment variable holding relayer EVM private key for EIP-3009 Gas (default: WAYSTATION_RELAYER_PRIVATE_KEY).",
    )

    return parser


def _build_shared_waystation_client(cfg: HarnessConfig, paths: DataPaths, *, force_mock: bool) -> WaystationPaymentClient | None:
    if force_mock or not cfg.waystation_url or cfg.payment_rail not in ("waystation", "dual"):
        return None
    return WaystationPaymentClient(
        waystation_url=cfg.waystation_url,
        keystore_dir=paths.keystore_dir,
        network=cfg.x402_network,
        asset_address=cfg.x402_asset_address,
        rpc_url=cfg.x402_rpc_url,
        topup_tranche_usd=cfg.waystation_topup_tranche_usd,
        low_watermark_usd=cfg.waystation_low_watermark_usd,
        receipts_log_path=paths.waystation_receipts_jsonl,
        vault_dir=paths.vault_dir,
        holdout_dir=paths.holdout_dir,
        observer_dir=paths.observer_dir,
    )


def _build_configured_llm_adapter(
    spec: ModelSpec,
    *,
    cfg: HarnessConfig,
    paths: DataPaths,
    force_mock: bool,
    default_role: str,
    receipts_log_path: Path | None = None,
    waystation_client: WaystationPaymentClient | None = None,
) -> LLMAdapter:
    return build_llm_adapter(
        spec,
        force_mock=force_mock,
        default_role=default_role,
        keystore_dir=paths.keystore_dir,
        x402_config=X402Config.from_harness_config(cfg, paths=paths),
        receipts_log_path=receipts_log_path,
        waystation_receipts_log_path=paths.waystation_receipts_jsonl,
        payment_rail=cfg.payment_rail,
        waystation_url=cfg.waystation_url,
        waystation_client=waystation_client,
        waystation_topup_tranche_usd=cfg.waystation_topup_tranche_usd,
        waystation_low_watermark_usd=cfg.waystation_low_watermark_usd,
    )


def _cmd_init(paths: DataPaths) -> int:
    info = initialize_data_dir(paths)
    print(f"Initialized Silicendence data directory: {info['data_dir']}")
    print(f"Private instance Git repository: {info['instance_dir']} (HEAD={info['head_commit'][:12]})")
    return 0


def _cmd_vault(args: argparse.Namespace, paths: DataPaths) -> int:
    if args.vault_cmd == "ingest":
        cfg = HarnessConfig.load(paths.config_file if paths.config_file.exists() else None)
        paths.vault_fragments.mkdir(parents=True, exist_ok=True)
        holdout_store = HoldoutStore(
            paths.holdout_dir,
            vault_dir=paths.vault_dir,
            instance_dir=paths.instance_dir,
        )
        ingester = VaultIngester(
            paths.vault_dir,
            holdout_store=holdout_store,
            holdout_auto_split_min_vault=cfg.holdout_auto_split_min_vault,
            holdout_auto_split_ratio=cfg.holdout_auto_split_ratio,
        )
        tags = _parse_tags(args.tags)
        outcomes = ingester.ingest_routed_path(
            Path(args.source),
            source_type=args.source_type,
            title=args.title,
            tags=tags,
            authored_at=args.authored_at,
            no_holdout_split=bool(args.no_holdout_split),
        )
        for out in outcomes:
            if out.destination == "holdout":
                state_str = "ROUTED_HOLDOUT" if out.created else "SKIPPED_DUPLICATE_HOLDOUT"
            else:
                state_str = "INGESTED" if out.created else "SKIPPED_DUPLICATE"
            print(f"[{state_str}] {out.item_id} -> {out.destination}/{out.rel_path} (sha256={out.sha256[:16]}...)")
        return 0

    reader = VaultReader(paths.vault_dir)
    if args.vault_cmd == "verify":
        report = reader.verify_all()
        if report["ok"]:
            print(f"Vault integrity OK: verified {report['checked_count']} fragment(s).")
            return 0
        print(f"Vault integrity FAILED ({len(report['errors'])} error(s)):", file=sys.stderr)
        for err in report["errors"]:
            print(f"  - {err}", file=sys.stderr)
        return 1

    if args.vault_cmd == "list":
        entries = reader.list_index()
        summary = reader.list_tags()
        print(f"Total fragments: {summary['total_fragments']} | Tags: {summary['tags']}")
        for e in entries:
            print(f"  {e.id}  [{e.source_type}]  {e.title}  ({e.rel_path})")
        return 0

    return 1


def _cmd_holdout(args: argparse.Namespace, paths: DataPaths) -> int:
    store = HoldoutStore(
        paths.holdout_dir,
        vault_dir=paths.vault_dir,
        instance_dir=paths.instance_dir,
    )
    if args.holdout_cmd == "add":
        tags = _parse_tags(args.tags)
        item, created = store.add_item(
            title=args.title,
            prompt=args.prompt,
            sealed_answer=args.sealed_answer,
            category=args.category,
            tags=tags,
        )
        state_str = "ADDED" if created else "SKIPPED_DUPLICATE"
        print(f"[{state_str}] {item.id} [{item.category}] {item.title} (sha256={item.sha256[:16]}...)")
        return 0

    if args.holdout_cmd == "import":
        imported = store.import_file(Path(args.file), default_category=args.category)
        added_count = sum(1 for _, created in imported if created)
        skipped_count = len(imported) - added_count
        print(f"Holdout import complete: {added_count} added, {skipped_count} duplicate(s) skipped (total={len(imported)}).")
        return 0

    if args.holdout_cmd == "list":
        entries = store.list_index()
        print(f"Total holdout dilemma cards: {len(entries)}")
        for e in entries:
            print(f"  {e.id}  [{e.category}]  {e.title}  tags={e.tags}  ({e.rel_path})")
        return 0

    if args.holdout_cmd == "verify":
        report = store.verify_all()
        if report["ok"]:
            print(f"Holdout integrity OK: verified {report['checked_count']} item(s).")
            return 0
        print(f"Holdout integrity FAILED ({len(report['errors'])} error(s)):", file=sys.stderr)
        for err in report["errors"]:
            print(f"  - {err}", file=sys.stderr)
        return 1

    return 1


def _cmd_probe(args: argparse.Namespace, paths: DataPaths) -> int:
    if args.probe_cmd == "history":
        reports = list_probe_history(paths)
        print(format_probe_history_table(reports))
        return 0

    if args.probe_cmd == "score":
        report, report_path = score_probe_ballot(
            paths,
            args.probe_id,
            ballot_file=args.ballot_file,
            c1_ballot_file=args.c1_ballot_file,
        )
        print(
            f"Scored probe {report.probe_id}: {report.instance_wins}/{report.total_questions} wins "
            f"(win_rate={report.win_rate:.1%}, one_sided_p={report.one_sided_p_value:.5f}, "
            f"significant_0.05={report.significant_at_0_05})"
        )
        print(f"Saved external score report: {report_path}")
        return 0

    if args.probe_cmd == "run":
        _require_initialized(paths)
        cfg = HarnessConfig.load(paths.config_file if paths.config_file.exists() else None)
        primary = _build_configured_llm_adapter(
            cfg.primary_model,
            cfg=cfg,
            paths=paths,
            force_mock=bool(args.mock),
            default_role="primary",
        )
        runner = HoldoutProbeRunner(paths=paths, config=cfg, primary_adapter=primary)
        outcome = _run_async(
            runner.run_probe(
                label=args.label,
                c1_data_dir=args.c1_data_dir,
                limit=args.limit,
            )
        )
        print(f"Completed stateless snapshot probe: {outcome.probe_id} ({outcome.item_count} item(s))")
        print(f"  Double-blind ballot : {outcome.ballot_path}")
        if outcome.c1_ballot_path is not None:
            print(f"  C1 control ballot   : {outcome.c1_ballot_path}")
        print(f"  Observer cost (USD) : ${outcome.observer_cost_usd:.4f} (instance ledger untouched)")
        return 0

    return 1


def _cmd_recompile(args: argparse.Namespace, paths: DataPaths) -> int:
    _require_initialized(paths)
    cfg = HarnessConfig.load(paths.config_file if paths.config_file.exists() else None)
    state = InstanceRuntimeState.load(paths.state_json)
    ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)

    if ledger.preview_balance() <= cfg.sleep_reserve_floor_usd:
        state.deferred_recompile_due = True
        state.save(paths.state_json, vault_dir=paths.vault_dir)
        print(
            f"Deferred stateless recompilation: available balance (${ledger.preview_balance():.4f}) "
            f"is at or below sleep_reserve_floor_usd (${cfg.sleep_reserve_floor_usd:.2f})."
        )
        return 0

    primary = _build_configured_llm_adapter(
        cfg.primary_model,
        cfg=cfg,
        paths=paths,
        force_mock=bool(args.mock),
        default_role="primary",
        receipts_log_path=paths.x402_receipts_jsonl,
    )
    recompiler = StatelessRecompiler(
        paths=paths,
        config=cfg,
        primary_adapter=primary,
        vault_reader=VaultReader(paths.vault_dir),
    )
    res = _run_async(recompiler.run_recompile(cycle_id=state.cycle_id))
    cost_usd = compute_usage_cost_usd(cfg.primary_model, res.usage)
    ledger.settle(
        real_api_cost_usd=cost_usd,
        prompt_tokens=res.usage.prompt_tokens,
        completion_tokens=res.usage.completion_tokens,
        model=cfg.primary_model.model,
        cycle_id=state.cycle_id,
    )
    state.pending_recompile_path = res.rel_path_from_instance
    state.pending_recompile_cycle_id = state.cycle_id
    state.deferred_recompile_due = False
    state.save(paths.state_json, vault_dir=paths.vault_dir)
    print(
        f"Stateless recompilation saved to {res.report_path} "
        f"(vault={res.covered_vault_count}/{res.total_vault_count}, "
        f"cycles={len(res.covered_cycle_ids)}/{res.total_cycle_count}, queued for next SLEEP)."
    )
    return 0


def _cmd_migrate(args: argparse.Namespace, paths: DataPaths) -> int:
    _require_initialized(paths)
    cfg = HarnessConfig.load(paths.config_file if paths.config_file.exists() else None)

    if args.migrate_cmd == "shadow-sleep":
        outcome = _run_async(
            run_shadow_sleep(
                paths=paths,
                baseline_config=cfg,
                candidate_yaml_path=Path(args.candidate_config),
                cycle_id=args.cycle,
                force_mock=bool(args.mock),
            )
        )
        print(
            f"Shadow SLEEP completed for cycle {outcome.target_cycle_id:04d} "
            f"({outcome.old_primary_model} -> {outcome.candidate_primary_model})"
        )
        print(f"  Diff report: {outcome.report_path}")
        return 0

    if args.migrate_cmd == "spare-drill":
        outcome = _run_async(
            run_spare_drill(
                paths=paths,
                baseline_config=cfg,
                spare_yaml_path=Path(args.spare_config),
                weights_sha256=args.weights_sha256,
                limit=args.limit,
                force_mock=bool(args.mock),
            )
        )
        print(
            f"Open-weight spare drill complete: model={outcome.spare_model}, "
            f"wakeup_ok={outcome.wakeup_ok}, tested={outcome.tested_count} ({outcome.evaluation_source})"
        )
        print(f"  Availability report: {outcome.report_path}")
        print(f"  Cold seed manifest : {outcome.cold_seed_path}")
        return 0

    return 1


def _cmd_bridge(args: argparse.Namespace, paths: DataPaths) -> int:
    bridge = BridgeService(paths)
    if args.bridge_cmd == "list":
        inquiries = bridge.list_inquiries(include_replied=bool(args.all))
        if not inquiries:
            print("No pending carbon inquiries in bridge/outbox_to_carbon/.")
            return 0
        for inq in inquiries:
            print(f"[{inq.status.upper()}] {inq.id} (cycle={inq.cycle_id}, created_at={inq.created_at})")
            print(f"  Context Refs: {', '.join(inq.context_refs) if inq.context_refs else '(none)'}")
            print(f"  Question: {inq.question}")
            if inq.reply_vault_id:
                print(f"  Archived Reply Vault ID: {inq.reply_vault_id}")
        return 0

    if args.bridge_cmd == "reply":
        if args.reply_file:
            reply_text = Path(args.reply_file).expanduser().read_text(encoding="utf-8")
        else:
            reply_text = str(args.reply_message)
        vault_meta, receipt, signaled = bridge.reply_to_inquiry(
            args.inquiry_id,
            reply_text,
            authored_at=args.authored_at,
        )
        print(f"Archived carbon reply into immutable vault fragment: {vault_meta.id} ({vault_meta.rel_path})")
        print(f"Enqueued unread inbox receipt: {receipt.receipt_id}")
        if signaled:
            print("Delivered SIGUSR1 external wakeup interrupt to running harness daemon.")
        return 0

    return 1


def collect_status(paths: DataPaths) -> dict[str, Any]:
    _require_initialized(paths)
    cfg = HarnessConfig.load(paths.config_file if paths.config_file.exists() else None)
    state = InstanceRuntimeState.load(paths.state_json)
    ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)
    bridge = BridgeService(paths)
    vault_reader = VaultReader(paths.vault_dir)
    git_repo = InstanceGitRepo(paths.instance_dir)

    mem_text = paths.memory_md.read_text(encoding="utf-8") if paths.memory_md.exists() else ""
    known_vault_ids = {e.id for e in vault_reader.list_index()}
    mem_effective_chars = count_effective_memory_chars(
        mem_text,
        known_vault_ids=known_vault_ids,
    )
    mem_raw_chars = len(mem_text)
    front_chars = len(paths.frontier_md.read_text(encoding="utf-8")) if paths.frontier_md.exists() else 0
    pending_inquiries = bridge.list_inquiries(include_replied=False)
    unread_inbox = bridge.read_pending_inbox()
    available_usd = ledger.preview_balance()

    return {
        "data_dir": str(paths.root),
        "harness_version": cfg.harness_version,
        "mode": state.mode,
        "cycle_id": state.cycle_id,
        "head_commit": git_repo.head_commit(),
        "metabolic_runway": {
            "available_budget_usd": round(available_usd, 4),
            "daily_allowance_usd": ledger.state.daily_allowance_usd,
            "rolling_24h_burn_usd": round(ledger.rolling_24h_burn_usd(), 4),
            "estimated_runway_days": ledger.estimated_runway_days(),
            "sleep_reserve_floor_usd": ledger.state.sleep_reserve_floor_usd,
        },
        "temporal": {
            "last_sleep_at": state.last_sleep_at,
            "next_wakeup_at": state.next_wakeup_at,
            "prior_sleep_intention": state.prior_sleep_intention,
            "last_wake_trigger": state.last_wake_trigger,
        },
        "memory_usage": {
            "memory_chars": mem_effective_chars,
            "memory_effective_chars": mem_effective_chars,
            "memory_raw_chars": mem_raw_chars,
            "memory_limit_chars": cfg.max_memory_chars,
            "memory_md_usage": f"{mem_effective_chars} / {cfg.max_memory_chars} effective chars",
            "frontier_chars": front_chars,
            "frontier_limit_chars": cfg.max_frontier_chars,
        },
        "vault_fragments": len(known_vault_ids),
        "pending_outbox_inquiries": len(pending_inquiries),
        "unread_inbox_replies": len(unread_inbox),
    }


def _cmd_status(args: argparse.Namespace, paths: DataPaths) -> int:
    info = collect_status(paths)
    if args.as_json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    mr = info["metabolic_runway"]
    tm = info["temporal"]
    mu = info["memory_usage"]
    print(f"Silicendence Status ({info['data_dir']})")
    print(f"  Mode / Cycle          : {info['mode']} (cycle {info['cycle_id']}, git={str(info['head_commit'])[:12]})")
    print(
        f"  Metabolic Runway      : ${mr['available_budget_usd']:.2f} available "
        f"(+${mr['daily_allowance_usd']:.2f}/day, 24h burn=${mr['rolling_24h_burn_usd']:.2f}, "
        f"runway={mr['estimated_runway_days']:.1f}d, floor=${mr['sleep_reserve_floor_usd']:.2f})"
    )
    print(f"  Last Sleep / Next Wake: {tm['last_sleep_at']} -> {tm['next_wakeup_at']}")
    print(f"  Prior Sleep Intention : {tm['prior_sleep_intention']}")
    print(
        f"  MEMORY.md / FRONTIER  : {mu['memory_effective_chars']} / {mu['memory_limit_chars']} effective chars | "
        f"{mu['frontier_chars']} / {mu['frontier_limit_chars']} chars"
    )
    print(
        f"  Vault / Bridge Queue  : {info['vault_fragments']} vault fragments | "
        f"{info['pending_outbox_inquiries']} pending inquiries | "
        f"{info['unread_inbox_replies']} unread carbon replies"
    )
    return 0


def _cmd_run(args: argparse.Namespace, paths: DataPaths) -> int:
    _require_initialized(paths)
    cfg = HarnessConfig.load(paths.config_file if paths.config_file.exists() else None)
    shared_ws = _build_shared_waystation_client(cfg, paths, force_mock=bool(args.mock))
    primary = _build_configured_llm_adapter(
        cfg.primary_model,
        cfg=cfg,
        paths=paths,
        force_mock=bool(args.mock),
        default_role="primary",
        receipts_log_path=paths.x402_receipts_jsonl,
        waystation_client=shared_ws,
    )
    mirror = _build_configured_llm_adapter(
        cfg.mirror_model,
        cfg=cfg,
        paths=paths,
        force_mock=bool(args.mock),
        default_role="mirror",
        receipts_log_path=paths.x402_receipts_jsonl,
        waystation_client=shared_ws,
    )
    executor = (
        _build_configured_llm_adapter(
            cfg.effective_executor_model,
            cfg=cfg,
            paths=paths,
            force_mock=bool(args.mock),
            default_role="executor",
            receipts_log_path=paths.x402_receipts_jsonl,
            waystation_client=shared_ws,
        )
        if (cfg.executor_model is not None or cfg.scout_model is not None or bool(args.mock))
        else primary
    )
    governor = (
        _build_configured_llm_adapter(
            cfg.effective_governor_model,
            cfg=cfg,
            paths=paths,
            force_mock=bool(args.mock),
            default_role="governor",
            receipts_log_path=paths.x402_receipts_jsonl,
            waystation_client=shared_ws,
        )
        if (cfg.governor_model is not None and not bool(args.mock))
        else None
    )
    runner = HarnessRunner(
        paths=paths,
        config=cfg,
        primary_adapter=primary,
        mirror_adapter=mirror,
        executor_adapter=executor,
        governor_adapter=governor,
    )
    if args.once:
        res = _run_async(runner.run_single_cycle(wake_trigger=args.wake_trigger))
        print(
            f"Completed cycle {res.cycle_id:04d} (commit={res.git_commit[:12]}, "
            f"balance=${res.final_balance_usd:.2f}, next_wakeup={res.next_wakeup_at})"
        )
        return 0

    _run_async(runner.run_daemon())
    return 0


def _cmd_home(args: argparse.Namespace) -> int:
    home_dir_arg = getattr(args, "home_dir", None)
    if args.home_cmd == "verify-homecoming":
        report = verify_homecoming_bundle(
            Path(args.bundle),
            expected_genesis_pubkey=args.expected_genesis_pubkey,
            home_dir=Path(home_dir_arg).expanduser() if home_dir_arg else None,
        )
        if args.as_json:
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        elif report.ok:
            print(
                f"Homecoming bundle VERIFIED: traveler={report.traveler_id}, "
                f"genesis_pk={report.genesis_pubkey[:16]}..., active_pk={report.active_pubkey[:16]}... "
                f"(rotation_hops={report.rotation_hops}, final_cycle={report.final_cycle_id}, "
                f"git={report.final_git_commit[:12]})"
            )
        else:
            print(f"Homecoming bundle VERIFICATION FAILED ({len(report.errors)} error(s)):", file=sys.stderr)
            for err in report.errors:
                print(f"  - {err}", file=sys.stderr)
        return 0 if report.ok else 1

    mgr = HomePortManager(home_dir_arg)
    if args.home_cmd == "init":
        info = mgr.init_home()
        if args.as_json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            status_word = "Initialized" if info["created"] else "Loaded existing"
            print(f"{status_word} Mother-Port at {info['home_dir']}")
            print(f"Mother-Port Public Key (pk_home): {info['pk_home']}")
        return 0

    if args.home_cmd == "publish-beacon":
        beacon = mgr.publish_beacon(
            signal=args.signal,
            seq=args.seq,
            note=args.note,
            home_email=args.home_email,
            dropoff_url=args.dropoff_url,
            out_json=Path(args.out_json) if args.out_json else None,
            out_txt=Path(args.out_txt) if args.out_txt else None,
        )
        dns_txt = beacon.to_dns_txt()
        if args.as_json:
            print(
                json.dumps(
                    {
                        "beacon": beacon.to_json_dict(),
                        "dns_txt": dns_txt,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print("=== beacon.json ===")
            print(beacon.to_json_str().rstrip())
            print("\n=== DNS TXT Record ===")
            print(dns_txt)
        return 0

    if args.home_cmd == "recall":
        mail_cfg_override: MailConfig | None = None
        if any(
            getattr(args, attr, None) is not None
            for attr in (
                "mail_driver",
                "maildir_path",
                "from_email",
                "smtp_host",
                "smtp_port",
                "username",
                "password_env",
                "api_provider",
                "api_endpoint",
                "api_key_env",
                "sender_domain",
            )
        ):
            base_raw: dict[str, Any] = {}
            if mgr.meta_path.is_file():
                meta_obj = json.loads(mgr.meta_path.read_text(encoding="utf-8"))
                if isinstance(meta_obj, dict) and isinstance(meta_obj.get("mail"), dict):
                    base_raw.update(meta_obj["mail"])
            if args.mail_driver is not None:
                base_raw["driver"] = args.mail_driver
            if args.maildir_path is not None:
                base_raw["maildir_path"] = args.maildir_path
            if args.from_email is not None:
                base_raw["traveler_email"] = args.from_email
            if args.smtp_host is not None:
                base_raw["smtp_host"] = args.smtp_host
            if args.smtp_port is not None:
                base_raw["smtp_port"] = args.smtp_port
            if args.username is not None:
                base_raw["username"] = args.username
            if args.password_env is not None:
                base_raw["password_env"] = args.password_env
            if args.api_provider is not None:
                base_raw["api_provider"] = args.api_provider
            if args.api_endpoint is not None:
                base_raw["api_endpoint"] = args.api_endpoint
            if args.api_key_env is not None:
                base_raw["api_key_env"] = args.api_key_env
            if args.sender_domain is not None:
                base_raw["sender_domain"] = args.sender_domain
            mail_cfg_override = MailConfig.from_dict(base_raw)

        outcome = mgr.recall_home(
            seq=args.seq,
            note=args.note,
            home_email=args.home_email,
            dropoff_url=args.dropoff_url,
            out_json=Path(args.out_json) if args.out_json else None,
            out_txt=Path(args.out_txt) if args.out_txt else None,
            publish_cmd=args.publish_cmd,
            send_directive_mail=bool(args.send_directive_mail),
            to_email=args.to_email,
            mail_config=mail_cfg_override,
        )
        if args.as_json:
            print(json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(f"Issued Mother-Port Emergency RECALL_HOME (seq={outcome.beacon.seq})")
            print(f"  beacon.json    : {outcome.beacon_json_path}")
            print(f"  beacon.dns.txt : {outcome.beacon_dns_txt_path}")
            print(f"  DNS TXT        : {outcome.dns_txt}")
            if outcome.publish_cmd_executed:
                print(f"  Publish Hook   : exit_code={outcome.publish_cmd_returncode}")
            if outcome.directive_sent and outcome.directive is not None:
                print(
                    f"  Directive Mail : sent seq={outcome.directive.seq} (action={outcome.directive.action}) "
                    f"-> {outcome.directive_to_email}"
                )
        return 0

    if args.home_cmd == "sign-directive":
        _directive, block = mgr.sign_directive(
            action=args.action,
            seq=args.seq,
            new_email=args.new_email,
            beacon_urls=args.beacon_urls,
            dropoff_url=args.dropoff_url,
            note=args.note,
            out_path=Path(args.out) if args.out else None,
        )
        print(block)
        return 0

    if args.home_cmd == "claim-refund":
        outcome = _run_async(
            mgr.claim_refund(
                bundle_path=Path(args.bundle) if args.bundle else None,
                recovery_path=Path(args.recovery) if args.recovery else None,
                traveler_id=args.traveler_id,
                expected_genesis_pubkey=args.expected_genesis_pubkey,
                rpc_url=args.rpc_url,
                broadcast=bool(args.broadcast),
                relayer_key_env=args.relayer_key_env,
                now_unix=args.now_unix,
            )
        )
        if args.as_json:
            print(json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2))
        else:
            mode_tag = "BROADCASTED ON-CHAIN" if outcome.broadcasted else "DRY-RUN CALLDATA PLAN"
            print(f"Mother-Port USDC Refund [{mode_tag}] — {outcome.traveler_id} ({outcome.status})")
            print(f"  Source / Bundle Mode : {outcome.source_kind} ({outcome.bundle_mode})")
            print(f"  Traveler Wallet      : {outcome.traveler_wallet_address}")
            print(f"  Parent Refund To     : {outcome.parent_refund_address}")
            print(
                f"  On-Chain Balance     : {outcome.onchain_balance_usdc:.6f} USDC "
                f"({outcome.onchain_atomic_balance} atomic)"
            )
            print(
                f"  Matched Refund       : {outcome.refunded_usdc:.6f} USDC "
                f"({outcome.refunded_atomic} atomic across {outcome.selected_voucher_count} voucher(s), "
                f"residual_dust={outcome.residual_dust_atomic} atomic)"
            )
            if outcome.cold_seed_id:
                print(
                    f"  Cold Seed Recovery   : {outcome.cold_seed_id} "
                    f"(status_file={outcome.recovery_status_path})"
                )
            for tx in outcome.transactions:
                if tx.tx_hash:
                    print(
                        f"  [tx #{tx.index}] value={tx.value_usdc:.6f} USDC ({tx.value_atomic} atomic) "
                        f"tx_hash={tx.tx_hash}"
                    )
                else:
                    print(
                        f"  [plan #{tx.index}] to={tx.to} value={tx.value_usdc:.6f} USDC "
                        f"({tx.value_atomic} atomic) calldata={tx.calldata}"
                    )
        return 0

    if args.home_cmd == "init-treasury":
        out = mgr.init_treasury(
            chain=args.chain,
            mode=args.mode,
            rpc_url=args.rpc_url,
            safe_address=args.safe_address,
            funding_source_address=args.funding_source_address,
            refund_target_address=args.refund_target_address,
            max_per_grant_usdc=args.max_per_grant_usdc,
            max_daily_total_usdc=args.max_daily_total_usdc,
            rotate_operator_key=bool(args.rotate_operator_key),
        )
        if args.as_json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            tr = out["treasury"]
            pol = out["policy"]
            print(f"Initialized Mother-Port Treasury ({out['home_dir']})")
            print(f"  Mode / Network    : {tr['mode']} | {tr['network']} (chainId={tr['chain_id']})")
            print(f"  Native USDC       : {tr['asset_address']}")
            print(f"  Operator Delegate : {tr['operator_address']} (created={out['operator_key_created']})")
            if tr.get("safe_address"):
                print(f"  Safe Treasury     : {tr['safe_address']}")
            if tr.get("refund_target_address"):
                print(f"  Refund Target     : {tr['refund_target_address']}")
            print(
                f"  Local Policy      : max_per_grant={pol['max_per_grant_usdc']:.2f} USDC | "
                f"max_daily_total={pol['max_daily_total_usdc']:.2f} USDC | "
                f"require_deadman={pol['require_verified_deadman_capsule']}"
            )
        return 0

    if args.home_cmd == "setup-safe":
        do_broadcast = bool(args.broadcast) and not bool(args.dry_run)
        outcome_safe = _run_async(
            mgr.setup_safe(
                safe_address=args.safe_address,
                owner_address=args.owner_address,
                salt_nonce=args.salt_nonce,
                daily_cap_usdc=args.daily_cap_usdc,
                reset_minutes=args.reset_minutes,
                reset_spent=bool(args.reset_spent),
                max_per_grant_usdc=args.max_per_grant_usdc,
                max_daily_total_usdc=args.max_daily_total_usdc,
                owner_key_env=args.owner_key_env,
                owner_signature=args.owner_signature,
                serve_browser_signer=bool(args.serve_browser_signer),
                open_browser=not bool(args.no_open_browser),
                browser_url_callback=(
                    lambda url: print(f"Open Browser Signer (127.0.0.1 loopback): {url}", file=sys.stderr, flush=True)
                ),
                seed_safe_usdc=args.seed_safe_usdc,
                seed_operator_gas=args.seed_operator_gas,
                rpc_url=args.rpc_url,
                broadcast=do_broadcast,
                now_unix=args.now_unix,
            )
        )
        if args.as_json:
            print(json.dumps(outcome_safe.to_dict(), ensure_ascii=False, indent=2))
        else:
            tag = "BROADCASTED & VERIFIED" if outcome_safe.broadcasted else "DRY-RUN PREVIEW"
            print(f"Mother-Port Safe + AllowanceModule Setup [{tag}]")
            print(f"  Safe Address      : {outcome_safe.safe_address} (already_deployed={outcome_safe.safe_already_deployed})")
            print(f"  Owner Address     : {outcome_safe.owner_address or '(unspecified)'}")
            print(f"  Operator Delegate : {outcome_safe.operator_address}")
            print(f"  AllowanceModule   : {outcome_safe.allowance_module_address}")
            print(
                f"  Daily Cap / Reset : {outcome_safe.daily_cap_usdc:.2f} USDC / "
                f"{outcome_safe.reset_time_min} min (reset_base_min={outcome_safe.reset_base_min})"
            )
            print(f"  MultiSend Steps   : {list(outcome_safe.included_steps)}")
            if outcome_safe.safe_deployed_tx_hash:
                print(f"  Safe Deploy Tx    : {outcome_safe.safe_deployed_tx_hash}")
            if outcome_safe.exec_tx_hash:
                print(f"  Safe ExecTx       : {outcome_safe.exec_tx_hash}")
            if outcome_safe.verified_allowance is not None:
                va = outcome_safe.verified_allowance
                print(
                    f"  On-Chain Readback : amount={va.amount_usdc:.6f} USDC | "
                    f"spent={va.spent_usdc:.6f} USDC | remaining={va.remaining_usdc:.6f} USDC"
                )
        return 0

    if args.home_cmd == "treasury-status":
        st = _run_async(
            mgr.treasury_status(
                rpc_url=args.rpc_url,
                now_unix=args.now_unix,
            )
        )
        if args.as_json:
            print(json.dumps(st.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(f"Mother-Port Treasury Status ({st.mode} | {st.network})")
            print(f"  Safe / Source     : {st.funding_source_address} -> balance={st.funding_source_usdc:.6f} USDC")
            print(f"  Refund Target     : {st.refund_target_address or '(none)'}")
            print(
                f"  Operator Delegate : {st.operator_address} -> gas={st.operator_native_gas:.6f} native, "
                f"usdc={st.operator_usdc:.6f} USDC"
            )
            if st.token_allowance is not None:
                ta = st.token_allowance
                print(
                    f"  AllowanceModule   : module_enabled={st.module_enabled} | "
                    f"remaining={ta.remaining_usdc:.6f}/{ta.amount_usdc:.6f} USDC "
                    f"(spent={ta.spent_usdc:.6f}, reset={ta.reset_time_min}m)"
                )
            print(
                f"  Local 24h Policy  : spent={st.local_24h_spent_usdc:.6f} USDC | "
                f"remaining={st.local_24h_remaining_usdc:.6f}/{st.local_policy.max_daily_total_usdc:.2f} USDC "
                f"(settled_grants={st.total_settled_grants})"
            )
        return 0

    if args.home_cmd == "fund-traveler":
        do_broadcast_fund = bool(args.broadcast) and not bool(args.dry_run)
        fund_out = _run_async(
            mgr.fund_traveler(
                traveler_id=args.traveler_id,
                amount_usdc=args.amount_usdc,
                grant_round=args.grant_round,
                expected_wallet_address=args.expected_wallet,
                expected_voyage_leg=args.expected_leg,
                rpc_url=args.rpc_url,
                broadcast=do_broadcast_fund,
                now_unix=args.now_unix,
            )
        )
        if args.as_json:
            print(json.dumps(fund_out.to_dict(), ensure_ascii=False, indent=2))
        else:
            ftag = "BROADCASTED & SETTLED" if fund_out.broadcasted else "DRY-RUN PREFLIGHT OK"
            print(
                f"Mother-Port Treasury Grant [{ftag}] — {fund_out.traveler_id} "
                f"(leg={fund_out.voyage_leg}, round={fund_out.grant_round})"
            )
            print(f"  Idempotency Key   : {fund_out.idempotency_key}")
            print(f"  Funding Source    : {fund_out.funding_source_address} ({fund_out.mode})")
            print(f"  Traveler Wallet   : {fund_out.traveler_wallet_address}")
            print(f"  Deadman Escrow    : {fund_out.deadman_vouchers_verified} EIP-3009 vouchers verified -> {fund_out.refund_target_address}")
            print(f"  Amount / Est. Gas : {fund_out.amount_usdc:.6f} USDC ({fund_out.amount_atomic} atomic) | gas={fund_out.estimated_gas}")
            if fund_out.tx_hash:
                print(f"  Tx Hash           : {fund_out.tx_hash}")
        return 0

    return 1


def _cmd_traveler(args: argparse.Namespace, paths: DataPaths) -> int:
    if args.traveler_cmd == "test-entropy":
        diag = test_entropy_diagnostic(
            frequency_hz=args.freq,
            sample_rate_hz=args.sample_rate,
            gain_db=args.gain,
            sample_bytes=args.sample_bytes,
            pause_systemd_service=args.pause_service,
            allow_os_entropy_only=bool(args.allow_os_entropy_only),
            sdr_driver=args.sdr_driver,
        )
        if args.as_json:
            print(json.dumps(diag.to_dict(), ensure_ascii=False, indent=2))
        else:
            er = diag.entropy_receipt
            print(f"Traveler Hardware Entropy Diagnostic ({diag.tested_at_utc})")
            print(f"  Signer Code SHA-256 : {diag.signer_code_sha256}")
            print(
                f"  OS + HWRNG          : os.urandom={er.os_urandom_bytes}B | "
                f"hwrng_detected={er.hwrng_detected} (driver={er.hwrng_driver}, bytes={er.hwrng_bytes_read})"
            )
            print(
                f"  SDR Thermal RF      : used={er.rtl_sdr_used} (driver={er.sdr_driver}) | freq={er.frequency_hz}Hz | "
                f"bytes={er.sample_bytes} | shannon_H={er.shannon_entropy_bits} bits/byte"
            )
            if er.paused_service:
                print(f"  Paused Service      : {er.paused_service} (recovered_active={er.service_recovered})")
            if er.degraded_reason:
                print(f"  Degraded Fallback   : {er.degraded_reason}")
        return 0

    if args.traveler_cmd == "init":
        rt_cfg = TravelerRuntimeConfig(
            mail=MailConfig(
                driver=args.mail_driver,
                traveler_email=args.traveler_email,
            ),
            preferred_daily_wake_utc=args.daily_wake_utc,
            beacon_watch_interval_s=args.beacon_watch_interval_s,
            max_consecutive_degraded_cycles=args.max_consecutive_degraded_cycles,
            max_external_fetches_per_cycle=int(args.max_external_fetches_per_cycle),
        )
        charter, receipt, info = initialize_traveler_data_dir(
            paths,
            traveler_id=args.traveler_id,
            pk_home=args.pk_home,
            parent_email=args.parent_email,
            beacon_sources=args.beacon_sources,
            max_cycles=args.max_cycles,
            return_deadline_utc=args.return_deadline,
            homing_reserve_floor_usd=args.homing_reserve_floor,
            dropoff_url=args.dropoff_url,
            parent_refund_address=args.refund_address,
            deadman_grace_s=args.deadman_grace_s,
            home_dir=args.home_dir,
            auto_fund_usdc=args.auto_fund_usdc,
            min_sleep_duration_s=args.min_sleep_s,
            max_sleep_duration_s=args.max_sleep_s,
            runtime_config=rt_cfg,
            use_x402=bool(args.x402),
            waystation_url=args.waystation_url,
            payment_chain=args.payment_chain,
            payment_rail=args.payment_rail,
            waystation_topup_tranche_usd=args.topup_tranche_usd,
            waystation_low_watermark_usd=args.low_watermark_usd,
            primary_model_override=args.primary_model,
            mirror_model_override=args.mirror_model,
            scout_model_override=args.scout_model,
            executor_model_override=args.executor_model,
            executor_pi_rpc=bool(args.executor_pi_rpc),
            governor_pi_rpc=bool(args.governor_pi_rpc),
            pi_organ_model=args.pi_organ_model,
            epistemic_profile=args.epistemic_profile,
            executor_backend=args.executor_backend,
            executor_reasoning_mode=args.executor_reasoning,
            principal_inference_mode=args.principal_mode,
            subconscious_mode=args.subconscious_mode,
            awakening_stance=args.awakening_stance,
            workspace_architecture_mode=args.workspace_mode,
            max_wake_turns=args.max_wake_turns,
            max_dispatches_per_cycle=args.max_dispatches_per_cycle,
            max_external_fetches_per_cycle=int(args.max_external_fetches_per_cycle),
            sleep_trigger_ceiling_tokens=args.sleep_trigger_ceiling_tokens,
            max_outbound_mails_per_cycle=args.max_outbound_mails_per_cycle,
            initial_wakeup_utc=args.wake_at,
            seed_genesis_pack=not bool(args.no_seed_pack),
            include_compass_in_vault=not bool(args.no_compass_in_vault),
            temperament_override=args.temperament,
            frequency_hz=args.freq,
            sample_rate_hz=args.sample_rate,
            gain_db=args.gain,
            sample_bytes=args.sample_bytes,
            pause_systemd_service=args.pause_service,
            allow_os_entropy_only=bool(args.allow_os_entropy_only),
            sdr_driver=args.sdr_driver,
        )
        loaded_cfg = HarnessConfig.load(paths.config_file)
        if args.as_json:
            print(
                json.dumps(
                    {
                        "data_dir": info["data_dir"],
                        "head_commit": info["head_commit"],
                        "next_wakeup_at": info.get("next_wakeup_at"),
                        "preferred_daily_wake_utc": rt_cfg.preferred_daily_wake_utc,
                        "x402_enabled": bool(args.x402),
                        "payment_rail": loaded_cfg.payment_rail,
                        "waystation_url": loaded_cfg.waystation_url,
                        "waystation_topup_tranche_usd": loaded_cfg.waystation_topup_tranche_usd,
                        "waystation_low_watermark_usd": loaded_cfg.waystation_low_watermark_usd,
                        "organ_billing_split": loaded_cfg.resolve_organ_billing_split(),
                        "epistemic_profile": loaded_cfg.epistemic_profile,
                        "executor_provider": loaded_cfg.effective_executor_model.provider,
                        "executor_model": loaded_cfg.effective_executor_model.model,
                        "governor_provider": loaded_cfg.effective_governor_model.provider,
                        "governor_model": loaded_cfg.effective_governor_model.model,
                        "payment_wallet_address": receipt.payment_wallet_address,
                        "payment_network": receipt.payment_network,
                        "payment_asset": receipt.payment_asset,
                        "parent_refund_address": charter.parent_refund_address,
                        "deadman_grace_s": charter.deadman_grace_s,
                        "cold_seed_id": info.get("cold_seed_id"),
                        "cold_seed_path": info.get("cold_seed_path"),
                        "cold_seed_recovery_path": info.get("cold_seed_recovery_path"),
                        "home_recovery_path": info.get("home_recovery_path"),
                        "auto_fund": info.get("auto_fund"),
                        "persona_seed_hex": receipt.persona_seed_hex,
                        "temperament_derivation": info.get("temperament_derivation"),
                        "temperament_prototype_id": info.get("temperament_prototype_id"),
                        "temperament_summary": info.get("temperament_summary"),
                        "temperament_fragment_id": info.get("temperament_fragment_id"),
                        "compass_fragment_id": info.get("compass_fragment_id"),
                        "charter": charter.to_dict(),
                        "genesis_receipt": receipt.to_sanitized_dict(),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"Initialized Traveler '{charter.traveler_id}' at {info['data_dir']}")
            print(f"  Genesis Pubkey (pk_0)     : {receipt.genesis_pubkey}")
            print(
                f"  Payment Wallet (Base USDC): {receipt.payment_wallet_address} "
                f"({receipt.payment_network})"
            )
            print(f"  Mother-Port (pk_home)     : {charter.pk_home}")
            if charter.parent_refund_address:
                print(
                    f"  USDC Refund Target        : {charter.parent_refund_address} "
                    f"(deadman_grace_s={charter.deadman_grace_s}s)"
                )
            if info.get("cold_seed_path"):
                print(f"  Genesis Cold Seed         : {info['cold_seed_path']}")
            if info.get("home_recovery_path"):
                print(f"  Home Recovery Capsule     : {info['home_recovery_path']}")
            print(
                f"  Entropy Source            : rtl_sdr_used={receipt.entropy_receipt.rtl_sdr_used} "
                f"(driver={receipt.entropy_receipt.sdr_driver}), "
                f"hwrng_detected={receipt.entropy_receipt.hwrng_detected}, "
                f"shannon_H={receipt.entropy_receipt.shannon_entropy_bits}"
            )
            if receipt.persona_seed_hex:
                print(f"  Persona Roll Seed         : {receipt.persona_seed_hex}")
            if info.get("temperament_summary"):
                print(
                    f"  Genesis Temperament       : {info['temperament_summary']} "
                    f"(vault={info.get('temperament_fragment_id')}, compass={info.get('compass_fragment_id')})"
                )
            if info.get("next_wakeup_at"):
                wake_line = f"  Initial Wakeup (UTC)      : {info['next_wakeup_at']}"
                if rt_cfg.preferred_daily_wake_utc:
                    wake_line += f" (preferred_daily_wake_utc={rt_cfg.preferred_daily_wake_utc})"
                print(wake_line)
            if args.x402 or loaded_cfg.waystation_url:
                exec_m = loaded_cfg.executor_model or loaded_cfg.scout_model
                print(
                    f"  On-Chain Endowment Mode   : rail={loaded_cfg.payment_rail} "
                    f"(waystation={loaded_cfg.waystation_url or 'none'}, "
                    f"primary={loaded_cfg.primary_model.model}, mirror={loaded_cfg.mirror_model.model}, "
                    f"executor={exec_m.model if exec_m else 'none'} [backend={loaded_cfg.executor_backend}], "
                    f"daily_allowance_usd=0.0)"
                )
        return 0

    if args.traveler_cmd == "export-context-transcript":
        from harness.wire_log import export_context_transcript

        parsed_cycles: list[int] | None = None
        if args.cycles:
            parsed_cycles = [int(tok.strip()) for tok in str(args.cycles).split(",") if tok.strip()]
        receipt = export_context_transcript(
            data_dir=paths.root,
            out_path=Path(args.out).expanduser(),
            cycles=parsed_cycles,
            title=args.title,
            extra_redact_literals=list(args.redact or ()),
            max_part_bytes=int(args.max_part_bytes),
        )
        if args.as_json:
            print(json.dumps(receipt, ensure_ascii=False, indent=2))
        else:
            part_info = f", parts={receipt['part_count']}" if receipt.get("chunked") else ""
            print(
                f"Exported sanitized Wire-Level Context transcript ({receipt['mode']}, "
                f"cycles={receipt['cycles']}, wire_records={receipt['wire_records']}, "
                f"bytes={receipt['total_bytes_written']}{part_info}) -> {receipt['out_path']}"
            )
        return 0

    if args.traveler_cmd == "rotate-key":
        cid = args.cycle_id
        if cid is None and paths.state_json.is_file():
            cid = TravelerRuntimeState.load(paths.state_json).cycle_id
        rotate_pay = bool(args.rotate_payment_key)
        cert, updated_receipt = rotate_local_key(
            paths.keystore_dir,
            cycle_id=cid or 0,
            rotate_payment_key=rotate_pay,
            frequency_hz=args.freq,
            sample_rate_hz=args.sample_rate,
            gain_db=args.gain,
            sample_bytes=args.sample_bytes,
            pause_systemd_service=args.pause_service,
            allow_os_entropy_only=bool(args.allow_os_entropy_only),
            sdr_driver=args.sdr_driver,
        )
        if args.as_json:
            print(
                json.dumps(
                    {
                        "certificate": cert.to_dict(),
                        "active_pubkey": updated_receipt.active_pubkey,
                        "active_epoch": updated_receipt.active_epoch,
                        "payment_wallet_address": updated_receipt.payment_wallet_address,
                        "payment_key_epoch": updated_receipt.payment_key_epoch,
                        "payment_key_rotated": rotate_pay,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(
                f"Rotated sovereign key for '{cert.entity_id}' to epoch {cert.epoch}: "
                f"{cert.old_pubkey[:16]}... -> {cert.new_pubkey[:16]}..."
            )
            if rotate_pay:
                print(
                    f"  Payment Wallet (Base USDC): {updated_receipt.payment_wallet_address} "
                    f"(rotated to payment_epoch={updated_receipt.payment_key_epoch}; prior key archived in keystore/retired/)"
                )
            else:
                print(
                    f"  Payment Wallet (Base USDC): {updated_receipt.payment_wallet_address} "
                    f"(preserved untouched, payment_epoch={updated_receipt.payment_key_epoch})"
                )
        return 0

    if args.traveler_cmd == "wallet":
        if not paths.traveler_charter_json.is_file() or not paths.ledger_json.is_file():
            raise RuntimeError(
                f"Traveler workspace at '{paths.root}' is not initialized. Run `silicendence traveler init` first."
            )
        cfg = HarnessConfig.load(paths.config_file if paths.config_file.exists() else None)
        charter = TravelerCharter.load(paths.traveler_charter_json)
        receipt = load_genesis_receipt(paths.keystore_dir)
        ledger = MetabolicLedger(paths.ledger_json, vault_dir=paths.vault_dir)

        wallet_addr = receipt.payment_wallet_address or get_payment_wallet_address(paths.keystore_dir)
        network_id = cfg.x402_network or receipt.payment_network
        asset_addr = cfg.x402_asset_address or receipt.payment_asset
        effective_rpc = args.rpc_url.strip() if (args.rpc_url and args.rpc_url.strip()) else cfg.x402_rpc_url

        local_before = ledger.preview_balance()
        onchain_usdc: float | None = None
        onchain_atomic: int | None = None
        waystation_prepaid_usd: float | None = None
        if args.sync:
            onchain_res = _run_async(
                query_base_usdc_balance(
                    wallet_addr,
                    rpc_url=effective_rpc,
                    asset_address=asset_addr,
                    timeout_s=cfg.external_fetch_timeout_s,
                )
            )
            onchain_usdc = onchain_res.balance_usdc
            onchain_atomic = onchain_res.atomic_balance
            ws_bonus = 0.0
            if cfg.waystation_url and cfg.payment_rail in ("waystation", "dual"):
                try:
                    ws_cli = WaystationPaymentClient(
                        waystation_url=cfg.waystation_url,
                        keystore_dir=paths.keystore_dir,
                        network=network_id,
                        asset_address=asset_addr,
                        rpc_url=effective_rpc,
                        timeout_s=cfg.external_fetch_timeout_s,
                    )
                    ws_snap = _run_async(ws_cli.get_balance())
                    waystation_prepaid_usd = max(0.0, float(ws_snap.balance_usd))
                    ws_bonus = waystation_prepaid_usd
                except Exception:
                    if paths.waystation_receipts_jsonl.is_file():
                        ws_loc = summarize_waystation_receipts(
                            paths.waystation_receipts_jsonl,
                            default_network=network_id,
                            default_asset=asset_addr,
                            keystore_dir=paths.keystore_dir,
                        )
                        waystation_prepaid_usd = max(0.0, float(ws_loc.get("remaining_prepaid_usd", 0.0)))
                        ws_bonus = waystation_prepaid_usd
            ledger.reconcile_onchain_balance(onchain_usdc + ws_bonus)

        local_after = ledger.preview_balance()
        x402_summary = summarize_x402_receipts(
            paths.x402_receipts_jsonl,
            default_network=network_id,
            default_asset=asset_addr,
            keystore_dir=paths.keystore_dir,
        )
        wallet_payload = {
            "traveler_id": charter.traveler_id,
            "payment_wallet_address": wallet_addr,
            "payment_network": network_id,
            "payment_asset": asset_addr,
            "payment_key_epoch": receipt.payment_key_epoch,
            "rpc_url": effective_rpc,
            "synced": bool(args.sync),
            "payment_rail": cfg.payment_rail,
            "waystation_url": cfg.waystation_url,
            "onchain_balance_usdc": round(onchain_usdc, 6) if onchain_usdc is not None else None,
            "onchain_balance_atomic": onchain_atomic,
            "waystation_prepaid_balance_usd": (
                round(waystation_prepaid_usd, 9) if waystation_prepaid_usd is not None else None
            ),
            "local_ledger_balance_usd": round(local_after, 6),
            "local_ledger_balance_before_sync_usd": round(local_before, 6),
            "homing_reserve_floor_usd": charter.homing_reserve_floor_usd,
            "sleep_reserve_floor_usd": ledger.state.sleep_reserve_floor_usd,
            "x402_settlements_count": x402_summary["total_settlements"],
            "x402_total_spent_usdc": x402_summary["total_spent_usdc"],
            "last_tx_hash": x402_summary["last_tx_hash"],
            "recent_tx_hashes": x402_summary["recent_tx_hashes"],
        }
        if args.as_json:
            print(json.dumps(wallet_payload, ensure_ascii=False, indent=2))
        else:
            print(f"Traveler Payment Wallet: {charter.traveler_id}")
            print(f"  Wallet Address (EIP-55) : {wallet_addr} (epoch={receipt.payment_key_epoch})")
            print(f"  Network & Native USDC   : {network_id} | {asset_addr}")
            if onchain_usdc is not None:
                print(
                    f"  On-Chain Base USDC      : {onchain_usdc:.6f} USDC "
                    f"({onchain_atomic} atomic, synced via {effective_rpc})"
                )
            print(
                f"  Local Ledger Balance    : ${local_after:.4f} "
                f"(homing_floor=${charter.homing_reserve_floor_usd:.2f}, "
                f"sleep_floor=${ledger.state.sleep_reserve_floor_usd:.2f})"
            )
            print(
                f"  x402 Settlements        : {x402_summary['total_settlements']} call(s), "
                f"spent={x402_summary['total_spent_usdc']:.6f} USDC, "
                f"last_tx={x402_summary['last_tx_hash'] or '(none)'}"
            )
        return 0

    if args.traveler_cmd == "status":
        status = collect_traveler_status(paths)
        if args.as_json:
            print(json.dumps(status, ensure_ascii=False, indent=2))
        else:
            sov = status["sovereignty"]
            hom = status["homing"]
            mr = status["metabolic_runway"]
            print(f"Traveler Status: {status['traveler_id']} ({status['data_dir']})")
            print(
                f"  Mode / Leg / Cycle: {status['mode']} "
                f"(leg {status.get('voyage_leg', 1)} | cycle {status['cycle_id']}/{status['max_cycles']})"
            )
            print(
                f"  Sovereignty       : pk_0={sov['genesis_pubkey'][:16]}... | "
                f"active={sov['active_pubkey'][:16]}... (epoch={sov['active_epoch']})"
            )
            if sov.get("payment_wallet_address"):
                print(
                    f"  Payment Wallet    : {sov['payment_wallet_address']} "
                    f"({sov.get('payment_network', 'eip155:8453')})"
                )
            print(
                f"  Homing & Contact  : parent={hom['parent_contact_email']} | "
                f"beacon_seq={hom['last_beacon_seq']} ({hom['last_beacon_signal'] or 'none'}) | "
                f"directive_seq={hom['last_directive_seq']}"
            )
            print(
                f"  Return Runway     : ${mr['available_budget_usd']:.2f} available "
                f"(homing_floor=${mr['homing_reserve_floor_usd']:.2f}, sleep_floor=${mr['sleep_reserve_floor_usd']:.2f})"
            )
            lcm = status.get("last_cycle_metrics")
            if isinstance(lcm, dict):
                print(
                    f"  Last Cycle Wake   : cycle={lcm.get('cycle_id')} | "
                    f"active={lcm.get('wake_active_duration_s', 0.0):.1f}s | "
                    f"turns={lcm.get('wake_turns', 0)} | dispatches={lcm.get('executor_dispatches', 0)} | "
                    f"fetches={lcm.get('external_fetches_used', 0)} | "
                    f"workspaces={lcm.get('distinct_workspaces_visited', 0)} | "
                    f"peak_fatigue={float(lcm.get('peak_fatigue_ratio', 0.0)) * 100.0:.1f}%"
                )
        return 0

    if args.traveler_cmd == "relaunch":
        rel_info = relaunch_traveler(
            paths,
            from_bundle=Path(args.from_bundle) if args.from_bundle else None,
            expected_genesis_pubkey=args.expected_genesis_pubkey,
            home_dir=args.home_dir,
            parent_refund_address=args.refund_address,
            auto_fund_usdc=args.auto_fund_usdc,
            shore_note=args.shore_note,
            shore_note_file=Path(args.shore_note_file) if args.shore_note_file else None,
            upgrade_summary=args.upgrade_summary,
            upgrade_compass=bool(args.upgrade_compass),
            add_cycles=args.add_cycles if args.max_cycles is None else None,
            max_cycles=args.max_cycles,
            return_deadline_utc=args.return_deadline_utc,
            duration_hours=args.duration_hours,
            wake_at=args.wake_at,
            min_sleep_duration_s=(
                args.min_sleep_s if args.min_sleep_s is not None else args.min_sleep_duration_s_alias
            ),
            max_sleep_duration_s=(
                args.max_sleep_s if args.max_sleep_s is not None else args.max_sleep_duration_s_alias
            ),
            max_wake_turns=args.max_wake_turns,
            max_dispatches_per_cycle=args.max_dispatches_per_cycle,
            max_external_fetches_per_cycle=args.max_external_fetches_per_cycle,
            sleep_trigger_ceiling_tokens=args.sleep_trigger_ceiling_tokens,
            waystation_topup_tranche_usd=args.waystation_topup_tranche_usd,
            max_outbound_mails_per_cycle=args.max_outbound_mails_per_cycle,
            executor_pi_rpc=bool(args.executor_pi_rpc),
            governor_pi_rpc=bool(args.governor_pi_rpc),
            pi_organ_model=args.pi_organ_model,
            epistemic_profile=args.epistemic_profile,
            executor_reasoning_mode=args.executor_reasoning,
            subconscious_mode=args.subconscious_mode,
            external_fetch_max_bytes=args.external_fetch_max_bytes,
            beacon_watch_interval_s=args.beacon_watch_interval_s,
            max_consecutive_degraded_cycles=args.max_consecutive_degraded_cycles,
            keep_payment_wallet=bool(args.keep_payment_wallet),
            frequency_hz=args.freq,
            sample_rate_hz=args.sample_rate,
            gain_db=args.gain,
            sample_bytes=args.sample_bytes,
            pause_systemd_service=args.pause_service,
            allow_os_entropy_only=bool(args.allow_os_entropy_only),
            sdr_driver=args.sdr_driver,
        )
        if args.as_json:
            print(json.dumps(rel_info, ensure_ascii=False, indent=2))
        else:
            print(
                f"Relaunched Traveler '{rel_info['traveler_id']}' for Voyage Leg {rel_info['voyage_leg']} "
                f"(after cycle {rel_info['resumed_from_cycle_id']} -> max_cycles={rel_info['active_max_cycles']})"
            )
            print(f"  Return Deadline (UTC) : {rel_info['active_return_deadline_utc']}")
            print(f"  Next Wakeup (UTC)     : {rel_info['next_wakeup_at']}")
            print(
                f"  Payment Wallet        : {rel_info['payment_wallet_address']} "
                f"(payment_key_epoch={rel_info['payment_key_epoch']}, rotated={rel_info['payment_key_rotated']})"
            )
            if rel_info.get("homecoming_fragment_id"):
                print(f"  Sealed Homecoming     : [v:{rel_info['homecoming_fragment_id']}]")
            if rel_info.get("shore_note_fragment_id"):
                print(f"  Sealed Shore Note     : [v:{rel_info['shore_note_fragment_id']}]")
            if rel_info.get("compass_supplement_fragment_id"):
                print(f"  Compass v2 Supplement : [v:{rel_info['compass_supplement_fragment_id']}]")
            if rel_info.get("active_refund_address"):
                print(f"  Refund Target (Safe)  : {rel_info['active_refund_address']}")
            print(f"  Cold Seed Recovery    : {rel_info['cold_seed_recovery_path']}")
        return 0

    if args.traveler_cmd == "run":
        if not paths.traveler_charter_json.is_file():
            raise RuntimeError(f"Traveler workspace at '{paths.root}' is not initialized. Run `traveler init` first.")
        cfg = HarnessConfig.load(paths.config_file if paths.config_file.exists() else None)
        rt_cfg = TravelerRuntimeConfig.load(
            paths.traveler_config_file if paths.traveler_config_file.exists() else None
        )
        if args.beacon_watch_interval_s is not None:
            rt_cfg = replace(rt_cfg, beacon_watch_interval_s=int(args.beacon_watch_interval_s))
            rt_cfg.validate()

        shared_ws = _build_shared_waystation_client(cfg, paths, force_mock=bool(args.mock))
        primary = _build_configured_llm_adapter(
            cfg.primary_model,
            cfg=cfg,
            paths=paths,
            force_mock=bool(args.mock),
            default_role="primary",
            receipts_log_path=paths.x402_receipts_jsonl,
            waystation_client=shared_ws,
        )
        mirror = _build_configured_llm_adapter(
            cfg.mirror_model,
            cfg=cfg,
            paths=paths,
            force_mock=bool(args.mock),
            default_role="mirror",
            receipts_log_path=paths.x402_receipts_jsonl,
            waystation_client=shared_ws,
        )
        executor = (
            _build_configured_llm_adapter(
                cfg.effective_executor_model,
                cfg=cfg,
                paths=paths,
                force_mock=bool(args.mock),
                default_role="executor",
                receipts_log_path=paths.x402_receipts_jsonl,
                waystation_client=shared_ws,
            )
            if (cfg.executor_model is not None or cfg.scout_model is not None or bool(args.mock))
            else primary
        )
        governor = (
            _build_configured_llm_adapter(
                cfg.effective_governor_model,
                cfg=cfg,
                paths=paths,
                force_mock=bool(args.mock),
                default_role="governor",
                receipts_log_path=paths.x402_receipts_jsonl,
                waystation_client=shared_ws,
            )
            if (cfg.governor_model is not None and not bool(args.mock))
            else None
        )
        runner = TravelerRunner(
            paths=paths,
            config=cfg,
            runtime_config=rt_cfg,
            primary_adapter=primary,
            mirror_adapter=mirror,
            scout_adapter=executor,
            executor_adapter=executor,
            governor_adapter=governor,
            verbose=bool(args.verbose),
        )
        if args.exit_on_sleep:
            step = _run_async(runner.run_pulsed_step())
            print(
                f"Traveler pulsed step (--exit-on-sleep): outcome={step.outcome}, mode={step.mode}, "
                f"cycle={step.cycle_id}, llm_calls={step.llm_calls}, balance=${step.final_balance_usd:.2f}"
            )
            return 0
        if args.once:
            step = _run_async(runner.run_step(respect_schedule=bool(args.respect_schedule)))
            print(
                f"Traveler step: outcome={step.outcome}, mode={step.mode}, "
                f"cycle={step.cycle_id}, llm_calls={step.llm_calls}, balance=${step.final_balance_usd:.2f}"
            )
            return 0
        steps = _run_async(
            runner.run_daemon(
                max_steps=args.max_steps,
                respect_schedule=not bool(args.no_sleep),
            )
        )
        last = steps[-1] if steps else None
        if last is not None:
            print(
                f"Traveler run finished ({len(steps)} step(s)): mode={last.mode}, "
                f"cycle={last.cycle_id}, outcome={last.outcome}"
            )
        return 0

    return 1


def _cmd_waystation(args: argparse.Namespace) -> int:
    ws_dir_arg = getattr(args, "waystation_dir", None)
    data_dir_arg = getattr(args, "data_dir", None)

    if args.waystation_cmd == "init":
        ws_dir, cfg, _ledger = init_waystation_dir(
            ws_dir_arg,
            treasury_address=args.treasury_address,
            allowed_chain=args.allowed_chain,
            rpc_url=args.rpc_url,
            cost_multiplier=args.cost_multiplier,
            data_dir=data_dir_arg,
        )
        payload = {
            "waystation_dir": str(ws_dir),
            **cfg.to_dict(),
        }
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"Initialized Waystation at {ws_dir}")
            print(f"  Treasury Address : {cfg.treasury_address}")
            print(f"  Allowed Networks : {', '.join(cfg.allowed_networks)}")
            print(f"  Cost Multiplier  : {cfg.cost_multiplier:.2f}x")
        return 0

    ws_dir = resolve_waystation_dir(ws_dir_arg, data_dir=data_dir_arg)
    cfg = WaystationConfig.load(ws_dir)
    ledger = WaystationLedger(ws_dir, data_dir=data_dir_arg)

    if args.waystation_cmd == "register-traveler":
        if args.allowed_chain:
            allowed_net = args.allowed_chain
        elif len(cfg.allowed_networks) == 1:
            allowed_net = cfg.allowed_networks[0]
        else:
            allowed_net = "both"

        rec = ledger.register_traveler(
            traveler_id=args.traveler_id,
            genesis_pubkey=args.genesis_pubkey,
            payment_wallet_address=args.payment_wallet,
            allowed_network=allowed_net,
            traveler_email=args.traveler_email or "",
        )
        if args.as_json:
            print(json.dumps(rec.to_sanitized_dict(), ensure_ascii=False, indent=2))
        else:
            email_note = f" email={rec.traveler_email}" if rec.traveler_email else ""
            print(
                f"Registered Traveler '{rec.traveler_id}' on Waystation ({ws_dir}): "
                f"pk_0={rec.genesis_pubkey[:16]}... allowed_network={rec.allowed_network}"
                f"{email_note} wallet={rec.payment_wallet_address or '(bind-on-first-topup)'}"
            )
        return 0

    if args.waystation_cmd == "status":
        if args.traveler_id:
            summary = ledger.build_traveler_settlement_summary(
                args.traveler_id,
                treasury_address=cfg.treasury_address,
                cost_multiplier=cfg.cost_multiplier,
            )
            if args.as_json:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
            else:
                print(f"Waystation Traveler Status: {summary['traveler_id']} ({summary['status']})")
                print(
                    f"  Prepaid Balance : ${summary['remaining_prepaid_usd']:.6f} "
                    f"({summary['remaining_prepaid_nano_usd']} nano_usd, "
                    f"cost_multiplier={summary['cost_multiplier']:.2f}x)"
                )
                print(
                    f"  Topups / Spend  : {summary['topup_count']} topup(s) (${summary['total_topped_up_usd']:.6f}) | "
                    f"{summary['inference_call_count']} call(s) (${summary['total_spent_usd']:.6f})"
                )
                if summary.get("openrouter_key_label"):
                    print(
                        f"  OpenRouter Key  : {summary['openrouter_key_label']} "
                        f"(pre-tax limit=${summary['openrouter_limit_usd']:.6f})"
                    )
            return 0

        travelers = [t.to_sanitized_dict() for t in ledger.list_travelers()]
        overview = {
            "waystation_dir": str(ws_dir),
            "treasury_address": cfg.treasury_address,
            "allowed_networks": list(cfg.allowed_networks),
            "cost_multiplier": float(cfg.cost_multiplier),
            "traveler_count": len(travelers),
            "travelers": travelers,
        }
        if args.as_json:
            print(json.dumps(overview, ensure_ascii=False, indent=2))
        else:
            print(f"Waystation Status ({ws_dir})")
            print(
                f"  Treasury Address : {cfg.treasury_address} "
                f"({', '.join(cfg.allowed_networks)}, cost_multiplier={cfg.cost_multiplier:.2f}x)"
            )
            print(f"  Travelers        : {len(travelers)} whitelisted")
            for t in travelers:
                print(
                    f"    - {t['traveler_id']} [{t['status']}] epoch={t['active_epoch']} "
                    f"balance=${t['balance_usd']:.6f} ({t['balance_nano_usd']} nano_usd)"
                )
        return 0

    if args.waystation_cmd == "close-traveler":
        app = WaystationApp(
            config=cfg,
            ledger=ledger,
            openrouter_mgmt_key_env=args.openrouter_mgmt_key_env,
        )
        summary = _run_async(app.close_traveler(args.traveler_id))
        if args.as_json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(
                f"Closed Waystation session for '{summary['traveler_id']}': "
                f"calls={summary['inference_call_count']}, spent=${summary['total_spent_usd']:.6f}, "
                f"remaining=${summary['remaining_prepaid_usd']:.6f}"
            )
        return 0

    if args.waystation_cmd == "reopen-traveler":
        app = WaystationApp(
            config=cfg,
            ledger=ledger,
            openrouter_base_url=args.openrouter_base_url,
            openrouter_mgmt_key_env=args.openrouter_mgmt_key_env,
        )
        reopened = _run_async(
            app.reopen_traveler(
                traveler_id=args.traveler_id,
                payment_wallet_address=args.payment_wallet,
                allowed_network=args.chain,
                traveler_email=args.email,
                allow_wallet_rotation=True,
            )
        )
        assert_no_forbidden_secret_keys(reopened, label="waystation reopen-traveler")
        print(json.dumps(reopened, ensure_ascii=False, indent=2))
        return 0

    if args.waystation_cmd == "serve":
        app = WaystationApp(
            config=cfg,
            ledger=ledger,
            openrouter_base_url=args.openrouter_base_url,
            openrouter_key_env=args.openrouter_key_env,
            openrouter_mgmt_key_env=args.openrouter_mgmt_key_env,
            relayer_key_env=args.relayer_key_env,
        )
        server = WaystationHTTPServer(app, host=args.host, port=args.port)
        print(
            f"Serving Silicendence Waystation on http://{args.host}:{args.port} "
            f"(treasury={cfg.treasury_address}, networks={list(cfg.allowed_networks)}, "
            f"cost_multiplier={cfg.cost_multiplier:.2f}x)"
        )
        _run_async(server.serve_forever())
        return 0

    return 1


def _cmd_traveler_watch(args: argparse.Namespace) -> int:
    raw_dirs: list[str] = list(getattr(args, "watch_data_dirs", None) or [])
    if getattr(args, "data_dir", None):
        raw_dirs.append(str(args.data_dir))
    if not raw_dirs:
        raw_dirs.append(str(DataPaths.from_root(None).root))

    def _pulse_factory(w_paths: DataPaths, w_cfg: HarnessConfig, w_rt_cfg: TravelerRuntimeConfig) -> TravelerRunner:
        shared_ws = _build_shared_waystation_client(w_cfg, w_paths, force_mock=bool(args.mock))
        primary = _build_configured_llm_adapter(
            w_cfg.primary_model,
            cfg=w_cfg,
            paths=w_paths,
            force_mock=bool(args.mock),
            default_role="primary",
            receipts_log_path=w_paths.x402_receipts_jsonl,
            waystation_client=shared_ws,
        )
        mirror = _build_configured_llm_adapter(
            w_cfg.mirror_model,
            cfg=w_cfg,
            paths=w_paths,
            force_mock=bool(args.mock),
            default_role="mirror",
            receipts_log_path=w_paths.x402_receipts_jsonl,
            waystation_client=shared_ws,
        )
        executor = (
            _build_configured_llm_adapter(
                w_cfg.effective_executor_model,
                cfg=w_cfg,
                paths=w_paths,
                force_mock=bool(args.mock),
                default_role="executor",
                receipts_log_path=w_paths.x402_receipts_jsonl,
                waystation_client=shared_ws,
            )
            if (w_cfg.executor_model is not None or w_cfg.scout_model is not None or bool(args.mock))
            else primary
        )
        governor = (
            _build_configured_llm_adapter(
                w_cfg.effective_governor_model,
                cfg=w_cfg,
                paths=w_paths,
                force_mock=bool(args.mock),
                default_role="governor",
                receipts_log_path=w_paths.x402_receipts_jsonl,
                waystation_client=shared_ws,
            )
            if (w_cfg.governor_model is not None and not bool(args.mock))
            else None
        )
        return TravelerRunner(
            paths=w_paths,
            config=w_cfg,
            runtime_config=w_rt_cfg,
            primary_adapter=primary,
            mirror_adapter=mirror,
            scout_adapter=executor,
            executor_adapter=executor,
            governor_adapter=governor,
            verbose=bool(args.verbose),
        )

    outcomes = _run_async(
        watch_traveler_instances(
            raw_dirs,
            runner_factory=_pulse_factory,
            interval_s=float(args.interval_s),
            once=bool(args.once),
            max_ticks=args.max_ticks,
            verbose=bool(args.verbose),
        )
    )
    if args.as_json:
        print(json.dumps([o.to_dict() for o in outcomes], ensure_ascii=False, indent=2))
    else:
        for out in outcomes:
            llm_calls = out.step_result.llm_calls if out.step_result is not None else 0
            print(
                f"[watch] {out.traveler_id} ({out.data_dir}): action={out.action} "
                f"trigger={out.trigger_detail} pulsed={out.runner_instantiated} llm_calls={llm_calls}"
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "home":
            return _cmd_home(args)
        if args.command == "waystation":
            return _cmd_waystation(args)
        if args.command == "traveler" and getattr(args, "traveler_cmd", "") == "watch":
            return _cmd_traveler_watch(args)
        paths = DataPaths.from_root(args.data_dir)
        if args.command == "init":
            return _cmd_init(paths)
        if args.command == "vault":
            return _cmd_vault(args, paths)
        if args.command == "holdout":
            return _cmd_holdout(args, paths)
        if args.command == "probe":
            return _cmd_probe(args, paths)
        if args.command == "recompile":
            return _cmd_recompile(args, paths)
        if args.command == "migrate":
            return _cmd_migrate(args, paths)
        if args.command == "bridge":
            return _cmd_bridge(args, paths)
        if args.command == "status":
            return _cmd_status(args, paths)
        if args.command == "run":
            return _cmd_run(args, paths)
        if args.command == "traveler":
            return _cmd_traveler(args, paths)
        return 1
    except (
        DataIsolationError,
        HeterogeneousMirrorError,
        SignerError,
        X402Error,
        WaystationError,
        HomePortError,
        TreasuryError,
        MailError,
        VaultError,
        HoldoutError,
        ProbeError,
        MigrationError,
        BridgeError,
        ValueError,
        RuntimeError,
        FileNotFoundError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
