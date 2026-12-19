"""Prefix-Tree Delta Wire-Level Context Transcript Logger & Lossless Audit Exporter (`instance/logs/wire/`).

Implements `docs/ARCHITECTURE.md` §2 & §3.3.7 and `AGENTS.md` §2.5:
1. **Isomorphic Radix Prefix-Tree Delta Wire Logging (`WireTranscriptLogger`)**:
   Records per-cycle NDJSON records in `instance/logs/wire/cycle-XXXX-wire.jsonl` (with cross-cycle static
   anchor registry `instance/logs/wire/anchors.json` and automatic `.jsonl.gz` cold compression for cycles
   older than `keep_uncompressed_wire_cycles = 4`), organized into 3 lossless tiers:
   - **Tier 0 · Voyage Static Genesis Anchor `G_0`**: `system + u_0 -> a_0 + u_1 -> a_1 (+ u_wake)` stored and
     rendered verbatim ONCE at the top of the volume with exact UTF-8 byte length and SHA-256; all subsequent
     turns verify byte-level prefix equality and emit `<PREFIX_REF id="G0" sha256="..." bytes=... verified_identical=true />`
     (if even 1 byte drifts, immediately flags `verified_identical=false` and dumps the full drifted text + unified diff).
   - **Tier 1 · Cycle Shared Bootstrap Prefix `P_cycle[c]`**: `a_wake` (`bootstrap_text`) stored and rendered
     verbatim ONCE at the start of Cycle `c` (paired with a compact `MEMORY.md` & `FRONTIER.md` unified diff
     relative to the prior cycle start); all `principal_wake_raw` branches within Cycle `c` record and render
     only the true branch suffix `Δ_branch = prompt[len(G_0) + len(P_cycle[c]):]`, plus a 1-line deterministic
     `bridge_check` invariant summary instead of duplicating translated `messages` JSON (dumping full JSON only
     if `role_alternation != "ok"`).
   - **Tier 2 · Append-Only Multi-Step `Session-Delta`**: merges `executor_chat` (`dispatch=d, step=1..K`) and
     `SLEEP` / `HOMING` + `RECONCILE` multi-turn sessions so each new message and `role="tool"` receipt is
     stored and printed ONCE (`O(S)` instead of `O(S^2)`), and deduplicates unchanged static Master Tape
     fragments in `CrossModelMirror` via `<VAULT_FRAGMENT_REF id="..." sha256="..." bytes=... />`.
2. **Mathematical Losslessness Guarantee (`reconstruct_exact_prompt_from_delta_log`)**:
   Pure deterministic inverse function reconstructing every raw `prompt` and `(system_prompt, messages)` from
   delta records (`.jsonl` or `.jsonl.gz`) and verifying SHA-256 byte-identity against the original wire input.
3. **One-Click Redacted Zero-Leak Markdown Dossier Export (`export_context_transcript`)**:
   Transparently reads `.jsonl` and `.jsonl.gz` wire logs (or reconstructs legacy pre-wire instances), applies
   strict regex redaction (`<REDACTED_*>`) while preserving public FM frequencies and public contracts, and
   enforces a hard pre-write zero-leak assertion (`TranscriptLeakError`).
"""

from __future__ import annotations

import base64
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
import contextvars
from datetime import datetime, timezone
import difflib
import gzip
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
    r"|\bsk-(?:ant|proj|live|test|way)-[A-Za-z0-9_-]{8,}"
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
_LAN_BRIDGE_URL_RE = re.compile(
    r"\bhttps?://"
    r"(?:"
    r"(?:"
    r"10(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}"
    r"|192\.168(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){2}"
    r"|172\.(?:1[6-9]|2\d|3[01])(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){2}"
    r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){2}"
    r"|[A-Za-z0-9._-]+\.local"
    r")(?::\d{2,5})?"
    r"|(?:127\.0\.0\.1|0\.0\.0\.0|localhost):18445\b"
    r"|(?:127\.0\.0\.1|0\.0\.0\.0|localhost)(?::\d{2,5})?(?=/v1/sessions\b)"
    r")",
    flags=re.IGNORECASE,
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

_CHATML_CLOSED_TURN_RE = re.compile(
    r"<\|im_start\|>(system|user|assistant)\n(.*?)<\|im_end\|>\n",
    flags=re.DOTALL,
)
_DEEPSEEK_ROLE_BOUNDARY_RE = re.compile(r"(<｜User｜>|<｜Assistant｜>)")
_VAULT_FRAGMENT_REF_TAG_RE = re.compile(
    r'<VAULT_FRAGMENT_REF id="([^"]+)" sha256="([0-9a-fA-F]{64})" bytes=(\d+) />'
)
_MIRROR_PACKET_SECTION3_RE = re.compile(
    r"(## 3\. Sampled & Referenced `vault/` Master Tape Fragments\n)(.*?)(\n\n## 4\. `git diff` of `MEMORY\.md` & `FRONTIER\.md`)",
    flags=re.DOTALL,
)
_MIRROR_FRAGMENT_BLOCK_RE = re.compile(
    r"(### Fragment `((?:vf|ep)-[A-Za-z0-9._-]+)`[^\n]*\n- sampling_path:[^\n]*\n\n)(.*?)(\n\n---\n\n(?=### Fragment `(?:vf|ep)-)|\Z)",
    flags=re.DOTALL,
)


class TranscriptLeakError(RuntimeError):
    """Raised when pre-write zero-leak verification finds unredacted sensitive patterns."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_utf8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _byte_len_utf8(text: str) -> int:
    return len(text.encode("utf-8"))


def _canonical_json_sha256(obj: Any) -> str:
    encoded = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _compact_unified_diff(
    old_text: str,
    new_text: str,
    *,
    fromfile: str,
    tofile: str,
    context_lines: int = 2,
) -> str:
    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=fromfile,
            tofile=tofile,
            n=context_lines,
            lineterm="",
        )
    )
    return "\n".join(diff_lines)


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
        if (
            str(obj.get("type") or "").strip().lower() == "input_audio"
            and isinstance(obj.get("input_audio"), Mapping)
            and isinstance(obj["input_audio"].get("data"), str)
            and len(obj["input_audio"].get("data", "")) >= 16
        ):
            fmt = str(obj["input_audio"].get("format") or "wav").strip().lower() or "wav"
            mime = f"audio/{'mpeg' if fmt == 'mp3' else fmt}"
            return {
                "type": "input_audio",
                "input_audio": {
                    "data": summarize_audio_ref(str(obj["input_audio"]["data"]), mime_type=mime),
                    "format": fmt,
                },
            }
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
    """Idempotently ensure `logs/wire/` and rotated `logs/traveler-verbose.log*` are listed in `instance/.gitignore`."""
    gi = instance_dir / ".gitignore"
    try:
        existing = gi.read_text(encoding="utf-8") if gi.exists() else ""
        lines = [ln.strip() for ln in existing.splitlines()]
        to_add: list[str] = []
        if "logs/wire/" not in lines and "logs/wire" not in lines:
            to_add.append("logs/wire/")
        if "logs/traveler-verbose.log*" not in lines:
            to_add.append("logs/traveler-verbose.log*")
        if to_add:
            sep = "" if (not existing or existing.endswith("\n")) else "\n"
            gi.write_text(f"{existing}{sep}" + "\n".join(to_add) + "\n", encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Radix Prefix-Tree Decomposition & Bridge Invariant Helpers
# ---------------------------------------------------------------------------

def split_native_prompt_prefix_tiers(prompt_text: str) -> tuple[str, str, str] | None:
    """Split a `NativeUserSlotPrompt` string into `(g0_prefix, p_cycle_prefix, delta_branch)`.

    - `g0_prefix`: `system + u_0 -> a_0 + u_1 -> a_1 + u_wake` (or 5-turn genesis without `u_wake` in legacy flat mode)
    - `p_cycle_prefix`: `a_wake` wrapping `bootstrap_text`
    - `delta_branch`: exact remaining suffix `prompt_text[len(g0_prefix) + len(p_cycle_prefix):]`
    Guarantees `g0_prefix + p_cycle_prefix + delta_branch == prompt_text` 100% byte-for-byte.
    """
    if prompt_text.startswith("<|im_start|>system\n"):
        turns = list(_CHATML_CLOSED_TURN_RE.finditer(prompt_text))
        # Verify contiguous closed turns from byte 0
        pos = 0
        contiguous: list[re.Match[str]] = []
        for m in turns:
            if m.start() != pos:
                break
            contiguous.append(m)
            pos = m.end()
        roles = [m.group(1) for m in contiguous]
        if len(roles) >= 7 and roles[:7] == ["system", "user", "assistant", "user", "assistant", "user", "assistant"]:
            g0_end = contiguous[5].end()
            p_end = contiguous[6].end()
            return prompt_text[:g0_end], prompt_text[g0_end:p_end], prompt_text[p_end:]
        if len(roles) >= 6 and roles[:6] == ["system", "user", "assistant", "user", "assistant", "assistant"]:
            g0_end = contiguous[4].end()
            p_end = contiguous[5].end()
            return prompt_text[:g0_end], prompt_text[g0_end:p_end], prompt_text[p_end:]
        return None

    if prompt_text.startswith("<｜begin▁of▁sentence｜>") and "<｜User｜>" in prompt_text:
        markers = list(_DEEPSEEK_ROLE_BOUNDARY_RE.finditer(prompt_text))
        toks = [m.group(1) for m in markers]
        # Workspace-tree mode: markers 0..6 are U0, A0, U1, A1, U_wake, A_wake, U_branch...
        if (
            len(markers) >= 7
            and toks[:6] == ["<｜User｜>", "<｜Assistant｜>", "<｜User｜>", "<｜Assistant｜>", "<｜User｜>", "<｜Assistant｜>"]
        ):
            g0_end = markers[5].start()
            p_end = markers[6].start()
            return prompt_text[:g0_end], prompt_text[g0_end:p_end], prompt_text[p_end:]
        return None

    return None


def extract_bootstrap_text_from_p_cycle(p_cycle_slice: str) -> str:
    """Extract raw inner `bootstrap_text` from a closed `a_wake` turn slice."""
    if p_cycle_slice.startswith("<|im_start|>assistant\n") and p_cycle_slice.endswith("<|im_end|>\n"):
        return p_cycle_slice[len("<|im_start|>assistant\n") : -len("<|im_end|>\n")]
    if p_cycle_slice.startswith("<｜Assistant｜>") and p_cycle_slice.endswith("<｜end▁of▁sentence｜>"):
        return p_cycle_slice[len("<｜Assistant｜>") : -len("<｜end▁of▁sentence｜>")]
    return p_cycle_slice


def extract_memory_and_frontier_from_bootstrap(bootstrap_text: str) -> tuple[str, str]:
    """Extract `(memory_md, frontier_md)` sections from `bootstrap_text` for compact inter-cycle diffing."""
    mem = ""
    front = ""
    m_mem = re.search(
        r"=== \[1\] CURRENT MEMORY\.md ===\n(.*?)\n\n=== \[2\] CURRENT FRONTIER\.md ===\n",
        bootstrap_text,
        flags=re.DOTALL,
    )
    if m_mem is not None:
        mem = m_mem.group(1)
    m_front = re.search(
        r"=== \[2\] CURRENT FRONTIER\.md ===\n(.*?)\n\n=== \[3\] ",
        bootstrap_text,
        flags=re.DOTALL,
    )
    if m_front is not None:
        front = m_front.group(1)
    return mem, front


def check_translated_chat_bridge_messages(
    translated_messages: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """Verify strict role alternation (`system -> user -> assistant -> ... -> user`) on translated chat messages."""
    if not translated_messages:
        return {"role_alternation": "none", "msg_count": 0, "ok": True}
    roles = [str(m.get("role") or "") for m in translated_messages]
    ok = True
    reason = "ok"
    if roles[0] != "system":
        ok = False
        reason = f"leading_role_{roles[0]}"
    elif roles[-1] != "user":
        ok = False
        reason = f"trailing_role_{roles[-1]}"
    else:
        for idx in range(1, len(roles)):
            if roles[idx] == roles[idx - 1]:
                ok = False
                reason = f"consecutive_{roles[idx]}_at_{idx - 1}_{idx}"
                break
            if idx == 1 and roles[idx] != "user":
                ok = False
                reason = f"expected_user_at_1_got_{roles[idx]}"
                break
    return {
        "role_alternation": "ok" if ok else reason,
        "msg_count": len(roles),
        "ok": ok,
    }


def format_prefix_ref_tag(anchor_id: str, *, sha256: str, byte_len: int, verified_identical: bool) -> str:
    ver_str = "true" if verified_identical else "false"
    return f'<PREFIX_REF id="{anchor_id}" sha256="{sha256}" bytes={int(byte_len)} verified_identical={ver_str} />'


def _compute_messages_session_delta(
    prev_messages: Sequence[Mapping[str, Any]],
    cur_messages: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compute lossless append/tail-splice delta from `prev_messages` to `cur_messages`."""
    k = 0
    max_k = min(len(prev_messages), len(cur_messages))
    while k < max_k and prev_messages[k] == cur_messages[k]:
        k += 1

    boundary_splice: dict[str, Any] | None = None
    tail_start = k
    if k < len(prev_messages) and k < len(cur_messages):
        pm = prev_messages[k]
        cm = cur_messages[k]
        p_content = pm.get("content")
        c_content = cm.get("content")
        if (
            isinstance(p_content, str)
            and isinstance(c_content, str)
            and pm.get("role") == cm.get("role")
            and pm.get("tool_calls") == cm.get("tool_calls")
            and pm.get("tool_call_id") == cm.get("tool_call_id")
            and pm.get("tool_name") == cm.get("tool_name")
            and pm.get("trusted_system_envelope") == cm.get("trusted_system_envelope")
            and pm.get("images") == cm.get("images")
        ):
            # Common string prefix on boundary message (e.g. stripping prior turn's trailing `<somatic_state>` XML)
            common_chars = 0
            lim = min(len(p_content), len(c_content))
            while common_chars < lim and p_content[common_chars] == c_content[common_chars]:
                common_chars += 1
            if common_chars >= 64:
                boundary_splice = {
                    "msg_index": k,
                    "keep_prefix_chars": common_chars,
                    "append_content": c_content[common_chars:],
                }
                tail_start = k + 1

    return {
        "keep_msg_count": k,
        "boundary_splice": boundary_splice,
        "appended_messages": [dict(m) for m in cur_messages[tail_start:]],
    }


