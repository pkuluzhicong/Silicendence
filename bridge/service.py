"""Asynchronous low-frequency Carbon-Silicon Anamnesis Bridge (outbox_to_carbon & inbox_from_carbon)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import signal
from typing import Any
import yaml

from harness.config import DataPaths
from harness.git_repo import format_utc_iso
from harness.vault_store import VaultFragmentMeta, VaultIngester, parse_fragment_text


class BridgeError(RuntimeError):
    """Raised when a bridge outbox/inbox operation fails validation."""


_INQUIRY_ID_RE = re.compile(r"^(?:inq|inquiry)-?(\d{1,8})$", re.IGNORECASE)


def normalize_inquiry_id(raw_id: str) -> tuple[str, int]:
    """Normalize 'inq-0001', 'inquiry-0001', or '1' to canonical ('inq-0001', 1) with strict traversal guard."""
    cleaned = raw_id.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise BridgeError(f"Invalid inquiry_id: {raw_id!r}")
    if cleaned.isdigit():
        num = int(cleaned)
    else:
        m = _INQUIRY_ID_RE.match(cleaned)
        if not m:
            raise BridgeError(f"Invalid inquiry_id format: {raw_id!r} (expected e.g. 'inq-0001')")
        num = int(m.group(1))
    if num < 0:
        raise BridgeError(f"Negative inquiry number: {raw_id!r}")
    return f"inq-{num:04d}", num


@dataclass(frozen=True)
class CarbonInquiry:
    """Silicon-to-Carbon high-signal inquiry stored in bridge/outbox_to_carbon/."""

    id: str
    cycle_id: int
    created_at: str
    status: str
    context_refs: list[str]
    trigger_context: str
    question: str
    replied_at: str | None = None
    reply_vault_id: str | None = None
    file_path: str = ""


@dataclass(frozen=True)
class CarbonInboxReceipt:
    """Unread Carbon-to-Silicon reply receipt stored in bridge/inbox_from_carbon/."""

    receipt_id: str
    inquiry_id: str
    vault_fragment_id: str
    vault_rel_path: str
    replied_at: str
    question: str
    reply_text: str


class BridgeService:
    """Manages SLEEP-phase outbox inquiries, carbon reply vault archival, and wakeup interrupts."""

    def __init__(self, paths: DataPaths) -> None:
        self.paths = paths

    def _outbox_path_for(self, cycle_num: int) -> Path:
        self.paths.bridge_outbox.mkdir(parents=True, exist_ok=True)
        return self.paths.bridge_outbox / f"inquiry-{cycle_num:04d}.md"

    def post_inquiry(
        self,
        *,
        cycle_id: int,
        question: str,
        context_refs: list[str] | None = None,
        trigger_context: str = "",
        now: datetime | None = None,
    ) -> CarbonInquiry:
        """Write a high-signal anamnesis inquiry into bridge/outbox_to_carbon/inquiry-<cycle>.md."""
        q = question.strip()
        if not q:
            raise BridgeError("Carbon inquiry question cannot be empty")
        canonical_id = f"inq-{cycle_id:04d}"
        outbox_file = self._outbox_path_for(cycle_id)
        if outbox_file.exists():
            raise BridgeError(f"Inquiry for cycle {cycle_id} already exists at {outbox_file.name}")

        created_iso = format_utc_iso(now)
        refs = [str(r).strip() for r in (context_refs or []) if str(r).strip()]
        trig = trigger_context.strip() or "SLEEP 期记忆再巩固过程中发现无法由现有母带解答的空白。"

        inquiry = CarbonInquiry(
            id=canonical_id,
            cycle_id=cycle_id,
            created_at=created_iso,
            status="pending",
            context_refs=refs,
            trigger_context=trig,
            question=q,
            replied_at=None,
            reply_vault_id=None,
            file_path=str(outbox_file),
        )
        self._write_inquiry_file(outbox_file, inquiry)
        return inquiry

    @staticmethod
    def _write_inquiry_file(path: Path, inquiry: CarbonInquiry) -> None:
        fm = {
            "id": inquiry.id,
            "cycle_id": inquiry.cycle_id,
            "created_at": inquiry.created_at,
            "status": inquiry.status,
            "context_refs": inquiry.context_refs,
            "replied_at": inquiry.replied_at,
            "reply_vault_id": inquiry.reply_vault_id,
        }
        yaml_str = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip()
        refs_md = ", ".join(f"`{r}`" for r in inquiry.context_refs) if inquiry.context_refs else "*(none)*"
        body = (
            f"# Carbon Anamnesis Inquiry `{inquiry.id}`\n\n"
            f"## Triggering Context\n{inquiry.trigger_context}\n\n"
            f"## Referenced Vault Fragments\n{refs_md}\n\n"
            f"## Question\n{inquiry.question}\n"
        )
        path.write_text(f"---\n{yaml_str}\n---\n\n{body}", encoding="utf-8")

    def _parse_inquiry_file(self, path: Path) -> CarbonInquiry:
        raw = path.read_text(encoding="utf-8")
        fm, body = parse_fragment_text(raw, source_label=str(path))
        trig_match = re.search(
            r"## Triggering Context\n(.*?)\n\n## Referenced Vault Fragments",
            body,
            flags=re.DOTALL,
        )
        q_match = re.search(r"## Question\n(.*)$", body, flags=re.DOTALL)
        return CarbonInquiry(
            id=str(fm["id"]),
            cycle_id=int(fm.get("cycle_id", 0)),
            created_at=str(fm.get("created_at", "")),
            status=str(fm.get("status", "pending")),
            context_refs=[str(r) for r in (fm.get("context_refs") or [])],
            trigger_context=trig_match.group(1).strip() if trig_match else "",
            question=q_match.group(1).strip() if q_match else body.strip(),
            replied_at=str(fm["replied_at"]) if fm.get("replied_at") else None,
            reply_vault_id=str(fm["reply_vault_id"]) if fm.get("reply_vault_id") else None,
            file_path=str(path),
        )

    def list_inquiries(self, *, include_replied: bool = False) -> list[CarbonInquiry]:
        if not self.paths.bridge_outbox.exists():
            return []
        items: list[CarbonInquiry] = []
        for p in sorted(self.paths.bridge_outbox.glob("inquiry-*.md")):
            inq = self._parse_inquiry_file(p)
            if not include_replied and inq.status != "pending":
                continue
            items.append(inq)
        return items

    def get_inquiry(self, inquiry_id: str) -> CarbonInquiry:
        canonical_id, num = normalize_inquiry_id(inquiry_id)
        candidate = self._outbox_path_for(num)
        if candidate.exists():
            return self._parse_inquiry_file(candidate)
        for inq in self.list_inquiries(include_replied=True):
            if inq.id == canonical_id:
                return inq
        raise FileNotFoundError(f"Inquiry '{inquiry_id}' (canonical '{canonical_id}') not found in outbox")

    def reply_to_inquiry(
        self,
        inquiry_id: str,
        reply_text: str,
        *,
        authored_at: str | None = None,
        now: datetime | None = None,
    ) -> tuple[VaultFragmentMeta, CarbonInboxReceipt, bool]:
        """Archive carbon reply + original inquiry verbatim into vault/, enqueue inbox receipt, and signal daemon."""
        clean_reply = reply_text
        if not clean_reply.strip():
            raise BridgeError("Carbon reply text cannot be empty")

        inq = self.get_inquiry(inquiry_id)
        if inq.status == "replied":
            raise BridgeError(f"Inquiry {inq.id} has already been answered (vault_id={inq.reply_vault_id})")

        replied_iso = format_utc_iso(now)
        refs_line = ", ".join(inq.context_refs) if inq.context_refs else "(none)"

        # Immutable verbatim dialogue record preserving both the silicon inquiry context and exact carbon words
        master_tape_body = (
            f"[Silicon Inquiry {inq.id} | created_at={inq.created_at}]\n"
            f"Triggering Context: {inq.trigger_context}\n"
            f"Referenced Vault Fragments: {refs_line}\n"
            f"Question:\n{inq.question}\n\n"
            f"---\n\n"
            f"[Carbon Source Verbatim Reply | replied_at={replied_iso}]\n"
            f"{clean_reply}"
        )

        ingester = VaultIngester(self.paths.vault_dir)
        vault_meta, _created = ingester.ingest_text(
            master_tape_body,
            title=f"碳硅追忆对谈回复 ({inq.id})",
            source_type="bridge_reply",
            tags=["bridge-reply", inq.id],
            authored_at=authored_at or replied_iso,
            reply_to_inquiry=inq.id,
            now=now,
        )

        # Write pending receipt into bridge/inbox_from_carbon/
        self.paths.bridge_inbox.mkdir(parents=True, exist_ok=True)
        receipt = CarbonInboxReceipt(
            receipt_id=f"rcpt-{inq.id}",
            inquiry_id=inq.id,
            vault_fragment_id=vault_meta.id,
            vault_rel_path=vault_meta.rel_path,
            replied_at=replied_iso,
            question=inq.question,
            reply_text=clean_reply,
        )
        receipt_path = self.paths.bridge_inbox / f"receipt-{inq.id}.json"
        receipt_path.write_text(
            json.dumps(asdict(receipt), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # Mark outbox inquiry as replied
        updated_inq = CarbonInquiry(
            id=inq.id,
            cycle_id=inq.cycle_id,
            created_at=inq.created_at,
            status="replied",
            context_refs=inq.context_refs,
            trigger_context=inq.trigger_context,
            question=inq.question,
            replied_at=replied_iso,
            reply_vault_id=vault_meta.id,
            file_path=inq.file_path,
        )
        self._write_inquiry_file(Path(inq.file_path), updated_inq)

        signaled = self._notify_running_daemon(replied_iso, inq.id)
        return vault_meta, receipt, signaled

    def _notify_running_daemon(self, replied_iso: str, inquiry_id: str) -> bool:
        """Write wakeup marker and deliver SIGUSR1 if a live harness daemon PID is registered."""
        self.paths.bridge_dir.mkdir(parents=True, exist_ok=True)
        self.paths.bridge_wakeup_signal.write_text(
            json.dumps({"replied_at": replied_iso, "inquiry_id": inquiry_id}) + "\n",
            encoding="utf-8",
        )
        if not self.paths.pid_file.exists():
            return False
        try:
            pid = int(self.paths.pid_file.read_text(encoding="utf-8").strip())
            if pid <= 0:
                return False
            os.kill(pid, signal.SIGUSR1)
            return True
        except (ValueError, ProcessLookupError, PermissionError, OSError):
            return False

    def read_pending_inbox(self) -> list[CarbonInboxReceipt]:
        if not self.paths.bridge_inbox.exists():
            return []
        receipts: list[CarbonInboxReceipt] = []
        for p in sorted(self.paths.bridge_inbox.glob("receipt-*.json")):
            data = json.loads(p.read_text(encoding="utf-8"))
            receipts.append(
                CarbonInboxReceipt(
                    receipt_id=str(data["receipt_id"]),
                    inquiry_id=str(data["inquiry_id"]),
                    vault_fragment_id=str(data["vault_fragment_id"]),
                    vault_rel_path=str(data["vault_rel_path"]),
                    replied_at=str(data["replied_at"]),
                    question=str(data["question"]),
                    reply_text=str(data["reply_text"]),
                )
            )
        return receipts

    def mark_inbox_consumed(self, receipt_ids: list[str]) -> None:
        """Move digested inbox receipts to bridge/inbox_from_carbon/processed/ upon cycle commit."""
        if not receipt_ids or not self.paths.bridge_inbox.exists():
            return
        self.paths.bridge_inbox_processed.mkdir(parents=True, exist_ok=True)
        wanted = set(receipt_ids)
        for p in sorted(self.paths.bridge_inbox.glob("receipt-*.json")):
            try:
                data: dict[str, Any] = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if str(data.get("receipt_id")) in wanted:
                dest = self.paths.bridge_inbox_processed / p.name
                p.replace(dest)
        if self.paths.bridge_wakeup_signal.exists() and not any(self.paths.bridge_inbox.glob("receipt-*.json")):
            self.paths.bridge_wakeup_signal.unlink(missing_ok=True)

    def cleanup_uncommitted_outbox(self, committed_cycle_id: int) -> list[str]:
        """Delete orphaned pending outbox inquiry drafts produced by an uncommitted crashed cycle."""
        if not self.paths.bridge_outbox.exists():
            return []
        removed: list[str] = []
        for p in sorted(self.paths.bridge_outbox.glob("inquiry-*.md")):
            try:
                inq = self._parse_inquiry_file(p)
            except Exception:
                continue
            if inq.status == "pending" and inq.cycle_id > committed_cycle_id:
                p.unlink(missing_ok=True)
                removed.append(inq.id)
        return removed
