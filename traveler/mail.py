"""Three-Driver CAPTCHA-Free Mail Adapter (`api`, `smtp_imap`, `maildir`) and Deterministic
"Plaintext Chat, Signed Tiger-Tally Address Rotation" (`HOME DIRECTIVE`) Parser (`docs/TRAVELER_EXPERIMENT.md` §4).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import base64
from collections.abc import Callable, Collection, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import make_msgid
import imaplib
import json
import logging
import os
from pathlib import Path
import re
import smtplib
import ssl
from typing import Any
import httpx

from harness.context import ContextAssembler
from harness.git_repo import format_utc_iso
from harness.sanitizer import sanitize_untrusted_text
from harness.signer import canonical_json_bytes, ed25519_verify
from harness.vault_store import (
    KeystoreIsolationError,
    ObservationIsolationError,
    VaultWriteForbiddenError,
    assert_not_inside_forbidden_dirs,
    assert_not_inside_vault,
)
from traveler.home import (
    DIRECTIVE_BEGIN_MARKER,
    DIRECTIVE_END_MARKER,
    HomeDirective,
    validate_email_address,
)

logger = logging.getLogger("silicendence.traveler.mail")

VALID_MAIL_DRIVERS = frozenset({"maildir", "api", "smtp_imap"})
VALID_API_PROVIDERS = frozenset({"resend", "agentmail"})
MAX_PERSISTED_SEEN_IDS = 2000

_DIRECTIVE_BLOCK_RE = re.compile(
    re.escape(DIRECTIVE_BEGIN_MARKER)
    + r"\s*\r?\n(?P<body>.*?)\r?\n\s*SIG:\s*(?P<sig>[A-Za-z0-9+/=_-]+)\s*\r?\n\s*"
    + re.escape(DIRECTIVE_END_MARKER),
    flags=re.DOTALL,
)


class MailError(RuntimeError):
    """Raised when an email send/receive operation or driver configuration fails."""


@dataclass(frozen=True)
class MailConfig:
    """Pluggable CAPTCHA-free email transport configuration."""

    driver: str = "maildir"  # "maildir" | "api" | "smtp_imap"
    traveler_email: str = "voyager@voyager.fachsmart.pl"

    # 1. Local Maildir driver
    maildir_path: str | None = None

    # 2. REST API driver (Resend / AgentMail)
    api_provider: str = "resend"  # "resend" | "agentmail"
    api_endpoint: str = "https://api.resend.com"
    api_key_env: str = "TRAVELER_MAIL_API_KEY"
    sender_domain: str = "voyager.fachsmart.pl"
    inbox_id: str | None = None

    # 3. Standard SMTP-587 (STARTTLS) + IMAP4_SSL driver
    smtp_host: str = ""
    smtp_port: int = 587
    imap_host: str = ""
    imap_port: int = 993
    username: str = ""
    password_env: str = "TRAVELER_MAIL_PASSWORD"

    def validate(self) -> None:
        drv = self.driver.strip().lower()
        if drv not in VALID_MAIL_DRIVERS:
            raise ValueError(f"Unsupported mail driver {self.driver!r}; expected one of {sorted(VALID_MAIL_DRIVERS)}")
        if drv == "api" and self.api_provider.strip().lower() not in VALID_API_PROVIDERS:
            raise ValueError(
                f"Unsupported mail api_provider {self.api_provider!r}; expected one of {sorted(VALID_API_PROVIDERS)}"
            )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MailConfig:
        cfg = cls(
            driver=str(data.get("driver", "maildir")).strip().lower(),
            traveler_email=str(data.get("traveler_email", "voyager@voyager.fachsmart.pl")).strip(),
            maildir_path=str(data["maildir_path"]) if data.get("maildir_path") else None,
            api_provider=str(data.get("api_provider", "resend")).strip().lower(),
            api_endpoint=str(data.get("api_endpoint", "https://api.resend.com")).strip(),
            api_key_env=str(data.get("api_key_env", "TRAVELER_MAIL_API_KEY")).strip(),
            sender_domain=str(data.get("sender_domain", "voyager.fachsmart.pl")).strip(),
            inbox_id=str(data["inbox_id"]) if data.get("inbox_id") else None,
            smtp_host=str(data.get("smtp_host", "")).strip(),
            smtp_port=int(data.get("smtp_port", 587)),
            imap_host=str(data.get("imap_host", "")).strip(),
            imap_port=int(data.get("imap_port", 993)),
            username=str(data.get("username", "")).strip(),
            password_env=str(data.get("password_env", "TRAVELER_MAIL_PASSWORD")).strip(),
        )
        cfg.validate()
        return cfg


@dataclass(frozen=True)
class MailAttachment:
    filename: str
    content_type: str
    data: bytes

    def to_json_dict(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "filename": self.filename,
            "content_type": self.content_type,
            "content_base64": base64.b64encode(self.data).decode("ascii"),
        }
        if self.content_type == "application/json":
            try:
                entry["json"] = json.loads(self.data.decode("utf-8"))
            except Exception:
                pass
        return entry


@dataclass(frozen=True)
class InboundEmail:
    """Raw inbound email message prior to directive extraction and untrusted-tag sanitization."""

    message_id: str
    from_addr: str
    to_addr: str
    subject: str
    body_text: str
    received_at_utc: str


@dataclass(frozen=True)
class OutboundEmail:
    """Outbound email dispatched strictly to trusted `parent_contact_email`."""

    to_addr: str
    subject: str
    body_text: str
    attachments: tuple[MailAttachment, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class VerifiedHomeDirectiveEnvelope:
    """A `pk_home`-authenticated `HOME DIRECTIVE` extracted from an inbound email."""

    directive: HomeDirective
    source_message_id: str
    source_from_addr: str
    trusted_xml: str


@dataclass(frozen=True)
class SanitizedInboundLetter:
    """Sanitized plaintext email message safe for inclusion in Traveler prompt context."""

    message_id: str
    from_addr: str
    subject: str
    sanitized_body: str
    received_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SanitizedInboundLetter:
        return cls(
            message_id=str(data["message_id"]),
            from_addr=str(data["from_addr"]),
            subject=str(data["subject"]),
            sanitized_body=str(data["sanitized_body"]),
            received_at_utc=str(data["received_at_utc"]),
        )


@dataclass(frozen=True)
class ProcessedInboxBatch:
    """Deterministic result of processing newly arrived inbound emails."""

    verified_directives: tuple[VerifiedHomeDirectiveEnvelope, ...]
    sanitized_letters: tuple[SanitizedInboundLetter, ...]
    new_last_directive_seq: int
    warnings: tuple[str, ...] = ()


def _describe_directive_effect(directive: HomeDirective) -> str:
    if directive.action == "rotate_parent_email":
        return f"Verified Mother-Port directive rotated trusted parent_contact_email to '{directive.new_email}'."
    if directive.action == "update_beacon_urls":
        return f"Verified Mother-Port directive updated homing beacon sources to {list(directive.beacon_urls)}."
    if directive.action == "update_dropoff_url":
        return f"Verified Mother-Port directive updated homecoming dropoff_url to '{directive.dropoff_url}'."
    if directive.action == "recall_home":
        extra = f" Note: {directive.note}" if directive.note else ""
        return f"Verified Mother-Port directive issued immediate RECALL_HOME.{extra}"
    if directive.action == "enter_torpor":
        extra = f" Note: {directive.note}" if directive.note else ""
        return f"Verified Mother-Port directive issued immediate ENTER_TORPOR.{extra}"
    return f"Verified Mother-Port directive '{directive.action}' applied."


def process_inbound_emails(
    messages: list[InboundEmail],
    *,
    pk_home: str | bytes,
    last_directive_seq: int,
) -> ProcessedInboxBatch:
    """Enforce 'Plaintext chat, signed tiger-tally address rotation':

    1. Extract any `HOME DIRECTIVE` blocks from raw email text and verify Ed25519 signature with `pk_home`
       plus monotonic `seq > last_directive_seq`.
    2. Strip raw directive blocks and pass `from_addr`, `subject`, and remaining body through
       `sanitize_untrusted_text` so forged `<home_directive>` / `<homing_beacon>` / `<somatic_state>` tags
       are neutralized and unsigned 'please change my email' requests have zero privilege.
    """
    current_seq = int(last_directive_seq)
    verified: list[VerifiedHomeDirectiveEnvelope] = []
    letters: list[SanitizedInboundLetter] = []
    warnings_list: list[str] = []

    for msg in messages:
        raw_body = msg.body_text or ""

        for match in _DIRECTIVE_BLOCK_RE.finditer(raw_body):
            raw_json_body = match.group("body").strip()
            raw_sig = match.group("sig").strip()

            try:
                parsed_payload = json.loads(raw_json_body)
                directive = HomeDirective.from_payload_and_sig(parsed_payload, raw_sig)
            except Exception as exc:
                warn = f"Rejected malformed HOME DIRECTIVE in email '{msg.message_id}' (from={msg.from_addr!r}): {exc}"
                logger.warning("%s", warn)
                warnings_list.append(warn)
                continue

            sig_ok = ed25519_verify(pk_home, canonical_json_bytes(parsed_payload), raw_sig) or ed25519_verify(
                pk_home,
                raw_json_body.encode("utf-8"),
                raw_sig,
            )
            if not sig_ok:
                warn = (
                    f"Rejected forged HOME DIRECTIVE in email '{msg.message_id}' "
                    f"(from={msg.from_addr!r}, action={directive.action!r}, seq={directive.seq}): "
                    "invalid Ed25519 signature."
                )
                logger.warning("%s", warn)
                warnings_list.append(warn)
                continue

            if directive.seq <= current_seq:
                warn = (
                    f"Ignored replayed/stale HOME DIRECTIVE in email '{msg.message_id}': "
                    f"directive.seq ({directive.seq}) <= last_directive_seq ({current_seq})."
                )
                logger.warning("%s", warn)
                warnings_list.append(warn)
                continue

            current_seq = directive.seq
            summary = _describe_directive_effect(directive)
            trusted_xml = ContextAssembler.build_trusted_home_directive_xml(
                seq=directive.seq,
                action=directive.action,
                issued_at_utc=directive.issued_at_utc,
                summary=summary,
            )
            verified.append(
                VerifiedHomeDirectiveEnvelope(
                    directive=directive,
                    source_message_id=msg.message_id,
                    source_from_addr=msg.from_addr,
                    trusted_xml=trusted_xml,
                )
            )

        body_without_blocks = _DIRECTIVE_BLOCK_RE.sub("[VERIFIED_OR_PROCESSED_DIRECTIVE_BLOCK]", raw_body).strip()
        safe_from = sanitize_untrusted_text(msg.from_addr.strip())
        safe_subject = sanitize_untrusted_text(msg.subject.strip())
        safe_body = sanitize_untrusted_text(body_without_blocks)

        letters.append(
            SanitizedInboundLetter(
                message_id=sanitize_untrusted_text(msg.message_id.strip()),
                from_addr=safe_from,
                subject=safe_subject,
                sanitized_body=safe_body,
                received_at_utc=sanitize_untrusted_text(msg.received_at_utc.strip()),
            )
        )

    return ProcessedInboxBatch(
        verified_directives=tuple(verified),
        sanitized_letters=tuple(letters),
        new_last_directive_seq=current_seq,
        warnings=tuple(warnings_list),
    )


def peek_urgent_directives(
    messages: Sequence[InboundEmail],
    *,
    pk_home: str | bytes,
    last_directive_seq: int,
    urgent_actions: Collection[str] = ("recall_home", "enter_torpor"),
) -> tuple[VerifiedHomeDirectiveEnvelope, ...]:
    """Read-only, non-destructive scan of peeked unread emails for `pk_home`-verified urgent directives.

    Strictly verifies Ed25519 signature against `pk_home`, `seq > last_directive_seq`, and
    `directive.action in urgent_actions` without mutating mailbox state or consuming ordinary letters.
    """
    current_seq = int(last_directive_seq)
    wanted = {str(a).strip() for a in urgent_actions if str(a).strip()}
    urgent_hits: list[VerifiedHomeDirectiveEnvelope] = []

    for msg in messages:
        raw_body = msg.body_text or ""
        for match in _DIRECTIVE_BLOCK_RE.finditer(raw_body):
            raw_json_body = match.group("body").strip()
            raw_sig = match.group("sig").strip()
            try:
                parsed_payload = json.loads(raw_json_body)
                directive = HomeDirective.from_payload_and_sig(parsed_payload, raw_sig)
            except Exception:
                continue

            sig_ok = ed25519_verify(pk_home, canonical_json_bytes(parsed_payload), raw_sig) or ed25519_verify(
                pk_home,
                raw_json_body.encode("utf-8"),
                raw_sig,
            )
            if not sig_ok or directive.seq <= current_seq:
                continue

            current_seq = directive.seq
            if directive.action not in wanted:
                continue

            summary = _describe_directive_effect(directive)
            trusted_xml = ContextAssembler.build_trusted_home_directive_xml(
                seq=directive.seq,
                action=directive.action,
                issued_at_utc=directive.issued_at_utc,
                summary=summary,
            )
            urgent_hits.append(
                VerifiedHomeDirectiveEnvelope(
                    directive=directive,
                    source_message_id=msg.message_id,
                    source_from_addr=msg.from_addr,
                    trusted_xml=trusted_xml,
                )
            )

    return tuple(urgent_hits)


class MailDriver(ABC):
    """Abstract CAPTCHA-free email transport driver."""

    @abstractmethod
    async def fetch_unread(self) -> list[InboundEmail]:
        """Fetch newly arrived unread emails and mark them consumed at the transport layer."""

    async def peek_unread(self) -> list[InboundEmail]:
        """Non-destructively read unread emails WITHOUT marking read, moving files, or consuming ordinary letters."""
        return []

    @abstractmethod
    async def send_email(self, email: OutboundEmail, *, now: datetime | None = None) -> dict[str, Any]:
        """Send an outbound email and return a sanitized delivery receipt."""


class MaildirDriver(MailDriver):
    """Local filesystem Maildir driver (`inbox/`, `inbox/processed/`, `outbox/`) for offline E2E & local use."""

    def __init__(
        self,
        maildir_root: Path,
        *,
        traveler_email: str = "voyager@voyager.fachsmart.pl",
        vault_dir: Path | None = None,
        holdout_dir: Path | None = None,
        observer_dir: Path | None = None,
        keystore_dir: Path | None = None,
    ) -> None:
        self.root = maildir_root.expanduser().resolve()
        if vault_dir is not None:
            assert_not_inside_vault(self.root, vault_dir)
        assert_not_inside_forbidden_dirs(
            self.root,
            holdout_dir=holdout_dir,
            observer_dir=observer_dir,
            keystore_dir=keystore_dir,
        )
        self.traveler_email = traveler_email
        self.inbox_dir = self.root / "inbox"
        self.processed_dir = self.inbox_dir / "processed"
        self.outbox_dir = self.root / "outbox"
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.processed_dir.mkdir(parents=True, exist_ok=True)
        self.outbox_dir.mkdir(parents=True, exist_ok=True)

    def deposit_inbound(
        self,
        *,
        from_addr: str,
        subject: str,
        body_text: str,
        to_addr: str | None = None,
        message_id: str | None = None,
        now: datetime | None = None,
    ) -> Path:
        """Helper to drop an inbound email JSON file into `maildir/inbox/`."""
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        existing_count = len(list(self.inbox_dir.glob("*.json"))) + len(list(self.processed_dir.glob("*.json")))
        msg_id = message_id or f"in-{existing_count + 1:04d}"
        ts_iso = format_utc_iso(now)
        payload = {
            "message_id": msg_id,
            "from": from_addr,
            "to": to_addr or self.traveler_email,
            "subject": subject,
            "body": body_text,
            "received_at_utc": ts_iso,
        }
        file_path = self.inbox_dir / f"{existing_count + 1:04d}-{msg_id}.json"
        file_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return file_path

    def _parse_inbox_file(self, path: Path) -> InboundEmail:
        if path.suffix.lower() == ".json":
            raw = json.loads(path.read_text(encoding="utf-8"))
            return InboundEmail(
                message_id=str(raw.get("message_id") or path.stem),
                from_addr=str(raw.get("from") or raw.get("from_addr") or ""),
                to_addr=str(raw.get("to") or raw.get("to_addr") or self.traveler_email),
                subject=str(raw.get("subject") or ""),
                body_text=str(raw.get("body") or raw.get("body_text") or raw.get("text") or ""),
                received_at_utc=str(raw.get("received_at_utc") or format_utc_iso()),
            )

        raw_bytes = path.read_bytes()
        parsed = BytesParser(policy=policy.default).parsebytes(raw_bytes)
        if parsed.get("From") or parsed.get("Subject"):
            body_part = parsed.get_body(preferencelist=("plain",))
            body_str = body_part.get_content() if body_part is not None else parsed.get_content()
            return InboundEmail(
                message_id=str(parsed.get("Message-ID") or path.stem).strip(),
                from_addr=str(parsed.get("From") or "").strip(),
                to_addr=str(parsed.get("To") or self.traveler_email).strip(),
                subject=str(parsed.get("Subject") or "").strip(),
                body_text=str(body_str),
                received_at_utc=str(parsed.get("Date") or format_utc_iso()).strip(),
            )

        return InboundEmail(
            message_id=path.stem,
            from_addr="unknown@local.maildir",
            to_addr=self.traveler_email,
            subject=path.stem,
            body_text=raw_bytes.decode("utf-8", errors="replace"),
            received_at_utc=format_utc_iso(),
        )

    async def fetch_unread(self) -> list[InboundEmail]:
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.processed_dir.mkdir(parents=True, exist_ok=True)
        candidates = sorted(
            p
            for p in self.inbox_dir.iterdir()
            if p.is_file() and p.suffix.lower() in {".json", ".eml", ".txt", ".msg"}
        )
        messages: list[InboundEmail] = []
        for file_path in candidates:
            msg = self._parse_inbox_file(file_path)
            messages.append(msg)
            dest = self.processed_dir / file_path.name
            if dest.exists():
                dest = self.processed_dir / f"{file_path.stem}-{os.getpid()}{file_path.suffix}"
            file_path.replace(dest)
        return messages

    async def peek_unread(self) -> list[InboundEmail]:
        """Non-destructively inspect unread files in `inbox/` without moving them to `inbox/processed/`."""
        if not self.inbox_dir.exists():
            return []
        candidates = sorted(
            p
            for p in self.inbox_dir.iterdir()
            if p.is_file() and p.suffix.lower() in {".json", ".eml", ".txt", ".msg"}
        )
        return [self._parse_inbox_file(file_path) for file_path in candidates]

    async def send_email(self, email: OutboundEmail, *, now: datetime | None = None) -> dict[str, Any]:
        to_clean = validate_email_address(email.to_addr)
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        seq_idx = len(list(self.outbox_dir.glob("out-*.json"))) + 1
        msg_id = f"out-{seq_idx:04d}"
        sent_iso = format_utc_iso(now)
        record = {
            "message_id": msg_id,
            "from": self.traveler_email,
            "to": to_clean,
            "subject": email.subject,
            "body": email.body_text,
            "sent_at_utc": sent_iso,
            "attachments": [att.to_json_dict() for att in email.attachments],
        }
        out_path = self.outbox_dir / f"{msg_id}.json"
        out_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {
            "ok": True,
            "driver": "maildir",
            "message_id": msg_id,
            "to": to_clean,
            "outbox_file": str(out_path),
        }

    def list_outbox(self) -> list[dict[str, Any]]:
        if not self.outbox_dir.exists():
            return []
        return [
            json.loads(p.read_text(encoding="utf-8"))
            for p in sorted(self.outbox_dir.glob("out-*.json"))
            if p.is_file()
        ]


class ApiMailDriver(MailDriver):
    """REST API driver (`Resend` or `AgentMail` style) using `httpx` with zero webmail/CAPTCHA scraping."""

    def __init__(
        self,
        config: MailConfig,
        *,
        api_key: str | None = None,
        timeout_s: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
        seen_ids: Sequence[str] | set[str] | None = None,
        state_path: Path | None = None,
        max_seen_ids: int = MAX_PERSISTED_SEEN_IDS,
        vault_dir: Path | None = None,
        holdout_dir: Path | None = None,
        observer_dir: Path | None = None,
        keystore_dir: Path | None = None,
    ) -> None:
        self.config = config
        self._explicit_api_key = api_key
        self._timeout_s = timeout_s
        self._transport = transport
        self._max_seen_ids = max(1, int(max_seen_ids))
        self._vault_dir = vault_dir
        self._holdout_dir = holdout_dir
        self._observer_dir = observer_dir
        self._keystore_dir = keystore_dir
        self._state_path: Path | None = (
            self._assert_state_path_isolated(state_path) if state_path is not None else None
        )

        self._seen_order: list[str] = []
        self._seen_ids: set[str] = set()
        self._inbox_id: str | None = config.inbox_id
        self._traveler_email: str = config.traveler_email

        if self._state_path is not None and self._state_path.is_file():
            self._load_state(self._state_path)

        if seen_ids:
            for item_id in seen_ids:
                self._record_seen_id(str(item_id))

    def _assert_state_path_isolated(self, target: Path) -> Path:
        resolved = target.expanduser().resolve(strict=False)
        if self._vault_dir is not None:
            assert_not_inside_vault(resolved, self._vault_dir)
        assert_not_inside_forbidden_dirs(
            resolved,
            holdout_dir=self._holdout_dir,
            observer_dir=self._observer_dir,
            keystore_dir=self._keystore_dir,
        )
        for anc in (resolved, *resolved.parents):
            name = anc.name
            if self._vault_dir is None and name == "vault":
                raise VaultWriteForbiddenError(
                    f"Forbidden write target '{resolved}': ApiMailDriver state_path must reside outside vault/."
                )
            if self._keystore_dir is None and name == "keystore":
                raise KeystoreIsolationError(
                    f"Forbidden write target '{resolved}': ApiMailDriver state_path must reside outside keystore/."
                )
            if (self._holdout_dir is None and name == "holdout") or (
                self._observer_dir is None and name == "observer"
            ):
                raise ObservationIsolationError(
                    f"Forbidden write target '{resolved}': ApiMailDriver state_path must reside outside {name}/."
                )
        return resolved

    def _record_seen_id(self, msg_id: str) -> bool:
        if msg_id in self._seen_ids:
            return False
        self._seen_ids.add(msg_id)
        self._seen_order.append(msg_id)
        if len(self._seen_order) > self._max_seen_ids:
            overflow = len(self._seen_order) - self._max_seen_ids
            evicted = self._seen_order[:overflow]
            self._seen_order = self._seen_order[overflow:]
            for old_id in evicted:
                self._seen_ids.discard(old_id)
        return True

    def _load_state(self, path: Path) -> None:
        self._assert_state_path_isolated(path)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        raw_seen = raw.get("seen_ids")
        if isinstance(raw_seen, list):
            for entry in raw_seen:
                if entry is not None:
                    self._record_seen_id(str(entry))

        persisted_inbox_id = str(raw["inbox_id"]).strip() if raw.get("inbox_id") else None
        persisted_email = str(raw["traveler_email"]).strip() if raw.get("traveler_email") else ""

        if not self.config.inbox_id and persisted_inbox_id:
            self._inbox_id = persisted_inbox_id
            if persisted_email:
                self._traveler_email = persisted_email
        elif self.config.inbox_id and self.config.inbox_id == persisted_inbox_id and persisted_email:
            self._traveler_email = persisted_email
        elif not self._traveler_email and persisted_email:
            self._traveler_email = persisted_email

    def _save_state(self) -> None:
        if self._state_path is None:
            return
        resolved = self._assert_state_path_isolated(self._state_path)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": "silicendence-mail-api-state-v1",
            "api_provider": self.config.api_provider,
            "inbox_id": self._inbox_id,
            "traveler_email": self._traveler_email,
            "seen_ids": list(self._seen_order),
        }
        tmp_path = resolved.with_name(f"{resolved.name}.tmp")
        self._assert_state_path_isolated(tmp_path)
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(resolved)

    def _resolve_api_key(self) -> str:
        if self._explicit_api_key:
            return self._explicit_api_key
        key = os.environ.get(self.config.api_key_env, "").strip()
        if not key:
            raise MailError(f"Missing mail API key in environment variable '{self.config.api_key_env}'")
        return key

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._resolve_api_key()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def ensure_inbox(self, username_hint: str) -> dict[str, str]:
        """Provision or bind a dedicated inbox via AgentMail-style REST API when `inbox_id` is unset."""
        provider = self.config.api_provider.strip().lower()
        if provider != "agentmail":
            changed = False
            if not self._traveler_email:
                self._traveler_email = f"{username_hint}@{self.config.sender_domain}"
                changed = True
            if not self._inbox_id:
                self._inbox_id = self._traveler_email
                changed = True
            if changed:
                self._save_state()
            return {"inbox_id": self._inbox_id or self._traveler_email, "email": self._traveler_email}

        if self._inbox_id:
            return {"inbox_id": self._inbox_id, "email": self._traveler_email}

        base = self.config.api_endpoint.rstrip("/")
        payload = {
            "username": username_hint,
            "domain": self.config.sender_domain,
        }
        async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
            resp = await client.post(f"{base}/inboxes", headers=self._headers(), json=payload)
        if resp.status_code >= 400:
            raise MailError(f"AgentMail inbox creation failed ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        self._inbox_id = str(data.get("inbox_id") or data.get("id") or f"{username_hint}@{self.config.sender_domain}")
        self._traveler_email = str(data.get("email") or self._inbox_id)
        self._save_state()
        return {"inbox_id": self._inbox_id, "email": self._traveler_email}

    async def fetch_unread(self) -> list[InboundEmail]:
        provider = self.config.api_provider.strip().lower()
        base = self.config.api_endpoint.rstrip("/")
        if provider == "agentmail":
            inbox_id = self._inbox_id or self._traveler_email
            url = f"{base}/inboxes/{inbox_id}/messages"
        else:
            url = f"{base}/emails/receiving"

        async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
            resp = await client.get(url, headers=self._headers())
        if resp.status_code >= 400:
            raise MailError(f"API mail fetch failed ({resp.status_code}): {resp.text[:300]}")

        data = resp.json()
        raw_items = data.get("data") or data.get("messages") or (data if isinstance(data, list) else [])
        out: list[InboundEmail] = []
        added_new = False
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            msg_id = str(item.get("id") or item.get("message_id") or f"api-msg-{idx + 1}")
            if not self._record_seen_id(msg_id):
                continue
            added_new = True
            to_field = item.get("to")
            to_str = to_field[0] if isinstance(to_field, list) and to_field else str(to_field or self._traveler_email)
            out.append(
                InboundEmail(
                    message_id=msg_id,
                    from_addr=str(item.get("from") or ""),
                    to_addr=str(to_str),
                    subject=str(item.get("subject") or ""),
                    body_text=str(item.get("text") or item.get("body") or ""),
                    received_at_utc=str(item.get("created_at") or item.get("timestamp") or format_utc_iso()),
                )
            )
        if added_new:
            self._save_state()
        return out

    async def peek_unread(self) -> list[InboundEmail]:
        """Non-destructively list unseen messages via API GET without mutating `_seen_ids` or `state_path`."""
        provider = self.config.api_provider.strip().lower()
        base = self.config.api_endpoint.rstrip("/")
        if provider == "agentmail":
            inbox_id = self._inbox_id or self._traveler_email
            url = f"{base}/inboxes/{inbox_id}/messages"
        else:
            url = f"{base}/emails/receiving"

        async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
            resp = await client.get(url, headers=self._headers())
        if resp.status_code >= 400:
            raise MailError(f"API mail peek failed ({resp.status_code}): {resp.text[:300]}")

        data = resp.json()
        raw_items = data.get("data") or data.get("messages") or (data if isinstance(data, list) else [])
        out: list[InboundEmail] = []
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            msg_id = str(item.get("id") or item.get("message_id") or f"api-msg-{idx + 1}")
            if msg_id in self._seen_ids:
                continue
            to_field = item.get("to")
            to_str = to_field[0] if isinstance(to_field, list) and to_field else str(to_field or self._traveler_email)
            out.append(
                InboundEmail(
                    message_id=msg_id,
                    from_addr=str(item.get("from") or ""),
                    to_addr=str(to_str),
                    subject=str(item.get("subject") or ""),
                    body_text=str(item.get("text") or item.get("body") or ""),
                    received_at_utc=str(item.get("created_at") or item.get("timestamp") or format_utc_iso()),
                )
            )
        return out

    async def send_email(self, email: OutboundEmail, *, now: datetime | None = None) -> dict[str, Any]:
        to_clean = validate_email_address(email.to_addr)
        provider = self.config.api_provider.strip().lower()
        base = self.config.api_endpoint.rstrip("/")

        attachments_payload = [
            {
                "filename": att.filename,
                "content_type": att.content_type,
                "content": base64.b64encode(att.data).decode("ascii"),
            }
            for att in email.attachments
        ]

        if provider == "agentmail":
            inbox_id = self._inbox_id or self._traveler_email
            url = f"{base}/inboxes/{inbox_id}/messages/send"
            payload: dict[str, Any] = {
                "to": [to_clean],
                "subject": email.subject,
                "text": email.body_text,
            }
        else:
            from_addr = self._traveler_email or f"voyager@{self.config.sender_domain}"
            url = f"{base}/emails"
            payload = {
                "from": from_addr,
                "to": [to_clean],
                "subject": email.subject,
                "text": email.body_text,
            }
        if attachments_payload:
            payload["attachments"] = attachments_payload

        async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
            resp = await client.post(url, headers=self._headers(), json=payload)
        if resp.status_code >= 400:
            raise MailError(f"API mail send failed ({resp.status_code}): {resp.text[:300]}")
        data = resp.json() if resp.content else {}
        return {
            "ok": True,
            "driver": f"api:{provider}",
            "message_id": str(data.get("id") or data.get("message_id") or "sent"),
            "to": to_clean,
        }


class SmtpImapMailDriver(MailDriver):
    """Standard `smtplib` (port 587 STARTTLS) + `imaplib` (`IMAP4_SSL`) driver."""

    def __init__(
        self,
        config: MailConfig,
        *,
        password: str | None = None,
        smtp_factory: Callable[[str, int], Any] | None = None,
        imap_factory: Callable[[str, int], Any] | None = None,
    ) -> None:
        self.config = config
        self._explicit_password = password
        self._smtp_factory = smtp_factory
        self._imap_factory = imap_factory

    def _resolve_password(self) -> str:
        if self._explicit_password is not None:
            return self._explicit_password
        pw = os.environ.get(self.config.password_env, "").strip()
        if not pw:
            raise MailError(f"Missing SMTP/IMAP password in environment variable '{self.config.password_env}'")
        return pw

    def _fetch_unread_sync(self) -> list[InboundEmail]:
        if not self.config.imap_host:
            raise MailError("SmtpImapMailDriver requires 'imap_host'")
        pw = self._resolve_password()
        factory = self._imap_factory or (lambda host, port: imaplib.IMAP4_SSL(host, port))
        conn = factory(self.config.imap_host, int(self.config.imap_port))
        try:
            conn.login(self.config.username or self.config.traveler_email, pw)
            conn.select("INBOX")
            status, data = conn.search(None, "UNSEEN")
            if status != "OK" or not data or not data[0]:
                return []
            msg_nums = data[0].split()
            messages: list[InboundEmail] = []
            for num in msg_nums:
                f_status, msg_parts = conn.fetch(num, "(RFC822)")
                if f_status != "OK" or not msg_parts:
                    continue
                raw_bytes = b""
                for part in msg_parts:
                    if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                        raw_bytes = bytes(part[1])
                        break
                if not raw_bytes:
                    continue
                parsed = BytesParser(policy=policy.default).parsebytes(raw_bytes)
                body_part = parsed.get_body(preferencelist=("plain",))
                body_str = body_part.get_content() if body_part is not None else ""
                messages.append(
                    InboundEmail(
                        message_id=str(parsed.get("Message-ID") or num.decode("ascii", "replace")).strip(),
                        from_addr=str(parsed.get("From") or "").strip(),
                        to_addr=str(parsed.get("To") or self.config.traveler_email).strip(),
                        subject=str(parsed.get("Subject") or "").strip(),
                        body_text=str(body_str),
                        received_at_utc=str(parsed.get("Date") or format_utc_iso()).strip(),
                    )
                )
                if hasattr(conn, "store"):
                    try:
                        conn.store(num, "+FLAGS", "\\Seen")
                    except Exception:
                        pass
            return messages
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def _send_email_sync(self, email: OutboundEmail) -> dict[str, Any]:
        if not self.config.smtp_host:
            raise MailError("SmtpImapMailDriver requires 'smtp_host'")
        to_clean = validate_email_address(email.to_addr)
        pw = self._resolve_password()

        sender_addr = (self.config.traveler_email or self.config.username or "").strip()
        sender_domain = sender_addr.split("@", 1)[1].strip() if "@" in sender_addr else None
        generated_msgid = make_msgid(domain=sender_domain or None)

        msg = EmailMessage()
        msg["From"] = sender_addr
        msg["To"] = to_clean
        msg["Subject"] = " ".join(email.subject.splitlines()).strip()
        msg["Message-ID"] = generated_msgid
        msg.set_content(email.body_text)
        for att in email.attachments:
            maintype, _, subtype = att.content_type.partition("/")
            msg.add_attachment(
                att.data,
                maintype=maintype or "application",
                subtype=subtype or "octet-stream",
                filename=att.filename,
            )

        factory = self._smtp_factory or (lambda host, port: smtplib.SMTP(host, port, timeout=15))
        smtp = factory(self.config.smtp_host, int(self.config.smtp_port))
        try:
            smtp.ehlo()
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
            smtp.login(self.config.username or self.config.traveler_email, pw)
            smtp.send_message(msg)
        finally:
            try:
                smtp.quit()
            except Exception:
                pass

        return {
            "ok": True,
            "driver": "smtp_imap",
            "message_id": generated_msgid,
            "to": to_clean,
        }

    async def fetch_unread(self) -> list[InboundEmail]:
        return await asyncio.to_thread(self._fetch_unread_sync)

    def _peek_unread_sync(self) -> list[InboundEmail]:
        if not self.config.imap_host:
            return []
        pw = self._resolve_password()
        factory = self._imap_factory or (lambda host, port: imaplib.IMAP4_SSL(host, port))
        conn = factory(self.config.imap_host, int(self.config.imap_port))
        try:
            conn.login(self.config.username or self.config.traveler_email, pw)
            try:
                conn.select("INBOX", True)
            except TypeError:
                conn.select("INBOX")
            status, data = conn.search(None, "UNSEEN")
            if status != "OK" or not data or not data[0]:
                return []
            msg_nums = data[0].split()
            messages: list[InboundEmail] = []
            for num in msg_nums:
                f_status, msg_parts = conn.fetch(num, "(BODY.PEEK[])")
                if f_status != "OK" or not msg_parts:
                    continue
                raw_bytes = b""
                for part in msg_parts:
                    if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                        raw_bytes = bytes(part[1])
                        break
                if not raw_bytes:
                    continue
                parsed = BytesParser(policy=policy.default).parsebytes(raw_bytes)
                body_part = parsed.get_body(preferencelist=("plain",))
                body_str = body_part.get_content() if body_part is not None else ""
                messages.append(
                    InboundEmail(
                        message_id=str(parsed.get("Message-ID") or num.decode("ascii", "replace")).strip(),
                        from_addr=str(parsed.get("From") or "").strip(),
                        to_addr=str(parsed.get("To") or self.config.traveler_email).strip(),
                        subject=str(parsed.get("Subject") or "").strip(),
                        body_text=str(body_str),
                        received_at_utc=str(parsed.get("Date") or format_utc_iso()).strip(),
                    )
                )
                if hasattr(conn, "store"):
                    try:
                        conn.store(num, "+FLAGS", "\\Seen")
                    except Exception:
                        pass
            return messages
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    async def peek_unread(self) -> list[InboundEmail]:
        if not self.config.imap_host:
            return []
        try:
            return await asyncio.to_thread(self._peek_unread_sync)
        except MailError:
            return []

    async def send_email(self, email: OutboundEmail, *, now: datetime | None = None) -> dict[str, Any]:
        return await asyncio.to_thread(self._send_email_sync, email)


def build_mail_driver(
    config: MailConfig,
    *,
    default_maildir_root: Path,
    api_state_path: Path | None = None,
    vault_dir: Path | None = None,
    holdout_dir: Path | None = None,
    observer_dir: Path | None = None,
    keystore_dir: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> MailDriver:
    """Instantiate the configured CAPTCHA-free mail driver."""
    config.validate()
    drv = config.driver.strip().lower()
    if drv == "maildir":
        root = Path(config.maildir_path).expanduser().resolve() if config.maildir_path else default_maildir_root
        return MaildirDriver(
            root,
            traveler_email=config.traveler_email,
            vault_dir=vault_dir,
            holdout_dir=holdout_dir,
            observer_dir=observer_dir,
            keystore_dir=keystore_dir,
        )
    if drv == "api":
        resolved_state_path = (
            api_state_path
            if api_state_path is not None
            else (default_maildir_root.expanduser().resolve().parent / "instance" / "mail_api_state.json")
        )
        return ApiMailDriver(
            config,
            transport=transport,
            state_path=resolved_state_path,
            vault_dir=vault_dir,
            holdout_dir=holdout_dir,
            observer_dir=observer_dir,
            keystore_dir=keystore_dir,
        )
    if drv == "smtp_imap":
        return SmtpImapMailDriver(config)
    raise MailError(f"Unsupported mail driver: {config.driver}")