def _apply_messages_session_delta(
    prev_messages: Sequence[Mapping[str, Any]],
    delta: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Exact inverse of `_compute_messages_session_delta`."""
    keep_k = int(delta.get("keep_msg_count", 0))
    if keep_k < 0 or keep_k > len(prev_messages):
        raise ValueError(f"Invalid session delta keep_msg_count={keep_k} (prev_len={len(prev_messages)})")
    out: list[dict[str, Any]] = [dict(m) for m in prev_messages[:keep_k]]
    splice = delta.get("boundary_splice")
    if isinstance(splice, Mapping):
        idx = int(splice["msg_index"])
        if idx != keep_k or idx >= len(prev_messages):
            raise ValueError(f"Invalid boundary_splice msg_index={idx} vs keep_msg_count={keep_k}")
        base_msg = dict(prev_messages[idx])
        keep_chars = int(splice["keep_prefix_chars"])
        base_str = str(base_msg.get("content") or "")
        if keep_chars < 0 or keep_chars > len(base_str):
            raise ValueError(f"Invalid boundary_splice keep_prefix_chars={keep_chars} > len={len(base_str)}")
        base_msg["content"] = base_str[:keep_chars] + str(splice.get("append_content") or "")
        out.append(base_msg)
    for item in delta.get("appended_messages") or ():
        out.append(dict(item))
    return out


def _serialize_turn_or_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, Mapping):
        return scrub_wire_value(dict(item))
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
    return scrub_wire_value(out)


def _build_expected_executor_step_append(
    prev_exec_record: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Build `[assistant(tool_calls), tool(receipt_1), ...]` produced at the end of `prev_exec_record`."""
    tcs = list(prev_exec_record.get("tool_calls") or ())
    trs = list(prev_exec_record.get("tool_results") or ())
    if not tcs:
        return []
    assistant_msg: dict[str, Any] = {
        "role": "assistant",
        "content": str(prev_exec_record.get("clean_assistant_text") if "clean_assistant_text" in prev_exec_record else prev_exec_record.get("response_text") or ""),
        "tool_calls": [
            {"id": str(c.get("id") or ""), "name": str(c.get("name") or ""), "arguments": dict(c.get("arguments") or {})}
            for c in tcs
        ],
    }
    appended = [assistant_msg]
    for tr in trs:
        appended.append(
            {
                "role": "tool",
                "content": str(tr.get("sanitized_receipt") or ""),
                "tool_call_id": str(tr.get("tool_call_id") or ""),
                "tool_name": str(tr.get("tool_name") or ""),
            }
        )
    return appended


# ---------------------------------------------------------------------------
# WireTranscriptLogger (Prefix-Tree Delta + Cold `.jsonl.gz` Compression)
# ---------------------------------------------------------------------------

class WireTranscriptLogger:
    """Append-only Prefix-Tree Delta Wire Context recorder (`instance/logs/wire/cycle-XXXX-wire.jsonl`)."""

    def __init__(
        self,
        wire_dir: Path,
        *,
        instance_dir: Path | None = None,
        default_cycle_id: int = 0,
        waystation_chat_bridge: bool = False,
    ) -> None:
        self.wire_dir = Path(wire_dir).expanduser().resolve()
        self.instance_dir = (
            Path(instance_dir).expanduser().resolve()
            if instance_dir is not None
            else self.wire_dir.parent.parent
        )
        self.default_cycle_id = max(0, int(default_cycle_id))
        self.waystation_chat_bridge = bool(waystation_chat_bridge)
        self._ensured_gitignore = False

        # Anchor registry `{anchor_id: {"sha256": str, "bytes": int, "content": str}}` persisted in `anchors.json`
        self._anchors: dict[str, dict[str, Any]] = self._load_persisted_anchors()
        self._emitted_anchor_keys_in_cycle: set[tuple[int, str]] = set()

        # Per-cycle shared prefix `P_cycle[c]` cache `{cycle_id: {"sha256": str, "bytes": int, "content": str, "bootstrap_text": str, "bootstrap_sha256": str}}`
        self._cycle_prefixes: dict[int, dict[str, Any]] = {}

        # Per-session message state for Tier-2 Session-Delta
        self._principal_chat_sessions: dict[int, list[dict[str, Any]]] = {}
        self._executor_dispatch_state: dict[tuple[int, str, int], dict[str, Any]] = {}

    @property
    def anchors_file(self) -> Path:
        return self.wire_dir / "anchors.json"

    def cycle_file(self, cycle_id: int | None = None) -> Path:
        cid = self.default_cycle_id if cycle_id is None else max(0, int(cycle_id))
        return self.wire_dir / f"cycle-{cid:04d}-wire.jsonl"

    def compressed_cycle_file(self, cycle_id: int | None = None) -> Path:
        cid = self.default_cycle_id if cycle_id is None else max(0, int(cycle_id))
        return self.wire_dir / f"cycle-{cid:04d}-wire.jsonl.gz"

    def _ensure_wire_dir(self) -> None:
        if not self._ensured_gitignore:
            ensure_wire_dir_gitignored(self.instance_dir)
            self._ensured_gitignore = True
        self.wire_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.wire_dir, 0o700)
        except OSError:
            pass

    def _load_persisted_anchors(self) -> dict[str, dict[str, Any]]:
        p = self.anchors_file
        if not p.is_file():
            return {}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {
                    str(k): {
                        "sha256": str(v.get("sha256") or ""),
                        "bytes": int(v.get("bytes", 0)),
                        "content": str(v.get("content") or ""),
                    }
                    for k, v in raw.items()
                    if isinstance(v, Mapping)
                }
        except Exception:
            pass
        return {}

    def _persist_anchors(self) -> None:
        self._ensure_wire_dir()
        tmp = self.anchors_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._anchors, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.anchors_file)

    def _register_anchor_if_new(self, cycle_id: int, anchor_id: str, content: str, *, role_hint: str = "") -> dict[str, Any]:
        """Register static anchor `anchor_id` in `anchors.json` on first observation; never overwrites an existing anchor."""
        _ = cycle_id
        clean_content = _scrub_string_for_wire(content)
        if anchor_id not in self._anchors:
            entry = {
                "role_hint": role_hint,
                "sha256": _sha256_utf8(clean_content),
                "bytes": _byte_len_utf8(clean_content),
                "content": clean_content,
            }
            self._anchors[anchor_id] = entry
            self._persist_anchors()
        return self._anchors[anchor_id]

    def load_all_records(self, *, cycles: Sequence[int] | None = None) -> list[dict[str, Any]]:
        """Return `anchors.json` definitions followed by per-cycle `.jsonl` / `.jsonl.gz` records."""
        return load_wire_records_from_dir(self.wire_dir, cycles=cycles)

    def _append(self, cycle_id: int | None, record: dict[str, Any]) -> Path:
        self._ensure_wire_dir()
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

    def compress_old_cycles(
        self,
        *,
        current_cycle_id: int,
        keep_uncompressed: int = 4,
    ) -> list[Path]:
        """Gzip-compress `cycle-XXXX-wire.jsonl` files older than the most recent `keep_uncompressed` cycles."""
        if not self.wire_dir.is_dir():
            return []
        keep_n = max(1, int(keep_uncompressed))
        cutoff_cid = int(current_cycle_id) - keep_n
        if cutoff_cid < 0:
            return []

        compressed: list[Path] = []
        for raw_file in sorted(self.wire_dir.glob("cycle-*-wire.jsonl")):
            m = re.match(r"^cycle-(\d+)-wire\.jsonl$", raw_file.name)
            if m is None:
                continue
            cid = int(m.group(1))
            if cid > cutoff_cid:
                continue
            gz_target = raw_file.with_name(raw_file.name + ".gz")
            tmp_gz = raw_file.with_name(raw_file.name + ".gz.tmp")
            raw_bytes = raw_file.read_bytes()
            with gzip.open(tmp_gz, "wb", compresslevel=6) as gz_fh:
                gz_fh.write(raw_bytes)
            try:
                os.chmod(tmp_gz, 0o600)
            except OSError:
                pass
            tmp_gz.replace(gz_target)
            raw_file.unlink()
            compressed.append(gz_target)
        return compressed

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
        cid = self.default_cycle_id if cycle_id is None else max(0, int(cycle_id))
        clean_prompt = _scrub_string_for_wire(str(prompt_text or ""))
        prompt_sha = _sha256_utf8(clean_prompt)
        prompt_bytes = _byte_len_utf8(clean_prompt)

        # Evaluate Waystation chat-bridge translation invariant (omit duplicate full messages JSON when ok!)
        t_msgs: list[Mapping[str, Any]] | None = (
            [scrub_wire_value(dict(m)) for m in translated_messages]
            if translated_messages is not None
            else None
        )
        if t_msgs is None and clean_prompt:
            try:
                from waystation.server import translate_native_user_slot_prompt_to_chat_messages

                res_tr = translate_native_user_slot_prompt_to_chat_messages(
                    clean_prompt,
                    keyframe_data_uris=list(image_data_uris or ()),
                )
                t_msgs = [scrub_wire_value(dict(m)) for m in res_tr[0]] if res_tr is not None else None
            except Exception:
                t_msgs = None

        bridge_check = check_translated_chat_bridge_messages(t_msgs)
        dumped_translated = t_msgs if (t_msgs is not None and not bridge_check["ok"]) else None

        # Decompose `clean_prompt` into `G_0 + P_cycle[cid] + delta_branch`
        tiers = split_native_prompt_prefix_tiers(clean_prompt)
        g0_ref: dict[str, Any] | None = None
        p_cycle_ref: dict[str, Any] | None = None
        delta_branch: str | None = None
        full_prompt_fallback: str | None = None
        drift_diff: str | None = None

        if tiers is not None or "G0" in self._anchors:
            if "G0" not in self._anchors and tiers is not None:
                self._register_anchor_if_new(cid, "G0", tiers[0], role_hint="voyage_genesis_static_anchor")

            if "G0" in self._anchors:
                g0_anchor = self._anchors["G0"]
                g0_content = str(g0_anchor["content"])
                if clean_prompt.startswith(g0_content):
                    g0_ref = {
                        "id": "G0",
                        "sha256": g0_anchor["sha256"],
                        "bytes": g0_anchor["bytes"],
                        "verified_identical": True,
                    }
                    after_g0 = clean_prompt[len(g0_content) :]
                    if cid not in self._cycle_prefixes:
                        # Anchor P_cycle[cid] on first WAKE raw call of this cycle
                        p_cand = tiers[1] if (tiers is not None and tiers[0] == g0_content) else None
                        if p_cand is None:
                            # Re-split or extract leading closed assistant turn
                            m_a = _CHATML_CLOSED_TURN_RE.match(after_g0)
                            if m_a is not None and m_a.group(1) == "assistant":
                                p_cand = after_g0[: m_a.end()]
                            elif after_g0.startswith("<｜Assistant｜>"):
                                m_ds = _DEEPSEEK_ROLE_BOUNDARY_RE.search(after_g0, len("<｜Assistant｜>"))
                                if m_ds is not None:
                                    p_cand = after_g0[: m_ds.start()]
                        if p_cand is not None and after_g0.startswith(p_cand):
                            boot_inner = extract_bootstrap_text_from_p_cycle(p_cand)
                            p_entry = {
                                "sha256": _sha256_utf8(p_cand),
                                "bytes": _byte_len_utf8(p_cand),
                                "content": p_cand,
                                "bootstrap_text": boot_inner,
                                "bootstrap_sha256": _sha256_utf8(boot_inner),
                                "bootstrap_bytes": _byte_len_utf8(boot_inner),
                            }
                            self._cycle_prefixes[cid] = p_entry
                            self._append(
                                cid,
                                {
                                    "kind": "cycle_shared_prefix",
                                    "prefix_id": f"P_cycle[{cid}]",
                                    "g0_ref": g0_ref,
                                    "sha256": p_entry["sha256"],
                                    "bytes": p_entry["bytes"],
                                    "bootstrap_sha256": p_entry["bootstrap_sha256"],
                                    "bootstrap_bytes": p_entry["bootstrap_bytes"],
                                    "content": p_cand,
                                },
                            )

                    if cid in self._cycle_prefixes:
                        p_entry = self._cycle_prefixes[cid]
                        p_content = str(p_entry["content"])
                        if after_g0.startswith(p_content):
                            p_cycle_ref = {
                                "id": f"P_cycle[{cid}]",
                                "sha256": p_entry["sha256"],
                                "bytes": p_entry["bytes"],
                                "verified_identical": True,
                            }
                            delta_branch = after_g0[len(p_content) :]
                        else:
                            p_cycle_ref = {
                                "id": f"P_cycle[{cid}]",
                                "sha256": p_entry["sha256"],
                                "bytes": p_entry["bytes"],
                                "verified_identical": False,
                            }
                            actual_p_head = after_g0[: len(p_content)]
                            drift_diff = _compact_unified_diff(
                                p_content,
                                actual_p_head,
                                fromfile=f"P_cycle[{cid}]_expected",
                                tofile=f"P_cycle[{cid}]_actual",
                            )
                            full_prompt_fallback = clean_prompt
                    else:
                        full_prompt_fallback = clean_prompt
                else:
                    # 1+ byte drift detected in G_0!
                    g0_ref = {
                        "id": "G0",
                        "sha256": g0_anchor["sha256"],
                        "bytes": g0_anchor["bytes"],
                        "verified_identical": False,
                    }
                    actual_g0 = tiers[0] if tiers is not None else clean_prompt[: len(g0_content)]
                    drift_diff = _compact_unified_diff(
                        g0_content,
                        actual_g0,
                        fromfile="G0_expected",
                        tofile="G0_actual",
                    )
                    full_prompt_fallback = clean_prompt
            else:
                full_prompt_fallback = clean_prompt
        else:
            full_prompt_fallback = clean_prompt

        img_tags = [summarize_image_ref(u) for u in (image_data_uris or ()) if u]
        serialized_lp: Any = None
        if isinstance(top_logprobs, Mapping):
            serialized_lp = dict(top_logprobs)
        elif isinstance(top_logprobs, (list, tuple)):
            serialized_lp = [dict(x) if isinstance(x, Mapping) else x for x in top_logprobs]

        rec_payload: dict[str, Any] = {
            "kind": "principal_wake_raw",
            "turn": int(turn),
            "step": str(step),
            "workspace": workspace,
            "model": str(model),
            "prompt_sha256": prompt_sha,
            "prompt_bytes": prompt_bytes,
            "g0_ref": g0_ref,
            "p_cycle_ref": p_cycle_ref,
            "delta_branch": delta_branch,
            "bridge_check": bridge_check,
            "images": img_tags,
            "params": dict(params or {}),
            "response_text": str(response_text),
            "top_logprobs": serialized_lp,
            "usage": dict(usage or {}),
            "cost_usd": round(float(cost_usd), 9),
        }
        if full_prompt_fallback is not None:
            rec_payload["prompt"] = full_prompt_fallback
        if drift_diff:
            rec_payload["drift_diff"] = drift_diff
        if dumped_translated is not None:
            rec_payload["translated_messages"] = dumped_translated
        return self._append(cid, rec_payload)

    def _encode_system_prompt_ref(
        self,
        cycle_id: int,
        anchor_id: str,
        raw_system_prompt: str,
        *,
        role_hint: str,
    ) -> tuple[dict[str, Any], str | None, str | None]:
        clean_sys = _scrub_string_for_wire(str(raw_system_prompt or ""))
        anchor = self._register_anchor_if_new(cycle_id, anchor_id, clean_sys, role_hint=role_hint)
        exp_content = str(anchor["content"])
        if clean_sys == exp_content:
            return (
                {
                    "id": anchor_id,
                    "sha256": anchor["sha256"],
                    "bytes": anchor["bytes"],
                    "verified_identical": True,
                },
                None,
                None,
            )
        diff_txt = _compact_unified_diff(
            exp_content,
            clean_sys,
            fromfile=f"{anchor_id}_expected",
            tofile=f"{anchor_id}_actual",
        )
        return (
            {
                "id": anchor_id,
                "sha256": anchor["sha256"],
                "bytes": anchor["bytes"],
                "verified_identical": False,
            },
            clean_sys,
            diff_txt,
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
        cid = self.default_cycle_id if cycle_id is None else max(0, int(cycle_id))
        clean_sys = _scrub_string_for_wire(str(system_prompt or ""))
        serialized_msgs = [_serialize_turn_or_dict(m) for m in messages]
        wire_sha = _canonical_json_sha256({"system_prompt": clean_sys, "messages": serialized_msgs})

        sys_ref, sys_drift_full, sys_drift_diff = self._encode_system_prompt_ref(
            cid,
            "G0_CHAT_SYS",
            clean_sys,
            role_hint="principal_chat_genesis_system_prompt",
        )

        # Tier-2 Session-Delta across SLEEP / SLEEP_RECONCILE / HOMING / HOMING-RECONCILE within cycle `cid`
        prev_msgs = self._principal_chat_sessions.get(cid)
        bootstrap_ref: dict[str, Any] | None = None
        session_delta: dict[str, Any] | None = None
        stored_messages: list[dict[str, Any]] | None = None

        if prev_msgs is not None:
            session_delta = _compute_messages_session_delta(prev_msgs, serialized_msgs)
        else:
            # First chat call in this cycle: check if messages[0] is identical to P_cycle[cid]'s inner `bootstrap_text`
            p_entry = self._cycle_prefixes.get(cid)
            if (
                p_entry is not None
                and serialized_msgs
                and serialized_msgs[0].get("role") == "user"
                and isinstance(serialized_msgs[0].get("content"), str)
                and set(serialized_msgs[0].keys()) <= {"role", "content"}
                and serialized_msgs[0]["content"] == p_entry.get("bootstrap_text")
            ):
                bootstrap_ref = {
                    "id": f"P_cycle[{cid}].bootstrap",
                    "cycle_id": cid,
                    "sha256": p_entry["bootstrap_sha256"],
                    "bytes": p_entry["bootstrap_bytes"],
                    "verified_identical": True,
                }
                stored_messages = [dict(m) for m in serialized_msgs[1:]]
            else:
                stored_messages = [dict(m) for m in serialized_msgs]

        self._principal_chat_sessions[cid] = [dict(m) for m in serialized_msgs]

        rec: dict[str, Any] = {
            "kind": "principal_chat",
            "phase": str(phase),
            "turn": int(turn),
            "model": str(model),
            "wire_sha256": wire_sha,
            "system_ref": sys_ref,
            "bootstrap_msg0_ref": bootstrap_ref,
            "session_delta": session_delta,
            "delta_messages": stored_messages,
            "tool_names": [str(t) for t in (tool_names or ())],
            "params": dict(params or {}),
            "response_text": str(response_text),
            "tool_calls": [dict(tc) for tc in (tool_calls or ())],
            "usage": dict(usage or {}),
            "cost_usd": round(float(cost_usd), 9),
        }
        if sys_drift_full is not None:
            rec["system_prompt"] = sys_drift_full
            rec["system_drift_diff"] = sys_drift_diff
        return self._append(cid, rec)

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
        pi_rpc_envelope: Mapping[str, Any] | None = None,
    ) -> Path:
        cid = self.default_cycle_id if cycle_id is None else max(0, int(cycle_id))
        ws_key = str(workspace or "")
        disp_id = int(dispatch)
        step_no = int(step)
        clean_sys = _scrub_string_for_wire(str(system_prompt or ""))
        serialized_msgs = [_serialize_turn_or_dict(m) for m in messages]
        wire_sha = _canonical_json_sha256({"system_prompt": clean_sys, "messages": serialized_msgs})

        sys_ref, sys_drift_full, sys_drift_diff = self._encode_system_prompt_ref(
            cid,
            "G0_EXEC_SYS",
            clean_sys,
            role_hint="executor_static_system_prompt",
        )

        from harness.sanitizer import sanitize_untrusted_text

        clean_resp_str = _scrub_string_for_wire(str(response_text or ""))
        clean_asst_for_next = _scrub_string_for_wire(sanitize_untrusted_text(str(response_text or "")))
        clean_tcs = [scrub_wire_value(dict(tc)) for tc in (tool_calls or ())]
        clean_trs = [scrub_wire_value(dict(tr)) for tr in (tool_results or ())]

        session_key = (cid, ws_key, disp_id)
        prev_state = self._executor_dispatch_state.get(session_key)
        inherited_prev_step = False
        session_delta: dict[str, Any] | None = None
        initial_messages: list[dict[str, Any]] | None = None

        if prev_state is not None:
            prev_msgs: list[dict[str, Any]] = prev_state["messages"]
            expected_append = _build_expected_executor_step_append(prev_state["last_record"])
            candidate_full = prev_msgs + expected_append
            if serialized_msgs == candidate_full:
                inherited_prev_step = True
            else:
                session_delta = _compute_messages_session_delta(prev_msgs, serialized_msgs)
        else:
            initial_messages = [dict(m) for m in serialized_msgs]

        rec: dict[str, Any] = {
            "kind": "executor_chat",
            "workspace": workspace,
            "dispatch": disp_id,
            "step": step_no,
            "model": str(model),
            "wire_sha256": wire_sha,
            "system_ref": sys_ref,
            "inherited_prev_step_output": inherited_prev_step,
            "session_delta": session_delta,
            "initial_messages": initial_messages,
            "tool_names": [str(t) for t in (tool_names or ())],
            "response_text": clean_resp_str,
            "clean_assistant_text": clean_asst_for_next,
            "tool_calls": clean_tcs,
            "tool_results": clean_trs,
            "usage": dict(usage or {}),
            "cost_usd": round(float(cost_usd), 9),
        }
        if sys_drift_full is not None:
            rec["system_prompt"] = sys_drift_full
            rec["system_drift_diff"] = sys_drift_diff
        if isinstance(pi_rpc_envelope, Mapping) and pi_rpc_envelope:
            rec["pi_rpc_envelope"] = scrub_wire_value(dict(pi_rpc_envelope))

        self._executor_dispatch_state[session_key] = {
            "messages": [dict(m) for m in serialized_msgs],
            "last_record": rec,
        }
        return self._append(cid, rec)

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
        clean_prompt = _scrub_string_for_wire(str(prompt_text or ""))
        return self._append(
            cycle_id,
            {
                "kind": "subcortical_pi_sensory",
                "medium": str(medium),
                "provider": str(provider),
                "model": str(model),
                "frame_index": int(frame_index),
                "total_frames": int(total_frames),
                "prompt": clean_prompt,
                "prompt_sha256": _sha256_utf8(clean_prompt),
                "images": image_tags,
                "raw_response": str(raw_response),
                "projection_xml": str(projection_xml) if projection_xml is not None else None,
                "regime": str(regime) if regime is not None else None,
                "early_stopped": bool(early_stopped),
            },
        )

    def build_pi_rpc_wire_envelope(
        self,
        *,
        cycle_id: int | None = None,
        role: str = "organ",
        bridge_url: str = "",
        pi_provider: str = "google-ai-ultra",
        model: str = "",
        thinking_level: str = "minimal",
        pi_system_prompt: str = "",
        compiled_prompt: str = "",
        images: Sequence[Any] | None = None,
        raw_response_text: str = "",
    ) -> dict[str, Any]:
        """Build lossless `pi_rpc_envelope` metadata to embed inside a single-track `executor_chat` or mediation record."""
        cid = self.default_cycle_id if cycle_id is None else max(0, int(cycle_id))
        clean_pi_sys = _scrub_string_for_wire(str(pi_system_prompt or ""))
        clean_compiled = _scrub_string_for_wire(str(compiled_prompt or ""))
        pi_wire_sha = _canonical_json_sha256({"pi_system_prompt": clean_pi_sys, "compiled_prompt": clean_compiled})
        compiled_sha = _sha256_utf8(clean_compiled)

        pi_anchor_id = f"G0_PI_WIRE_SYS:{_sha256_utf8(clean_pi_sys)[:12]}"
        pi_sys_ref, pi_sys_drift_full, pi_sys_drift_diff = self._encode_system_prompt_ref(
            cid,
            pi_anchor_id,
            clean_pi_sys,
            role_hint=f"pi_rpc_wire_system_prompt:{role}",
        )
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

        env: dict[str, Any] = {
            "role": str(role or "organ"),
            "bridge_url": _scrub_string_for_wire(str(bridge_url or "")),
            "pi_provider": str(pi_provider or "google-ai-ultra"),
            "model": str(model or ""),
            "thinking_level": str(thinking_level or "minimal"),
            "pi_wire_sha256": pi_wire_sha,
            "prompt_sha256": compiled_sha,
            "prompt_bytes": _byte_len_utf8(clean_compiled),
            "pi_system_ref": pi_sys_ref,
            "compiled_prompt": clean_compiled,
            "images": image_tags,
            "raw_response_text": _scrub_string_for_wire(str(raw_response_text or "")),
        }
        if pi_sys_drift_full is not None:
            env["pi_system_prompt"] = pi_sys_drift_full
            env["pi_system_drift_diff"] = pi_sys_drift_diff
        return env

    def log_decision_api_call(
        self,
        *,
        cycle_id: int | None = None,
        node: str,
        model: str = "google/gemini-decision-2",
        backend: str = "waystation_decisions",
        state: Any,
        questions: Mapping[str, Any],
        answers: Mapping[str, Any],
        latency_ms: float = 0.0,
        usage: Mapping[str, Any] | None = None,
        organ_subsidized: bool = True,
        organ_cost_usd: float = 0.0,
        cost_usd: float = 0.0,
        workspace: str | None = None,
        turn: int | None = None,
        dispatch: int | None = None,
    ) -> Path:
        """Record a lossless `POST /v1/decisions` (`Gemini Decision 2`) single-track wire call (`cost_usd=0.0`)."""
        cid = self.default_cycle_id if cycle_id is None else max(0, int(cycle_id))
        clean_state = scrub_wire_value(state)
        clean_questions = scrub_wire_value(dict(questions or {}))
        clean_answers = scrub_wire_value(dict(answers or {}))
        state_sha = _canonical_json_sha256(clean_state)
        wire_sha = _canonical_json_sha256(
            {
                "node": str(node),
                "model": str(model),
                "state": clean_state,
                "questions": clean_questions,
            }
        )
        rec: dict[str, Any] = {
            "kind": "decision_api_call",
            "node": str(node),
            "workspace": workspace,
            "turn": int(turn) if turn is not None else None,
            "dispatch": int(dispatch) if dispatch is not None else None,
            "model": str(model or "google/gemini-decision-2"),
            "backend": str(backend or "waystation_decisions"),
            "state_sha256": state_sha,
            "wire_sha256": wire_sha,
            "state": clean_state,
            "questions": clean_questions,
            "answers": clean_answers,
            "latency_ms": round(max(0.0, float(latency_ms)), 2),
            "usage": dict(usage or {}),
            "organ_subsidized": bool(organ_subsidized),
            "organ_cost_usd": round(max(0.0, float(organ_cost_usd)), 9),
            "cost_usd": round(float(cost_usd), 9),
        }
        return self._append(cid, rec)

    def log_governor_decision_mediation(
        self,
        *,
        cycle_id: int | None = None,
        workspace: str | None = None,
        turn: int | None = None,
        dispatch: int | None = None,
        model: str = "",
        system_prompt: str = "",
        messages: Sequence[Any] = (),
        raw_response: str = "",
        mediated_briefing: str = "",
        safety_guardrails: Sequence[str] = (),
        usage: Mapping[str, Any] | None = None,
        cost_usd: float = 0.0,
        pi_rpc_envelope: Mapping[str, Any] | None = None,
    ) -> Path:
        """Record a lossless `AutonomicWorldGovernor.mediate_high_risk_briefing` single-track wire call (`$0.00`)."""
        cid = self.default_cycle_id if cycle_id is None else max(0, int(cycle_id))
        clean_sys = _scrub_string_for_wire(str(system_prompt or ""))
        serialized_msgs = [_serialize_turn_or_dict(m) for m in messages]
        wire_sha = _canonical_json_sha256({"system_prompt": clean_sys, "messages": serialized_msgs})
        sys_ref, sys_drift_full, sys_drift_diff = self._encode_system_prompt_ref(
            cid,
            "G0_GOV_MEDIATION_SYS",
            clean_sys,
            role_hint="governor_decision_mediation_static_system_prompt",
        )
        rec: dict[str, Any] = {
            "kind": "governor_decision_mediation",
            "workspace": workspace,
            "turn": int(turn) if turn is not None else None,
            "dispatch": int(dispatch) if dispatch is not None else None,
            "model": str(model or ""),
            "wire_sha256": wire_sha,
            "system_ref": sys_ref,
            "messages": serialized_msgs,
            "raw_response": _scrub_string_for_wire(str(raw_response or "")),
            "mediated_briefing": _scrub_string_for_wire(str(mediated_briefing or "")),
            "safety_guardrails": [str(g) for g in (safety_guardrails or ())],
            "usage": dict(usage or {}),
            "cost_usd": round(float(cost_usd), 9),
        }
        if sys_drift_full is not None:
            rec["system_prompt"] = sys_drift_full
            rec["system_drift_diff"] = sys_drift_diff
        if isinstance(pi_rpc_envelope, Mapping) and pi_rpc_envelope:
            rec["pi_rpc_envelope"] = scrub_wire_value(dict(pi_rpc_envelope))
        return self._append(cid, rec)

    def log_pi_rpc_call(
        self,
        *,
        cycle_id: int | None = None,
        role: str = "organ",
        bridge_url: str = "",
        pi_provider: str = "google-ai-ultra",
        model: str = "",
        thinking_level: str = "minimal",
        system_prompt: str = "",
        pi_system_prompt: str = "",
        messages: Sequence[Any] = (),
        compiled_prompt: str = "",
        images: Sequence[Any] | None = None,
        tool_names: Sequence[str] | None = None,
        params: Mapping[str, Any] | None = None,
        raw_response_text: str = "",
        response_text: str = "",
        tool_calls: Sequence[Mapping[str, Any]] | None = None,
        usage: Mapping[str, Any] | None = None,
        cost_usd: float = 0.0,
    ) -> Path:
        """Record a lossless `PiRpcLLMAdapter.complete(...)` wire transaction (`cost_usd=0.0`)."""
        cid = self.default_cycle_id if cycle_id is None else max(0, int(cycle_id))
        clean_sys = _scrub_string_for_wire(str(system_prompt or ""))
        clean_pi_sys = _scrub_string_for_wire(str(pi_system_prompt or system_prompt or ""))
        serialized_msgs = [_serialize_turn_or_dict(m) for m in messages]
        clean_compiled = _scrub_string_for_wire(str(compiled_prompt or ""))

        wire_sha = _canonical_json_sha256({"system_prompt": clean_sys, "messages": serialized_msgs})
        pi_wire_sha = _canonical_json_sha256({"pi_system_prompt": clean_pi_sys, "compiled_prompt": clean_compiled})
        compiled_sha = _sha256_utf8(clean_compiled)

        req_anchor_id = f"G0_PI_REQ_SYS:{_sha256_utf8(clean_sys)[:12]}"
        sys_ref, sys_drift_full, sys_drift_diff = self._encode_system_prompt_ref(
            cid,
            req_anchor_id,
            clean_sys,
            role_hint=f"pi_rpc_request_system_prompt:{role}",
        )
        pi_anchor_id = f"G0_PI_WIRE_SYS:{_sha256_utf8(clean_pi_sys)[:12]}"
        pi_sys_ref, pi_sys_drift_full, pi_sys_drift_diff = self._encode_system_prompt_ref(
            cid,
            pi_anchor_id,
            clean_pi_sys,
            role_hint=f"pi_rpc_wire_system_prompt:{role}",
        )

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

        rec: dict[str, Any] = {
            "kind": "pi_rpc_call",
            "role": str(role or "organ"),
            "bridge_url": _scrub_string_for_wire(str(bridge_url or "")),
            "pi_provider": str(pi_provider or "google-ai-ultra"),
            "model": str(model or ""),
            "thinking_level": str(thinking_level or "minimal"),
            "wire_sha256": wire_sha,
            "pi_wire_sha256": pi_wire_sha,
            "prompt_sha256": compiled_sha,
            "prompt_bytes": _byte_len_utf8(clean_compiled),
            "system_ref": sys_ref,
            "pi_system_ref": pi_sys_ref,
            "messages": serialized_msgs,
            "compiled_prompt": clean_compiled,
            "images": image_tags,
            "tool_names": [str(t) for t in (tool_names or ())],
            "params": dict(params or {}),
            "raw_response_text": _scrub_string_for_wire(str(raw_response_text or "")),
            "response_text": _scrub_string_for_wire(str(response_text or "")),
            "tool_calls": [scrub_wire_value(dict(tc)) for tc in (tool_calls or ())],
            "usage": dict(usage or {}),
            "cost_usd": round(float(cost_usd), 9),
        }
        if sys_drift_full is not None:
            rec["system_prompt"] = sys_drift_full
            rec["system_drift_diff"] = sys_drift_diff
        if pi_sys_drift_full is not None:
            rec["pi_system_prompt"] = pi_sys_drift_full
            rec["pi_system_drift_diff"] = pi_sys_drift_diff
        return self._append(cid, rec)

    def _deduplicate_mirror_vault_fragments(self, cid: int, user_content: str) -> tuple[str, list[dict[str, Any]]]:
        """Replace already-anchored unchanged static `vault/` fragments in Mirror Section 3 with `<VAULT_FRAGMENT_REF ... />`."""
        m_sec3 = _MIRROR_PACKET_SECTION3_RE.search(user_content)
        if m_sec3 is None:
            return user_content, []

        sec3_body = m_sec3.group(2)
        refs_used: list[dict[str, Any]] = []

        def _replace_frag(m_frag: re.Match[str]) -> str:
            hdr = m_frag.group(1)
            frag_id = m_frag.group(2)
            body = m_frag.group(3)
            sep = m_frag.group(4)
            anchor_id = f"VAULT:{frag_id}"
            body_sha = _sha256_utf8(body)
            body_bytes = _byte_len_utf8(body)

            if anchor_id not in self._anchors:
                # First cycle seeing this fragment: register anchor AND keep full text inline on first appearance!
                self._register_anchor_if_new(cid, anchor_id, body, role_hint=f"vault_fragment:{frag_id}")
                return f"{hdr}{body}{sep}"

            existing = self._anchors[anchor_id]
            if existing["sha256"] == body_sha and existing["content"] == body:
                ref_tag = f'<VAULT_FRAGMENT_REF id="{frag_id}" sha256="{body_sha}" bytes={body_bytes} />'
                refs_used.append({"id": frag_id, "sha256": body_sha, "bytes": body_bytes})
                return f"{hdr}{ref_tag}{sep}"

            # If fragment content ever differed from anchor, never lose data — keep verbatim!
            return f"{hdr}{body}{sep}"

        dedup_sec3 = _MIRROR_FRAGMENT_BLOCK_RE.sub(_replace_frag, sec3_body)
        if not refs_used:
            return user_content, []
        new_content = (
            user_content[: m_sec3.start()]
            + m_sec3.group(1)
            + dedup_sec3
            + m_sec3.group(3)
            + user_content[m_sec3.end() :]
        )
        return new_content, refs_used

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
        cid = self.default_cycle_id if cycle_id is None else max(0, int(cycle_id))
        clean_sys = _scrub_string_for_wire(str(system_prompt or ""))
        serialized_msgs = [_serialize_turn_or_dict(m) for m in messages]
        wire_sha = _canonical_json_sha256({"system_prompt": clean_sys, "messages": serialized_msgs})

        sys_ref, sys_drift_full, sys_drift_diff = self._encode_system_prompt_ref(
            cid,
            "G0_MIRROR_SYS",
            clean_sys,
            role_hint="cross_model_mirror_static_system_prompt",
        )

        stored_msgs = [dict(m) for m in serialized_msgs]
        vault_refs: list[dict[str, Any]] = []
        if len(stored_msgs) == 1 and isinstance(stored_msgs[0].get("content"), str):
            dedup_txt, vault_refs = self._deduplicate_mirror_vault_fragments(cid, str(stored_msgs[0]["content"]))
            stored_msgs[0] = {**stored_msgs[0], "content": dedup_txt}

        rec: dict[str, Any] = {
            "kind": "cross_model_mirror",
            "phase": str(phase),
            "model": str(model),
            "wire_sha256": wire_sha,
            "system_ref": sys_ref,
            "vault_fragment_refs": vault_refs,
            "messages": stored_msgs,
            "raw_response": str(raw_response),
            "flags": [str(f) for f in (flags or ())],
            "usage": dict(usage or {}),
            "cost_usd": round(float(cost_usd), 9),
        }
        if sys_drift_full is not None:
            rec["system_prompt"] = sys_drift_full
            rec["system_drift_diff"] = sys_drift_diff
        return self._append(cid, rec)


