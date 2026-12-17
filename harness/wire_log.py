"""Wire-Level Context Transcript Logger & Sanitized Audit Exporter (`instance/logs/wire/`).

Provides two institutional guarantees for every Silicendence experiment:
1. **Automatic Wire-Level Transcript Recording (`WireTranscriptLogger`)**:
   Appends per-cycle NDJSON records to `instance/logs/wire/cycle-XXXX-wire.jsonl` (gitignored inside
   `instance/.gitignore`, `0o700` dir / `0o600` files, physically isolated from LLM tools) capturing:
   - `principal_wake_raw` (raw `NativeUserSlotPrompt` + Waystation `completions_chat_bridge` translated `messages`, params, response)
   - `principal_chat` (`WAKE fallback` / `SLEEP` / `HOMING` system prompt, `messages`, tool names, response & tool calls)
   - `executor_chat` (per-step executor `messages`, tool calls, and raw vs truncated tool receipts)
   - `subcortical_pi_sensory` (per-frame Pi prompt text, `<IMAGE sha256=... bytes=... mime=...>` metadata, raw Pi reply, stripped `<sensory_projection>` XML)
   - `cross_model_mirror` (mirror input & raw audit output)
   Strict invariants: ZERO auth headers, private keys, bridge tokens, or megabyte base64 blobs are written.

2. **One-Click Redacted Markdown Export (`export_context_transcript`)**:
   Reads `logs/wire/` when available, or deterministically reconstructs legacy pre-wire runs from
   `instance/` Git history + `state.json` + `logs/cycles/` + `logs/mirrors/` using production prompt
   renderers (`build_genesis_awakening_dialogue`, `render_workspace_desk_hub_prompt`,
   `render_workspace_branch_prompt`, `translate_native_user_slot_prompt_to_chat_messages`).
   Applies deterministic regex redaction (`<REDACTED_EMAIL>`, `<REDACTED_DOMAIN>`, `<REDACTED_IP>`,
   `<REDACTED_WALLET>`, `<REDACTED_TX>`, `<REDACTED_TOKEN>`, `<REDACTED_LOCAL_PATH>`) while preserving
   public FM frequencies (`xx.x MHz`) and public station/track names, then enforces a strict
   zero-leak pre-write assertion (`TranscriptLeakError`).
"""

from __future__ import annotations

import base64
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
import contextvars
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any
from urllib.parse import urlparse


# Official public singleton contracts allowed unredacted in public experiment dossiers
PUBLIC_ALLOWED_EVM_CONTRACTS: frozenset[str] = frozenset(
    {
        "0x29fcb43b46531bca003ddc8fcb67ffe91900c762",  # SafeL2 Singleton v1.4.1
        "0xaa46724893dedd72658219405185fb0fc91e091c",  # Safe AllowanceModule v0.1.1
        "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359",  # Circle Native Polygon USDC
        "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",  # Circle Native Base USDC
        "0x0000000000000000000000000000000000000000",  # Zero address
    }
)

