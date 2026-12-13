"""Command-line interface (`silicendence`) for init, vault, bridge, status, and harness run."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
from typing import Any

from bridge.service import BridgeError, BridgeService
from harness.config import DataIsolationError, DataPaths, HarnessConfig, HeterogeneousMirrorError
from harness.git_repo import InstanceGitRepo, initialize_data_dir
from harness.ledger import MetabolicLedger
from harness.llm import build_llm_adapter
from harness.loop import HarnessRunner, InstanceRuntimeState
from harness.provenance import count_effective_memory_chars
from harness.vault_store import VALID_SOURCE_TYPES, VaultError, VaultIngester, VaultReader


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="silicendence",
        description="Silicendence v0.2 — Bionic harness, immutable master-tape vault, and carbon-silicon bridge.",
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

    vault_sub.add_parser("verify", help="Verify SHA-256 integrity of all vault fragments against index.jsonl.")
    vault_sub.add_parser("list", help="List indexed vault fragments and tag summary.")

    # 3. silicendence bridge {list,reply}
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

    # 4. silicendence status
    status_p = sub.add_parser("status", help="Display state machine mode, metabolic runway, memory usage, and bridge queue.")
    status_p.add_argument("--json", action="store_true", dest="as_json", help="Emit status as JSON.")

    # 5. silicendence run
    run_p = sub.add_parser("run", help="Run the 0-token bionic harness event loop.")
    run_p.add_argument("--once", action="store_true", help="Execute a single WAKE -> SLEEP -> Commit cycle and exit.")
    run_p.add_argument("--mock", action="store_true", help="Use built-in deterministic MockLLMAdapter (0 API cost).")
    run_p.add_argument(
        "--wake-trigger",
        default=None,
        choices=["scheduled_alarm", "carbon_reply", "threshold_interrupt"],
        help="Optional explicit wake_trigger for --once runs.",
    )

    return parser


def _cmd_init(paths: DataPaths) -> int:
    info = initialize_data_dir(paths)
    print(f"Initialized Silicendence data directory: {info['data_dir']}")
    print(f"Private instance Git repository: {info['instance_dir']} (HEAD={info['head_commit'][:12]})")
    return 0


def _cmd_vault(args: argparse.Namespace, paths: DataPaths) -> int:
    if args.vault_cmd == "ingest":
        paths.vault_fragments.mkdir(parents=True, exist_ok=True)
        ingester = VaultIngester(paths.vault_dir)
        tags = _parse_tags(args.tags)
        results = ingester.ingest_path(
            Path(args.source),
            source_type=args.source_type,
            title=args.title,
            tags=tags,
            authored_at=args.authored_at,
        )
        for meta, created in results:
            state_str = "INGESTED" if created else "SKIPPED_DUPLICATE"
            print(f"[{state_str}] {meta.id} -> {meta.rel_path} (sha256={meta.sha256[:16]}...)")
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
    primary = build_llm_adapter(cfg.primary_model, force_mock=bool(args.mock), default_role="primary")
    mirror = build_llm_adapter(cfg.mirror_model, force_mock=bool(args.mock), default_role="mirror")
    runner = HarnessRunner(
        paths=paths,
        config=cfg,
        primary_adapter=primary,
        mirror_adapter=mirror,
    )
    if args.once:
        res = asyncio.run(runner.run_single_cycle(wake_trigger=args.wake_trigger))
        print(
            f"Completed cycle {res.cycle_id:04d} (commit={res.git_commit[:12]}, "
            f"balance=${res.final_balance_usd:.2f}, next_wakeup={res.next_wakeup_at})"
        )
        return 0

    asyncio.run(runner.run_daemon())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        paths = DataPaths.from_root(args.data_dir)
        if args.command == "init":
            return _cmd_init(paths)
        if args.command == "vault":
            return _cmd_vault(args, paths)
        if args.command == "bridge":
            return _cmd_bridge(args, paths)
        if args.command == "status":
            return _cmd_status(args, paths)
        if args.command == "run":
            return _cmd_run(args, paths)
        return 1
    except (DataIsolationError, HeterogeneousMirrorError, VaultError, BridgeError, RuntimeError, FileNotFoundError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