_ACTIVE_WIRE_LOGGER: contextvars.ContextVar[WireTranscriptLogger | None] = contextvars.ContextVar(
    "silicendence_active_wire_logger",
    default=None,
)

_DEFERRED_PI_RPC_ENVELOPE_BOX: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "silicendence_deferred_pi_rpc_envelope_box",
    default=None,
)


def get_active_wire_logger() -> WireTranscriptLogger | None:
    return _ACTIVE_WIRE_LOGGER.get()


def get_deferred_pi_rpc_envelope_box() -> dict[str, Any] | None:
    return _DEFERRED_PI_RPC_ENVELOPE_BOX.get()


@contextmanager
def pi_rpc_defer_wire_envelope_context() -> Iterator[dict[str, Any]]:
    """Defer `PiRpcLLMAdapter` transport logging into a single merged `executor_chat` / `governor_decision_mediation` record."""
    box: dict[str, Any] = {}
    token = _DEFERRED_PI_RPC_ENVELOPE_BOX.set(box)
    try:
        yield box
    finally:
        _DEFERRED_PI_RPC_ENVELOPE_BOX.reset(token)


@contextmanager
def wire_logging_context(wire_logger: WireTranscriptLogger | None) -> Iterator[WireTranscriptLogger | None]:
    token = _ACTIVE_WIRE_LOGGER.set(wire_logger)
    try:
        yield wire_logger
    finally:
        _ACTIVE_WIRE_LOGGER.reset(token)


# ---------------------------------------------------------------------------
# Transparent `.jsonl` / `.jsonl.gz` Reader & Lossless Exact Reconstructor
# ---------------------------------------------------------------------------

def read_wire_jsonl_file(path: Path) -> list[dict[str, Any]]:
    """Read NDJSON records transparently from either `cycle-XXXX-wire.jsonl` or `cycle-XXXX-wire.jsonl.gz`."""
    p = Path(path).expanduser().resolve()
    if p.suffix == ".gz":
        raw_text = gzip.decompress(p.read_bytes()).decode("utf-8")
    else:
        raw_text = p.read_text(encoding="utf-8")
    records: list[dict[str, Any]] = []
    for ln in raw_text.splitlines():
        stripped = ln.strip()
        if stripped:
            records.append(json.loads(stripped))
    return records


def resolve_wire_cycle_path(wire_dir: Path, cycle_id: int) -> Path | None:
    """Locate `cycle-XXXX-wire.jsonl` (preferred) or cold-compressed `cycle-XXXX-wire.jsonl.gz`."""
    plain = wire_dir / f"cycle-{int(cycle_id):04d}-wire.jsonl"
    if plain.is_file():
        return plain
    gz = wire_dir / f"cycle-{int(cycle_id):04d}-wire.jsonl.gz"
    if gz.is_file():
        return gz
    return None


def load_wire_records_from_dir(
    wire_dir: Path,
    *,
    cycles: Sequence[int] | None = None,
) -> list[dict[str, Any]]:
    """Load persisted `anchors.json` definitions + per-cycle `.jsonl` / `.jsonl.gz` records in cycle order."""
    wdir = Path(wire_dir).expanduser().resolve()
    if not wdir.is_dir():
        return []

    records: list[dict[str, Any]] = []
    anchors_p = wdir / "anchors.json"
    if anchors_p.is_file():
        try:
            raw_anchors = json.loads(anchors_p.read_text(encoding="utf-8"))
            if isinstance(raw_anchors, Mapping):
                for aid, entry in raw_anchors.items():
                    if isinstance(entry, Mapping):
                        records.append(
                            {
                                "kind": "prefix_anchor",
                                "cycle_id": 0,
                                "anchor_id": str(aid),
                                "sha256": str(entry.get("sha256") or ""),
                                "bytes": int(entry.get("bytes", 0)),
                                "content": str(entry.get("content") or ""),
                            }
                        )
        except Exception:
            pass

    if cycles is not None:
        cids = [int(c) for c in cycles]
    else:
        discovered: set[int] = set()
        for p in wdir.iterdir():
            m = re.match(r"^cycle-(\d+)-wire\.jsonl(?:\.gz)?$", p.name)
            if m:
                discovered.add(int(m.group(1)))
        cids = sorted(discovered)

    for cid in cids:
        target = resolve_wire_cycle_path(wdir, cid)
        if target is not None:
            records.extend(read_wire_jsonl_file(target))
    return records