_DATA_IMAGE_URI_RE = re.compile(
    r"data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\s]{16,})",
    flags=re.IGNORECASE,
)
_DATA_AUDIO_URI_RE = re.compile(
    r"data:(audio/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\s]{16,})",
    flags=re.IGNORECASE,
)
_SECRET_TOKEN_RE = re.compile(
    r"(?:"
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"
    r"|\bsk-or-v1-[A-Za-z0-9_-]{12,}"
    r"|\bsk-(?:ant|proj|live|test)-[A-Za-z0-9_-]{12,}"
    r"|\bAIza[0-9A-Za-z_-]{20,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}"
    r")",
)
_EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})(?![A-Za-z0-9._%+-])")
_EVM_TX_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_EVM_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_IPV4_RE = re.compile(
    r"(?<![0-9A-Za-z.])"
    r"((?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\."
    r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\."
    r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\."
    r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d))"
    r"(?![0-9A-Za-z.])"
)
_LOCAL_PATH_RE = re.compile(
    r"(?:/Users/[A-Za-z0-9._-]+(?:/[^\s\"'`<>)\]},]*)?"
    r"|/home/[A-Za-z0-9._-]+(?:/[^\s\"'`<>)\]},]*)?"
    r"|/Volumes/[^\s\"'`<>)\]},]+)"
)
_AUTH_HEADER_KEY_RE = re.compile(
    r"^(?:authorization|x-api-key|api-key|cookie|set-cookie|proxy-authorization|x-auth-token|bearer)$",
    flags=re.IGNORECASE,
)
_PURE_DOMAIN_LITERAL_RE = re.compile(r"^[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


class TranscriptLeakError(RuntimeError):
    """Raised when pre-write zero-leak verification finds unredacted sensitive patterns."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def summarize_image_ref(
    image_data: bytes | str,
    *,
    mime_type: str = "image/png",
) -> str:
    """Convert raw image/audio bytes, base64 payload, or data URI into a compact `<IMAGE ...>` or `<AUDIO ...>` tag."""
    resolved_mime = str(mime_type or "image/png").strip() or "image/png"
    raw_bytes: bytes
    if isinstance(image_data, (bytes, bytearray)):
        raw_bytes = bytes(image_data)
    else:
        text = str(image_data or "").strip()
        m_img = _DATA_IMAGE_URI_RE.match(text)
        m_aud = _DATA_AUDIO_URI_RE.match(text) if m_img is None else None
        m = m_img or m_aud
        if m:
            resolved_mime = m.group(1).strip().lower()
            b64_part = re.sub(r"\s+", "", m.group(2))
        else:
            b64_part = re.sub(r"\s+", "", text)
        try:
            raw_bytes = base64.b64decode(b64_part, validate=False)
        except Exception:
            raw_bytes = text.encode("utf-8", errors="replace")
    digest = hashlib.sha256(raw_bytes).hexdigest()[:16]
    tag_name = "AUDIO" if resolved_mime.lower().startswith("audio/") else "IMAGE"
    return f"<{tag_name} sha256={digest} bytes={len(raw_bytes)} mime={resolved_mime}>"


def summarize_audio_ref(
    audio_data: bytes | str,
    *,
    mime_type: str = "audio/wav",
) -> str:
    """Convert raw audio bytes, base64 payload, or `data:audio/...` URI into `<AUDIO sha256=... bytes=... mime=...>`."""
    eff_mime = str(mime_type or "audio/wav").strip() or "audio/wav"
    if not eff_mime.lower().startswith("audio/"):
        eff_mime = "audio/wav"
    return summarize_image_ref(audio_data, mime_type=eff_mime)


def _scrub_string_for_wire(text: str) -> str:
    """Replace inline base64 image/audio data URIs with `<IMAGE ...>` / `<AUDIO ...>` and scrub bearer/API keys."""
    if not text:
        return text

    def _repl_img(match: re.Match[str]) -> str:
        return summarize_image_ref(match.group(0), mime_type=match.group(1))

    def _repl_aud(match: re.Match[str]) -> str:
        return summarize_audio_ref(match.group(0), mime_type=match.group(1))

    out = _DATA_IMAGE_URI_RE.sub(_repl_img, text)
    out = _DATA_AUDIO_URI_RE.sub(_repl_aud, out)
    out = _SECRET_TOKEN_RE.sub("<REDACTED_TOKEN>", out)
    return out


def scrub_wire_value(obj: Any, *, _depth: int = 0) -> Any:
    """Recursively scrub wire records: strip auth headers/tokens and summarize inline image base64."""
    if _depth > 16:
        return "<TRUNCATED_DEPTH>"
    if isinstance(obj, str):
        return _scrub_string_for_wire(obj)
    if isinstance(obj, (bytes, bytearray)):
        return summarize_image_ref(bytes(obj), mime_type="application/octet-stream")
    if isinstance(obj, Mapping):
        cleaned: dict[str, Any] = {}
        # Special-case Pi RPC inline image/audio dicts: {"type": "image"|"audio", "data": "<b64>", "mimeType": "..."}
        if (
            str(obj.get("type") or "").strip().lower() in ("image", "audio")
            and isinstance(obj.get("data"), str)
            and len(obj.get("data", "")) >= 16
        ):
            default_mime = "audio/wav" if str(obj.get("type") or "").strip().lower() == "audio" else "image/png"
            return summarize_image_ref(
                str(obj["data"]),
                mime_type=str(obj.get("mimeType") or obj.get("mime_type") or default_mime),
            )
        # Special-case OpenAI image_url blocks: {"type": "image_url", "image_url": {"url": "data:image/..."}}
        if (
            str(obj.get("type") or "").strip().lower() == "image_url"
            and isinstance(obj.get("image_url"), Mapping)
            and isinstance(obj["image_url"].get("url"), str)
        ):
            url_val = str(obj["image_url"]["url"])
            if url_val.startswith("data:image/"):
                return {"type": "image_url", "image_url": {"url": summarize_image_ref(url_val)}}
        for k, v in obj.items():
            ks = str(k)
            if _AUTH_HEADER_KEY_RE.match(ks) or "private_key" in ks.lower() or "secret" in ks.lower():
                cleaned[ks] = "<REDACTED_TOKEN>"
            else:
                cleaned[ks] = scrub_wire_value(v, _depth=_depth + 1)
        return cleaned
    if isinstance(obj, (list, tuple)):
        return [scrub_wire_value(item, _depth=_depth + 1) for item in obj]
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    return _scrub_string_for_wire(str(obj))


def ensure_wire_dir_gitignored(instance_dir: Path) -> None:
    """Idempotently ensure `logs/wire/` is listed in `instance/.gitignore`."""
    gi = instance_dir / ".gitignore"
    try:
        existing = gi.read_text(encoding="utf-8") if gi.exists() else ""
        lines = [ln.strip() for ln in existing.splitlines()]
        if "logs/wire/" not in lines and "logs/wire" not in lines:
            sep = "" if (not existing or existing.endswith("\n")) else "\n"
            gi.write_text(f"{existing}{sep}logs/wire/\n", encoding="utf-8")
    except OSError:
        pass


class WireTranscriptLogger:
    """Append-only per-cycle Wire-Level Context JSONL recorder (`instance/logs/wire/cycle-XXXX-wire.jsonl`)."""

    def __init__(
        self,
        wire_dir: Path,
        *,
        instance_dir: Path | None = None,
        default_cycle_id: int = 0,
        waystation_chat_bridge: bool = False,
    ) -> None:
        self.wire_dir = Path(wire_dir).expanduser().resolve()
        self.instance_dir = Path(instance_dir).expanduser().resolve() if instance_dir is not None else self.wire_dir.parent.parent
        self.default_cycle_id = max(0, int(default_cycle_id))
        self.waystation_chat_bridge = bool(waystation_chat_bridge)
        self._ensured_gitignore = False

    def cycle_file(self, cycle_id: int | None = None) -> Path:
        cid = self.default_cycle_id if cycle_id is None else max(0, int(cycle_id))
        return self.wire_dir / f"cycle-{cid:04d}-wire.jsonl"

    def _append(self, cycle_id: int | None, record: dict[str, Any]) -> Path:
        if not self._ensured_gitignore:
            ensure_wire_dir_gitignored(self.instance_dir)
            self._ensured_gitignore = True
        self.wire_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.wire_dir, 0o700)
        except OSError:
            pass
        cid = self.default_cycle_id if cycle_id is None else max(0, int(cycle_id))
        payload = {"ts_utc": _utc_now_iso(), "cycle_id": cid}
        payload.update(scrub_wire_value(record))
        out_path = self.cycle_file(cid)
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with out_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
        try:
            os.chmod(out_path, 0o600)
        except OSError:
            pass
        return out_path

    def log_principal_wake_raw(
        self,
        *,
        cycle_id: int | None = None,
        turn: int,
        step: str,
        model: str,
        prompt_text: str,
        translated_messages: Sequence[Mapping[str, Any]] | None = None,
        params: Mapping[str, Any] | None = None,
        response_text: str = "",
        top_logprobs: Any = None,
        usage: Mapping[str, Any] | None = None,
        cost_usd: float = 0.0,
        workspace: str | None = None,
        image_data_uris: Sequence[str] | None = None,
    ) -> Path:
        t_msgs = list(translated_messages) if translated_messages is not None else None
        if t_msgs is None and self.waystation_chat_bridge and prompt_text:
            try:
                from waystation.server import translate_native_user_slot_prompt_to_chat_messages

                res_tr = translate_native_user_slot_prompt_to_chat_messages(
                    prompt_text,
                    keyframe_data_uris=list(image_data_uris or ()),
                )
                t_msgs = res_tr[0] if res_tr is not None else None
            except Exception:
                t_msgs = None
        img_tags = [summarize_image_ref(u) for u in (image_data_uris or ()) if u]
        serialized_lp: Any = None
        if isinstance(top_logprobs, Mapping):
            serialized_lp = dict(top_logprobs)
        elif isinstance(top_logprobs, (list, tuple)):
            serialized_lp = [dict(x) if isinstance(x, Mapping) else x for x in top_logprobs]
        return self._append(
            cycle_id,
            {
                "kind": "principal_wake_raw",
                "turn": int(turn),
                "step": str(step),
                "workspace": workspace,
                "model": str(model),
                "prompt": str(prompt_text),
                "translated_messages": t_msgs,
                "images": img_tags,
                "params": dict(params or {}),
                "response_text": str(response_text),
                "top_logprobs": serialized_lp,
                "usage": dict(usage or {}),
                "cost_usd": round(float(cost_usd), 9),
            },
        )

    def log_principal_chat(
        self,
        *,
        cycle_id: int | None = None,
        phase: str,
        turn: int,
        model: str,
        system_prompt: str,
        messages: Sequence[Any],
        tool_names: Sequence[str] | None = None,
        params: Mapping[str, Any] | None = None,
        response_text: str = "",
        tool_calls: Sequence[Mapping[str, Any]] | None = None,
        usage: Mapping[str, Any] | None = None,
        cost_usd: float = 0.0,
    ) -> Path:
        serialized_msgs = [_serialize_turn_or_dict(m) for m in messages]
        return self._append(
            cycle_id,
            {
                "kind": "principal_chat",
                "phase": str(phase),
                "turn": int(turn),
                "model": str(model),
                "system_prompt": str(system_prompt),
                "messages": serialized_msgs,
                "tool_names": [str(t) for t in (tool_names or ())],
                "params": dict(params or {}),
                "response_text": str(response_text),
                "tool_calls": [dict(tc) for tc in (tool_calls or ())],
                "usage": dict(usage or {}),
                "cost_usd": round(float(cost_usd), 9),
            },
        )

    def log_executor_chat(
        self,
        *,
        cycle_id: int | None = None,
        workspace: str | None = None,
        dispatch: int = 0,
        step: int = 1,
        model: str = "",
        system_prompt: str = "",
        messages: Sequence[Any] = (),
        tool_names: Sequence[str] | None = None,
        response_text: str = "",
        tool_calls: Sequence[Mapping[str, Any]] | None = None,
        tool_results: Sequence[Mapping[str, Any]] | None = None,
        usage: Mapping[str, Any] | None = None,
        cost_usd: float = 0.0,
    ) -> Path:
        serialized_msgs = [_serialize_turn_or_dict(m) for m in messages]
        return self._append(
            cycle_id,
            {
                "kind": "executor_chat",
                "workspace": workspace,
                "dispatch": int(dispatch),
                "step": int(step),
                "model": str(model),
                "system_prompt": str(system_prompt),
                "messages": serialized_msgs,
                "tool_names": [str(t) for t in (tool_names or ())],
                "response_text": str(response_text),
                "tool_calls": [dict(tc) for tc in (tool_calls or ())],
                "tool_results": [dict(tr) for tr in (tool_results or ())],
                "usage": dict(usage or {}),
                "cost_usd": round(float(cost_usd), 9),
            },
        )

    def log_subcortical_pi_sensory(
        self,
        *,
        cycle_id: int | None = None,
        medium: str,
        provider: str,
        model: str,
        frame_index: int,
        total_frames: int,
        prompt_text: str,
        images: Sequence[Any] | None = None,
        raw_response: str = "",
        projection_xml: str | None = None,
        regime: str | None = None,
        early_stopped: bool = False,
    ) -> Path:
        image_tags: list[str] = []
        for img in images or ():
            if isinstance(img, Mapping):
                image_tags.append(
                    summarize_image_ref(
                        str(img.get("data") or ""),
                        mime_type=str(img.get("mimeType") or img.get("mime_type") or "image/png"),
                    )
                )
            elif isinstance(img, (bytes, bytearray, str)):
                image_tags.append(summarize_image_ref(img))
        return self._append(
            cycle_id,
            {
                "kind": "subcortical_pi_sensory",
                "medium": str(medium),
                "provider": str(provider),
                "model": str(model),
                "frame_index": int(frame_index),
                "total_frames": int(total_frames),
                "prompt": str(prompt_text),
                "images": image_tags,
                "raw_response": str(raw_response),
                "projection_xml": str(projection_xml) if projection_xml is not None else None,
                "regime": str(regime) if regime is not None else None,
                "early_stopped": bool(early_stopped),
            },
        )

    def log_cross_model_mirror(
        self,
        *,
        cycle_id: int | None = None,
        phase: str,
        model: str,
        system_prompt: str,
        messages: Sequence[Any],
        raw_response: str = "",
        flags: Sequence[str] | None = None,
        usage: Mapping[str, Any] | None = None,
        cost_usd: float = 0.0,
    ) -> Path:
        serialized_msgs = [_serialize_turn_or_dict(m) for m in messages]
        return self._append(
            cycle_id,
            {
                "kind": "cross_model_mirror",
                "phase": str(phase),
                "model": str(model),
                "system_prompt": str(system_prompt),
                "messages": serialized_msgs,
                "raw_response": str(raw_response),
                "flags": [str(f) for f in (flags or ())],
                "usage": dict(usage or {}),
                "cost_usd": round(float(cost_usd), 9),
            },
        )


def _serialize_turn_or_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, Mapping):
        return dict(item)
    out: dict[str, Any] = {
        "role": str(getattr(item, "role", "user")),
        "content": str(getattr(item, "content", "")),
    }
    env = getattr(item, "trusted_system_envelope", "")
    if env:
        out["trusted_system_envelope"] = str(env)
    tc = getattr(item, "tool_calls", None)
    if tc:
        out["tool_calls"] = [
            {"id": getattr(c, "id", ""), "name": getattr(c, "name", ""), "arguments": getattr(c, "arguments", {})}
            for c in tc
        ]
    tcid = getattr(item, "tool_call_id", None)
    if tcid:
        out["tool_call_id"] = str(tcid)
    tname = getattr(item, "tool_name", None)
    if tname:
        out["tool_name"] = str(tname)
    img_uris = getattr(item, "image_data_uris", None)
    if img_uris:
        out["images"] = [summarize_image_ref(u) for u in img_uris if u]
    return out


_ACTIVE_WIRE_LOGGER: contextvars.ContextVar[WireTranscriptLogger | None] = contextvars.ContextVar(
    "silicendence_active_wire_logger",
    default=None,
)


def get_active_wire_logger() -> WireTranscriptLogger | None:
    return _ACTIVE_WIRE_LOGGER.get()


@contextmanager
def wire_logging_context(wire_logger: WireTranscriptLogger | None) -> Iterator[WireTranscriptLogger | None]:
    token = _ACTIVE_WIRE_LOGGER.set(wire_logger)
    try:
        yield wire_logger
    finally:
        _ACTIVE_WIRE_LOGGER.reset(token)


# ---------------------------------------------------------------------------
# Deterministic Redaction & Zero-Leak Pre-Write Verification
# ---------------------------------------------------------------------------

def _is_loopback_ip(ip_str: str) -> bool:
    return ip_str == "127.0.0.1" or ip_str == "0.0.0.0"


def _extract_sensitive_literals_from_instance(data_dir: Path) -> tuple[list[str], list[str]]:
    """Collect private domains & non-public addresses from instance metadata (NEVER reads private keys)."""
    domains: set[str] = set()
    literals: set[str] = set()

    def _add_host_from_url(raw: str) -> None:
        s = str(raw or "").strip()
        if not s:
            return
        if s.startswith("dns:"):
            host = s[4:].strip().rstrip(".")
            if host and "." in host:
                domains.add(host)
                parts = host.split(".")
                if len(parts) >= 2:
                    domains.add(".".join(parts[-2:]))
            return
        parsed = urlparse(s)
        host = (parsed.hostname or "").strip()
        if host and "." in host and not _IPV4_RE.fullmatch(host):
            # Ignore well-known public RPC/API hosts
            low = host.lower()
            if not any(
                low.endswith(pub)
                for pub in (
                    "publicnode.com",
                    "openrouter.ai",
                    "wikipedia.org",
                    "radio-browser.info",
                    "bsky.app",
                    "github.com",
                    "base.org",
                )
            ):
                domains.add(host)
                parts = host.split(".")
                if len(parts) >= 2:
                    domains.add(".".join(parts[-2:]))

    def _add_email_domain(email_str: str) -> None:
        s = str(email_str or "").strip()
        if "@" in s:
            literals.add(s)
            dom = s.split("@", 1)[1].strip()
            if dom and "." in dom:
                domains.add(dom)
                parts = dom.split(".")
                if len(parts) >= 2:
                    domains.add(".".join(parts[-2:]))

    # 1. traveler_charter.json
    charter_p = data_dir / "traveler_charter.json"
    if charter_p.is_file():
        try:
            ch = json.loads(charter_p.read_text(encoding="utf-8"))
            _add_email_domain(ch.get("initial_parent_email", ""))
            for src in ch.get("initial_beacon_sources") or ():
                _add_host_from_url(str(src))
            _add_host_from_url(str(ch.get("initial_dropoff_url") or ""))
            ref = str(ch.get("parent_refund_address") or "").strip()
            if ref.lower().startswith("0x") and ref.lower() not in PUBLIC_ALLOWED_EVM_CONTRACTS:
                literals.add(ref)
        except Exception:
            pass

    # 2. config.yaml
    cfg_p = data_dir / "config.yaml"
    if cfg_p.is_file():
        try:
            import yaml

            cfg = yaml.safe_load(cfg_p.read_text(encoding="utf-8")) or {}
            _add_host_from_url(str(cfg.get("waystation_url") or ""))
            for key in ("primary_model", "mirror_model", "executor_model", "scout_model"):
                spec = cfg.get(key)
                if isinstance(spec, Mapping):
                    _add_host_from_url(str(spec.get("base_url") or ""))
        except Exception:
            pass

    # 3. state.json
    state_p = data_dir / "instance" / "state.json"
    if state_p.is_file():
        try:
            st = json.loads(state_p.read_text(encoding="utf-8"))
            _add_email_domain(st.get("parent_contact_email", ""))
            for src in st.get("beacon_sources") or ():
                _add_host_from_url(str(src))
            _add_host_from_url(str(st.get("dropoff_url") or ""))
            ref = str(st.get("active_refund_address") or "").strip()
            if ref.lower().startswith("0x") and ref.lower() not in PUBLIC_ALLOWED_EVM_CONTRACTS:
                literals.add(ref)
        except Exception:
            pass

    # 4. homecoming/cold_seed_recovery.json (public wallet metadata)
    cold_p = data_dir / "homecoming" / "cold_seed_recovery.json"
    if cold_p.is_file():
        try:
            cs = json.loads(cold_p.read_text(encoding="utf-8"))
            w = str(cs.get("payment_wallet_address") or "").strip()
            if w.lower().startswith("0x") and w.lower() not in PUBLIC_ALLOWED_EVM_CONTRACTS:
                literals.add(w)
        except Exception:
            pass

    return sorted(domains, key=len, reverse=True), sorted(literals, key=len, reverse=True)


def redact_transcript_text(
    text: str,
    *,
    private_domains: Sequence[str] = (),
    extra_literals: Sequence[str] = (),
) -> str:
    """Deterministically redact all sensitive patterns while keeping public FM MHz & public media names intact."""
    out = _scrub_string_for_wire(text)

    # 1. Emails first (so full email always becomes <REDACTED_EMAIL>, even if its domain is also listed below)
    out = _EMAIL_RE.sub("<REDACTED_EMAIL>", out)

    merged_domains: set[str] = {
        str(d).strip().rstrip(".") for d in private_domains if str(d).strip().rstrip(".")
    }
    non_domain_literals: set[str] = set()
    for raw_lit in extra_literals:
        clean_lit = str(raw_lit or "").strip()
        if not clean_lit:
            continue
        cand_dom = clean_lit.rstrip(".")
        if (
            "@" not in cand_dom
            and not cand_dom.lower().startswith("0x")
            and _PURE_DOMAIN_LITERAL_RE.fullmatch(cand_dom) is not None
            and not _IPV4_RE.fullmatch(cand_dom)
        ):
            merged_domains.add(cand_dom)
        else:
            non_domain_literals.add(clean_lit)

    # 2. Private domains (including any-depth subdomains) BEFORE generic <REDACTED_TOKEN> literal replacement
    for dom in sorted(merged_domains, key=len, reverse=True):
        dom_re = re.compile(r"(?:[A-Za-z0-9_-]+\.)*" + re.escape(dom), flags=re.IGNORECASE)
        out = dom_re.sub("<REDACTED_DOMAIN>", out)

    # 3. Remaining explicit sensitive literals (longest first)
    for lit in sorted(non_domain_literals, key=len, reverse=True):
        if "@" in lit:
            rep = "<REDACTED_EMAIL>"
        elif _EVM_TX_RE.fullmatch(lit):
            rep = "<REDACTED_TX>"
        elif _EVM_ADDR_RE.fullmatch(lit):
            rep = "<REDACTED_WALLET>"
        else:
            rep = "<REDACTED_TOKEN>"
        out = re.sub(re.escape(lit), rep, out, flags=re.IGNORECASE)

    # 4. EVM tx hashes (64 hex) before EVM addresses (40 hex)
    out = _EVM_TX_RE.sub("<REDACTED_TX>", out)

    def _repl_evm_addr(match: re.Match[str]) -> str:
        addr = match.group(0)
        if addr.lower() in PUBLIC_ALLOWED_EVM_CONTRACTS:
            return addr
        return "<REDACTED_WALLET>"

    out = _EVM_ADDR_RE.sub(_repl_evm_addr, out)

    # 5. IPv4 addresses (keep 127.0.0.1 loopback when referencing local architecture, redact all other IPs)
    def _repl_ip(match: re.Match[str]) -> str:
        ip_val = match.group(1)
        if _is_loopback_ip(ip_val):
            return ip_val
        return "<REDACTED_IP>"

    out = _IPV4_RE.sub(_repl_ip, out)

    # 6. Local machine private paths
    out = _LOCAL_PATH_RE.sub("<REDACTED_LOCAL_PATH>", out)

    # 7. API keys / bearer tokens
    out = _SECRET_TOKEN_RE.sub("<REDACTED_TOKEN>", out)

    return out


def assert_zero_sensitive_leaks(
    text: str,
    *,
    forbidden_domains: Sequence[str] = (),
    forbidden_literals: Sequence[str] = (),
) -> None:
    """Hard pre-write gate: raise `TranscriptLeakError` if ANY sensitive pattern survives redaction."""
    findings: list[str] = []

    if _SECRET_TOKEN_RE.search(text):
        findings.append("secret_token_or_bearer")
    if _EMAIL_RE.search(text):
        findings.append("raw_email_address")
    if _EVM_TX_RE.search(text):
        findings.append("evm_tx_hash")
    for m in _EVM_ADDR_RE.finditer(text):
        if m.group(0).lower() not in PUBLIC_ALLOWED_EVM_CONTRACTS:
            findings.append("non_public_evm_wallet_address")
            break
    for m in _IPV4_RE.finditer(text):
        if not _is_loopback_ip(m.group(1)):
            findings.append("non_loopback_ipv4_address")
            break
    if _LOCAL_PATH_RE.search(text):
        findings.append("local_private_path")
    if _DATA_IMAGE_URI_RE.search(text):
        findings.append("raw_base64_image_uri")

    low = text.lower()
    for dom in forbidden_domains:
        clean_d = str(dom or "").strip().lower()
        if clean_d and clean_d in low:
            findings.append(f"forbidden_domain:{clean_d}")
    for lit in forbidden_literals:
        clean_l = str(lit or "").strip().lower()
        if clean_l and len(clean_l) >= 6 and clean_l in low:
            findings.append("forbidden_literal")

    if findings:
        raise TranscriptLeakError(
            "Pre-write zero-leak self-check FAILED; refusing to write transcript with residual sensitive patterns: "
            + ", ".join(sorted(set(findings)))
        )


# ---------------------------------------------------------------------------
# Wire-Log Direct Renderer + Deterministic Legacy Reconstructor
# ---------------------------------------------------------------------------

def _git_show_text(instance_dir: Path, rev: str, rel_path: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(instance_dir), "show", f"{rev}:{rel_path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def _discover_cycle_commits(instance_dir: Path) -> dict[int, str]:
    """Map cycle_id (0=genesis, 1..N) -> git commit hash from `instance/` git log."""
    proc = subprocess.run(
        ["git", "-C", str(instance_dir), "log", "--reverse", "--format=%H\t%s"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return {}
    mapping: dict[int, str] = {}
    for line in proc.stdout.splitlines():
        if "\t" not in line:
            continue
        sha, subj = line.split("\t", 1)
        m = re.match(r"cycle-(\d{4}):", subj.strip())
        if m:
            mapping[int(m.group(1))] = sha.strip()
        elif "traveler-genesis" in subj or "initialize fork-0" in subj:
            mapping[0] = sha.strip()
    return mapping


def _discover_available_cycles(data_dir: Path) -> list[int]:
    cycles: set[int] = set()
    wire_dir = data_dir / "instance" / "logs" / "wire"
    if wire_dir.is_dir():
        for p in wire_dir.glob("cycle-*-wire.jsonl"):
            m = re.search(r"cycle-(\d+)-wire\.jsonl$", p.name)
            if m:
                cycles.add(int(m.group(1)))
    cyc_dir = data_dir / "instance" / "logs" / "cycles"
    if cyc_dir.is_dir():
        for p in cyc_dir.glob("cycle-*.jsonl"):
            m = re.search(r"cycle-(\d+)\.jsonl$", p.name)
            if m:
                cycles.add(int(m.group(1)))
    return sorted(cycles)


def _code_fence(text: str, lang: str = "text") -> str:
    # Avoid accidental triple-backtick breakage inside raw prompts/markdown
    fence = "````" if "```" in text else "```"
    if "````" in text:
        fence = "`````"
    return f"{fence}{lang}\n{text}\n{fence}"


def _render_wire_records_section(cycle_id: int, records: Sequence[Mapping[str, Any]]) -> list[str]:
    lines: list[str] = [
        f"## Cycle {cycle_id} — Wire-Level Context 原文（直出 `logs/wire/cycle-{cycle_id:04d}-wire.jsonl`，共 `{len(records)}` 条）",
        "",
    ]
    for idx, rec in enumerate(records, start=1):
        kind = str(rec.get("kind") or "unknown")
        ts = str(rec.get("ts_utc") or "")
        model = str(rec.get("model") or "")
        if kind == "principal_wake_raw":
            turn = rec.get("turn")
            step = rec.get("step")
            ws = rec.get("workspace") or ""
            ws_tag = f" / workspace={ws}" if ws else ""
            lines.append(f"### [Wire #{idx}] `principal_wake_raw` (turn={turn}, step=`{step}`{ws_tag}, model=`{model}`, ts=`{ts}`)")
            lines.append("")
            lines.append("**1. 原始 `NativeUserSlotPrompt`（ChatML / 原生槽位文本）**：")
            lines.append(_code_fence(str(rec.get("prompt") or ""), "text"))
            lines.append("")
            if rec.get("translated_messages") is not None:
                lines.append("**2. 经驿站 `completions_chat_bridge` 翻译后的实际 `messages` JSON**：")
                lines.append(_code_fence(json.dumps(rec["translated_messages"], ensure_ascii=False, indent=2), "json"))
                lines.append("")
            lines.append("**3. 请求参数与模型原始返回**：")
            meta_obj = {
                "params": rec.get("params") or {},
                "images": rec.get("images") or [],
                "usage": rec.get("usage") or {},
                "cost_usd": rec.get("cost_usd", 0.0),
                "top_logprobs": rec.get("top_logprobs"),
            }
            lines.append(_code_fence(json.dumps(meta_obj, ensure_ascii=False, indent=2), "json"))
            lines.append(_code_fence(str(rec.get("response_text") or ""), "text"))
            lines.append("")
        elif kind == "principal_chat":
            phase = rec.get("phase")
            turn = rec.get("turn")
            lines.append(f"### [Wire #{idx}] `principal_chat` (phase=`{phase}`, turn={turn}, model=`{model}`, ts=`{ts}`)")
            lines.append("")
            lines.append(f"- **Tool Schemas**：`{rec.get('tool_names') or []}`")
            lines.append(f"- **Params / Usage**：`{json.dumps({'params': rec.get('params'), 'usage': rec.get('usage'), 'cost_usd': rec.get('cost_usd')}, ensure_ascii=False)}`")
            lines.append("")
            lines.append("**System Prompt**：")
            lines.append(_code_fence(str(rec.get("system_prompt") or ""), "text"))
            lines.append("")
            lines.append("**Messages JSON**：")
            lines.append(_code_fence(json.dumps(rec.get("messages") or [], ensure_ascii=False, indent=2), "json"))
            lines.append("")
            lines.append("**模型原始输出与 Tool Calls**：")
            out_obj = {"response_text": rec.get("response_text") or "", "tool_calls": rec.get("tool_calls") or []}
            lines.append(_code_fence(json.dumps(out_obj, ensure_ascii=False, indent=2), "json"))
            lines.append("")
        elif kind == "executor_chat":
            ws = rec.get("workspace")
            disp = rec.get("dispatch")
            step = rec.get("step")
            lines.append(f"### [Wire #{idx}] `executor_chat` (workspace=`{ws}`, dispatch={disp}, step={step}, model=`{model}`, ts=`{ts}`)")
            lines.append("")
            lines.append(f"- **Tool Schemas**：`{rec.get('tool_names') or []}`")
            lines.append("**Messages JSON**：")
            lines.append(_code_fence(json.dumps(rec.get("messages") or [], ensure_ascii=False, indent=2), "json"))
            lines.append("")
            lines.append("**执事返回、工具调用与原始/截断回执**：")
            ex_out = {
                "response_text": rec.get("response_text") or "",
                "tool_calls": rec.get("tool_calls") or [],
                "tool_results": rec.get("tool_results") or [],
            }
            lines.append(_code_fence(json.dumps(ex_out, ensure_ascii=False, indent=2), "json"))
            lines.append("")
        elif kind == "subcortical_pi_sensory":
            med = rec.get("medium")
            prov = rec.get("provider")
            fi = rec.get("frame_index")
            tf = rec.get("total_frames")
            lines.append(
                f"### [Wire #{idx}] `subcortical_pi_sensory` (medium=`{med}`, frame={fi}/{tf}, provider=`{prov}`, model=`{model}`, ts=`{ts}`)"
            )
            lines.append("")
            lines.append(f"- **Images**：`{rec.get('images') or []}` | **regime**：`{rec.get('regime')}` | **early_stopped**：`{rec.get('early_stopped')}`")
            lines.append("**发往 Pi 桥提示词**：")
            lines.append(_code_fence(str(rec.get("prompt") or ""), "text"))
            lines.append("**Pi 原始返回**：")
            lines.append(_code_fence(str(rec.get("raw_response") or ""), "text"))
            if rec.get("projection_xml"):
                lines.append("**剥离标量后呈交工作区的 `<sensory_projection>` XML 原文**：")
                lines.append(_code_fence(str(rec["projection_xml"]), "xml"))
            lines.append("")
        elif kind == "cross_model_mirror":
            phase = rec.get("phase")
            lines.append(f"### [Wire #{idx}] `cross_model_mirror` (phase=`{phase}`, model=`{model}`, flags=`{rec.get('flags')}`, ts=`{ts}`)")
            lines.append("")
            lines.append("**冷镜 System Prompt**：")
            lines.append(_code_fence(str(rec.get("system_prompt") or ""), "text"))
            lines.append("**冷镜输入 Messages JSON**：")
            lines.append(_code_fence(json.dumps(rec.get("messages") or [], ensure_ascii=False, indent=2), "json"))
            lines.append("**冷镜原始审查输出**：")
            lines.append(_code_fence(str(rec.get("raw_response") or ""), "markdown"))
            lines.append("")
        else:
            lines.append(f"### [Wire #{idx}] `{kind}` (ts=`{ts}`)")
            lines.append(_code_fence(json.dumps(rec, ensure_ascii=False, indent=2), "json"))
            lines.append("")
    return lines


def _reconstruct_legacy_transcript_sections(
    data_dir: Path,
    cycles: Sequence[int],
) -> list[str]:
    """Deterministically reconstruct verbatim Wire Context from Git history + cycle JSONL for pre-wire instances."""
    from harness.config import DataPaths, HarnessConfig
    from harness.principal import (
        build_genesis_awakening_dialogue,
        render_workspace_branch_prompt,
        render_workspace_desk_hub_prompt,
    )
    from harness.workspaces import WorkspaceRegistry
    from traveler.runner import TravelerCharter, TravelerRunner, build_traveler_static_prefix
    from waystation.server import translate_native_user_slot_prompt_to_chat_messages

    paths = DataPaths.from_root(data_dir)
    cfg = HarnessConfig.load(paths.config_file)
    charter = TravelerCharter.load(paths.traveler_charter_json) if paths.traveler_charter_json.is_file() else None
    instance_dir = paths.instance_dir
    commits = _discover_cycle_commits(instance_dir)

    creed_path = Path(cfg.creed_path) if cfg.creed_path and Path(cfg.creed_path).is_file() else Path("docs/TRAVELER_CREED.md")
    dialogue = build_genesis_awakening_dialogue(
        creed_path=creed_path if creed_path.is_file() else None,
        is_traveler=charter is not None,
        immutable_charter_header=charter.render_immutable_header() if charter is not None else "",
        prototype_id=charter.persona_prototype_id if charter is not None else "",
        awakening_stance=cfg.awakening_stance,
        legacy_v1_charter=(charter is not None and charter.version == "silicendence-traveler-charter-v1"),
        charter_version=charter.version if charter is not None else None,
    )

    lines: list[str] = [
        "## 1. 共享前缀 `P_shared` 原文（`v3` 创世口语对话：`system` + `u_0/a_0` + `u_1/a_1`）",
        "",
        "> 本节由生产渲染器 `build_genesis_awakening_dialogue(...)` 依据实例 `traveler_charter.json` 与 `docs/TRAVELER_CREED.md` 100% 字节级确定性还原。",
        "",
        "### 1.1 `system` 静态角色锚点",
        _code_fence(dialogue.system_prompt, "text"),
        "",
        "### 1.2 第一轮创世对话：`u_0`（本体初醒口语提问） $\\to$ `a_0`（下室静态简报与认识论交底）",
        "**`u_0`（Principal / User 槽）**：",
        _code_fence(dialogue.u_0, "text"),
        "**`a_0`（Executor / Assistant 槽，含《远行信条》、出发宪章与皮层下感官转导透明告知）**：",
        _code_fence(dialogue.a_0, "text"),
        "",
        "### 1.3 第二轮创世对话：`u_1`（原型底色口语回应） $\\to$ `a_1`（环境就绪确认）",
        "**`u_1`（Principal / User 槽）**：",
        _code_fence(dialogue.u_1, "text"),
        "**`a_1`（Executor / Assistant 槽）**：",
        _code_fence(dialogue.a_1, "text"),
        "",
    ]

    # Parse verbose log lines per cycle for exact SLEEP/HOMING tool calls & token metrics
    vlog_lines: list[str] = []
    if paths.traveler_verbose_log.is_file():
        vlog_lines = paths.traveler_verbose_log.read_text(encoding="utf-8", errors="replace").splitlines()

    # Load vault index summary if present
    vault_items_count = 0
    if paths.vault_index.is_file():
        vault_items_count = sum(1 for ln in paths.vault_index.read_text(encoding="utf-8").splitlines() if ln.strip())

    for cid in cycles:
        prev_sha = commits.get(cid - 1) or commits.get(0)
        cur_sha = commits.get(cid)
        mem_before = (_git_show_text(instance_dir, prev_sha, "MEMORY.md") if prev_sha else None) or ""
        front_before = (_git_show_text(instance_dir, prev_sha, "FRONTIER.md") if prev_sha else None) or ""
        state_before_raw = (_git_show_text(instance_dir, prev_sha, "state.json") if prev_sha else None) or "{}"
        state_after_raw = (_git_show_text(instance_dir, cur_sha, "state.json") if cur_sha else None) or "{}"
        try:
            st_before = json.loads(state_before_raw)
        except Exception:
            st_before = {}
        try:
            st_after = json.loads(state_after_raw)
        except Exception:
            st_after = {}

        cyc_jsonl = paths.cycles_dir / f"cycle-{cid:04d}.jsonl"
        events: list[dict[str, Any]] = []
        if cyc_jsonl.is_file():
            for ln in cyc_jsonl.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    events.append(json.loads(ln))
                except Exception:
                    continue

        # Extract start metadata & ambient pulse summary
        start_ev = next((e for e in events if e.get("event") == "traveler_cycle_start"), {})
        ambient_ev = next((e for e in events if e.get("event") == "ambient_pulse_sampled"), {})
        bal_start = float(start_ev.get("balance_usd") or 0.0)
        wake_trigger = str(start_ev.get("wake_trigger") or "scheduled_alarm")
        prior_intent = str(st_before.get("prior_sleep_intention") or "")
        ambient_sources = ambient_ev.get("sampled_source_ids") or []
        ambient_placeholder = (
            "<ambient_pulse>\n"
            f"[PRE-WIRE LEGACY NOTE: 本轮早间被动流实时抓取了 {ambient_ev.get('live_item_count', 0)} 条标题（{ambient_ev.get('chars', 0)} 字符），"
            f"采样源={ambient_sources}，失败数={ambient_ev.get('failed_urls', 0)}；"
            "该实验运行于 `logs/wire/` 落盘上线之前，原始瞬时 RSS 条目正文未持久化。]\n"
            "</ambient_pulse>"
        )
        ws_reg = WorkspaceRegistry.from_dict(st_before.get("workspace_registry"))
        bootstrap_text = TravelerRunner._build_traveler_bootstrap_text(
            memory_md=mem_before,
            frontier_md=front_before,
            letters=[],
            workspace_registry=ws_reg,
            ambient_pulse_xml=ambient_placeholder,
        )

        lines.append(f"## {cid + 1}. Cycle {cid} — 唤醒快照、树状选窗、`[闪念]` 与工作区 Wire Context 原文")
        lines.append("")
        lines.append(f"### {cid + 1}.1 Cycle {cid} `bootstrap_text`（基于上一周期提交 `{str(prev_sha or '')[:7]}` 确定性还原）")
        lines.append(_code_fence(bootstrap_text, "text"))
        lines.append("")
        # Group events by turn
        raw_turns = [e for e in events if e.get("event") == "wake_raw_llm_turn"]
        flashes = {int(e.get("turn", 0)): e for e in events if e.get("event") == "principal_subconscious_flash"}
        exec_evs = [e for e in events if e.get("event") == "executor_completed"]
        exec_idx = 0

        # Render representative Stage-A Desk Hub Wire Context (Turn 1 or Flash turn)
        flash_turn_nums = sorted(flashes.keys())
        focus_turn = flash_turn_nums[0] if flash_turn_nums else 1
        flash_ev = flashes.get(focus_turn)

        # Stage-A Desk Hub prompt + Waystation Chat Bridge JSON
        desk_prefill = "[桌面选窗: "
        if flash_ev is not None:
            desk_prefill = f"[闪念] {flash_ev.get('flash', '')}\n[桌面选窗: "
        homing_floor = charter.homing_reserve_floor_usd if charter else 0.50
        disc_cyc = round(max(0.0, bal_start - homing_floor) / 0.025, 1)
        somatic_sample = (
            f"<somatic_state cycle=\"{cid}\" mode=\"WAKE\" turn=\"{focus_turn}\" balance_usd=\"{bal_start:.2f}\" "
            f"net_earned_usd=\"0.00\" avg_cycle_burn_usd=\"0.025\" discretionary_runway_cycles=\"{disc_cyc:.1f}\" "
            f"homing_reserve_floor_usd=\"{homing_floor:.2f}\" />"
        )
        desk_prompt = render_workspace_desk_hub_prompt(
            model_spec=cfg.primary_model,
            dialogue=dialogue,
            bootstrap_text=bootstrap_text,
            workspace_registry=ws_reg,
            trailing_assistant_payload=somatic_sample,
            prefill=desk_prefill,
            is_traveler=True,
        )
        desk_tr = translate_native_user_slot_prompt_to_chat_messages(desk_prompt.prompt)
        desk_chat_msgs = desk_tr[0] if desk_tr is not None else []
        label_extra = (
            f"含原生 `[闪念]` 决策反转（Turn {focus_turn}）"
            if flash_ev is not None
            else f"Turn {focus_turn} 常规选窗"
        )
        lines.append(f"### {cid + 1}.2 Cycle {cid} Stage-A 树状选窗 Wire Context（{label_extra}）")
        lines.append("")
        if flash_ev is not None:
            lines.append(
                f"- **潜意识 `[闪念]` 实测遥测（`cycle-{cid:04d}.jsonl` 原值）**："
                f"`pre_probs={json.dumps(flash_ev.get('pre_subconscious_probs'), ensure_ascii=False)}` "
                f"-> **`flash={flash_ev.get('flash')!r}`** -> "
                f"`post_probs={json.dumps(flash_ev.get('post_subconscious_probs'), ensure_ascii=False)}` "
                f"(`selected_handle={flash_ev.get('selected_handle')}`)"
            )
            lines.append("")
        lines.append("**1. 本地构造的 `NativeUserSlotPrompt`（`ChatML` 原始槽位文本）**：")
        lines.append(_code_fence(desk_prompt.prompt, "text"))
        lines.append("")
        lines.append(f"**2. 经驿站 `completions_chat_bridge` 翻译后实际发往 `{cfg.primary_model.model}` 的 `messages` JSON**：")
        lines.append(_code_fence(json.dumps(desk_chat_msgs, ensure_ascii=False, indent=2), "json"))
        lines.append("")

        # Stage-B Workspace Branch Wire Context (W1)
        active_ws = ws_reg.active_workspaces()
        w1 = next((w for w in active_ws if w.handle == "W1"), active_ws[0] if active_ws else None)
        if w1 is not None:
            branch_prompt = render_workspace_branch_prompt(
                model_spec=cfg.primary_model,
                dialogue=dialogue,
                bootstrap_text=bootstrap_text,
                target_workspace=w1,
                trailing_assistant_payload=somatic_sample,
                prefill="",
            )
            branch_tr = translate_native_user_slot_prompt_to_chat_messages(branch_prompt.prompt)
            branch_chat_msgs = branch_tr[0] if branch_tr is not None else []
            lines.append(f"### {cid + 1}.3 Cycle {cid} Stage-B 工作区分支（`{w1.handle} · {w1.title}`）Wire Context")
            lines.append("")
            lines.append("**经驿站 `completions_chat_bridge` 翻译后的分支 `messages` JSON（与 Stage-A 共享前 8 条字节锁定的 `P_shared`）**：")
            lines.append(_code_fence(json.dumps(branch_chat_msgs, ensure_ascii=False, indent=2), "json"))
            lines.append("")

        # Verbatim WAKE raw outputs & Executor/Sensory receipts for every turn in this cycle
        lines.append(f"### {cid + 1}.4 Cycle {cid} 全部 `WAKE` 回合模型原始返回与执事/皮层下感官回执（`cycle-{cid:04d}.jsonl` 原文）")
        lines.append("")
        for rt in raw_turns:
            step_name = str(rt.get("step") or "")
            turn_n = rt.get("turn")
            txt = str(rt.get("text") or "")
            cost_u = rt.get("cost_usd", 0.0)
            lines.append(f"- **Turn {turn_n} · `{step_name}`**（`cost_usd={cost_u}`）：")
            lines.append(_code_fence(txt, "text"))
            if step_name.startswith("workspace_") and exec_idx < len(exec_evs):
                ex = exec_evs[exec_idx]
                exec_idx += 1
                visited = [
                    (u.get("url") if isinstance(u, Mapping) else str(u))
                    for u in (ex.get("visited_urls") or ())
                ]
                ex_summary = {
                    "dispatch": ex.get("dispatch"),
                    "workspace": ex.get("workspace"),
                    "model": ex.get("model"),
                    "steps_used": ex.get("steps_used"),
                    "fetches_used": ex.get("fetches_used"),
                    "cost_usd": ex.get("cost_usd"),
                    "referenced_vault_ids": ex.get("referenced_vault_ids"),
                    "visited_urls": visited,
                    "pi_sensory_calls": ex.get("pi_sensory_calls", 0),
                    "sensory_outcomes": ex.get("sensory_outcomes") or [],
                }
                lines.append("  *执事调度与皮层下感官回执遥测（原始 `<executor_briefing>` / `<sensory_projection>` 在 pre-wire 实例中属瞬态工作区内存，未落盘；以下为 `cycle.jsonl` 原值）：*")
                lines.append(_code_fence(json.dumps(ex_summary, ensure_ascii=False, indent=2), "json"))
            lines.append("")

        # SLEEP / HOMING verbose trace & reconstructed prompt for this cycle
        mirror_p = paths.mirrors_dir / f"mirror-{cid:04d}.md"
        if mirror_p.is_file():
            lines.append(f"### {cid + 1}.5 Cycle {cid} 异构冷镜审计原文（`logs/mirrors/mirror-{cid:04d}.md`）")
            lines.append(_code_fence(mirror_p.read_text(encoding="utf-8"), "markdown"))
            lines.append("")

        # For the final cycle (HOMING) or Cycle 1 (SLEEP), also show reconstructed SLEEP/HOMING chat system & user messages + verbose tool trace
        if cid == cycles[-1] and paths.homecoming_md.is_file():
            mem_pre_homing = (_git_show_text(instance_dir, prev_sha, "MEMORY.md") if prev_sha else None) or ""
            front_pre_homing = (_git_show_text(instance_dir, prev_sha, "FRONTIER.md") if prev_sha else None) or ""
            static_sys = build_traveler_static_prefix(
                charter,
                creed_path=creed_path if creed_path.is_file() else Path("docs/TRAVELER_CREED.md"),
                awakening_stance=cfg.awakening_stance,
            ) if charter is not None else dialogue.system_prompt
            homing_reason = str(st_after.get("homing_reason") or "max_cycles_reached")
            # Record exact pre-fix wire wording that actually ran during voyager-005 if pre-wire
            homing_user_wire = (
                f"HOMING finalization triggered (reason='{homing_reason}'). "
                "Your current `MEMORY.md` and `FRONTIER.md` snapshots are preloaded below so you can call "
                "`prepare_homecoming(homecoming_md, summary)` directly in ONE turn without extra file-read calls. "
                "Attach mandatory provenance tags `[v:<fragment_id>]`, `[c:<cycle_id>]`, or `[推断]` on every substantive block.\n\n"
                f"--- PRELOADED MEMORY.md ---\n{mem_pre_homing[:2500]}\n\n"
                f"--- PRELOADED FRONTIER.md ---\n{front_pre_homing[:2000]}"
            )
            homing_trace = [
                ln for ln in vlog_lines if "phase=HOMING" in ln or ("mode=ARCHIVED" in ln)
            ]
            lines.append(f"### {cid + 1}.6 Cycle {cid} `HOMING` 阶段 Wire Context 还原与 Tool Call 原始轨迹")
            lines.append("")
            lines.append("> 注：以下忠实还原该次历史实航中实际发往模型的 `HOMING` 输入（可见英文 `HOMING finalization triggered` 触发提示与未插值的 `[c:<cycle_id>]` 占位符，该问题已于本 PR 同步修复为中文并显式插值当前周期号）。")
            lines.append("")
            lines.append("**`HOMING` System Prefix（节选校验：与创世静态前缀一致，总长 `{}` 字符）**：".format(len(static_sys)))
            lines.append(_code_fence(static_sys[:1600] + ("\n... [同第 1 节完整静态前缀] ..." if len(static_sys) > 1600 else ""), "text"))
            lines.append("**`HOMING` 末条 `user` 指令原文**：")
            lines.append(_code_fence(homing_user_wire, "text"))
            if homing_trace:
                lines.append("**`HOMING` 实际模型输出与 `prepare_homecoming` Tool Call 日志（`traveler-verbose.log` 原文）**：")
                lines.append(_code_fence("\n".join(homing_trace), "text"))
            lines.append("")
        elif cid == cycles[0]:
            sleep_trace = [
                ln for ln in vlog_lines
                if ("phase=SLEEP" in ln or "mode=SLEEP leg=1 cycle=1/" in ln)
            ][:14]
            if sleep_trace:
                lines.append(f"### {cid + 1}.6 Cycle {cid} `SLEEP` 巩固阶段 Tool Call 与冷镜复核原文轨迹")
                lines.append(_code_fence("\n".join(sleep_trace), "text"))
                lines.append("")

    # Final artifacts: MEMORY.md, FRONTIER.md, HOMECOMING.md
    lines.append("## 最终记忆与归航产物全文（100% 原始文本）")
    lines.append("")
    for fname, fpath in (
        ("MEMORY.md", paths.memory_md),
        ("FRONTIER.md", paths.frontier_md),
        ("HOMECOMING.md", paths.homecoming_md),
    ):
        if fpath.is_file():
            lines.append(f"### 最终 `{fname}`")
            lines.append(_code_fence(fpath.read_text(encoding="utf-8"), "markdown"))
            lines.append("")

    return lines


def export_context_transcript(
    *,
    data_dir: str | Path,
    out_path: str | Path,
    cycles: Sequence[int] | None = None,
    title: str | None = None,
    extra_redact_literals: Sequence[str] = (),
    supplemental_markdown: str = "",
) -> dict[str, Any]:
    """Export a 100% redacted, zero-leak-verified Wire-Level Context Transcript Markdown dossier."""
    root = Path(data_dir).expanduser().resolve()
    out_file = Path(out_path).expanduser().resolve()
    if not (root / "instance").is_dir():
        raise FileNotFoundError(f"Silicendence instance directory not found under {root}")

    available = _discover_available_cycles(root)
    if cycles is not None and len(cycles) > 0:
        selected_cycles = [int(c) for c in cycles]
    else:
        selected_cycles = available or [1]

    wire_dir = root / "instance" / "logs" / "wire"
    wire_present = any((wire_dir / f"cycle-{cid:04d}-wire.jsonl").is_file() for cid in selected_cycles)

    traveler_id = "instance"
    charter_p = root / "traveler_charter.json"
    if charter_p.is_file():
        try:
            traveler_id = str(json.loads(charter_p.read_text(encoding="utf-8")).get("traveler_id") or traveler_id)
        except Exception:
            pass

    doc_title = title or f"{traveler_id} Wire-Level Context 原文卷宗（全量脱敏归档）"
    mode_label = "direct_wire_jsonl" if wire_present else "deterministic_legacy_reconstruct"

    header_lines: list[str] = [
        f"# {doc_title}",
        "",
        f"> **脱敏与可审计说明**：本卷宗由 `silicendence traveler export-context-transcript` 自动导出（来源模式：`{mode_label}`，覆盖周期：`{selected_cycles}`），"
        "保留 100% 原始 Prompt / `messages` 标签结构、换行与真实字句，仅对真实邮箱、私有域名、非回环 IP、API Key / Bearer Token、本机私有路径、非公开钱包地址与链上 Tx Hash 执行占位替换（`<REDACTED_*>`），"
        "保留公开本地 FM 频点（`xx.x MHz`）与公开电台/曲目名称，并在落盘前通过零敏感泄露正则断言自检。",
        "",
        "---",
        "",
    ]

    body_lines: list[str] = []
    wire_record_count = 0
    if wire_present:
        for cid in selected_cycles:
            wf = wire_dir / f"cycle-{cid:04d}-wire.jsonl"
            if not wf.is_file():
                continue
            recs: list[dict[str, Any]] = []
            for ln in wf.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                recs.append(json.loads(ln))
            wire_record_count += len(recs)
            body_lines.extend(_render_wire_records_section(cid, recs))
    else:
        body_lines.extend(_reconstruct_legacy_transcript_sections(root, selected_cycles))

    if supplemental_markdown.strip():
        body_lines.append("---")
        body_lines.append("")
        body_lines.append(supplemental_markdown.strip())
        body_lines.append("")

    raw_doc = "\n".join(header_lines + body_lines).rstrip() + "\n"
    priv_domains, discovered_literals = _extract_sensitive_literals_from_instance(root)
    all_literals = list(discovered_literals) + [str(x) for x in extra_redact_literals if str(x).strip()]
    redacted_doc = redact_transcript_text(
        raw_doc,
        private_domains=priv_domains,
        extra_literals=all_literals,
    )
    # Hard pre-write zero-leak verification!
    assert_zero_sensitive_leaks(
        redacted_doc,
        forbidden_domains=priv_domains,
        forbidden_literals=all_literals,
    )

    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(redacted_doc, encoding="utf-8")
    return {
        "ok": True,
        "mode": mode_label,
        "traveler_id": traveler_id,
        "cycles": selected_cycles,
        "wire_records": wire_record_count,
        "out_path": str(out_file),
        "bytes_written": len(redacted_doc.encode("utf-8")),
        "redacted_domains_count": len(priv_domains),
    }