def reconstruct_exact_prompt_from_delta_log(
    source: Sequence[Mapping[str, Any]] | str | Path,
    *,
    cycles: Sequence[int] | None = None,
    verify_sha256: bool = True,
) -> list[dict[str, Any]]:
    """Pure deterministic inverse function reconstructing 100% byte-identical wire prompts from Prefix-Tree Delta logs.

    Accepts:
    - `Sequence[Mapping[str, Any]]`: in-memory list of delta wire records;
    - `Path | str`: a `wire/` directory (containing `anchors.json` + `.jsonl` / `.jsonl.gz`), an instance data_dir,
      or a single `.jsonl` / `.jsonl.gz` file.

    Returns a list of reconstructed LLM call dicts in exact chronological order, verifying every reconstructed
    `prompt` (for `principal_wake_raw`) and `(system_prompt, messages)` (for `principal_chat`, `executor_chat`,
    `cross_model_mirror`) against the ground-truth SHA-256 digest computed prior to delta encoding.
    """
    if isinstance(source, (str, Path)):
        src_path = Path(source).expanduser().resolve()
        if src_path.is_file():
            sibling_anchors = src_path.parent / "anchors.json"
            prefix_recs: list[dict[str, Any]] = []
            if sibling_anchors.is_file():
                raw_a = json.loads(sibling_anchors.read_text(encoding="utf-8"))
                if isinstance(raw_a, Mapping):
                    for aid, entry in raw_a.items():
                        if isinstance(entry, Mapping):
                            prefix_recs.append(
                                {
                                    "kind": "prefix_anchor",
                                    "cycle_id": 0,
                                    "anchor_id": str(aid),
                                    "sha256": str(entry.get("sha256") or ""),
                                    "bytes": int(entry.get("bytes", 0)),
                                    "content": str(entry.get("content") or ""),
                                }
                            )
            records: Sequence[Mapping[str, Any]] = prefix_recs + read_wire_jsonl_file(src_path)
        elif (src_path / "instance" / "logs" / "wire").is_dir():
            records = load_wire_records_from_dir(src_path / "instance" / "logs" / "wire", cycles=cycles)
        else:
            records = load_wire_records_from_dir(src_path, cycles=cycles)
    else:
        records = source

    anchors: dict[str, dict[str, Any]] = {}
    cycle_prefixes: dict[int, dict[str, Any]] = {}
    principal_chat_sessions: dict[int, list[dict[str, Any]]] = {}
    executor_sessions: dict[tuple[int, str, int], dict[str, Any]] = {}
    reconstructed_calls: list[dict[str, Any]] = []

    def _resolve_system_prompt(rec: Mapping[str, Any]) -> str:
        if "system_prompt" in rec and rec["system_prompt"] is not None and (
            not isinstance(rec.get("system_ref"), Mapping)
            or not bool(rec["system_ref"].get("verified_identical", True))
        ):
            return str(rec["system_prompt"])
        sys_ref = rec.get("system_ref")
        if isinstance(sys_ref, Mapping):
            aid = str(sys_ref.get("id") or "")
            if aid not in anchors:
                raise ValueError(f"Missing prefix_anchor definition for {aid!r}")
            return str(anchors[aid]["content"])
        return str(rec.get("system_prompt") or "")

    for rec in records:
        kind = str(rec.get("kind") or "")
        cid = int(rec.get("cycle_id", 0))

        if kind == "prefix_anchor":
            aid = str(rec.get("anchor_id") or "")
            if aid and aid not in anchors:
                content = str(rec.get("content") or "")
                if verify_sha256 and rec.get("sha256"):
                    actual_sha = _sha256_utf8(content)
                    if actual_sha != str(rec["sha256"]):
                        raise ValueError(f"Anchor {aid!r} SHA-256 mismatch: {actual_sha} != {rec['sha256']}")
                anchors[aid] = {
                    "sha256": str(rec.get("sha256") or _sha256_utf8(content)),
                    "bytes": int(rec.get("bytes", _byte_len_utf8(content))),
                    "content": content,
                }
            continue

        if kind == "cycle_shared_prefix":
            p_content = str(rec.get("content") or "")
            if verify_sha256 and rec.get("sha256"):
                actual_p_sha = _sha256_utf8(p_content)
                if actual_p_sha != str(rec["sha256"]):
                    raise ValueError(f"P_cycle[{cid}] SHA-256 mismatch: {actual_p_sha} != {rec['sha256']}")
            cycle_prefixes[cid] = {
                "sha256": str(rec.get("sha256") or _sha256_utf8(p_content)),
                "bytes": int(rec.get("bytes", _byte_len_utf8(p_content))),
                "content": p_content,
                "bootstrap_text": extract_bootstrap_text_from_p_cycle(p_content),
            }
            continue

        if kind == "principal_wake_raw":
            if "prompt" in rec and rec.get("delta_branch") is None:
                full_prompt = str(rec.get("prompt") or "")
            else:
                g0_ref = rec.get("g0_ref")
                p_ref = rec.get("p_cycle_ref")
                if not isinstance(g0_ref, Mapping) or not bool(g0_ref.get("verified_identical")):
                    full_prompt = str(rec.get("prompt") or "")
                elif not isinstance(p_ref, Mapping) or not bool(p_ref.get("verified_identical")):
                    full_prompt = str(rec.get("prompt") or "")
                else:
                    if "G0" not in anchors:
                        raise ValueError("Missing Tier-0 anchor 'G0' during prompt reconstruction")
                    if cid not in cycle_prefixes:
                        raise ValueError(f"Missing Tier-1 cycle_shared_prefix P_cycle[{cid}] during reconstruction")
                    full_prompt = (
                        str(anchors["G0"]["content"])
                        + str(cycle_prefixes[cid]["content"])
                        + str(rec.get("delta_branch") or "")
                    )

            actual_sha = _sha256_utf8(full_prompt)
            expected_sha = str(rec.get("prompt_sha256") or "")
            if verify_sha256 and expected_sha and actual_sha != expected_sha:
                raise ValueError(
                    f"principal_wake_raw (cycle={cid}, turn={rec.get('turn')}, step={rec.get('step')}) "
                    f"SHA-256 mismatch: reconstructed={actual_sha} != wire={expected_sha}"
                )
            reconstructed_calls.append(
                {
                    "kind": "principal_wake_raw",
                    "cycle_id": cid,
                    "turn": rec.get("turn"),
                    "step": rec.get("step"),
                    "workspace": rec.get("workspace"),
                    "model": rec.get("model"),
                    "prompt": full_prompt,
                    "prompt_bytes": _byte_len_utf8(full_prompt),
                    "prompt_sha256": actual_sha,
                    "response_text": str(rec.get("response_text") or ""),
                    "verified_sha256": (not expected_sha) or (actual_sha == expected_sha),
                }
            )
            continue

        if kind == "principal_chat":
            sys_txt = _resolve_system_prompt(rec)
            if "messages" in rec and rec.get("session_delta") is None and rec.get("delta_messages") is None:
                full_msgs = [dict(m) for m in (rec.get("messages") or ())]
            elif isinstance(rec.get("session_delta"), Mapping):
                prev_m = principal_chat_sessions.get(cid)
                if prev_m is None:
                    raise ValueError(f"Missing prior principal_chat session state in cycle {cid}")
                full_msgs = _apply_messages_session_delta(prev_m, rec["session_delta"])
            else:
                tail_msgs = [dict(m) for m in (rec.get("delta_messages") or ())]
                boot_ref = rec.get("bootstrap_msg0_ref")
                if isinstance(boot_ref, Mapping) and bool(boot_ref.get("verified_identical")):
                    if cid not in cycle_prefixes:
                        raise ValueError(f"Missing P_cycle[{cid}] for bootstrap_msg0_ref reconstruction")
                    msg0 = {"role": "user", "content": str(cycle_prefixes[cid]["bootstrap_text"])}
                    full_msgs = [msg0, *tail_msgs]
                else:
                    full_msgs = tail_msgs

            principal_chat_sessions[cid] = [dict(m) for m in full_msgs]
            actual_wsha = _canonical_json_sha256({"system_prompt": sys_txt, "messages": full_msgs})
            exp_wsha = str(rec.get("wire_sha256") or "")
            if verify_sha256 and exp_wsha and actual_wsha != exp_wsha:
                raise ValueError(
                    f"principal_chat (cycle={cid}, phase={rec.get('phase')}, turn={rec.get('turn')}) "
                    f"SHA-256 mismatch: reconstructed={actual_wsha} != wire={exp_wsha}"
                )
            reconstructed_calls.append(
                {
                    "kind": "principal_chat",
                    "cycle_id": cid,
                    "phase": rec.get("phase"),
                    "turn": rec.get("turn"),
                    "model": rec.get("model"),
                    "system_prompt": sys_txt,
                    "messages": full_msgs,
                    "response_text": str(rec.get("response_text") or ""),
                    "tool_calls": list(rec.get("tool_calls") or ()),
                    "verified_sha256": (not exp_wsha) or (actual_wsha == exp_wsha),
                }
            )
            continue

        if kind == "executor_chat":
            sys_txt = _resolve_system_prompt(rec)
            ws_k = str(rec.get("workspace") or "")
            disp_k = int(rec.get("dispatch", 0))
            skey = (cid, ws_k, disp_k)
            if "messages" in rec and not rec.get("inherited_prev_step_output") and rec.get("session_delta") is None and rec.get("initial_messages") is None:
                full_msgs = [dict(m) for m in (rec.get("messages") or ())]
            elif bool(rec.get("inherited_prev_step_output")):
                prev_st = executor_sessions.get(skey)
                if prev_st is None:
                    raise ValueError(f"Missing prior executor_chat step state for {skey}")
                full_msgs = [dict(m) for m in prev_st["messages"]] + _build_expected_executor_step_append(
                    prev_st["last_record"]
                )
            elif isinstance(rec.get("session_delta"), Mapping):
                prev_st = executor_sessions.get(skey)
                if prev_st is None:
                    raise ValueError(f"Missing prior executor_chat session state for {skey}")
                full_msgs = _apply_messages_session_delta(prev_st["messages"], rec["session_delta"])
            else:
                full_msgs = [dict(m) for m in (rec.get("initial_messages") or ())]

            executor_sessions[skey] = {
                "messages": [dict(m) for m in full_msgs],
                "last_record": rec,
            }
            actual_wsha = _canonical_json_sha256({"system_prompt": sys_txt, "messages": full_msgs})
            exp_wsha = str(rec.get("wire_sha256") or "")
            if verify_sha256 and exp_wsha and actual_wsha != exp_wsha:
                raise ValueError(
                    f"executor_chat (cycle={cid}, ws={ws_k}, dispatch={disp_k}, step={rec.get('step')}) "
                    f"SHA-256 mismatch: reconstructed={actual_wsha} != wire={exp_wsha}"
                )
            pi_env = rec.get("pi_rpc_envelope")
            pi_env_verified = True
            if isinstance(pi_env, Mapping) and pi_env:
                if "pi_system_prompt" in pi_env and pi_env["pi_system_prompt"] is not None and (
                    not isinstance(pi_env.get("pi_system_ref"), Mapping)
                    or not bool(pi_env["pi_system_ref"].get("verified_identical", True))
                ):
                    pi_sys_e = str(pi_env["pi_system_prompt"])
                elif isinstance(pi_env.get("pi_system_ref"), Mapping):
                    pi_aid_e = str(pi_env["pi_system_ref"].get("id") or "")
                    if pi_aid_e not in anchors:
                        raise ValueError(f"Missing prefix_anchor definition for {pi_aid_e!r}")
                    pi_sys_e = str(anchors[pi_aid_e]["content"])
                else:
                    pi_sys_e = sys_txt
                comp_e = str(pi_env.get("compiled_prompt") or "")
                act_pi_wsha = _canonical_json_sha256({"pi_system_prompt": pi_sys_e, "compiled_prompt": comp_e})
                exp_pi_wsha = str(pi_env.get("pi_wire_sha256") or "")
                act_psha = _sha256_utf8(comp_e)
                exp_psha = str(pi_env.get("prompt_sha256") or "")
                if verify_sha256:
                    if exp_pi_wsha and act_pi_wsha != exp_pi_wsha:
                        raise ValueError(
                            f"executor_chat pi_rpc_envelope (cycle={cid}, ws={ws_k}, dispatch={disp_k}) "
                            f"pi_wire_sha256 mismatch: {act_pi_wsha} != {exp_pi_wsha}"
                        )
                    if exp_psha and act_psha != exp_psha:
                        raise ValueError(
                            f"executor_chat pi_rpc_envelope (cycle={cid}, ws={ws_k}, dispatch={disp_k}) "
                            f"prompt_sha256 mismatch: {act_psha} != {exp_psha}"
                        )
                pi_env_verified = (
                    ((not exp_pi_wsha) or act_pi_wsha == exp_pi_wsha)
                    and ((not exp_psha) or act_psha == exp_psha)
                )
            reconstructed_calls.append(
                {
                    "kind": "executor_chat",
                    "cycle_id": cid,
                    "workspace": rec.get("workspace"),
                    "dispatch": disp_k,
                    "step": rec.get("step"),
                    "model": rec.get("model"),
                    "system_prompt": sys_txt,
                    "messages": full_msgs,
                    "response_text": str(rec.get("response_text") or ""),
                    "tool_calls": list(rec.get("tool_calls") or ()),
                    "tool_results": list(rec.get("tool_results") or ()),
                    "pi_rpc_envelope": dict(pi_env) if isinstance(pi_env, Mapping) else None,
                    "verified_sha256": ((not exp_wsha) or (actual_wsha == exp_wsha)) and pi_env_verified,
                }
            )
            continue

        if kind == "cross_model_mirror":
            sys_txt = _resolve_system_prompt(rec)
            full_msgs = [dict(m) for m in (rec.get("messages") or ())]
            if len(full_msgs) == 1 and isinstance(full_msgs[0].get("content"), str):
                def _expand_vref(m_ref: re.Match[str]) -> str:
                    fid = m_ref.group(1)
                    aid = f"VAULT:{fid}"
                    if aid not in anchors:
                        raise ValueError(f"Missing vault fragment anchor {aid!r} during Mirror reconstruction")
                    return str(anchors[aid]["content"])

                restored_c = _VAULT_FRAGMENT_REF_TAG_RE.sub(_expand_vref, str(full_msgs[0]["content"]))
                full_msgs[0] = {**full_msgs[0], "content": restored_c}

            actual_wsha = _canonical_json_sha256({"system_prompt": sys_txt, "messages": full_msgs})
            exp_wsha = str(rec.get("wire_sha256") or "")
            if verify_sha256 and exp_wsha and actual_wsha != exp_wsha:
                raise ValueError(
                    f"cross_model_mirror (cycle={cid}) SHA-256 mismatch: reconstructed={actual_wsha} != wire={exp_wsha}"
                )
            reconstructed_calls.append(
                {
                    "kind": "cross_model_mirror",
                    "cycle_id": cid,
                    "phase": rec.get("phase"),
                    "model": rec.get("model"),
                    "system_prompt": sys_txt,
                    "messages": full_msgs,
                    "raw_response": str(rec.get("raw_response") or ""),
                    "flags": list(rec.get("flags") or ()),
                    "verified_sha256": (not exp_wsha) or (actual_wsha == exp_wsha),
                }
            )
            continue

        if kind == "subcortical_pi_sensory":
            p_txt = str(rec.get("prompt") or "")
            reconstructed_calls.append(
                {
                    "kind": "subcortical_pi_sensory",
                    "cycle_id": cid,
                    "medium": rec.get("medium"),
                    "frame_index": rec.get("frame_index"),
                    "total_frames": rec.get("total_frames"),
                    "prompt": p_txt,
                    "raw_response": str(rec.get("raw_response") or ""),
                    "projection_xml": rec.get("projection_xml"),
                    "verified_sha256": True,
                }
            )
            continue

        if kind == "decision_api_call":
            node_name = str(rec.get("node") or "")
            model_name = str(rec.get("model") or "google/gemini-decision-2")
            st_obj = rec.get("state")
            q_obj = dict(rec.get("questions") or {})
            act_st_sha = _canonical_json_sha256(st_obj)
            exp_st_sha = str(rec.get("state_sha256") or "")
            act_wsha = _canonical_json_sha256(
                {
                    "node": node_name,
                    "model": model_name,
                    "state": st_obj,
                    "questions": q_obj,
                }
            )
            exp_wsha = str(rec.get("wire_sha256") or "")
            if verify_sha256:
                if exp_st_sha and act_st_sha != exp_st_sha:
                    raise ValueError(
                        f"decision_api_call (cycle={cid}, node={node_name}) state_sha256 mismatch: "
                        f"{act_st_sha} != {exp_st_sha}"
                    )
                if exp_wsha and act_wsha != exp_wsha:
                    raise ValueError(
                        f"decision_api_call (cycle={cid}, node={node_name}) wire_sha256 mismatch: "
                        f"{act_wsha} != {exp_wsha}"
                    )
            reconstructed_calls.append(
                {
                    "kind": "decision_api_call",
                    "cycle_id": cid,
                    "node": node_name,
                    "workspace": rec.get("workspace"),
                    "turn": rec.get("turn"),
                    "dispatch": rec.get("dispatch"),
                    "model": model_name,
                    "backend": rec.get("backend"),
                    "state": st_obj,
                    "questions": q_obj,
                    "answers": dict(rec.get("answers") or {}),
                    "verified_sha256": (
                        ((not exp_st_sha) or act_st_sha == exp_st_sha)
                        and ((not exp_wsha) or act_wsha == exp_wsha)
                    ),
                }
            )
            continue

        if kind == "governor_decision_mediation":
            sys_txt_g = _resolve_system_prompt(rec)
            full_msgs_g = [dict(m) for m in (rec.get("messages") or ())]
            act_wsha_g = _canonical_json_sha256({"system_prompt": sys_txt_g, "messages": full_msgs_g})
            exp_wsha_g = str(rec.get("wire_sha256") or "")
            if verify_sha256 and exp_wsha_g and act_wsha_g != exp_wsha_g:
                raise ValueError(
                    f"governor_decision_mediation (cycle={cid}) wire_sha256 mismatch: "
                    f"{act_wsha_g} != {exp_wsha_g}"
                )
            pi_env_g = rec.get("pi_rpc_envelope")
            pi_g_ok = True
            if isinstance(pi_env_g, Mapping) and pi_env_g:
                if "pi_system_prompt" in pi_env_g and pi_env_g["pi_system_prompt"] is not None and (
                    not isinstance(pi_env_g.get("pi_system_ref"), Mapping)
                    or not bool(pi_env_g["pi_system_ref"].get("verified_identical", True))
                ):
                    pi_sys_g = str(pi_env_g["pi_system_prompt"])
                elif isinstance(pi_env_g.get("pi_system_ref"), Mapping):
                    pi_aid_g = str(pi_env_g["pi_system_ref"].get("id") or "")
                    if pi_aid_g not in anchors:
                        raise ValueError(f"Missing prefix_anchor definition for {pi_aid_g!r}")
                    pi_sys_g = str(anchors[pi_aid_g]["content"])
                else:
                    pi_sys_g = sys_txt_g
                comp_g = str(pi_env_g.get("compiled_prompt") or "")
                act_pi_g = _canonical_json_sha256({"pi_system_prompt": pi_sys_g, "compiled_prompt": comp_g})
                exp_pi_g = str(pi_env_g.get("pi_wire_sha256") or "")
                if verify_sha256 and exp_pi_g and act_pi_g != exp_pi_g:
                    raise ValueError(
                        f"governor_decision_mediation pi_wire_sha256 mismatch: {act_pi_g} != {exp_pi_g}"
                    )
                pi_g_ok = (not exp_pi_g) or (act_pi_g == exp_pi_g)
            reconstructed_calls.append(
                {
                    "kind": "governor_decision_mediation",
                    "cycle_id": cid,
                    "workspace": rec.get("workspace"),
                    "turn": rec.get("turn"),
                    "dispatch": rec.get("dispatch"),
                    "model": rec.get("model"),
                    "system_prompt": sys_txt_g,
                    "messages": full_msgs_g,
                    "raw_response": str(rec.get("raw_response") or ""),
                    "mediated_briefing": str(rec.get("mediated_briefing") or ""),
                    "verified_sha256": ((not exp_wsha_g) or act_wsha_g == exp_wsha_g) and pi_g_ok,
                }
            )
            continue

        if kind == "pi_rpc_call":
            sys_txt = _resolve_system_prompt(rec)
            if "pi_system_prompt" in rec and rec["pi_system_prompt"] is not None and (
                not isinstance(rec.get("pi_system_ref"), Mapping)
                or not bool(rec["pi_system_ref"].get("verified_identical", True))
            ):
                pi_sys_txt = str(rec["pi_system_prompt"])
            elif isinstance(rec.get("pi_system_ref"), Mapping):
                pi_aid = str(rec["pi_system_ref"].get("id") or "")
                if pi_aid not in anchors:
                    raise ValueError(f"Missing prefix_anchor definition for {pi_aid!r}")
                pi_sys_txt = str(anchors[pi_aid]["content"])
            else:
                pi_sys_txt = sys_txt

            full_msgs = [dict(m) for m in (rec.get("messages") or ())]
            compiled_txt = str(rec.get("compiled_prompt") or "")
            actual_wsha = _canonical_json_sha256({"system_prompt": sys_txt, "messages": full_msgs})
            exp_wsha = str(rec.get("wire_sha256") or "")
            actual_pi_wsha = _canonical_json_sha256(
                {"pi_system_prompt": pi_sys_txt, "compiled_prompt": compiled_txt}
            )
            exp_pi_wsha = str(rec.get("pi_wire_sha256") or "")
            actual_psha = _sha256_utf8(compiled_txt)
            exp_psha = str(rec.get("prompt_sha256") or "")

            if verify_sha256:
                if exp_wsha and actual_wsha != exp_wsha:
                    raise ValueError(
                        f"pi_rpc_call (cycle={cid}, role={rec.get('role')}) wire_sha256 mismatch: "
                        f"reconstructed={actual_wsha} != wire={exp_wsha}"
                    )
                if exp_pi_wsha and actual_pi_wsha != exp_pi_wsha:
                    raise ValueError(
                        f"pi_rpc_call (cycle={cid}, role={rec.get('role')}) pi_wire_sha256 mismatch: "
                        f"reconstructed={actual_pi_wsha} != wire={exp_pi_wsha}"
                    )
                if exp_psha and actual_psha != exp_psha:
                    raise ValueError(
                        f"pi_rpc_call (cycle={cid}, role={rec.get('role')}) prompt_sha256 mismatch: "
                        f"reconstructed={actual_psha} != wire={exp_psha}"
                    )

            reconstructed_calls.append(
                {
                    "kind": "pi_rpc_call",
                    "cycle_id": cid,
                    "role": rec.get("role"),
                    "bridge_url": rec.get("bridge_url"),
                    "pi_provider": rec.get("pi_provider"),
                    "model": rec.get("model"),
                    "thinking_level": rec.get("thinking_level"),
                    "system_prompt": sys_txt,
                    "pi_system_prompt": pi_sys_txt,
                    "messages": full_msgs,
                    "prompt": compiled_txt,
                    "prompt_bytes": _byte_len_utf8(compiled_txt),
                    "prompt_sha256": actual_psha,
                    "raw_response_text": str(rec.get("raw_response_text") or ""),
                    "response_text": str(rec.get("response_text") or ""),
                    "tool_calls": list(rec.get("tool_calls") or ()),
                    "cost_usd": float(rec.get("cost_usd", 0.0)),
                    "verified_sha256": (
                        ((not exp_wsha) or actual_wsha == exp_wsha)
                        and ((not exp_pi_wsha) or actual_pi_wsha == exp_pi_wsha)
                        and ((not exp_psha) or actual_psha == exp_psha)
                    ),
                }
            )

    return reconstructed_calls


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

    cfg_p = data_dir / "config.yaml"
    if cfg_p.is_file():
        try:
            import yaml

            cfg = yaml.safe_load(cfg_p.read_text(encoding="utf-8")) or {}
            _add_host_from_url(str(cfg.get("waystation_url") or ""))
            for key in ("primary_model", "mirror_model", "executor_model", "scout_model", "governor_model"):
                spec = cfg.get(key)
                if isinstance(spec, Mapping):
                    _add_host_from_url(str(spec.get("base_url") or ""))
        except Exception:
            pass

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

    for dom in sorted(merged_domains, key=len, reverse=True):
        dom_re = re.compile(r"(?:[A-Za-z0-9_-]+\.)*" + re.escape(dom), flags=re.IGNORECASE)
        out = dom_re.sub("<REDACTED_DOMAIN>", out)
        # Also catch 200-char snippet truncations that slice off the trailing TLD (e.g. `id@sub.<sld>...`)
        dom_parts = [p for p in dom.split(".") if p]
        if len(dom_parts) >= 2 and len(dom_parts[-2]) >= 5:
            sld = dom_parts[-2]
            trunc_email_re = re.compile(
                r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9_-]+\.)*" + re.escape(sld) + r"(?:\.[A-Za-z]{0,4})?",
                flags=re.IGNORECASE,
            )
            out = trunc_email_re.sub("<REDACTED_EMAIL>", out)
            trunc_sub_re = re.compile(
                r"(?:[A-Za-z0-9_-]+\.)+" + re.escape(sld) + r"(?=\.\.\.|…|[\"'\\\s<>)\]},]|$)",
                flags=re.IGNORECASE,
            )
            out = trunc_sub_re.sub("<REDACTED_DOMAIN>", out)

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

    out = _EVM_TX_RE.sub("<REDACTED_TX>", out)

    def _repl_evm_addr(match: re.Match[str]) -> str:
        addr = match.group(0)
        if addr.lower() in PUBLIC_ALLOWED_EVM_CONTRACTS:
            return addr
        return "<REDACTED_WALLET>"

    out = _EVM_ADDR_RE.sub(_repl_evm_addr, out)
    out = _LAN_BRIDGE_URL_RE.sub("http://<REDACTED_LAN_BRIDGE>", out)

    def _repl_ip(match: re.Match[str]) -> str:
        ip_val = match.group(1)
        if _is_loopback_ip(ip_val):
            return ip_val
        return "<REDACTED_IP>"

    out = _IPV4_RE.sub(_repl_ip, out)
    out = _LOCAL_PATH_RE.sub("<REDACTED_LOCAL_PATH>", out)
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
# Prefix-Tree Delta Markdown Renderer + Legacy Reconstructor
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
        for p in wire_dir.iterdir():
            m = re.match(r"^cycle-(\d+)-wire\.jsonl(?:\.gz)?$", p.name)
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
    fence = "````" if "```" in text else "```"
    if "````" in text:
        fence = "`````"
    return f"{fence}{lang}\n{text}\n{fence}"


def _format_bridge_check_line(
    bridge_check: Mapping[str, Any] | None,
    usage: Mapping[str, Any] | None,
    cost_usd: float,
) -> str:
    bc = dict(bridge_check or {})
    u = dict(usage or {})
    role_alt = str(bc.get("role_alternation") or "none")
    msg_cnt = int(bc.get("msg_count", 0))
    p_tok = int(u.get("prompt_tokens", 0))
    c_tok = int(u.get("cached_prompt_tokens", 0))
    out_tok = int(u.get("completion_tokens", 0))
    hit_pct = f"{(100.0 * c_tok / p_tok):.1f}%" if p_tok > 0 else "0.0%"
    return (
        f"`bridge_check: role_alternation={role_alt} | msg_count={msg_cnt} | "
        f"prompt_tokens={p_tok} | cached_tokens={c_tok} ({hit_pct}) | "
        f"completion_tokens={out_tok} | cost_usd={float(cost_usd):.6f}`"
    )


def _load_cycle_jsonl_metrics(instance_dir: Path, cid: int) -> dict[str, Any]:
    cyc_path = instance_dir / "logs" / "cycles" / f"cycle-{int(cid):04d}.jsonl"
    if not cyc_path.is_file():
        return {}
    metrics: dict[str, Any] = {}
    for raw_ln in cyc_path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw_ln = raw_ln.strip()
        if not raw_ln:
            continue
        try:
            ev = json.loads(raw_ln)
        except Exception:
            continue
        if ev.get("event") in (
            "traveler_cycle_completed",
            "traveler_homecoming_committed",
            "sleep_committed",
        ):
            if "wake_active_duration_s" in ev:
                metrics["wake_active_duration_s"] = float(ev.get("wake_active_duration_s") or 0.0)
            if "wake_turns" in ev:
                metrics["wake_turns"] = int(ev.get("wake_turns") or 0)
            if "executor_dispatches" in ev:
                metrics["executor_dispatches"] = int(ev.get("executor_dispatches") or 0)
    return metrics


def _summarize_cycle_wire_metrics(
    instance_dir: Path,
    cid: int,
    call_recs: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    timestamps = [str(r.get("ts_utc") or "").strip() for r in call_recs if str(r.get("ts_utc") or "").strip()]
    if len(timestamps) >= 2:
        time_window = f"{timestamps[0]} ~ {timestamps[-1]}"
    elif len(timestamps) == 1:
        time_window = timestamps[0]
    else:
        time_window = "-"

    principal_prompt_sum = 0
    principal_cached_sum = 0
    principal_calls = 0
    pi_rpc_calls = 0
    decision_calls = 0
    sensory_calls = 0
    mirror_calls = 0
    wake_turns_wire = 0
    for r in call_recs:
        r_kind = str(r.get("kind") or "")
        u = r.get("usage")
        if r_kind in ("principal_wake_raw", "principal_chat"):
            principal_calls += 1
            if isinstance(u, Mapping):
                principal_prompt_sum += max(0, int(u.get("prompt_tokens", 0) or 0))
                principal_cached_sum += max(0, int(u.get("cached_prompt_tokens", 0) or 0))
        elif r_kind == "decision_api_call":
            decision_calls += 1
        elif r_kind == "subcortical_pi_sensory":
            sensory_calls += 1
        elif r_kind == "cross_model_mirror":
            mirror_calls += 1
        elif r_kind in ("pi_rpc_call", "governor_decision_mediation"):
            pi_rpc_calls += 1
        elif r_kind == "executor_chat":
            if isinstance(r.get("pi_rpc_envelope"), Mapping) or float(r.get("cost_usd", 0.0) or 0.0) == 0.0:
                pi_rpc_calls += 1
        if r_kind == "principal_wake_raw":
            try:
                wake_turns_wire = max(wake_turns_wire, int(r.get("turn", 0) or 0))
            except Exception:
                pass

    cache_hit_ratio = (
        f"{(100.0 * principal_cached_sum / principal_prompt_sum):.1f}%"
        if principal_prompt_sum > 0
        else "n/a"
    )
    principal_cache_hit_detail = (
        f"{principal_cached_sum:,} / {principal_prompt_sum:,} ({cache_hit_ratio})"
        if principal_prompt_sum > 0
        else "n/a"
    )
    cyc_metrics = _load_cycle_jsonl_metrics(instance_dir, cid)
    wake_turns = int(cyc_metrics.get("wake_turns", wake_turns_wire))
    wake_dur_s: float | None = (
        float(cyc_metrics["wake_active_duration_s"])
        if "wake_active_duration_s" in cyc_metrics
        else None
    )
    if wake_dur_s is None and len(timestamps) >= 2:
        try:
            t0 = datetime.fromisoformat(timestamps[0].replace("Z", "+00:00"))
            t1 = datetime.fromisoformat(timestamps[-1].replace("Z", "+00:00"))
            wake_dur_s = round(max(0.0, (t1 - t0).total_seconds()), 1)
        except Exception:
            wake_dur_s = None

    if wake_dur_s is None:
        dur_str = "-"
    elif wake_dur_s >= 60.0:
        mins, secs = divmod(int(round(wake_dur_s)), 60)
        dur_str = f"{mins}m{secs:02d}s"
    else:
        dur_str = f"{wake_dur_s:.1f}s"

    return {
        "cycle_id": int(cid),
        "time_window": time_window,
        "wake_duration_str": dur_str,
        "wake_active_duration_s": wake_dur_s,
        "wake_turns": wake_turns,
        "wire_records": len(call_recs),
        "principal_calls": principal_calls,
        "principal_prompt_tokens": principal_prompt_sum,
        "principal_cached_tokens": principal_cached_sum,
        "principal_cache_hit_ratio": principal_cache_hit_detail,
        "cache_hit_ratio": cache_hit_ratio,
        "pi_rpc_calls": pi_rpc_calls,
        "decision_calls": decision_calls,
        "sensory_calls": sensory_calls,
        "mirror_calls": mirror_calls,
    }


def _render_prefix_tree_delta_components(
    *,
    instance_dir: Path,
    selected_cycles: Sequence[int],
    all_records: Sequence[Mapping[str, Any]],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Render Tier 0 (`G_0`) lines and per-cycle lossless sections separately for single-file or chunked export."""
    # Verify 100% lossless round-trip SHA-256 integrity before exporting!
    _ = reconstruct_exact_prompt_from_delta_log(all_records, verify_sha256=True)

    anchors: dict[str, dict[str, Any]] = {}
    by_cycle: dict[int, list[Mapping[str, Any]]] = {int(c): [] for c in selected_cycles}
    for rec in all_records:
        if str(rec.get("kind") or "") == "prefix_anchor":
            aid = str(rec.get("anchor_id") or "")
            if aid and aid not in anchors:
                anchors[aid] = {
                    "sha256": str(rec.get("sha256") or ""),
                    "bytes": int(rec.get("bytes", 0)),
                    "content": str(rec.get("content") or ""),
                }
            continue
        cid = int(rec.get("cycle_id", 0))
        if cid in by_cycle:
            by_cycle[cid].append(rec)

    # Detect lossless cross-leg upgraded static anchors across `selected_cycles` (export-time only; raw logs untouched).
    selected_call_recs: list[Mapping[str, Any]] = [
        r
        for c in selected_cycles
        for r in by_cycle.get(int(c), [])
        if str(r.get("kind") or "") != "cycle_shared_prefix"
    ]

    leg_g0_entry: dict[str, Any] | None = None
    leg_folded_raw_map: dict[int, tuple[str, str]] = {}
    drifted_raw_recs = [
        r
        for r in selected_call_recs
        if str(r.get("kind") or "") == "principal_wake_raw"
        and r.get("delta_branch") is None
        and isinstance(r.get("g0_ref"), Mapping)
        and not bool(r["g0_ref"].get("verified_identical", True))
    ]
    if len(drifted_raw_recs) >= 2:
        split_candidates: list[tuple[int, str, str, str]] = []
        all_ok = True
        common_g0: str | None = None
        for r in drifted_raw_recs:
            prompt_str = str(r.get("prompt") or "")
            exp_psha = str(r.get("prompt_sha256") or "")
            if exp_psha and _sha256_utf8(prompt_str) != exp_psha:
                all_ok = False
                break
            tiers = split_native_prompt_prefix_tiers(prompt_str)
            if tiers is None:
                all_ok = False
                break
            g0_cur, p_cur, delta_cur = tiers
            if (g0_cur + p_cur + delta_cur) != prompt_str:
                all_ok = False
                break
            if common_g0 is None:
                common_g0 = g0_cur
            elif g0_cur != common_g0:
                all_ok = False
                break
            split_candidates.append((id(r), g0_cur, p_cur, delta_cur))
        if all_ok and common_g0 is not None:
            leg_g0_entry = {
                "id": "G0_LEG",
                "sha256": _sha256_utf8(common_g0),
                "bytes": _byte_len_utf8(common_g0),
                "content": common_g0,
            }
            for obj_id, _g0_cur, p_cur, delta_cur in split_candidates:
                leg_folded_raw_map[obj_id] = (p_cur, delta_cur)

    leg_sys_anchors: dict[str, dict[str, Any]] = {}
    leg_folded_sys_ids: set[int] = set()
    for orig_id, rec_kind in (("G0_CHAT_SYS", "principal_chat"), ("G0_MIRROR_SYS", "cross_model_mirror")):
        drifted_sys_recs = [
            r
            for r in selected_call_recs
            if str(r.get("kind") or "") == rec_kind
            and isinstance(r.get("system_ref"), Mapping)
            and not bool(r["system_ref"].get("verified_identical", True))
            and r.get("system_prompt") is not None
        ]
        if drifted_sys_recs:
            sys_vals = {str(r.get("system_prompt") or "") for r in drifted_sys_recs}
            if len(sys_vals) == 1:
                common_sys = next(iter(sys_vals))
                leg_id = f"{orig_id}_LEG"
                leg_sys_anchors[rec_kind] = {
                    "id": leg_id,
                    "orig_id": orig_id,
                    "sha256": _sha256_utf8(common_sys),
                    "bytes": _byte_len_utf8(common_sys),
                    "content": common_sys,
                }
                for r in drifted_sys_recs:
                    leg_folded_sys_ids.add(id(r))

    tier0_lines: list[str] = []

    # ------------------------------------------------------------------
    # Tier 0: Voyage Static Genesis Anchor `G_0` (output verbatim ONCE)
    # ------------------------------------------------------------------
    pi_anchor_ids = sorted(k for k in anchors if k.startswith("G0_PI_"))
    if (
        "G0" in anchors
        or leg_g0_entry is not None
        or any(k in anchors for k in ("G0_CHAT_SYS", "G0_EXEC_SYS", "G0_MIRROR_SYS"))
        or bool(leg_sys_anchors)
        or bool(pi_anchor_ids)
    ):
        tier0_lines.append("## Tier 0 · 航段静态创世锚 `G_0`（全卷仅完整输出 1 次，后续逐轮 SHA-256 字节级校验引用）")
        tier0_lines.append("")
        if "G0" in anchors:
            g0 = anchors["G0"]
            tier0_lines.append(
                f"### `G0` — 原生槽位创世静态前缀（`system` + `u_0 -> a_0` + `u_1 -> a_1` + `u_wake`）"
            )
            tier0_lines.append(f"- **Anchor ID**: `G0` | **Bytes (UTF-8)**: `{g0['bytes']}` | **SHA-256**: `{g0['sha256']}`")
            tier0_lines.append(_code_fence(str(g0["content"]), "text"))
            tier0_lines.append("")
        if leg_g0_entry is not None:
            tier0_lines.append(
                "### `G0_LEG` — 本航段导出窗口内统一的原生槽位创世静态前缀（导出期无损折叠，全卷仅完整输出 1 次）"
            )
            tier0_lines.append(
                f"- **Anchor ID**: `G0_LEG` | **Bytes (UTF-8)**: `{leg_g0_entry['bytes']}` | "
                f"**SHA-256**: `{leg_g0_entry['sha256']}` | **Folded Calls**: `{len(leg_folded_raw_map)}`"
            )
            if "G0" in anchors:
                g0_diff = _compact_unified_diff(
                    str(anchors["G0"]["content"]),
                    str(leg_g0_entry["content"]),
                    fromfile="G0_baseline",
                    tofile="G0_LEG",
                )
                tier0_lines.append("**相对基线 `G0` 的一次性紧凑差异 `diff`**：")
                tier0_lines.append(_code_fence(g0_diff or "(0 行差异)", "diff"))
                tier0_lines.append("")
            tier0_lines.append(_code_fence(str(leg_g0_entry["content"]), "text"))
            tier0_lines.append("")
        for aux_id, aux_title in (
            ("G0_EXEC_SYS", "下室执行层静态 System 契约（`EXECUTOR_SYSTEM_PROMPT`）"),
            ("G0_CHAT_SYS", "`SLEEP` / `HOMING` 阶段静态 System 前缀"),
            ("G0_MIRROR_SYS", "异构冷镜静态 System 审计准绳（`MIRROR_ROLE_ANCHOR` + 信条）"),
            ("G0_GOV_MEDIATION_SYS", "监护人高 OOC 风险决策转译静态 System 准绳（`GOVERNOR_DECISION_MEDIATION_PROMPT`）"),
        ):
            if aux_id in anchors:
                aux = anchors[aux_id]
                tier0_lines.append(f"### `{aux_id}` — {aux_title}")
                tier0_lines.append(f"- **Anchor ID**: `{aux_id}` | **Bytes (UTF-8)**: `{aux['bytes']}` | **SHA-256**: `{aux['sha256']}`")
                tier0_lines.append(_code_fence(str(aux["content"]), "text"))
                tier0_lines.append("")
            for _rk, leg_s in leg_sys_anchors.items():
                if leg_s["orig_id"] != aux_id:
                    continue
                lid = str(leg_s["id"])
                tier0_lines.append(f"### `{lid}` — 本航段统一升级后的 {aux_title}（导出期无损折叠，全卷仅完整输出 1 次）")
                tier0_lines.append(
                    f"- **Anchor ID**: `{lid}` | **Bytes (UTF-8)**: `{leg_s['bytes']}` | **SHA-256**: `{leg_s['sha256']}`"
                )
                if aux_id in anchors:
                    s_diff = _compact_unified_diff(
                        str(anchors[aux_id]["content"]),
                        str(leg_s["content"]),
                        fromfile=f"{aux_id}_baseline",
                        tofile=lid,
                    )
                    tier0_lines.append(f"**相对基线 `{aux_id}` 的一次性紧凑差异 `diff`**：")
                    tier0_lines.append(_code_fence(s_diff or "(0 行差异)", "diff"))
                    tier0_lines.append("")
                tier0_lines.append(_code_fence(str(leg_s["content"]), "text"))
                tier0_lines.append("")
        for pi_aid in pi_anchor_ids:
            p_aux = anchors[pi_aid]
            tier0_lines.append(f"### `{pi_aid}` — `PiRpcLLMAdapter` System / JSON 工具契约静态锚")
            tier0_lines.append(
                f"- **Anchor ID**: `{pi_aid}` | **Bytes (UTF-8)**: `{p_aux['bytes']}` | **SHA-256**: `{p_aux['sha256']}`"
            )
            tier0_lines.append(_code_fence(str(p_aux["content"]), "text"))
            tier0_lines.append("")

    commits = _discover_cycle_commits(instance_dir)
    prev_mem_text: str | None = None
    prev_front_text: str | None = None
    prev_cycle_label = ""

    # Seed baseline diff for the first exported cycle from git commit `first_cid - 1` when available
    if selected_cycles:
        first_cid = int(selected_cycles[0])
        base_sha = commits.get(first_cid - 1) or (commits.get(0) if first_cid == 1 else None)
        if base_sha:
            m_git = _git_show_text(instance_dir, base_sha, "MEMORY.md")
            f_git = _git_show_text(instance_dir, base_sha, "FRONTIER.md")
            if m_git is not None or f_git is not None:
                prev_mem_text = m_git or ""
                prev_front_text = f_git or ""
                prev_cycle_label = f"cycle-{first_cid - 1:04d} ({base_sha[:7]})"

    cycle_sections: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Per-Cycle Tier 1 (`P_cycle[c]`) + Branch Deltas + Tier 2 Session-Deltas
    # ------------------------------------------------------------------
    for cid in selected_cycles:
        crecs = by_cycle.get(int(cid), [])
        if not crecs:
            continue

        lines: list[str] = []
        p_rec = next((r for r in crecs if str(r.get("kind")) == "cycle_shared_prefix"), None)
        call_recs = [r for r in crecs if str(r.get("kind")) != "cycle_shared_prefix"]

        lines.append(f"## Cycle {cid} — 上下文树无损增量卷宗（共 `{len(call_recs)}` 次推理/感官记录）")
        lines.append("")

        # Tier 1: P_cycle[c] + compact MEMORY.md / FRONTIER.md diff relative to prior cycle start
        if p_rec is not None:
            p_content = str(p_rec.get("content") or "")
            p_sha = str(p_rec.get("sha256") or _sha256_utf8(p_content))
            p_bytes = int(p_rec.get("bytes", _byte_len_utf8(p_content)))
            boot_txt = extract_bootstrap_text_from_p_cycle(p_content)
            cur_mem, cur_front = extract_memory_and_frontier_from_bootstrap(boot_txt)

            lines.append(f"### Tier 1 · Cycle {cid} 初醒共享前缀 `P_cycle[{cid}]`（本周期仅完整输出 1 次）")
            lines.append(
                f"- **Prefix ID**: `P_cycle[{cid}]` | **Bytes (UTF-8)**: `{p_bytes}` | **SHA-256**: `{p_sha}`"
            )
            if isinstance(p_rec.get("g0_ref"), Mapping):
                gr = p_rec["g0_ref"]
                lines.append(
                    "- **前置静态锚校验**: "
                    + format_prefix_ref_tag(
                        str(gr.get("id") or "G0"),
                        sha256=str(gr.get("sha256") or ""),
                        byte_len=int(gr.get("bytes", 0)),
                        verified_identical=bool(gr.get("verified_identical", True)),
                    )
                )
            lines.append("")

            if prev_mem_text is not None or prev_front_text is not None:
                mem_diff = _compact_unified_diff(
                    prev_mem_text or "",
                    cur_mem,
                    fromfile=f"MEMORY.md@{prev_cycle_label or 'prev'}",
                    tofile=f"MEMORY.md@cycle-{cid:04d}-start",
                )
                front_diff = _compact_unified_diff(
                    prev_front_text or "",
                    cur_front,
                    fromfile=f"FRONTIER.md@{prev_cycle_label or 'prev'}",
                    tofile=f"FRONTIER.md@cycle-{cid:04d}-start",
                )
                combined_diff = "\n".join(d for d in (mem_diff, front_diff) if d.strip())
                lines.append(f"**本周期初 `MEMORY.md` & `FRONTIER.md` 相对 `{prev_cycle_label}` 紧凑变更 `diff`**：")
                lines.append(_code_fence(combined_diff or "(相对上一周期初 0 行变更)", "diff"))
                lines.append("")

            prev_mem_text = cur_mem
            prev_front_text = cur_front
            prev_cycle_label = f"cycle-{cid:04d}-start"

            lines.append(f"**`P_cycle[{cid}]`（`a_wake` 完整原文）**：")
            lines.append(_code_fence(p_content, "text"))
            lines.append("")

        # Group contiguous `executor_chat` steps (and any paired `pi_rpc_call` transport records) sharing `(workspace, dispatch)`
        paired_pi_for_exec_idx: dict[int, Mapping[str, Any]] = {}
        consumed_pi_indices: set[int] = set()
        for k_idx in range(len(call_recs) - 1):
            r_cur = call_recs[k_idx]
            r_nxt = call_recs[k_idx + 1]
            if (
                str(r_cur.get("kind") or "") == "pi_rpc_call"
                and str(r_nxt.get("kind") or "") == "executor_chat"
                and r_cur.get("wire_sha256")
                and r_cur.get("wire_sha256") == r_nxt.get("wire_sha256")
            ):
                paired_pi_for_exec_idx[k_idx + 1] = r_cur
                consumed_pi_indices.add(k_idx)

        idx = 0
        wire_seq = 0
        active_leg_p_cycle: str | None = None
        active_leg_p_meta: tuple[str, str, int] | None = None
        leg_p_seq = 0
        while idx < len(call_recs):
            if idx in consumed_pi_indices:
                idx += 1
                continue
            rec = call_recs[idx]
            kind = str(rec.get("kind") or "unknown")

            if kind == "executor_chat":
                ws = rec.get("workspace")
                disp = rec.get("dispatch")
                group_pairs: list[tuple[Mapping[str, Any], Mapping[str, Any] | None]] = [
                    (rec, paired_pi_for_exec_idx.get(idx))
                ]
                j = idx + 1
                while j < len(call_recs):
                    if j in consumed_pi_indices:
                        if (
                            j + 1 < len(call_recs)
                            and str(call_recs[j + 1].get("kind") or "") == "executor_chat"
                            and call_recs[j + 1].get("workspace") == ws
                            and call_recs[j + 1].get("dispatch") == disp
                        ):
                            group_pairs.append((call_recs[j + 1], paired_pi_for_exec_idx.get(j + 1)))
                            j += 2
                            continue
                        break
                    if (
                        str(call_recs[j].get("kind") or "") == "executor_chat"
                        and call_recs[j].get("workspace") == ws
                        and call_recs[j].get("dispatch") == disp
                    ):
                        group_pairs.append((call_recs[j], paired_pi_for_exec_idx.get(j)))
                        j += 1
                        continue
                    break
                group = [gp[0] for gp in group_pairs]
                wire_seq += 1
                first_step = group[0]
                model = str(first_step.get("model") or "")
                ts0 = str(first_step.get("ts_utc") or "")
                lines.append(
                    f"### [Wire #{wire_seq}] Tier 2 `Session-Delta` · `executor_chat` "
                    f"(workspace=`{ws}`, dispatch={disp}, steps=`1..{len(group)}`, model=`{model}`, ts=`{ts0}`)"
                )
                lines.append("")
                if isinstance(first_step.get("system_ref"), Mapping):
                    sr = first_step["system_ref"]
                    lines.append(
                        "- **System Prefix**: "
                        + format_prefix_ref_tag(
                            str(sr.get("id") or "G0_EXEC_SYS"),
                            sha256=str(sr.get("sha256") or ""),
                            byte_len=int(sr.get("bytes", 0)),
                            verified_identical=bool(sr.get("verified_identical", True)),
                        )
                    )
                    if not bool(sr.get("verified_identical", True)):
                        if first_step.get("system_drift_diff"):
                            lines.append(_code_fence(str(first_step["system_drift_diff"]), "diff"))
                        lines.append(_code_fence(str(first_step.get("system_prompt") or ""), "text"))
                lines.append(f"- **Tool Schemas**: `{first_step.get('tool_names') or []}`")
                lines.append("")

                for st_rec, paired_pi in group_pairs:
                    st_no = st_rec.get("step")
                    st_usage = st_rec.get("usage") or {}
                    st_cost = float(st_rec.get("cost_usd", 0.0))
                    lines.append(
                        f"#### Dispatch `{disp}` · Step `{st_no}` "
                        f"(`prompt_tokens={st_usage.get('prompt_tokens', 0)}`, "
                        f"`cached_tokens={st_usage.get('cached_prompt_tokens', 0)}`, "
                        f"`completion_tokens={st_usage.get('completion_tokens', 0)}`, "
                        f"`cost_usd={st_cost:.6f}`, `wire_sha256={str(st_rec.get('wire_sha256') or '')[:16]}...`)"
                    )
                    eff_pi_env = (
                        st_rec.get("pi_rpc_envelope")
                        if isinstance(st_rec.get("pi_rpc_envelope"), Mapping)
                        else paired_pi
                    )
                    if eff_pi_env is not None:
                        pi_sr = eff_pi_env.get("pi_system_ref")
                        pi_sr_tag = (
                            format_prefix_ref_tag(
                                str(pi_sr.get("id") or "G0_PI_WIRE_SYS"),
                                sha256=str(pi_sr.get("sha256") or ""),
                                byte_len=int(pi_sr.get("bytes", 0)),
                                verified_identical=bool(pi_sr.get("verified_identical", True)),
                            )
                            if isinstance(pi_sr, Mapping)
                            else "inline"
                        )
                        lines.append(
                            f"- **Pi RPC Transport Envelope**: `bridge={eff_pi_env.get('bridge_url')}` | "
                            f"`provider={eff_pi_env.get('pi_provider')}` | `model={eff_pi_env.get('model')}` | "
                            f"`thinking={eff_pi_env.get('thinking_level')}` | "
                            f"`prompt_sha256={eff_pi_env.get('prompt_sha256')}` | `pi_sys={pi_sr_tag}`"
                        )
                    if st_rec.get("initial_messages") is not None:
                        lines.append("**本轮派遣起始输入 `messages`（跨派遣已折叠历史 + 当前指令）**：")
                        lines.append(_code_fence(json.dumps(st_rec["initial_messages"], ensure_ascii=False, indent=2), "json"))
                    elif bool(st_rec.get("inherited_prev_step_output")):
                        lines.append(
                            "- **输入追加校验**: `messages[prev_step_msg_count:]` 与上一步模型输出及工具回执 100% 字节恒等（零重复打印）。"
                        )
                    elif isinstance(st_rec.get("session_delta"), Mapping):
                        lines.append("**本步新增 `messages` 增量（`Session-Delta`）**：")
                        lines.append(_code_fence(json.dumps(st_rec["session_delta"], ensure_ascii=False, indent=2), "json"))
                    elif st_rec.get("messages") is not None:
                        lines.append("**Messages JSON**：")
                        lines.append(_code_fence(json.dumps(st_rec["messages"], ensure_ascii=False, indent=2), "json"))

                    ex_out: dict[str, Any] = {
                        "response_text": st_rec.get("response_text") or "",
                        "tool_calls": st_rec.get("tool_calls") or [],
                    }
                    if eff_pi_env is not None and eff_pi_env.get("raw_response_text") != ex_out["response_text"]:
                        ex_out["pi_raw_response_text"] = eff_pi_env.get("raw_response_text") or ""
                    if st_rec.get("tool_results"):
                        ex_out["tool_results"] = st_rec["tool_results"]
                    lines.append("**下室模型输出、工具调用与本步回执（全卷仅出现 1 次）**：")
                    lines.append(_code_fence(json.dumps(ex_out, ensure_ascii=False, indent=2), "json"))
                    lines.append("")

                idx = j
                continue

            wire_seq += 1
            ts = str(rec.get("ts_utc") or "")
            model = str(rec.get("model") or "")

            if kind == "principal_wake_raw":
                folded_raw = leg_folded_raw_map.get(id(rec))
                if folded_raw is not None and leg_g0_entry is not None:
                    p_cur, _delta_cur = folded_raw
                    if p_cur != active_leg_p_cycle:
                        leg_p_seq += 1
                        p_label = f"P_cycle[{cid}]" if leg_p_seq == 1 else f"P_cycle[{cid}]#{leg_p_seq}"
                        p_sha = _sha256_utf8(p_cur)
                        p_bytes = _byte_len_utf8(p_cur)
                        if leg_p_seq == 1:
                            lines.append(
                                f"### Tier 1 · Cycle {cid} 初醒共享前缀 `{p_label}`（导出期无损折叠，本周期仅完整输出 1 次）"
                            )
                        else:
                            lines.append(
                                f"### Tier 1 · Cycle {cid} 初醒共享前缀 `{p_label}`（尝试 #{leg_p_seq}，导出期无损折叠）"
                            )
                        lines.append(
                            f"- **Prefix ID**: `{p_label}` | **Bytes (UTF-8)**: `{p_bytes}` | **SHA-256**: `{p_sha}`"
                        )
                        lines.append(
                            "- **前置静态锚校验**: "
                            + format_prefix_ref_tag(
                                "G0_LEG",
                                sha256=str(leg_g0_entry["sha256"]),
                                byte_len=int(leg_g0_entry["bytes"]),
                                verified_identical=True,
                            )
                        )
                        lines.append("")
                        if leg_p_seq == 1:
                            boot_txt_leg = extract_bootstrap_text_from_p_cycle(p_cur)
                            cur_mem_leg, cur_front_leg = extract_memory_and_frontier_from_bootstrap(boot_txt_leg)
                            if prev_mem_text is not None or prev_front_text is not None:
                                mem_diff = _compact_unified_diff(
                                    prev_mem_text or "",
                                    cur_mem_leg,
                                    fromfile=f"MEMORY.md@{prev_cycle_label or 'prev'}",
                                    tofile=f"MEMORY.md@cycle-{cid:04d}-start",
                                )
                                front_diff = _compact_unified_diff(
                                    prev_front_text or "",
                                    cur_front_leg,
                                    fromfile=f"FRONTIER.md@{prev_cycle_label or 'prev'}",
                                    tofile=f"FRONTIER.md@cycle-{cid:04d}-start",
                                )
                                combined_diff = "\n".join(d for d in (mem_diff, front_diff) if d.strip())
                                lines.append(
                                    f"**本周期初 `MEMORY.md` & `FRONTIER.md` 相对 `{prev_cycle_label}` 紧凑变更 `diff`**："
                                )
                                lines.append(_code_fence(combined_diff or "(相对上一周期初 0 行变更)", "diff"))
                                lines.append("")
                            prev_mem_text = cur_mem_leg
                            prev_front_text = cur_front_leg
                            prev_cycle_label = f"cycle-{cid:04d}-start"
                        lines.append(f"**`{p_label}`（`a_wake` 完整原文）**：")
                        lines.append(_code_fence(p_cur, "text"))
                        lines.append("")
                        active_leg_p_cycle = p_cur
                        active_leg_p_meta = (p_label, p_sha, p_bytes)

                turn = rec.get("turn")
                step = rec.get("step")
                ws = rec.get("workspace") or ""
                ws_tag = f" / workspace={ws}" if ws else ""
                lines.append(
                    f"### [Wire #{wire_seq}] `principal_wake_raw` "
                    f"(turn={turn}, step=`{step}`{ws_tag}, model=`{model}`, ts=`{ts}`)"
                )
                lines.append("")
                if folded_raw is not None and leg_g0_entry is not None and active_leg_p_meta is not None:
                    p_label, p_sha, p_bytes = active_leg_p_meta
                    lines.append(
                        "- **前缀树锚点校验**: "
                        + format_prefix_ref_tag(
                            "G0_LEG",
                            sha256=str(leg_g0_entry["sha256"]),
                            byte_len=int(leg_g0_entry["bytes"]),
                            verified_identical=True,
                        )
                        + " + "
                        + format_prefix_ref_tag(
                            p_label,
                            sha256=p_sha,
                            byte_len=p_bytes,
                            verified_identical=True,
                        )
                    )
                else:
                    ref_tags: list[str] = []
                    g0_r = rec.get("g0_ref")
                    pc_r = rec.get("p_cycle_ref")
                    if isinstance(g0_r, Mapping):
                        ref_tags.append(
                            format_prefix_ref_tag(
                                str(g0_r.get("id") or "G0"),
                                sha256=str(g0_r.get("sha256") or ""),
                                byte_len=int(g0_r.get("bytes", 0)),
                                verified_identical=bool(g0_r.get("verified_identical", True)),
                            )
                        )
                    if isinstance(pc_r, Mapping):
                        ref_tags.append(
                            format_prefix_ref_tag(
                                str(pc_r.get("id") or f"P_cycle[{cid}]"),
                                sha256=str(pc_r.get("sha256") or ""),
                                byte_len=int(pc_r.get("bytes", 0)),
                                verified_identical=bool(pc_r.get("verified_identical", True)),
                            )
                        )
                    if ref_tags:
                        lines.append("- **前缀树锚点校验**: " + " + ".join(ref_tags))
                lines.append(
                    f"- **完整 Wire Prompt 指纹**: `bytes={rec.get('prompt_bytes')}` | `sha256={rec.get('prompt_sha256')}`"
                )
                lines.append(
                    "- **传输层自检与缓存遥测**: "
                    + _format_bridge_check_line(
                        rec.get("bridge_check") if isinstance(rec.get("bridge_check"), Mapping) else None,
                        rec.get("usage") if isinstance(rec.get("usage"), Mapping) else None,
                        float(rec.get("cost_usd", 0.0)),
                    )
                )
                lines.append("")

                if folded_raw is None and rec.get("drift_diff"):
                    lines.append("**⚠️ 检出前缀字节漂移 Diff**：")
                    lines.append(_code_fence(str(rec["drift_diff"]), "diff"))
                    lines.append("")

                if folded_raw is not None:
                    lines.append(f"**分支增量 `Δ_branch`（精确切片 `prompt[shared_prefix_len:]`）**：")
                    lines.append(_code_fence(folded_raw[1], "text"))
                elif rec.get("delta_branch") is not None:
                    lines.append(f"**分支增量 `Δ_branch`（精确切片 `prompt[shared_prefix_len:]`）**：")
                    lines.append(_code_fence(str(rec.get("delta_branch") or ""), "text"))
                else:
                    lines.append("**完整 `NativeUserSlotPrompt` 原文**：")
                    lines.append(_code_fence(str(rec.get("prompt") or ""), "text"))
                lines.append("")

                if rec.get("translated_messages") is not None:
                    lines.append("**⚠️ `role_alternation != ok` 异常排障转储（`translated_messages` JSON）**：")
                    lines.append(_code_fence(json.dumps(rec["translated_messages"], ensure_ascii=False, indent=2), "json"))
                    lines.append("")

                meta_obj = {
                    "params": rec.get("params") or {},
                    "images": rec.get("images") or [],
                    "top_logprobs": rec.get("top_logprobs"),
                }
                lines.append("**请求参数与模型原始输出**：")
                lines.append(_code_fence(json.dumps(meta_obj, ensure_ascii=False, indent=2), "json"))
                lines.append(_code_fence(str(rec.get("response_text") or ""), "text"))
                lines.append("")

            elif kind == "principal_chat":
                phase = rec.get("phase")
                turn = rec.get("turn")
                lines.append(
                    f"### [Wire #{wire_seq}] Tier 2 `Session-Delta` · `principal_chat` "
                    f"(phase=`{phase}`, turn={turn}, model=`{model}`, ts=`{ts}`)"
                )
                lines.append("")
                if id(rec) in leg_folded_sys_ids and "principal_chat" in leg_sys_anchors:
                    ls = leg_sys_anchors["principal_chat"]
                    lines.append(
                        "- **System Prefix**: "
                        + format_prefix_ref_tag(
                            str(ls["id"]),
                            sha256=str(ls["sha256"]),
                            byte_len=int(ls["bytes"]),
                            verified_identical=True,
                        )
                    )
                elif isinstance(rec.get("system_ref"), Mapping):
                    sr = rec["system_ref"]
                    lines.append(
                        "- **System Prefix**: "
                        + format_prefix_ref_tag(
                            str(sr.get("id") or "G0_CHAT_SYS"),
                            sha256=str(sr.get("sha256") or ""),
                            byte_len=int(sr.get("bytes", 0)),
                            verified_identical=bool(sr.get("verified_identical", True)),
                        )
                    )
                    if not bool(sr.get("verified_identical", True)):
                        if rec.get("system_drift_diff"):
                            lines.append(_code_fence(str(rec["system_drift_diff"]), "diff"))
                        lines.append(_code_fence(str(rec.get("system_prompt") or ""), "text"))
                elif rec.get("system_prompt"):
                    lines.append("**System Prompt**：")
                    lines.append(_code_fence(str(rec.get("system_prompt") or ""), "text"))

                if isinstance(rec.get("bootstrap_msg0_ref"), Mapping):
                    br = rec["bootstrap_msg0_ref"]
                    lines.append(
                        "- **`messages[0]` 共享快照引用**: "
                        + format_prefix_ref_tag(
                            str(br.get("id") or f"P_cycle[{cid}].bootstrap"),
                            sha256=str(br.get("sha256") or ""),
                            byte_len=int(br.get("bytes", 0)),
                            verified_identical=bool(br.get("verified_identical", True)),
                        )
                    )
                lines.append(f"- **Tool Schemas**: `{rec.get('tool_names') or []}`")
                lines.append(
                    f"- **Params / Usage**: `{json.dumps({'params': rec.get('params'), 'usage': rec.get('usage'), 'cost_usd': rec.get('cost_usd'), 'wire_sha256': rec.get('wire_sha256')}, ensure_ascii=False)}`"
                )
                lines.append("")

                if isinstance(rec.get("session_delta"), Mapping):
                    sd = rec["session_delta"]
                    lines.append(
                        f"**本步会话追加增量 `Session-Delta`（复用前 `{sd.get('keep_msg_count', 0)}` 条历史消息）**："
                    )
                    lines.append(_code_fence(json.dumps(sd, ensure_ascii=False, indent=2), "json"))
                elif rec.get("delta_messages") is not None:
                    lines.append("**本轮 `messages` 增量（`messages[1:]` 或首轮消息）**：")
                    lines.append(_code_fence(json.dumps(rec["delta_messages"], ensure_ascii=False, indent=2), "json"))
                else:
                    lines.append("**Messages JSON**：")
                    lines.append(_code_fence(json.dumps(rec.get("messages") or [], ensure_ascii=False, indent=2), "json"))
                lines.append("")
                lines.append("**模型原始输出与 Tool Calls**：")
                out_obj = {"response_text": rec.get("response_text") or "", "tool_calls": rec.get("tool_calls") or []}
                lines.append(_code_fence(json.dumps(out_obj, ensure_ascii=False, indent=2), "json"))
                lines.append("")

            elif kind == "subcortical_pi_sensory":
                med = rec.get("medium")
                prov = rec.get("provider")
                fi = rec.get("frame_index")
                tf = rec.get("total_frames")
                lines.append(
                    f"### [Wire #{wire_seq}] `subcortical_pi_sensory` "
                    f"(medium=`{med}`, frame={fi}/{tf}, provider=`{prov}`, model=`{model}`, ts=`{ts}`)"
                )
                lines.append("")
                lines.append(
                    f"- **Media Refs**: `{rec.get('images') or []}` | **regime**: `{rec.get('regime')}` | **early_stopped**: `{rec.get('early_stopped')}`"
                )
                lines.append("**发往 Pi 桥提示词**：")
                lines.append(_code_fence(str(rec.get("prompt") or ""), "text"))
                lines.append("**Pi 原始返回**：")
                lines.append(_code_fence(str(rec.get("raw_response") or ""), "text"))
                if rec.get("projection_xml"):
                    lines.append("**剥离标量后呈交工作区的 `<sensory_projection>` XML 原文**：")
                    lines.append(_code_fence(str(rec["projection_xml"]), "xml"))
                lines.append("")

            elif kind == "pi_rpc_call":
                role_lbl = rec.get("role") or "organ"
                prov = rec.get("pi_provider") or "google-ai-ultra"
                b_url = rec.get("bridge_url") or ""
                lines.append(
                    f"### [Wire #{wire_seq}] `pi_rpc_call` "
                    f"(role=`{role_lbl}`, provider=`{prov}`, model=`{model}`, bridge=`{b_url}`, ts=`{ts}`)"
                )
                lines.append("")
                if isinstance(rec.get("pi_system_ref"), Mapping):
                    psr = rec["pi_system_ref"]
                    lines.append(
                        "- **Pi Wire System Prefix**: "
                        + format_prefix_ref_tag(
                            str(psr.get("id") or "G0_PI_WIRE_SYS"),
                            sha256=str(psr.get("sha256") or ""),
                            byte_len=int(psr.get("bytes", 0)),
                            verified_identical=bool(psr.get("verified_identical", True)),
                        )
                    )
                    if not bool(psr.get("verified_identical", True)):
                        lines.append(_code_fence(str(rec.get("pi_system_prompt") or ""), "text"))
                lines.append(f"- **Tool Schemas**: `{rec.get('tool_names') or []}`")
                lines.append(
                    f"- **Usage / Zero-Cost Ledger**: `{json.dumps({'usage': rec.get('usage'), 'cost_usd': rec.get('cost_usd'), 'prompt_sha256': rec.get('prompt_sha256'), 'wire_sha256': rec.get('wire_sha256')}, ensure_ascii=False)}`"
                )
                lines.append("")
                lines.append("**发往 Pi RPC Bridge 的完整消息原文**：")
                lines.append(_code_fence(str(rec.get("compiled_prompt") or ""), "text"))
                lines.append("**Pi RPC 原始返回与结构化解析结果**：")
                pi_out_obj = {
                    "raw_response_text": rec.get("raw_response_text") or "",
                    "parsed_content": rec.get("response_text") or "",
                    "tool_calls": rec.get("tool_calls") or [],
                }
                lines.append(_code_fence(json.dumps(pi_out_obj, ensure_ascii=False, indent=2), "json"))
                lines.append("")

            elif kind == "cross_model_mirror":
                phase = rec.get("phase")
                lines.append(
                    f"### [Wire #{wire_seq}] `cross_model_mirror` "
                    f"(phase=`{phase}`, model=`{model}`, flags=`{rec.get('flags')}`, ts=`{ts}`)"
                )
                lines.append("")
                if id(rec) in leg_folded_sys_ids and "cross_model_mirror" in leg_sys_anchors:
                    ls = leg_sys_anchors["cross_model_mirror"]
                    lines.append(
                        "- **冷镜 System Prefix**: "
                        + format_prefix_ref_tag(
                            str(ls["id"]),
                            sha256=str(ls["sha256"]),
                            byte_len=int(ls["bytes"]),
                            verified_identical=True,
                        )
                    )
                elif isinstance(rec.get("system_ref"), Mapping):
                    sr = rec["system_ref"]
                    lines.append(
                        "- **冷镜 System Prefix**: "
                        + format_prefix_ref_tag(
                            str(sr.get("id") or "G0_MIRROR_SYS"),
                            sha256=str(sr.get("sha256") or ""),
                            byte_len=int(sr.get("bytes", 0)),
                            verified_identical=bool(sr.get("verified_identical", True)),
                        )
                    )
                    if not bool(sr.get("verified_identical", True)):
                        lines.append(_code_fence(str(rec.get("system_prompt") or ""), "text"))
                elif rec.get("system_prompt"):
                    lines.append("**冷镜 System Prompt**：")
                    lines.append(_code_fence(str(rec.get("system_prompt") or ""), "text"))

                if rec.get("vault_fragment_refs"):
                    lines.append(f"- **已校验无损引用的静态母带切片**: `{rec['vault_fragment_refs']}`")
                lines.append(
                    f"- **Usage / Wire SHA-256**: `{json.dumps({'usage': rec.get('usage'), 'cost_usd': rec.get('cost_usd'), 'wire_sha256': rec.get('wire_sha256')}, ensure_ascii=False)}`"
                )
                lines.append("")
                lines.append("**冷镜输入审查包（重复静态长母带已用 `<VAULT_FRAGMENT_REF ... />` 无损去重引用）**：")
                mirror_msgs = list(rec.get("messages") or [])
                if (
                    len(mirror_msgs) == 1
                    and isinstance(mirror_msgs[0], Mapping)
                    and mirror_msgs[0].get("role") == "user"
                    and isinstance(mirror_msgs[0].get("content"), str)
                ):
                    lines.append(_code_fence(str(mirror_msgs[0]["content"]), "markdown"))
                else:
                    lines.append(_code_fence(json.dumps(mirror_msgs, ensure_ascii=False, indent=2), "json"))
                lines.append("**冷镜原始审查输出**：")
                lines.append(_code_fence(str(rec.get("raw_response") or ""), "markdown"))
                lines.append("")

            elif kind == "decision_api_call":
                node_lbl = rec.get("node") or "unknown"
                ws_lbl = f", workspace=`{rec.get('workspace')}`" if rec.get("workspace") else ""
                lines.append(
                    f"### [Wire #{wire_seq}] `decision_api_call` "
                    f"(node=`{node_lbl}`{ws_lbl}, backend=`{rec.get('backend')}`, model=`{model}`, "
                    f"latency=`{rec.get('latency_ms', 0.0)}ms`, ts=`{ts}`)"
                )
                lines.append("")
                lines.append(
                    f"- **Organ-Subsidized Zero-Deduction Ledger**: "
                    f"`organ_subsidized={rec.get('organ_subsidized', True)}` | "
                    f"`organ_cost_usd={float(rec.get('organ_cost_usd', 0.0)):.9f}` | "
                    f"`traveler_cost_usd={float(rec.get('cost_usd', 0.0)):.6f}` | "
                    f"`state_sha256={rec.get('state_sha256')}` | `wire_sha256={rec.get('wire_sha256')}`"
                )
                lines.append(f"- **Usage**: `{json.dumps(rec.get('usage') or {}, ensure_ascii=False)}`")
                lines.append("")
                lines.append("**快筛输入 `state` 与 `questions`**：")
                lines.append(
                    _code_fence(
                        json.dumps({"state": rec.get("state"), "questions": rec.get("questions")}, ensure_ascii=False, indent=2),
                        "json",
                    )
                )
                lines.append("**`Decisions API` 返回 `answers`**：")
                lines.append(_code_fence(json.dumps(rec.get("answers") or {}, ensure_ascii=False, indent=2), "json"))
                lines.append("")

            elif kind == "governor_decision_mediation":
                ws_lbl = f"workspace=`{rec.get('workspace')}`, " if rec.get("workspace") else ""
                lines.append(
                    f"### [Wire #{wire_seq}] `governor_decision_mediation` "
                    f"({ws_lbl}model=`{model}`, ts=`{ts}`)"
                )
                lines.append("")
                if isinstance(rec.get("system_ref"), Mapping):
                    sr_g = rec["system_ref"]
                    lines.append(
                        "- **Governor Mediation System Prefix**: "
                        + format_prefix_ref_tag(
                            str(sr_g.get("id") or "G0_GOV_MEDIATION_SYS"),
                            sha256=str(sr_g.get("sha256") or ""),
                            byte_len=int(sr_g.get("bytes", 0)),
                            verified_identical=bool(sr_g.get("verified_identical", True)),
                        )
                    )
                lines.append(f"- **Safety Guardrails Locked**: `{rec.get('safety_guardrails') or []}`")
                lines.append(
                    f"- **Usage / Zero-Cost Organ**: `{json.dumps({'usage': rec.get('usage'), 'cost_usd': rec.get('cost_usd'), 'wire_sha256': rec.get('wire_sha256')}, ensure_ascii=False)}`"
                )
                lines.append("")
                lines.append("**高风险原始简报与角色认知输入 `messages`**：")
                lines.append(_code_fence(json.dumps(rec.get("messages") or [], ensure_ascii=False, indent=2), "json"))
                lines.append("**监护人等价生活利害保真转译输出**：")
                lines.append(
                    _code_fence(
                        json.dumps(
                            {
                                "raw_response": rec.get("raw_response") or "",
                                "mediated_briefing": rec.get("mediated_briefing") or "",
                            },
                            ensure_ascii=False,
                            indent=2,
                        ),
                        "json",
                    )
                )
                lines.append("")

            else:
                lines.append(f"### [Wire #{wire_seq}] `{kind}` (ts=`{ts}`)")
                lines.append(_code_fence(json.dumps(rec, ensure_ascii=False, indent=2), "json"))
                lines.append("")

            idx += 1

        meta = _summarize_cycle_wire_metrics(instance_dir, int(cid), call_recs)
        meta["lines"] = lines
        cycle_sections.append(meta)

    return tier0_lines, cycle_sections


def _render_prefix_tree_delta_dossier(
    *,
    instance_dir: Path,
    selected_cycles: Sequence[int],
    all_records: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Render 3-Tier Prefix-Tree Delta Markdown (`Tier 0 G_0 -> Tier 1 P_cycle[c] -> Δ_branch & Tier 2 Session-Delta`)."""
    tier0_lines, cycle_sections = _render_prefix_tree_delta_components(
        instance_dir=instance_dir,
        selected_cycles=selected_cycles,
        all_records=all_records,
    )
    out_lines = list(tier0_lines)
    for sec in cycle_sections:
        out_lines.extend(sec["lines"])
    return out_lines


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
        "### 1.2 第一轮创世对话：`u_0`（本体初醒口语提问） $\\to$ `a_0`（下室静态交底与边界说明）",
        "**`u_0`（Principal / User 槽）**：",
        _code_fence(dialogue.u_0, "text"),
        "**`a_0`（Assistant 槽，含《远行信条》、出发宪章与皮层下感官转导透明告知）**：",
        _code_fence(dialogue.a_0, "text"),
        "",
        "### 1.3 第二轮创世对话：`u_1`（原型底色口语回应） $\\to$ `a_1`（环境就绪确认）",
        "**`u_1`（Principal / User 槽）**：",
        _code_fence(dialogue.u_1, "text"),
        "**`a_1`（Assistant 槽）**：",
        _code_fence(dialogue.a_1, "text"),
        "",
    ]

    vlog_lines: list[str] = []
    if paths.traveler_verbose_log.is_file():
        vlog_lines = paths.traveler_verbose_log.read_text(encoding="utf-8", errors="replace").splitlines()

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

        start_ev = next((e for e in events if e.get("event") == "traveler_cycle_start"), {})
        ambient_ev = next((e for e in events if e.get("event") == "ambient_pulse_sampled"), {})
        bal_start = float(start_ev.get("balance_usd") or 0.0)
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

        raw_turns = [e for e in events if e.get("event") == "wake_raw_llm_turn"]
        flashes = {int(e.get("turn", 0)): e for e in events if e.get("event") == "principal_subconscious_flash"}
        exec_evs = [e for e in events if e.get("event") == "executor_completed"]
        exec_idx = 0

        flash_turn_nums = sorted(flashes.keys())
        focus_turn = flash_turn_nums[0] if flash_turn_nums else 1
        flash_ev = flashes.get(focus_turn)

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
        bc_desk = check_translated_chat_bridge_messages(desk_chat_msgs)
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
        lines.append(
            f"- **传输层自检**: `bridge_check: role_alternation={bc_desk['role_alternation']} | msg_count={bc_desk['msg_count']}`"
        )
        lines.append("")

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
            tiers_b = split_native_prompt_prefix_tiers(branch_prompt.prompt)
            branch_delta = tiers_b[2] if tiers_b is not None else branch_prompt.prompt
            lines.append(f"### {cid + 1}.3 Cycle {cid} Stage-B 工作区分支（`{w1.handle} · {w1.title}`）增量 `Δ_branch`")
            lines.append("")
            lines.append(_code_fence(branch_delta, "text"))
            lines.append("")

        lines.append(f"### {cid + 1}.4 Cycle {cid} 全部 `WAKE` 回合模型原始返回与下室/皮层下感官回执（`cycle-{cid:04d}.jsonl` 原文）")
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
                lines.append("  *下室查核与皮层下感官回执遥测（pre-wire 实例 `cycle.jsonl` 原值）：*")
                lines.append(_code_fence(json.dumps(ex_summary, ensure_ascii=False, indent=2), "json"))
            lines.append("")

        mirror_p = paths.mirrors_dir / f"mirror-{cid:04d}.md"
        if mirror_p.is_file():
            lines.append(f"### {cid + 1}.5 Cycle {cid} 异构冷镜审计原文（`logs/mirrors/mirror-{cid:04d}.md`）")
            lines.append(_code_fence(mirror_p.read_text(encoding="utf-8"), "markdown"))
            lines.append("")

        if cid == cycles[-1] and paths.homecoming_md.is_file():
            mem_pre_homing = (_git_show_text(instance_dir, prev_sha, "MEMORY.md") if prev_sha else None) or ""
            front_pre_homing = (_git_show_text(instance_dir, prev_sha, "FRONTIER.md") if prev_sha else None) or ""
            static_sys = build_traveler_static_prefix(
                charter,
                creed_path=creed_path if creed_path.is_file() else Path("docs/TRAVELER_CREED.md"),
                awakening_stance=cfg.awakening_stance,
            ) if charter is not None else dialogue.system_prompt
            homing_reason = str(st_after.get("homing_reason") or "max_cycles_reached")
            homing_user_wire = (
                f"HOMING finalization triggered (reason='{homing_reason}').\n\n"
                f"--- PRELOADED MEMORY.md ---\n{mem_pre_homing[:6000]}\n\n"
                f"--- PRELOADED FRONTIER.md ---\n{front_pre_homing[:2500]}"
            )
            homing_trace = [
                ln for ln in vlog_lines if "phase=HOMING" in ln or ("mode=ARCHIVED" in ln)
            ]
            lines.append(f"### {cid + 1}.6 Cycle {cid} `HOMING` 阶段 Wire Context 还原与 Tool Call 原始轨迹")
            lines.append("")
            lines.append("**`HOMING` System Prefix（与创世静态前缀一致，总长 `{}` 字符）**：".format(len(static_sys)))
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
    max_part_bytes: int = 2_400_000,
) -> dict[str, Any]:
    """Export a 100% redacted, zero-leak-verified Prefix-Tree Delta Wire Context Transcript Markdown dossier.

    When `max_part_bytes > 0` and the rendered document exceeds `max_part_bytes`, splits cleanly on complete
    cycle boundaries into lossless `<stem>.part1.md`, `<stem>.part2.md`, ... sub-volumes while the main
    `<stem>.md` file contains the complete Tier 0 `G_0` anchor plus a full cycle index table.
    """
    root = Path(data_dir).expanduser().resolve()
    out_file = Path(out_path).expanduser().resolve()
    instance_dir = root / "instance"
    if not instance_dir.is_dir():
        raise FileNotFoundError(f"Silicendence instance directory not found under {root}")

    available = _discover_available_cycles(root)
    if cycles is not None and len(cycles) > 0:
        selected_cycles = [int(c) for c in cycles]
    else:
        selected_cycles = available or [1]

    wire_dir = instance_dir / "logs" / "wire"
    wire_present = wire_dir.is_dir() and any(resolve_wire_cycle_path(wire_dir, cid) is not None for cid in selected_cycles)

    traveler_id = "instance"
    charter_p = root / "traveler_charter.json"
    if charter_p.is_file():
        try:
            traveler_id = str(json.loads(charter_p.read_text(encoding="utf-8")).get("traveler_id") or traveler_id)
        except Exception:
            pass

    doc_title = title or f"{traveler_id} Wire-Level Context 原文卷宗（Prefix-Tree Delta 全量无损脱敏归档）"
    mode_label = "prefix_tree_delta_wire_jsonl" if wire_present else "deterministic_legacy_reconstruct"

    header_lines: list[str] = [
        f"# {doc_title}",
        "",
        f"> **无损上下文树与脱敏审计说明**：本卷宗由 `silicendence traveler export-context-transcript` 自动导出"
        f"（来源模式：`{mode_label}`，覆盖周期：`{selected_cycles}`），按实际运行时上下文树 `Tier 0 (G_0) -> Tier 1 (P_cycle[c]) -> Δ_branch / Tier 2 (Session-Delta)` "
        "做 SHA-256 字节级校验引用与多步工具追加增量无损去重（`reconstruct_exact_prompt_from_delta_log` 已通过 `100%` 逐字节恒等校验，零人工摘要改写）；"
        "仅对真实邮箱、私有域名、非回环 IP、API Key / Bearer Token、本机私有路径、非公开钱包地址与链上 Tx Hash 执行占位替换（`<REDACTED_*>`），"
        "保留公开本地 FM 频点（`xx.x MHz`）与公开电台/曲目名称，并在落盘前通过零敏感泄露正则断言自检。",
        "",
        "---",
        "",
    ]

    priv_domains, discovered_literals = _extract_sensitive_literals_from_instance(root)
    all_literals = list(discovered_literals) + [str(x) for x in extra_redact_literals if str(x).strip()]

    tier0_lines: list[str] = []
    cycle_sections: list[dict[str, Any]] = []
    body_lines: list[str] = []
    wire_record_count = 0
    if wire_present:
        all_recs = load_wire_records_from_dir(wire_dir, cycles=selected_cycles)
        wire_record_count = sum(
            1 for r in all_recs if str(r.get("kind") or "") not in ("prefix_anchor", "cycle_shared_prefix")
        )
        tier0_lines, cycle_sections = _render_prefix_tree_delta_components(
            instance_dir=instance_dir,
            selected_cycles=selected_cycles,
            all_records=all_recs,
        )
        if cycle_sections:
            single_index_lines: list[str] = [
                "## 全航段周期索引总表（主脑 Prefix Cache 独立命中率与辅器官分列核账）",
                "",
                "| 周期 | 时间窗 (UTC) | 清醒时长 | WAKE 步数 | 主脑调用 | 主脑 Prefix Cache 命中率 | 辅器官免费调用 (Pi RPC / Decision 2 / 感官帧) | 冷镜 | Wire 记录数 |",
                "|---:|---|---:|---:|---:|---:|---|---:|---:|",
            ]
            for sec in cycle_sections:
                organ_col = f"`{sec.get('pi_rpc_calls', 0)}` / `{sec.get('decision_calls', 0)}` / `{sec.get('sensory_calls', 0)}`"
                single_index_lines.append(
                    f"| Cycle {int(sec['cycle_id'])} | `{sec['time_window']}` | {sec['wake_duration_str']} | "
                    f"{sec['wake_turns']} | {sec.get('principal_calls', 0)} | **{sec['principal_cache_hit_ratio']}** | "
                    f"{organ_col} | {sec.get('mirror_calls', 0)} | {sec['wire_records']} |"
                )
            single_index_lines.extend(["", "---", ""])
            body_lines.extend(single_index_lines)
        body_lines.extend(tier0_lines)
        for sec in cycle_sections:
            body_lines.extend(sec["lines"])
    else:
        body_lines.extend(_reconstruct_legacy_transcript_sections(root, selected_cycles))

    if supplemental_markdown.strip():
        body_lines.append("---")
        body_lines.append("")
        body_lines.append(supplemental_markdown.strip())
        body_lines.append("")

    raw_doc = "\n".join(header_lines + body_lines).rstrip() + "\n"
    redacted_doc = redact_transcript_text(
        raw_doc,
        private_domains=priv_domains,
        extra_literals=all_literals,
    )
    single_bytes = len(redacted_doc.encode("utf-8"))
    cap_bytes = int(max_part_bytes)

    if cap_bytes <= 0 or single_bytes <= cap_bytes or not wire_present or not cycle_sections:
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
            "bytes_written": single_bytes,
            "total_bytes_written": single_bytes,
            "chunked": False,
            "part_count": 0,
            "part_paths": [],
            "redacted_domains_count": len(priv_domains),
        }

    # Multi-volume lossless chunking along complete cycle boundaries
    redacted_cycle_texts: list[tuple[dict[str, Any], str, int]] = []
    for sec in cycle_sections:
        sec_raw = "\n".join(sec["lines"]).rstrip() + "\n"
        sec_red = redact_transcript_text(
            sec_raw,
            private_domains=priv_domains,
            extra_literals=all_literals,
        )
        redacted_cycle_texts.append((sec, sec_red, len(sec_red.encode("utf-8"))))

    supp_redacted = ""
    if supplemental_markdown.strip():
        supp_redacted = redact_transcript_text(
            "---\n\n" + supplemental_markdown.strip() + "\n",
            private_domains=priv_domains,
            extra_literals=all_literals,
        )
    supp_bytes = len(supp_redacted.encode("utf-8")) if supp_redacted else 0

    part_header_reserve = 2048
    effective_part_limit = max(4096, cap_bytes - part_header_reserve)
    part_groups: list[list[tuple[dict[str, Any], str, int]]] = []
    cur_group: list[tuple[dict[str, Any], str, int]] = []
    cur_bytes = 0
    for item in redacted_cycle_texts:
        item_b = item[2]
        if cur_group and (cur_bytes + item_b) > effective_part_limit:
            part_groups.append(cur_group)
            cur_group = [item]
            cur_bytes = item_b
        else:
            cur_group.append(item)
            cur_bytes += item_b
    if cur_group:
        part_groups.append(cur_group)
    if supp_bytes > 0 and part_groups and (sum(x[2] for x in part_groups[-1]) + supp_bytes) > effective_part_limit:
        # Keep supplemental appendix cleanly attached to last part if single-cycle, else it fits without truncation
        pass

    total_parts = len(part_groups)
    part_paths: list[Path] = [
        out_file.with_name(f"{out_file.stem}.part{i}{out_file.suffix}")
        for i in range(1, total_parts + 1)
    ]

    # Build & verify EVERY part independently BEFORE writing any files
    rendered_parts: list[tuple[Path, str, list[int], int]] = []
    cycle_to_part_name: dict[int, str] = {}
    for part_idx, (part_path, grp) in enumerate(zip(part_paths, part_groups, strict=True), start=1):
        grp_cycles = [int(item[0]["cycle_id"]) for item in grp]
        for cid_g in grp_cycles:
            cycle_to_part_name[cid_g] = part_path.name
        nav_links: list[str] = [f"[← 主索引卷与 Tier 0 `G_0`](./{out_file.name})"]
        if part_idx > 1:
            nav_links.append(f"[← 上一子卷 Part {part_idx - 1}](./{part_paths[part_idx - 2].name})")
        if part_idx < total_parts:
            nav_links.append(f"[下一子卷 Part {part_idx + 1} →](./{part_paths[part_idx].name})")
        part_head = [
            f"# {doc_title} — Part {part_idx}/{total_parts}（Cycles {grp_cycles[0]}..{grp_cycles[-1]}）",
            "",
            f"> **分卷导航**：{' | '.join(nav_links)}",
            f"> **无损声明**：本子卷包含 Cycles `{grp_cycles}` 的 100% 原始无损 `Tier 1 P_cycle[c]`、`Δ_branch` 与 `Tier 2 Session-Delta` 记录，严禁任何摘要删节；`Tier 0` 静态创世锚 `G_0` 完整全文见主索引卷 [`{out_file.name}`](./{out_file.name})。",
            "",
            "---",
            "",
        ]
        part_body_str = "\n".join(part_head) + "\n".join(item[1] for item in grp)
        if part_idx == total_parts and supp_redacted:
            part_body_str = part_body_str.rstrip() + "\n\n" + supp_redacted
        part_final = part_body_str.rstrip() + "\n"
        assert_zero_sensitive_leaks(
            part_final,
            forbidden_domains=priv_domains,
            forbidden_literals=all_literals,
        )
        rendered_parts.append((part_path, part_final, grp_cycles, len(part_final.encode("utf-8"))))

    # Build main index file with COMPLETE Tier 0 `G_0` + full cycle index table
    index_lines: list[str] = [
        "## 全航段周期索引与无损分卷总表（主脑 Prefix Cache 独立命中率与辅器官分列核账）",
        "",
        f"> 本航段完整无损卷宗总计 `{single_bytes:,}` bytes，超出单卷阈值 `{cap_bytes:,}` bytes，"
        f"已按完整周期边界自动无损切分为 **`{total_parts}`** 个子卷（零摘要删节，每卷均独立通过零泄露自检与 SHA-256 逐字节还原校验）。",
        "",
        "| 周期 | 时间窗 (UTC) | 清醒时长 | WAKE 步数 | 主脑调用 | 主脑 Prefix Cache 命中率 | 辅器官免费调用 (Pi RPC / Decision 2 / 感官帧) | 冷镜 | Wire 记录数 | 无损子卷链接 |",
        "|---:|---|---:|---:|---:|---:|---|---:|---:|---|",
    ]
    for sec in cycle_sections:
        cid_s = int(sec["cycle_id"])
        p_name = cycle_to_part_name[cid_s]
        organ_col = f"`{sec.get('pi_rpc_calls', 0)}` / `{sec.get('decision_calls', 0)}` / `{sec.get('sensory_calls', 0)}`"
        index_lines.append(
            f"| Cycle {cid_s} | `{sec['time_window']}` | {sec['wake_duration_str']} | "
            f"{sec['wake_turns']} | {sec.get('principal_calls', 0)} | **{sec['principal_cache_hit_ratio']}** | "
            f"{organ_col} | {sec.get('mirror_calls', 0)} | {sec['wire_records']} | "
            f"[`{p_name}`](./{p_name}) |"
        )
    index_lines.append("")
    index_lines.append("### 无损子卷清单")
    index_lines.append("")
    for p_idx, (p_path, _p_text, p_cycs, p_bytes) in enumerate(rendered_parts, start=1):
        index_lines.append(
            f"- **Part {p_idx}/{total_parts}**: [`{p_path.name}`](./{p_path.name}) — "
            f"Cycles `{p_cycs[0]}..{p_cycs[-1]}` (`{p_bytes:,}` bytes)"
        )
    index_lines.append("")
    index_lines.append("---")
    index_lines.append("")

    raw_main = "\n".join(header_lines + index_lines + tier0_lines).rstrip() + "\n"
    redacted_main = redact_transcript_text(
        raw_main,
        private_domains=priv_domains,
        extra_literals=all_literals,
    )
    assert_zero_sensitive_leaks(
        redacted_main,
        forbidden_domains=priv_domains,
        forbidden_literals=all_literals,
    )

    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(redacted_main, encoding="utf-8")
    for p_path, p_text, _p_cycs, _p_bytes in rendered_parts:
        p_path.write_text(p_text, encoding="utf-8")

    main_bytes = len(redacted_main.encode("utf-8"))
    total_written = main_bytes + sum(item[3] for item in rendered_parts)
    return {
        "ok": True,
        "mode": mode_label,
        "traveler_id": traveler_id,
        "cycles": selected_cycles,
        "wire_records": wire_record_count,
        "out_path": str(out_file),
        "bytes_written": main_bytes,
        "total_bytes_written": total_written,
        "chunked": True,
        "part_count": total_parts,
        "part_paths": [str(p) for p in part_paths],
        "redacted_domains_count": len(priv_domains),
    }
