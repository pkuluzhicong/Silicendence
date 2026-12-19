"""Subcortical Predictive-Coding Multimodal Sensory Transduction (`docs/ARCHITECTURE.md` §3.3.4).

Decouples frame-by-frame subcortical predictive perception from upper-chamber conscious narration:
- `PiRpcSensoryClient`: strict-LF NDJSON client for out-of-repo Mother-Port `Pi RPC Bridge`
  (`--mode rpc --no-tools --no-session`, inline `images`, `google-ai-ultra -> claude -> codex` fallback).
- `AcousticFrameRenderer`: splits live radio or local SDRplay FM audio into `3 x 5s` blind frames and
  renders compact `PNG` acoustic cards (Mel spectrogram + 12-pitch Chromagram + RMS transient envelope)
  using `numpy` when available or pure-Python stdlib FFT + `zlib`/`struct`.
- `LocalRFBroadcastTuner`: scans/tunes `88–108 MHz` local FM via `SDRplay / SoapySDR` (with DI hook),
  withholding real `xx.x MHz` & RDS labels during blind listening and revealing them afterwards.
- `SensoryTransducer`: same-session blind prediction -> reveal -> prediction-error extraction & early stop;
  enforces Hard Invariants 3 & 6 (ZERO numeric surprise/resolution floats leak into `<sensory_projection>`).
"""

from __future__ import annotations

import asyncio
import base64
import cmath
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
from typing import Any, Protocol
import wave
from xml.sax.saxutils import escape as xml_escape
import zlib

import httpx

from harness.sanitizer import sanitize_untrusted_text
from harness.wire_log import get_active_wire_logger

logger = logging.getLogger("silicendence.sensory")

DEFAULT_PI_SENSORY_PROVIDERS: tuple[str, ...] = ("google-ai-ultra", "claude", "codex")
DEFAULT_SENSORY_CONFIG_PATHS: tuple[Path, ...] = (
    Path("~/.config/silicendence/pi-sensory.json"),
    Path("~/.silicendence-sensory.json"),
)
DEFAULT_SENSORY_TOKEN_PATHS: tuple[Path, ...] = (
    Path("~/.config/silicendence/pi-sensory-token.txt"),
)

VALID_SENSORY_REGIMES: frozenset[str] = frozenset(
    {"bored_flat", "chaotic_noise", "intriguing_twist", "aesthetic_groove", "text_fallback"}
)

_TRAILING_JSON_BLOCK_RE = re.compile(
    r"(?:```(?:json)?\s*)?(\{[^{}]*(?:\"surprise\"|\"resolution\"|\"continue\"|\"regime\")[^{}]*\})(?:\s*```)?\s*$",
    flags=re.IGNORECASE | re.DOTALL,
)
_INLINE_JSON_SCORE_RE = re.compile(
    r"\{[^{}]*(?:\"surprise\"|\"resolution\"|\"continue\"|\"regime\")[^{}]*\}",
    flags=re.IGNORECASE | re.DOTALL,
)
_SCALAR_LEAK_RE = re.compile(
    r"(?:"
    r"\b(?:surprise|resolution|prediction[_\s-]*error)\s*[:=：]\s*[0-9]+(?:\.[0-9]+)?%?"
    r"|(?:惊奇度|惊喜度|消解度|预测误差|无聊度)\s*[:=：]?\s*[0-9]+(?:\.[0-9]+)?%?"
    r")",
    flags=re.IGNORECASE,
)

_SUBCORTICAL_AUDIO_SYSTEM_PROMPT = (
    "你是人类的皮层下听觉区（Subcortical Auditory Cortex），不是看图员，也不是聊天助手。\n"
    "输入是连续 5 秒盲听广播或电台声音的耳蜗时频投影（上方对应人声咬字、管弦泛音与高音空气感；"
    "中部对应和弦冷暖与调性转折；下方对应鼓点轻重弹性、语流停顿与呼吸起伏）。\n"
    "铁律：你必须把输入 100% 还原为「人耳亲耳听到的真实声音质感」（例如鼓点轻重弹性、贝斯与和弦冷暖、"
    "男女主持人语速语气与大致语种腔调感、器乐音色、电台电流底噪或断续感）。"
    "严禁在输出的任何文字中提及：声学帧卡、帧卡、频谱图、频谱、Mel、梅尔、Chromagram、12音高、和声条带、"
    "RMS、瞬态包络、包络曲线、上图/中图/下图、色带、亮带、横轴纵轴等任何图像渲染或信号工程术语！"
    "禁止寒暄，禁止臆测歌名或电台名。"
)

FORBIDDEN_ACOUSTIC_JARGON_MARKERS: tuple[str, ...] = (
    "声学帧卡",
    "帧卡",
    "chromagram",
    "mel频谱",
    "mel 频谱",
    "梅尔频谱",
    "频谱图",
    "频谱",
    "rms",
    "瞬态包络",
    "包络曲线",
    "12音高",
    "12 音高",
    "和声条带",
    "和声条",
)

_ACOUSTIC_JARGON_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:时频)?(?:声学|音频)?帧卡", flags=re.IGNORECASE), "这段声音"),
    (re.compile(r"(?:12\s*音高(?:类)?\s*)?chromagram(?:\s*和声条(?:带)?)?", flags=re.IGNORECASE), "和弦走向"),
    (re.compile(r"(?:mel|梅尔)\s*频谱(?:图)?", flags=re.IGNORECASE), "中高音层次"),
    (re.compile(r"\bmel\b", flags=re.IGNORECASE), "音色"),
    (re.compile(r"频谱图|时频图|谱图|频谱", flags=re.IGNORECASE), "音色层次"),
    (re.compile(r"rms\s*(?:瞬态)?包络(?:曲线)?", flags=re.IGNORECASE), "鼓点与响度起伏"),
    (re.compile(r"瞬态包络(?:曲线)?|包络曲线|(?:振幅|能量)包络", flags=re.IGNORECASE), "节奏轻重起伏"),
    (re.compile(r"\brms\b", flags=re.IGNORECASE), "音量动态"),
    (re.compile(r"12\s*音高(?:类)?", flags=re.IGNORECASE), "和弦音高"),
    (re.compile(r"和声(?:条带|色带|条)", flags=re.IGNORECASE), "和弦铺底"),
    (re.compile(r"(?:上|顶)(?:方|部|面)?(?:图(?:层|面板|区)?|面板)", flags=re.IGNORECASE), "高音泛音处"),
    (re.compile(r"中(?:间|部)?(?:图(?:层|面板|区)?|面板)", flags=re.IGNORECASE), "中音和弦处"),
    (re.compile(r"(?:下|底)(?:方|部|面)?(?:图(?:层|面板|区)?|面板)", flags=re.IGNORECASE), "低音节拍处"),
    (re.compile(r"(?:横向|水平|高亮)?(?:亮带|色带|条带)", flags=re.IGNORECASE), "持续声线"),
)


def scrub_subcortical_acoustic_jargon(text: str) -> str:
    """Deterministically purify any leaked spectrogram/card engineering jargon into natural auditory prose."""
    if not text:
        return ""
    out = str(text)
    for pattern, repl in _ACOUSTIC_JARGON_REPLACEMENTS:
        out = pattern.sub(repl, out)
    return out

_SUBCORTICAL_NATIVE_AUDIO_SYSTEM_PROMPT = (
    "你是人类的皮层下原生听觉区（Subcortical Native Auditory Cortex），正在盲听连续 5 秒的真实广播或电台原声切片。\n"
    "铁律：你必须同时忠实听取并报告两类真实听觉信息：\n"
    "1. 声音质感、配器鼓点律动、音色冷暖或无线电电流沙沙底噪；\n"
    "2. 若有人声播报、谈话、新闻或演唱，请如实写出听到的语种/口音（如粤语、普通话、英语等）、"
    "说话人语气节奏，以及听清的大致话题或原话词句片段（严禁编造没听清的字词）。\n"
    "严禁猜测或编造电台台标与歌名；严禁使用任何信号工程术语（如频谱、Mel、RMS、包络等）；禁止寒暄。"
)


def resolve_ffmpeg_binary() -> str | None:
    """Resolve `ffmpeg` binary including non-interactive macOS background paths (`~/.local/bin`, Homebrew)."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    candidates = (
        str(Path.home() / ".local/bin/ffmpeg"),
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "/usr/bin/ffmpeg",
    )
    for cand in candidates:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


class NativeAudioSensoryBackend(Protocol):
    """Protocol for native multimodal `input_audio` (`wav`) blind-listening backends."""

    @property
    def is_configured(self) -> bool: ...

    async def chat_with_audio(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        temperature: float = 0.2,
        max_tokens: int = 768,
    ) -> dict[str, Any]: ...


class WaystationNativeAudioSensoryBackend:
    """Mother-Port subsidized native `input_audio` (`wav`) backend via `Waystation POST /v1/sensory/audio`."""

    def __init__(
        self,
        waystation_client: Any,
        *,
        model: str | None = None,
        bearer_token: str | None = None,
        timeout_s: float = 45.0,
    ) -> None:
        self.waystation_client = waystation_client
        self.model = str(model).strip() if (model and str(model).strip()) else None
        self.bearer_token = bearer_token
        self.timeout_s = max(5.0, float(timeout_s))

    @property
    def is_configured(self) -> bool:
        return self.waystation_client is not None and callable(
            getattr(self.waystation_client, "post_sensory_audio", None)
        )

    async def chat_with_audio(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        temperature: float = 0.2,
        max_tokens: int = 768,
    ) -> dict[str, Any]:
        if not self.is_configured:
            raise SensoryBridgeError("Waystation native audio sensory backend is not configured.")
        return await self.waystation_client.post_sensory_audio(
            messages=messages,
            model=self.model,
            temperature=temperature,
            max_tokens=max_tokens,
            bearer_token=self.bearer_token,
            timeout_s=self.timeout_s,
        )


_SUBCORTICAL_VISUAL_SYSTEM_PROMPT = (
    "你是皮层下视觉预测编码转导回路（Subcortical Visual Transducer），不是聊天助手。"
    "你按顺序逐帧观察图文帖子的画面细节、构图、文字/价格信息与情绪张力，捕捉每一帧相对上一帧预期是平淡重复、杂乱无章还是意外反转/有美感。"
    "请用简短、具体的中文知觉描述回应（禁止寒暄）。"
)


class SensoryBridgeError(RuntimeError):
    """Raised when the Pi RPC sensory bridge is unreachable or rejects a request."""


@dataclass(frozen=True)
class PiSensoryConfig:
    """Out-of-repo Pi RPC sensory bridge endpoint & provider fallback settings."""

    bridge_url: str | None = None
    bridge_token: str | None = None
    providers: tuple[str, ...] = DEFAULT_PI_SENSORY_PROVIDERS
    model: str | None = None
    thinking_level: str = "minimal"
    timeout_s: float = 45.0


def load_pi_sensory_config(
    *,
    bridge_url: str | None = None,
    bridge_token: str | None = None,
    config_path: str | Path | None = None,
    providers: Sequence[str] | None = None,
    model: str | None = None,
) -> PiSensoryConfig:
    """Resolve `PI_SENSORY_BRIDGE_URL` and `PI_SENSORY_BRIDGE_TOKEN` from args, env, or out-of-repo 0600 files."""
    resolved_url = (
        bridge_url
        or os.environ.get("PI_SENSORY_BRIDGE_URL")
        or os.environ.get("SILICENDENCE_PI_BRIDGE_URL")
        or ""
    ).strip().rstrip("/") or None
    resolved_token = (
        bridge_token
        or os.environ.get("PI_SENSORY_BRIDGE_TOKEN")
        or os.environ.get("SILICENDENCE_PI_BRIDGE_TOKEN")
        or ""
    ).strip() or None
    resolved_model = (
        model
        or os.environ.get("PI_SENSORY_MODEL")
        or os.environ.get("SILICENDENCE_PI_ORGAN_MODEL")
        or ""
    ).strip() or None
    token_file_hint = (os.environ.get("PI_SENSORY_BRIDGE_TOKEN_FILE") or "").strip() or None
    resolved_providers = tuple(str(p).strip() for p in (providers or ()) if str(p).strip())

    cfg_candidates: list[Path] = []
    if config_path is not None and str(config_path).strip():
        cfg_candidates.append(Path(config_path).expanduser())
    env_cfg = os.environ.get("PI_SENSORY_CONFIG_FILE", "").strip()
    if env_cfg:
        cfg_candidates.append(Path(env_cfg).expanduser())
    cfg_candidates.extend(p.expanduser() for p in DEFAULT_SENSORY_CONFIG_PATHS)

    for cand in cfg_candidates:
        if not cand.is_file():
            continue
        try:
            data = json.loads(cand.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if resolved_url is None and isinstance(data.get("bridge_url"), str) and data["bridge_url"].strip():
            resolved_url = data["bridge_url"].strip().rstrip("/")
        if resolved_token is None and isinstance(data.get("token"), str) and data["token"].strip():
            resolved_token = data["token"].strip()
        if token_file_hint is None and isinstance(data.get("token_file"), str) and data["token_file"].strip():
            token_file_hint = data["token_file"].strip()
        if not resolved_providers and isinstance(data.get("providers"), list):
            p_list = [str(p).strip() for p in data["providers"] if str(p).strip()]
            if p_list:
                resolved_providers = tuple(p_list)
        elif not resolved_providers and isinstance(data.get("provider"), str) and data["provider"].strip():
            p0 = data["provider"].strip()
            resolved_providers = tuple(dict.fromkeys((p0, *DEFAULT_PI_SENSORY_PROVIDERS)))
        if resolved_model is None and isinstance(data.get("model"), str) and data["model"].strip():
            resolved_model = data["model"].strip()
        if resolved_url is not None:
            break

    if resolved_token is None:
        tok_candidates: list[Path] = []
        if token_file_hint:
            tok_candidates.append(Path(token_file_hint).expanduser())
        tok_candidates.extend(p.expanduser() for p in DEFAULT_SENSORY_TOKEN_PATHS)
        for tpath in tok_candidates:
            if tpath.is_file():
                try:
                    val = tpath.read_text(encoding="utf-8").strip()
                    if val:
                        resolved_token = val
                        break
                except OSError:
                    continue

    if not resolved_providers:
        env_provs = os.environ.get("PI_SENSORY_PROVIDERS", "").strip()
        if env_provs:
            resolved_providers = tuple(p.strip() for p in env_provs.split(",") if p.strip())
        else:
            resolved_providers = DEFAULT_PI_SENSORY_PROVIDERS

    return PiSensoryConfig(
        bridge_url=resolved_url,
        bridge_token=resolved_token,
        providers=resolved_providers,
        model=resolved_model,
    )


def iter_strict_lf_bytes(raw: bytes) -> list[bytes]:
    """Split NDJSON byte stream strictly on ASCII LF (`b'\\n'`), never on Unicode U+2028/U+2029."""
    lines: list[bytes] = []
    start = 0
    total = len(raw)
    while start < total:
        nl = raw.find(b"\n", start)
        if nl < 0:
            seg = raw[start:]
            start = total
        else:
            seg = raw[start:nl]
            start = nl + 1
        if seg.endswith(b"\r"):
            seg = seg[:-1]
        if seg:
            lines.append(seg)
    return lines


@dataclass(frozen=True)
class PiSensorySessionHandle:
    session_id: str
    provider: str
    model: str


class PiRpcSensoryClient:
    """Async strict-LF NDJSON client for the Mother-Port `Pi RPC Bridge` (`/v1/sessions*`)."""

    def __init__(
        self,
        *,
        config: PiSensoryConfig | None = None,
        bridge_url: str | None = None,
        bridge_token: str | None = None,
        providers: Sequence[str] | None = None,
        timeout_s: float = 45.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if config is not None:
            self.config = config
        else:
            self.config = load_pi_sensory_config(
                bridge_url=bridge_url,
                bridge_token=bridge_token,
                providers=providers,
            )
        self.timeout_s = max(2.0, float(timeout_s))
        self._transport = transport

    @property
    def is_configured(self) -> bool:
        return bool(self.config.bridge_url and self.config.bridge_token)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.config.bridge_token or ''}",
            "Content-Type": "application/json",
        }

    async def open_session(
        self,
        *,
        system_prompt: str,
        thinking_level: str | None = None,
    ) -> PiSensorySessionHandle:
        """Open a short-lived Pi RPC session, auto-falling back across `google-ai-ultra -> claude -> codex`."""
        if not self.is_configured:
            raise SensoryBridgeError("Pi sensory bridge URL or token is not configured.")
        base = str(self.config.bridge_url).rstrip("/")
        eff_think = thinking_level if thinking_level is not None else self.config.thinking_level
        errors: list[str] = []

        async with httpx.AsyncClient(timeout=self.timeout_s, transport=self._transport) as client:
            for provider in self.config.providers:
                payload: dict[str, Any] = {
                    "system_prompt": system_prompt,
                    "provider": provider,
                    "thinking_level": eff_think,
                }
                if self.config.model and provider == "google-ai-ultra":
                    from harness.config import normalize_pi_rpc_model_slug

                    payload["model"] = normalize_pi_rpc_model_slug(self.config.model)
                try:
                    resp = await client.post(
                        f"{base}/v1/sessions",
                        headers=self._headers(),
                        json=payload,
                    )
                except httpx.HTTPError as exc:
                    errors.append(f"{provider}: {exc}")
                    continue

                if resp.status_code >= 400:
                    errors.append(f"{provider}: HTTP {resp.status_code} {resp.text[:160]}")
                    continue
                try:
                    data = resp.json()
                except ValueError as exc:
                    errors.append(f"{provider}: invalid JSON ({exc})")
                    continue
                sid = str(data.get("session_id") or "").strip()
                if not sid:
                    errors.append(f"{provider}: missing session_id")
                    continue
                return PiSensorySessionHandle(
                    session_id=sid,
                    provider=str(data.get("provider") or provider),
                    model=str(data.get("model") or ""),
                )

        raise SensoryBridgeError("All Pi sensory providers failed: " + "; ".join(errors[:3]))

    async def send_prompt(
        self,
        session_id: str,
        message: str,
        *,
        images: Sequence[dict[str, str]] | None = None,
    ) -> str:
        """Send one multimodal prompt (`message` + optional base64 `images`) and collect NDJSON `text_delta`s."""
        if not self.is_configured:
            raise SensoryBridgeError("Pi sensory bridge is not configured.")
        base = str(self.config.bridge_url).rstrip("/")
        payload: dict[str, Any] = {"message": message}
        if images:
            payload["images"] = [
                {
                    "type": "image",
                    "data": str(img["data"]),
                    "mimeType": str(img["mimeType"]),
                }
                for img in images
            ]

        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, transport=self._transport) as client:
                resp = await client.post(
                    f"{base}/v1/sessions/{session_id}/prompt",
                    headers={**self._headers(), "Accept": "application/x-ndjson"},
                    json=payload,
                )
        except httpx.HTTPError as exc:
            raise SensoryBridgeError(f"Pi sensory prompt request failed: {exc}") from exc

        if resp.status_code >= 400:
            raise SensoryBridgeError(f"Pi sensory prompt HTTP {resp.status_code}: {resp.text[:240]}")

        deltas: list[str] = []
        final_fallback_text = ""
        for raw_line in iter_strict_lf_bytes(resp.content):
            try:
                ev = json.loads(raw_line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            ev_type = ev.get("type")
            if ev_type == "bridge_error":
                raise SensoryBridgeError(str(ev.get("error") or "Pi bridge_error"))
            if ev_type == "message_update":
                ame = ev.get("assistantMessageEvent")
                if isinstance(ame, dict) and ame.get("type") == "text_delta":
                    d_txt = ame.get("delta")
                    if isinstance(d_txt, str) and d_txt:
                        deltas.append(d_txt)
            elif ev_type == "message_end":
                msg = ev.get("message")
                if isinstance(msg, dict) and msg.get("role") == "assistant":
                    if msg.get("stopReason") == "error":
                        raise SensoryBridgeError(str(msg.get("errorMessage") or "Pi assistant error"))
                    content = msg.get("content")
                    if isinstance(content, list):
                        text_blocks = [
                            str(b.get("text") or "")
                            for b in content
                            if isinstance(b, dict) and b.get("type") == "text"
                        ]
                        if text_blocks:
                            final_fallback_text = "".join(text_blocks)
                    elif isinstance(content, str) and content:
                        final_fallback_text = content
            elif ev_type in ("agent_end", "agent_settled"):
                if not ev.get("willRetry", False):
                    break

        return "".join(deltas).strip() or final_fallback_text.strip()

    async def close_session(self, session_id: str) -> None:
        if not self.is_configured or not session_id:
            return
        base = str(self.config.bridge_url).rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=5.0, transport=self._transport) as client:
                await client.delete(f"{base}/v1/sessions/{session_id}", headers=self._headers())
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Pure-Python / Optional-NumPy Acoustic Frame Card Renderer (PNG via zlib+struct)
# ---------------------------------------------------------------------------

def _encode_rgb_png(width: int, height: int, rgb_rows: Sequence[bytes]) -> bytes:
    """Encode raw 8-bit RGB scanlines into a compact standards-compliant PNG using stdlib `zlib` + `struct`."""
    if len(rgb_rows) != height:
        raise ValueError(f"Expected {height} scanlines, got {len(rgb_rows)}")
    raw_buf = bytearray()
    expected_row_bytes = width * 3
    for row in rgb_rows:
        if len(row) != expected_row_bytes:
            raise ValueError(f"Row length {len(row)} != {expected_row_bytes}")
        raw_buf.append(0)  # Filter type 0 (None)
        raw_buf.extend(row)

    def _png_chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_buf), level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _inferno_rgb(val: float) -> tuple[int, int, int]:
    """Compact perceptual dark->purple->orange->yellow color ramp for spectrogram intensity `val in [0, 1]`."""
    v = max(0.0, min(1.0, float(val)))
    stops = (
        (0.00, (10, 8, 24)),
        (0.25, (74, 18, 108)),
        (0.55, (186, 54, 85)),
        (0.80, (249, 142, 9)),
        (1.00, (252, 255, 164)),
    )
    for idx in range(len(stops) - 1):
        t0, c0 = stops[idx]
        t1, c1 = stops[idx + 1]
        if v <= t1:
            frac = (v - t0) / max(1e-9, (t1 - t0))
            return (
                int(c0[0] + (c1[0] - c0[0]) * frac),
                int(c0[1] + (c1[1] - c0[1]) * frac),
                int(c0[2] + (c1[2] - c0[2]) * frac),
            )
    return stops[-1][1]


def _chroma_rgb(val: float) -> tuple[int, int, int]:
    """Teal-cyan-gold perceptual ramp for 12-pitch-class Chromagram strips."""
    v = max(0.0, min(1.0, float(val)))
    stops = (
        (0.00, (12, 18, 28)),
        (0.35, (18, 92, 118)),
        (0.70, (46, 196, 182)),
        (1.00, (255, 226, 112)),
    )
    for idx in range(len(stops) - 1):
        t0, c0 = stops[idx]
        t1, c1 = stops[idx + 1]
        if v <= t1:
            frac = (v - t0) / max(1e-9, (t1 - t0))
            return (
                int(c0[0] + (c1[0] - c0[0]) * frac),
                int(c0[1] + (c1[1] - c0[1]) * frac),
                int(c0[2] + (c1[2] - c0[2]) * frac),
            )
    return stops[-1][1]


def _radix2_fft_inplace(buf: list[complex]) -> None:
    """Pure-Python iterative Cooley-Tukey radix-2 FFT fallback (zero external dependencies)."""
    n = len(buf)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            buf[i], buf[j] = buf[j], buf[i]
    length = 2
    while length <= n:
        ang = -2.0 * math.pi / length
        wlen = complex(math.cos(ang), math.sin(ang))
        half = length >> 1
        for i in range(0, n, length):
            w = 1.0 + 0.0j
            for k in range(half):
                u = buf[i + k]
                v = buf[i + k + half] * w
                buf[i + k] = u + v
                buf[i + k + half] = u - v
                w *= wlen
        length <<= 1


def _hz_to_mel(hz: float) -> float:
    return 2595.0 * math.log10(1.0 + max(0.0, hz) / 700.0)


def _mel_to_hz(mel: float) -> float:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def encode_pcm_16k_wav(samples: Sequence[float], *, sample_rate_hz: int = 16000) -> bytes:
    """Encode mono float PCM `[-1, 1]` into a compact 16-bit PCM `audio/wav` byte buffer."""
    sr = max(8000, int(sample_rate_hz))
    clamped = [max(-32768, min(32767, int(round(max(-1.0, min(1.0, float(x))) * 32767.0)))) for x in samples]
    pcm_i16 = struct.pack(f"<{len(clamped)}h", *clamped) if clamped else b""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm_i16)
    return buf.getvalue()


@dataclass(frozen=True)
class AcousticFrameCard:
    """One rendered 5s time-frequency PNG acoustic frame card + 16kHz mono WAV slice + objective DSP hints."""

    frame_index: int
    start_s: float
    duration_s: float
    png_bytes: bytes
    rms_mean: float
    rms_peak: float
    silence_ratio: float
    dominant_pitch_class: str
    wav_bytes: bytes = b""

    @property
    def png_base64(self) -> str:
        return base64.b64encode(self.png_bytes).decode("ascii")

    @property
    def wav_base64(self) -> str:
        return base64.b64encode(self.wav_bytes).decode("ascii") if self.wav_bytes else ""


_PITCH_CLASS_NAMES: tuple[str, ...] = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


class AcousticFrameRenderer:
    """Splits audio into `3 x 5s` blind frames and renders Mel + Chromagram + RMS envelope PNG cards."""

    def __init__(
        self,
        *,
        target_sample_rate_hz: int = 16000,
        frame_duration_s: float = 5.0,
        max_frames: int = 3,
        n_fft: int = 512,
        n_mels: int = 36,
        time_bins: int = 160,
    ) -> None:
        self.target_sample_rate_hz = int(target_sample_rate_hz)
        self.frame_duration_s = float(frame_duration_s)
        self.max_frames = max(1, min(4, int(max_frames)))
        self.n_fft = int(n_fft)
        self.n_mels = int(n_mels)
        self.time_bins = max(48, int(time_bins))

    def decode_audio_bytes_to_pcm(self, audio_bytes: bytes) -> tuple[list[float], int]:
        """Decode WAV or compressed stream bytes (`mp3`/`aac`/`ogg`) into mono float PCM `[-1, 1]`."""
        if not audio_bytes:
            return [], self.target_sample_rate_hz

        # Fast stdlib path for WAV bytes
        if audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
            try:
                with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
                    sr = wf.getframerate()
                    ch = wf.getnchannels()
                    sw = wf.getsampwidth()
                    raw = wf.readframes(wf.getnframes())
                if sw == 2 and raw:
                    total_i16 = len(raw) // 2
                    vals = struct.unpack(f"<{total_i16}h", raw[: total_i16 * 2])
                    if ch > 1:
                        mono = [
                            sum(vals[i : i + ch]) / (float(ch) * 32768.0)
                            for i in range(0, len(vals) - ch + 1, ch)
                        ]
                    else:
                        mono = [v / 32768.0 for v in vals]
                    return mono, sr
            except Exception:
                pass

        # Compressed radio stream decode via `ffmpeg` if available on host
        ffmpeg_bin = resolve_ffmpeg_binary()
        if not ffmpeg_bin:
            return [], self.target_sample_rate_hz

        try:
            proc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    "pipe:0",
                    "-ac",
                    "1",
                    "-ar",
                    str(self.target_sample_rate_hz),
                    "-f",
                    "s16le",
                    "pipe:1",
                ],
                input=audio_bytes,
                capture_output=True,
                check=False,
                timeout=15.0,
            )
        except (OSError, subprocess.SubprocessError):
            return [], self.target_sample_rate_hz

        pcm_raw = proc.stdout or b""
        count = len(pcm_raw) // 2
        if count <= 0:
            return [], self.target_sample_rate_hz
        decoded_duration_s = count / float(self.target_sample_rate_hz)
        # Live MP3/AAC streams truncated at a byte cap routinely end with a partial frame,
        # causing ffmpeg to emit >= 3s of clean PCM before exiting non-zero on EOF.
        if proc.returncode != 0 and decoded_duration_s < 1.5:
            return [], self.target_sample_rate_hz
        ints = struct.unpack(f"<{count}h", pcm_raw[: count * 2])
        return [v / 32768.0 for v in ints], self.target_sample_rate_hz

    def decode_audio_url_via_ffmpeg(
        self,
        url: str,
        *,
        duration_s: float = 15.0,
        timeout_s: float = 22.0,
    ) -> tuple[list[float], int]:
        """Pull & decode live HTTP/HLS radio URL into mono PCM (caller MUST SSRF-validate `url` first)."""
        clean_url = str(url or "").strip()
        if not clean_url.lower().startswith(("http://", "https://")):
            return [], self.target_sample_rate_hz
        ffmpeg_bin = resolve_ffmpeg_binary()
        if not ffmpeg_bin:
            return [], self.target_sample_rate_hz
        dur_clamped = max(3.0, min(20.0, float(duration_s)))
        try:
            proc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-rw_timeout",
                    "12000000",
                    "-t",
                    f"{dur_clamped:.1f}",
                    "-i",
                    clean_url,
                    "-ac",
                    "1",
                    "-ar",
                    str(self.target_sample_rate_hz),
                    "-f",
                    "s16le",
                    "pipe:1",
                ],
                capture_output=True,
                check=False,
                timeout=max(5.0, float(timeout_s)),
            )
        except (OSError, subprocess.SubprocessError):
            return [], self.target_sample_rate_hz

        pcm_raw = proc.stdout or b""
        count = len(pcm_raw) // 2
        if count <= 0:
            return [], self.target_sample_rate_hz
        decoded_duration_s = count / float(self.target_sample_rate_hz)
        if proc.returncode != 0 and decoded_duration_s < 1.5:
            return [], self.target_sample_rate_hz
        ints = struct.unpack(f"<{count}h", pcm_raw[: count * 2])
        return [v / 32768.0 for v in ints], self.target_sample_rate_hz

    def _compute_stft_features(
        self,
        samples: Sequence[float],
        sample_rate_hz: int,
    ) -> tuple[list[list[float]], list[list[float]], list[float]]:
        """Return `(mel_matrix[n_mels][T], chroma_matrix[12][T], rms_envelope[T])`, all normalized to `[0, 1]`."""
        n_fft = self.n_fft
        n_bins = n_fft // 2 + 1
        t_bins = self.time_bins
        n_samples = len(samples)
        if n_samples < n_fft:
            padded = list(samples) + [0.0] * (n_fft - n_samples)
        else:
            padded = list(samples)
        n_pad = len(padded)
        max_start = max(0, n_pad - n_fft)

        # Build Mel triangular filterbank weights & FFT-bin -> pitch-class mapping
        f_min = 60.0
        f_max = min(7600.0, float(sample_rate_hz) * 0.48)
        mel_lo = _hz_to_mel(f_min)
        mel_hi = _hz_to_mel(f_max)
        mel_pts = [mel_lo + (mel_hi - mel_lo) * i / float(self.n_mels + 1) for i in range(self.n_mels + 2)]
        hz_pts = [_mel_to_hz(m) for m in mel_pts]
        bin_pts = [int(math.floor((n_fft + 1) * hz / float(sample_rate_hz))) for hz in hz_pts]

        mel_filters: list[list[tuple[int, float]]] = []
        for m in range(self.n_mels):
            left, center, right = bin_pts[m], bin_pts[m + 1], bin_pts[m + 2]
            if center <= left:
                center = left + 1
            if right <= center:
                right = center + 1
            weights: list[tuple[int, float]] = []
            for k in range(max(1, left), min(n_bins, right)):
                if k <= center:
                    w = (k - left) / float(max(1, center - left))
                else:
                    w = (right - k) / float(max(1, right - center))
                if w > 0.0:
                    weights.append((k, w))
            mel_filters.append(weights)

        bin_to_chroma: list[int | None] = [None] * n_bins
        for k in range(1, n_bins):
            freq = k * float(sample_rate_hz) / float(n_fft)
            if 65.0 <= freq <= 2600.0:
                midi = 69.0 + 12.0 * math.log2(freq / 440.0)
                bin_to_chroma[k] = int(round(midi)) % 12

        # Compute magnitude spectrogram frames using numpy if available, else pure-Python Cooley-Tukey FFT
        try:
            import numpy as np  # type: ignore[import-not-found]

            arr = np.asarray(padded, dtype=np.float32)
            starts = np.linspace(0, max_start, t_bins, dtype=np.int64)
            window = np.hanning(n_fft).astype(np.float32)
            idx_mat = starts[:, None] + np.arange(n_fft, dtype=np.int64)[None, :]
            frames = arr[idx_mat]
            rms_arr = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
            spec = np.abs(np.fft.rfft(frames * window[None, :], axis=1))
            mag_frames: list[list[float]] = spec.tolist()
            rms_vals: list[float] = rms_arr.tolist()
        except ImportError:
            hann = [0.5 - 0.5 * math.cos(2.0 * math.pi * i / float(n_fft - 1)) for i in range(n_fft)]
            mag_frames = []
            rms_vals = []
            for t in range(t_bins):
                st = int(round(max_start * t / float(max(1, t_bins - 1))))
                seg = padded[st : st + n_fft]
                rms_sq = sum(x * x for x in seg) / float(n_fft)
                rms_vals.append(math.sqrt(rms_sq + 1e-12))
                c_buf = [complex(seg[i] * hann[i], 0.0) for i in range(n_fft)]
                _radix2_fft_inplace(c_buf)
                mag_frames.append([abs(c_buf[k]) for k in range(n_bins)])

        mel_mat: list[list[float]] = [[0.0] * t_bins for _ in range(self.n_mels)]
        chroma_mat: list[list[float]] = [[0.0] * t_bins for _ in range(12)]
        mel_max = 1e-9
        chroma_max = 1e-9

        for t in range(t_bins):
            mags = mag_frames[t]
            for m_idx, flt in enumerate(mel_filters):
                val = sum(mags[k] * w for k, w in flt)
                lv = math.log1p(val * 4.0)
                mel_mat[m_idx][t] = lv
                if lv > mel_max:
                    mel_max = lv
            for k in range(1, n_bins):
                pc = bin_to_chroma[k]
                if pc is not None:
                    chroma_mat[pc][t] += mags[k]
            for pc in range(12):
                lc = math.log1p(chroma_mat[pc][t] * 3.0)
                chroma_mat[pc][t] = lc
                if lc > chroma_max:
                    chroma_max = lc

        for m_idx in range(self.n_mels):
            mel_mat[m_idx] = [v / mel_max for v in mel_mat[m_idx]]
        for pc in range(12):
            chroma_mat[pc] = [v / chroma_max for v in chroma_mat[pc]]

        rms_peak = max(rms_vals) if rms_vals else 1e-6
        rms_norm = [min(1.0, v / max(1e-6, rms_peak)) for v in rms_vals]
        return mel_mat, chroma_mat, rms_norm

    def render_single_frame_card(
        self,
        samples: Sequence[float],
        *,
        sample_rate_hz: int,
        frame_index: int,
        start_s: float,
    ) -> AcousticFrameCard:
        """Render one 5s audio segment into a 3-panel PNG (Mel spectrogram + 12-Chroma + RMS envelope)."""
        mel_mat, chroma_mat, rms_norm = self._compute_stft_features(samples, sample_rate_hz)

        width = self.time_bins * 2  # 320px wide
        mel_h = self.n_mels * 2  # 72px Mel spectrogram (high freq at top)
        sep_h = 4
        chroma_h = 12 * 4  # 48px Chromagram (12 pitch classes x 4px)
        env_h = 48  # 48px RMS transient & syncopation curve
        height = mel_h + sep_h + chroma_h + sep_h + env_h  # 176px

        rgb_rows: list[bytes] = []

        # Panel 1: Mel Spectrogram (top = highest Mel band, bottom = lowest bass band)
        for m_rev in range(self.n_mels - 1, -1, -1):
            row = bytearray(width * 3)
            band_vals = mel_mat[m_rev]
            for t in range(self.time_bins):
                r, g, b = _inferno_rgb(band_vals[t])
                off = t * 6
                row[off : off + 6] = bytes((r, g, b, r, g, b))
            row_b = bytes(row)
            rgb_rows.append(row_b)
            rgb_rows.append(row_b)

        # Separator bar
        sep_row = bytes((48, 52, 66)) * width
        for _ in range(sep_h):
            rgb_rows.append(sep_row)

        # Panel 2: 12-pitch-class Chromagram (C..B)
        for pc in range(11, -1, -1):
            row = bytearray(width * 3)
            pc_vals = chroma_mat[pc]
            for t in range(self.time_bins):
                r, g, b = _chroma_rgb(pc_vals[t])
                off = t * 6
                row[off : off + 6] = bytes((r, g, b, r, g, b))
            row_b = bytes(row)
            for _ in range(4):
                rgb_rows.append(row_b)

        for _ in range(sep_h):
            rgb_rows.append(sep_row)

        # Panel 3: RMS Beat / Syncopation Transient Envelope Curve
        env_grid = [bytearray(bytes((14, 18, 28)) * width) for _ in range(env_h)]
        # Faint horizontal guide lines at 25%, 50%, 75%
        for frac in (0.25, 0.50, 0.75):
            gy = int(round((1.0 - frac) * (env_h - 1)))
            for x in range(width):
                off = x * 3
                env_grid[gy][off : off + 3] = bytes((32, 42, 58))

        prev_y: int | None = None
        for t in range(self.time_bins):
            lvl = rms_norm[t]
            y = max(1, min(env_h - 2, int(round((1.0 - lvl) * (env_h - 3))) + 1))
            # Filled translucent teal bar underneath envelope curve
            for fy in range(y, env_h - 1):
                for dx in (0, 1):
                    off = (t * 2 + dx) * 3
                    env_grid[fy][off : off + 3] = bytes((36, 130, 152))
            # Bright highlight along the transient contour
            y_lo = min(y, prev_y) if prev_y is not None else y
            y_hi = max(y, prev_y) if prev_y is not None else y
            for cy in range(max(0, y_lo - 1), min(env_h, y_hi + 2)):
                for dx in (0, 1):
                    off = (t * 2 + dx) * 3
                    env_grid[cy][off : off + 3] = bytes((245, 250, 255))
            prev_y = y

        for row_mut in env_grid:
            rgb_rows.append(bytes(row_mut))

        png_bytes = _encode_rgb_png(width, height, rgb_rows)

        # Objective DSP hints for text-only fallback mode
        n_s = max(1, len(samples))
        rms_mean = math.sqrt(sum(x * x for x in samples) / float(n_s))
        rms_peak = max((abs(x) for x in samples), default=0.0)
        silence_bins = sum(1 for v in rms_norm if v < 0.08)
        silence_ratio = silence_bins / float(max(1, len(rms_norm)))
        chroma_sums = [sum(chroma_mat[pc]) for pc in range(12)]
        dom_pc_idx = max(range(12), key=lambda idx: chroma_sums[idx]) if chroma_sums else 0

        return AcousticFrameCard(
            frame_index=frame_index,
            start_s=round(start_s, 2),
            duration_s=round(len(samples) / float(max(1, sample_rate_hz)), 2),
            png_bytes=png_bytes,
            rms_mean=round(rms_mean, 5),
            rms_peak=round(rms_peak, 5),
            silence_ratio=round(silence_ratio, 4),
            dominant_pitch_class=_PITCH_CLASS_NAMES[dom_pc_idx],
            wav_bytes=encode_pcm_16k_wav(samples, sample_rate_hz=sample_rate_hz),
        )

    def render_frames_from_pcm(
        self,
        samples: Sequence[float],
        *,
        sample_rate_hz: int,
    ) -> list[AcousticFrameCard]:
        """Split PCM audio into up to `max_frames` (default `3 x 5s`) continuous blind acoustic PNG cards."""
        if not samples or sample_rate_hz <= 0:
            return []
        frame_len = max(self.n_fft, int(round(self.frame_duration_s * sample_rate_hz)))
        total_len = len(samples)

        # If clip is shorter than `2 * frame_len`, split cleanly into 2 or 3 equal segments (min 1s each)
        if total_len < frame_len * 2:
            n_frames = 3 if total_len >= sample_rate_hz * 3 else (2 if total_len >= sample_rate_hz * 2 else 1)
            seg_len = max(self.n_fft, total_len // max(1, n_frames))
            cards: list[AcousticFrameCard] = []
            for idx in range(n_frames):
                st = idx * seg_len
                en = total_len if idx == n_frames - 1 else min(total_len, st + seg_len)
                seg = samples[st:en]
                if len(seg) < 64:
                    break
                cards.append(
                    self.render_single_frame_card(
                        seg,
                        sample_rate_hz=sample_rate_hz,
                        frame_index=idx + 1,
                        start_s=st / float(sample_rate_hz),
                    )
                )
            return cards

        cards = []
        for idx in range(self.max_frames):
            st = idx * frame_len
            if st >= total_len:
                break
            en = min(total_len, st + frame_len)
            seg = samples[st:en]
            if len(seg) < max(self.n_fft, int(sample_rate_hz * 0.8)):
                break
            cards.append(
                self.render_single_frame_card(
                    seg,
                    sample_rate_hz=sample_rate_hz,
                    frame_index=idx + 1,
                    start_s=st / float(sample_rate_hz),
                )
            )
        return cards


# ---------------------------------------------------------------------------
# Local SDRplay Real Over-the-Air FM Broadcast Tuner (88–108 MHz)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LocalRFBroadcastSample:
    """Demodulated real over-the-air FM broadcast audio + post-blind reveal metadata."""

    freq_mhz: float
    sample_rate_hz: int
    pcm_samples: tuple[float, ...]
    snr_db: float | None = None
    signal_strength_db: float | None = None
    rds_station: str = ""
    rds_radiotext: str = ""
    driver: str = "sdrplay"
    scanned_candidates: tuple[dict[str, Any], ...] = ()


def _capture_local_fm_via_soapysdr_helper(
    *,
    freq_mhz: float | None = None,
    duration_s: float = 15.0,
    target_audio_sr: int = 16000,
    timeout_s: float = 45.0,
) -> LocalRFBroadcastSample:
    """Scan `88–108 MHz` (or tune explicit `freq_mhz`) on local `SDRplay` and WFM-demodulate `duration_s` mono PCM."""
    script = r"""
import glob, json, math, os, struct, sys, time
_out_fd = os.dup(1)
os.dup2(2, 1)
import numpy as np
import SoapySDR

_pdir = os.environ.get("SOAPY_SDR_PLUGIN_PATH", "")
if _pdir and os.path.isdir(_pdir):
    for _so in glob.glob(os.path.join(_pdir, "*.so")):
        try:
            SoapySDR.loadModule(_so)
        except Exception:
            pass

req_freq_mhz = float(sys.argv[1]) if sys.argv[1] != "AUTO" else None
duration_s = float(sys.argv[2])
audio_sr = int(sys.argv[3])

sdr = SoapySDR.Device("driver=sdrplay")
sr_rf = 2_000_000.0
sdr.setSampleRate(SoapySDR.SOAPY_SDR_RX, 0, sr_rf)
for _setting_k in ("rfnotch_ctrl", "dabnotch_ctrl"):
    try:
        sdr.writeSetting(_setting_k, "false")
    except Exception:
        pass
try:
    sdr.setGainMode(SoapySDR.SOAPY_SDR_RX, 0, False)
except Exception:
    pass
try:
    gnames = list(sdr.listGains(SoapySDR.SOAPY_SDR_RX, 0))
    if "IFGR" in gnames:
        sdr.setGain(SoapySDR.SOAPY_SDR_RX, 0, "IFGR", 32.0)
        if "RFGR" in gnames:
            sdr.setGain(SoapySDR.SOAPY_SDR_RX, 0, "RFGR", 0.0)
except Exception:
    pass

stream = sdr.setupStream(SoapySDR.SOAPY_SDR_RX, SoapySDR.SOAPY_SDR_CF32, [0])
mtu = max(16384, int(sdr.getStreamMTU(stream) or 20480))
sdr.activateStream(stream)
scanned = []
chosen_mhz = req_freq_mhz
chosen_snr = None
chosen_pwr = None

def _read_exact(buf_arr, want_n, max_wait_s=2.5):
    got = 0
    t_end = time.monotonic() + max_wait_s
    tmp = np.zeros(mtu, dtype=np.complex64)
    while got < want_n and time.monotonic() < t_end:
        sr = sdr.readStream(stream, [tmp], mtu, 0, 200000)
        if sr.ret <= 0:
            time.sleep(0.015)
            continue
        take = min(sr.ret, want_n - got)
        buf_arr[got:got + take] = tmp[:take]
        got += take
    return got

try:
    if chosen_mhz is None:
        buf = np.zeros(32768, dtype=np.complex64)
        peaks = []
        for center_mhz in np.arange(88.8, 108.4, 1.4):
            sdr.setFrequency(SoapySDR.SOAPY_SDR_RX, 0, float(center_mhz * 1e6))
            _read_exact(buf, 16384, max_wait_s=1.0)  # settle after retune
            n_got = _read_exact(buf, 32768, max_wait_s=1.5)
            if n_got < 16384:
                continue
            seg = buf[:16384] - np.mean(buf[:16384])
            win = np.hanning(len(seg))
            spec = np.abs(np.fft.fftshift(np.fft.fft(seg * win))) ** 2 + 1e-12
            freqs_mhz = center_mhz + np.fft.fftshift(np.fft.fftfreq(len(seg), d=1.0 / sr_rf)) / 1e6
            med_floor = float(np.median(spec))
            # Evaluate 0.1 MHz FM broadcast raster avoiding DC center bin (+/- 0.08 MHz)
            for fm in np.arange(center_mhz - 0.75, center_mhz + 0.80, 0.1):
                fm_r = round(float(fm), 1)
                if fm_r < 88.0 or fm_r > 108.0 or abs(fm_r - center_mhz) < 0.08:
                    continue
                mask = np.abs(freqs_mhz - fm_r) <= 0.065
                if not np.any(mask):
                    continue
                ch_pwr = float(np.mean(spec[mask]))
                snr = 10.0 * math.log10(ch_pwr / max(1e-12, med_floor))
                peaks.append((snr, 10.0 * math.log10(ch_pwr), fm_r))
        # Deduplicate nearby peaks (within 0.25 MHz keep strongest)
        peaks.sort(reverse=True)
        dedup = []
        for snr, pwr, fm_r in peaks:
            if all(abs(fm_r - x[2]) >= 0.25 for x in dedup):
                dedup.append((snr, pwr, fm_r))
            if len(dedup) >= 6:
                break
        scanned = [{"freq_mhz": round(x[2], 1), "snr_db": round(x[0], 1)} for x in dedup]
        if not dedup:
            raise RuntimeError("No local FM stations found in 88-108 MHz scan.")
        chosen_snr, chosen_pwr, chosen_mhz = dedup[0]

    # Tune 200 kHz below target frequency to keep carrier well away from SDR DC spike
    offset_hz = 200_000.0
    sdr.setFrequency(SoapySDR.SOAPY_SDR_RX, 0, float(chosen_mhz * 1e6) - offset_hz)
    chunk_n = mtu
    iq_chunk = np.zeros(chunk_n, dtype=np.complex64)
    warm = 0
    for _ in range(40):
        sr = sdr.readStream(stream, [iq_chunk], chunk_n, 0, 200000)
        if sr.ret > 0:
            warm += 1
            if warm >= 3:
                break
        else:
            time.sleep(0.015)

    total_rf_samples = int(round(duration_s * sr_rf))
    decim1 = 8  # 2,000,000 -> 250,000 Hz WFM baseband
    baseband_sr = sr_rf / decim1  # 250 kHz
    # 50 us European FM de-emphasis IIR coeff (clean for EU/global mono voice & music)
    dt = 1.0 / baseband_sr
    alpha_de = dt / (50e-6 + dt)
    audio_parts = []
    mpx_parts = []
    phase_acc = 0.0
    prev_z = np.complex64(1.0 + 0.0j)
    de_state = 0.0
    collected_rf = 0
    pwr_acc = []
    deadline = time.monotonic() + max(25.0, duration_s + 15.0)

    while collected_rf < total_rf_samples and time.monotonic() < deadline:
        sr = sdr.readStream(stream, [iq_chunk], chunk_n, 0, 200000)
        if sr.ret <= 0:
            time.sleep(0.015)
            continue
        n_use = min(sr.ret, total_rf_samples - collected_rf)
        n_use = (n_use // decim1) * decim1
        if n_use <= 0:
            break
        seg = iq_chunk[:n_use]
        t_idx = np.arange(n_use, dtype=np.float64)
        rot = np.exp(-1j * (2.0 * math.pi * offset_hz / sr_rf * t_idx + phase_acc)).astype(np.complex64)
        phase_acc = (phase_acc + 2.0 * math.pi * offset_hz * n_use / sr_rf) % (2.0 * math.pi)
        shifted = seg * rot
        # Decimate 2 MS/s -> 250 kHz by boxcar average (anti-aliases +/-125 kHz FM channel cleanly)
        bb = shifted.reshape(-1, decim1).mean(axis=1)
        if len(pwr_acc) < 8:
            pwr_acc.append(float(np.mean(np.abs(bb) ** 2)))
        # Polar WFM discriminator
        bb_ext = np.empty(len(bb) + 1, dtype=np.complex64)
        bb_ext[0] = prev_z
        bb_ext[1:] = bb
        prev_z = bb[-1]
        fm_demod = np.angle(bb_ext[1:] * np.conj(bb_ext[:-1])).astype(np.float32)
        mpx_parts.append(fm_demod)

        # Decimate 250 kHz -> ~16 kHz (factor 15 -> 16,666.7 Hz, then linear resample to exact audio_sr)
        d2 = 15
        m2 = (len(fm_demod) // d2) * d2
        if m2 > 0:
            blk = fm_demod[:m2].reshape(-1, d2).mean(axis=1)
            # Gentle 50us de-emphasis approximation at audio rate
            dt_a = d2 / baseband_sr
            a_a = dt_a / (50e-6 + dt_a)
            out_a = np.empty_like(blk)
            s_val = de_state
            for i in range(len(blk)):
                s_val = s_val + a_a * (float(blk[i]) - s_val)
                out_a[i] = s_val
            de_state = s_val
            audio_parts.append(out_a)
        collected_rf += n_use

    if not audio_parts:
        raise RuntimeError("No FM audio samples demodulated from SDRplay.")
    audio_raw = np.concatenate(audio_parts)
    # Remove DC offset and normalize peak safely to [-0.95, 0.95]
    audio_raw = audio_raw - float(np.mean(audio_raw))
    peak = float(np.max(np.abs(audio_raw))) + 1e-9
    audio_norm = np.clip(audio_raw / peak * 0.92, -1.0, 1.0)
    target_n = int(round(duration_s * audio_sr))
    x_old = np.linspace(0.0, 1.0, len(audio_norm))
    x_new = np.linspace(0.0, 1.0, target_n)
    audio_resamp = np.interp(x_new, x_old, audio_norm).astype(np.float32)
    i16_bytes = (audio_resamp * 32767.0).astype(np.int16).tobytes()
    if chosen_pwr is None and pwr_acc:
        chosen_pwr = 10.0 * math.log10(float(np.mean(pwr_acc)) + 1e-12)

    # Optional best-effort RDS decode via `redsea` when available on host (zero impact if absent)
    rds_station = ""
    rds_radiotext = ""
    import shutil as _shutil, subprocess as _subp
    redsea_bin = _shutil.which("redsea")
    if redsea_bin and mpx_parts:
        try:
            mpx_all = np.concatenate(mpx_parts)
            mpx_peak = float(np.max(np.abs(mpx_all))) + 1e-9
            mpx_i16 = np.clip(mpx_all / mpx_peak * 24000.0, -32767.0, 32767.0).astype(np.int16).tobytes()
            rp = _subp.run(
                [redsea_bin, "-r", str(int(baseband_sr)), "-u"],
                input=mpx_i16,
                capture_output=True,
                check=False,
                timeout=8.0,
            )
            for line in rp.stdout.decode("utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                ps = str(obj.get("ps") or "").strip()
                if ps and len(ps) >= len(rds_station):
                    rds_station = ps
                rt = str(obj.get("radiotext") or "").strip()
                if rt and len(rt) >= len(rds_radiotext):
                    rds_radiotext = rt
        except Exception:
            pass

    meta = {
        "freq_mhz": round(float(chosen_mhz), 1),
        "sample_rate_hz": int(audio_sr),
        "snr_db": round(float(chosen_snr), 1) if chosen_snr is not None else None,
        "signal_strength_db": round(float(chosen_pwr), 1) if chosen_pwr is not None else None,
        "rds_station": rds_station,
        "rds_radiotext": rds_radiotext,
        "scanned_candidates": scanned,
        "pcm_i16_bytes_len": len(i16_bytes),
    }
    hdr = (json.dumps(meta, ensure_ascii=False) + "\n").encode("utf-8")
    with os.fdopen(_out_fd, "wb") as _outf:
        _outf.write(hdr)
        _outf.write(i16_bytes)
        _outf.flush()
finally:
    sdr.deactivateStream(stream)
    sdr.closeStream(stream)
"""
    freq_arg = "AUTO" if freq_mhz is None else f"{float(freq_mhz):.3f}"
    py_candidates: list[str] = []
    env_py = os.environ.get("SILICENDENCE_SOAPY_PYTHON", "").strip()
    if env_py:
        py_candidates.append(env_py)
    micromamba_py = Path.home() / ".local" / "micromamba" / "envs" / "sdr" / "bin" / "python"
    if micromamba_py.is_file():
        py_candidates.append(str(micromamba_py))
    for cand in (sys.executable, "/opt/homebrew/bin/python3", "/usr/local/bin/python3", "python3"):
        if cand and cand not in py_candidates:
            py_candidates.append(cand)
    sub_env = dict(os.environ)
    mm_mod_dir = Path.home() / ".local" / "micromamba" / "envs" / "sdr" / "lib" / "SoapySDR" / "modules0.8"
    if mm_mod_dir.is_dir() and not sub_env.get("SOAPY_SDR_PLUGIN_PATH"):
        sub_env["SOAPY_SDR_PLUGIN_PATH"] = str(mm_mod_dir)
    last_err = ""
    for py_bin in py_candidates:
        try:
            proc = subprocess.run(
                [py_bin, "-c", script, freq_arg, f"{float(duration_s):.2f}", str(int(target_audio_sr))],
                capture_output=True,
                check=False,
                timeout=timeout_s,
                env=sub_env,
            )
        except (FileNotFoundError, subprocess.SubprocessError, OSError) as exc:
            last_err = str(exc)
            continue
        if proc.returncode != 0:
            last_err = proc.stderr.decode("utf-8", errors="replace").strip() or f"{py_bin} rc={proc.returncode}"
            continue
        out = proc.stdout
        nl = out.find(b"\n")
        if nl <= 0:
            last_err = "Malformed SDRplay FM helper output"
            continue
        meta = json.loads(out[:nl].decode("utf-8"))
        pcm_raw = out[nl + 1 :]
        n_i16 = len(pcm_raw) // 2
        ints = struct.unpack(f"<{n_i16}h", pcm_raw[: n_i16 * 2])
        pcm_floats = tuple(v / 32768.0 for v in ints)
        return LocalRFBroadcastSample(
            freq_mhz=float(meta["freq_mhz"]),
            sample_rate_hz=int(meta["sample_rate_hz"]),
            pcm_samples=pcm_floats,
            snr_db=float(meta["snr_db"]) if meta.get("snr_db") is not None else None,
            signal_strength_db=float(meta["signal_strength_db"]) if meta.get("signal_strength_db") is not None else None,
            rds_station=str(meta.get("rds_station") or ""),
            rds_radiotext=str(meta.get("rds_radiotext") or ""),
            driver="sdrplay",
            scanned_candidates=tuple(meta.get("scanned_candidates") or ()),
        )
    raise RuntimeError(f"Local SDRplay FM broadcast capture unavailable: {last_err}")


class LocalRFBroadcastTuner:
    """Host-local `SDRplay` real over-the-air FM broadcast tuner (`88.0–108.0 MHz`, `3 x 5s` blind capture)."""

    def __init__(
        self,
        *,
        capture_fn: Callable[[float | None, float], LocalRFBroadcastSample] | None = None,
    ) -> None:
        self._capture_fn = capture_fn

    async def capture_fm_broadcast(
        self,
        *,
        freq_mhz: float | None = None,
        duration_s: float = 15.0,
    ) -> LocalRFBroadcastSample:
        if freq_mhz is not None:
            f_val = float(freq_mhz)
            if not (87.5 <= f_val <= 108.0):
                raise ValueError(f"FM broadcast freq_mhz must lie in [87.5, 108.0] MHz (got {freq_mhz})")
        else:
            f_val = None

        eff_dur = max(3.0, min(20.0, float(duration_s)))
        if self._capture_fn is not None:
            return self._capture_fn(f_val, eff_dur)
        return await asyncio.to_thread(
            _capture_local_fm_via_soapysdr_helper,
            freq_mhz=f_val,
            duration_s=eff_dur,
        )


# ---------------------------------------------------------------------------
# Subcortical Predictive-Coding Sensory Transducer (Hard Invariants 3 & 6)
# ---------------------------------------------------------------------------

def _clamp01(v: Any, default: float = 0.5) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if math.isnan(f) or math.isinf(f):
        return default
    return max(0.0, min(1.0, f))


def parse_and_strip_subcortical_eval(
    raw_text: str,
    *,
    medium: str = "audio",
) -> tuple[str, dict[str, Any]]:
    """Extract internal `{regime, surprise, resolution, continue}` JSON, strip ALL scalars, and purify acoustic jargon."""
    text = str(raw_text or "").strip()
    meta: dict[str, Any] = {
        "regime": "intriguing_twist",
        "surprise": 0.5,
        "resolution": 0.5,
        "continue": True,
    }
    m = _TRAILING_JSON_BLOCK_RE.search(text)
    if m is None:
        m = _INLINE_JSON_SCORE_RE.search(text)
    if m is not None:
        try:
            obj = json.loads(m.group(1) if m.lastindex else m.group(0))
            if isinstance(obj, dict):
                raw_reg = str(obj.get("regime") or "").strip().lower()
                if raw_reg in VALID_SENSORY_REGIMES:
                    meta["regime"] = raw_reg
                if "surprise" in obj:
                    meta["surprise"] = _clamp01(obj["surprise"], 0.5)
                if "resolution" in obj:
                    meta["resolution"] = _clamp01(obj["resolution"], 0.5)
                if "continue" in obj:
                    meta["continue"] = bool(obj["continue"])
                elif meta["regime"] in ("bored_flat", "chaotic_noise"):
                    meta["continue"] = False
        except ValueError:
            pass

    # Strip JSON blocks and any explicit numeric score strings so ZERO pet-scalars ever enter Principal prompt!
    cleaned = _TRAILING_JSON_BLOCK_RE.sub("", text)
    cleaned = _INLINE_JSON_SCORE_RE.sub("", cleaned)
    cleaned = _SCALAR_LEAK_RE.sub("", cleaned)
    if str(medium or "audio").strip().lower() in ("audio", "radio", "local_rf"):
        cleaned = scrub_subcortical_acoustic_jargon(cleaned)
    cleaned = sanitize_untrusted_text(cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip(" \t\r\n,;:-—")
    return cleaned, meta


def build_trusted_sensory_projection_xml(
    *,
    qualitative_body: str,
    source: str = "pi_subcortical_subsidy",
    frames_label: str = "3/3",
    medium: str = "audio",
) -> str:
    """Wrap sanitized, zero-scalar, jargon-free qualitative perception in `<sensory_projection>` envelope."""
    attr_quotes = {'"': "&quot;"}
    safe_source = xml_escape(sanitize_untrusted_text(str(source or "pi_subcortical_subsidy").strip()), attr_quotes)
    safe_frames = xml_escape(sanitize_untrusted_text(str(frames_label or "1/1").strip()), attr_quotes)
    safe_medium = xml_escape(sanitize_untrusted_text(str(medium or "audio").strip()), attr_quotes)
    # Re-apply scalar strip, acoustic jargon scrubbing & reserved-tag sanitization defensively
    scrubbed, _ = parse_and_strip_subcortical_eval(qualitative_body, medium=medium)
    safe_body = xml_escape(scrubbed)
    return (
        f'<sensory_projection source="{safe_source}" medium="{safe_medium}" frames="{safe_frames}">\n'
        f"{safe_body}\n"
        "</sensory_projection>"
    )


@dataclass(frozen=True)
class SensoryProjectionResult:
    """Output of `SensoryTransducer`: qualitative `<sensory_projection>` for Principal + internal floats for drives."""

    qualitative_text: str
    projection_xml: str
    surprise: float  # INTERNAL ONLY -> NeuromodulatoryGateNetwork + telemetry; NEVER enters prompt
    resolution: float  # INTERNAL ONLY -> NeuromodulatoryGateNetwork + telemetry; NEVER enters prompt
    regime: str  # "bored_flat" | "chaotic_noise" | "intriguing_twist" | "aesthetic_groove" | "text_fallback"
    frames_processed: int
    total_frames: int
    early_stopped: bool
    pi_calls_made: int
    provider_used: str = ""
    model_used: str = ""
    medium: str = "audio"
    reveal_line: str = ""
    keyframe_data_uri: str | None = None

    def telemetry_dict(self) -> dict[str, Any]:
        return {
            "medium": self.medium,
            "regime": self.regime,
            "surprise": round(float(self.surprise), 4),
            "resolution": round(float(self.resolution), 4),
            "frames_processed": int(self.frames_processed),
            "total_frames": int(self.total_frames),
            "early_stopped": bool(self.early_stopped),
            "pi_calls_made": int(self.pi_calls_made),
            "provider_used": self.provider_used,
            "model_used": self.model_used,
        }


class SensoryTransducer:
    """Executes same-session frame-by-frame blind prediction -> reveal -> early-stop via MacBook `Pi RPC Bridge`."""

    def __init__(
        self,
        *,
        pi_client: PiRpcSensoryClient | None = None,
        frame_renderer: AcousticFrameRenderer | None = None,
        prefer_inline_audio: bool = False,
        native_audio_backend: NativeAudioSensoryBackend | None = None,
    ) -> None:
        self.pi_client = pi_client if pi_client is not None else PiRpcSensoryClient()
        self.frame_renderer = frame_renderer if frame_renderer is not None else AcousticFrameRenderer()
        # Note: Pi CLI 1.9.0 `agent-session.js -> image-process.js` strips `audio/wav` (`image/*` schema allowlist),
        # so default to 3-panel AcousticFrameRenderer PNG cards when falling back to Pi RPC; native `input_audio`
        # routes directly through `native_audio_backend` (Waystation `POST /v1/sensory/audio`).
        self.prefer_inline_audio = bool(prefer_inline_audio)
        self.native_audio_backend = native_audio_backend

    @staticmethod
    def _build_dsp_fallback_audio_result(
        cards: Sequence[AcousticFrameCard],
        *,
        medium: str,
        reveal_line: str,
        fallback_note: str = "",
    ) -> SensoryProjectionResult:
        lines: list[str] = []
        if cards:
            for card in cards:
                quiet_desc = (
                    "留白/停顿明显" if card.silence_ratio >= 0.25 else ("动态饱满" if card.rms_peak > 0.45 else "声场平稳")
                )
                lines.append(
                    f"[第 {card.frame_index} 拍 ({card.start_s:.0f}–{card.start_s + card.duration_s:.0f}s 盲听声学轮廓)] "
                    f"主调色彩偏向 {card.dominant_pitch_class}，整体{quiet_desc}。"
                )
        else:
            lines.append("[声学转导降级] 当前仅捕获到元数据或极短音频流，未能展开多帧盲听声学轮廓。")
        if fallback_note:
            lines.append(f"（皮层下多模态通道当前不可达，已静默降级为本地纯文本轮廓：{sanitize_untrusted_text(fallback_note)[:120]}）")
        if reveal_line:
            lines.append(f"[盲听后揭晓] {sanitize_untrusted_text(reveal_line)}")
        body = "\n".join(lines)
        total_f = max(1, len(cards))
        xml = build_trusted_sensory_projection_xml(
            qualitative_body=body,
            source="local_dsp_fallback",
            frames_label=f"{len(cards)}/{total_f}",
            medium=medium,
        )
        keyframe_uri = (
            f"data:image/png;base64,{cards[0].png_base64}" if cards else None
        )
        return SensoryProjectionResult(
            qualitative_text=body,
            projection_xml=xml,
            surprise=0.35,
            resolution=0.45,
            regime="text_fallback",
            frames_processed=len(cards),
            total_frames=total_f,
            early_stopped=False,
            pi_calls_made=0,
            provider_used="text_fallback",
            model_used="",
            medium=medium,
            reveal_line=reveal_line,
            keyframe_data_uri=keyframe_uri,
        )

    async def _transduce_audio_via_native_backend(
        self,
        cards: Sequence[AcousticFrameCard],
        *,
        medium: str,
        reveal_line: str,
    ) -> SensoryProjectionResult:
        """Same-session 3-beat native `input_audio` (`audio/wav`) blind listening for speech + music."""
        backend = self.native_audio_backend
        assert backend is not None

        def _extract_reply_text(resp: Mapping[str, Any]) -> tuple[str, str, str]:
            txt = str(resp.get("text") or "").strip()
            if not txt:
                choices = resp.get("choices") or []
                if choices and isinstance(choices[0], Mapping):
                    msg = choices[0].get("message") or {}
                    if isinstance(msg, Mapping):
                        txt = str(msg.get("content") or "").strip()
            if not txt:
                raise SensoryBridgeError("Native audio sensory backend returned empty text.")
            prov = str(resp.get("provider") or "waystation_native_audio").strip() or "waystation_native_audio"
            mdl = str(resp.get("model") or "google/gemini-3.8-flash").strip() or "google/gemini-3.8-flash"
            return txt, prov, mdl

        def _wav_user_msg(text_prompt: str, card: AcousticFrameCard) -> dict[str, Any]:
            return {
                "role": "user",
                "content": [
                    {"type": "text", "text": text_prompt},
                    {"type": "input_audio", "input_audio": {"data": card.wav_base64, "format": "wav"}},
                ],
            }

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _SUBCORTICAL_NATIVE_AUDIO_SYSTEM_PROMPT},
        ]
        audio_calls = 0
        f1 = cards[0]
        prompt_1 = (
            "【第 1 拍原生盲听（0–5 秒真实广播/电台原声，已隐去任何台标与歌名）】\n"
            "请以人耳亲耳听感，用 2~3 句自然鲜活的中文如实写下：\n"
            "① 声音质感、配器鼓点律动、旋律冷暖或无线电沙沙底噪；\n"
            "② 若听到人声播报、谈话或演唱，写出听到的语种/口音（如粤语、普通话、英语等）、说话人语气节奏，"
            "以及听清的大致话题或词句片段（严禁编造没听清的字词，严禁猜测台标歌名）。\n"
            "最后顺嘴说说你预期接下来第 2 拍（5–10 秒）会怎么往下走。"
        )
        messages.append(_wav_user_msg(prompt_1, f1))
        resp_1 = await backend.chat_with_audio(messages=messages, temperature=0.2, max_tokens=768)
        raw_1, used_provider, used_model = _extract_reply_text(resp_1)
        audio_calls += 1
        messages.append({"role": "assistant", "content": raw_1})
        desc_1, _ = parse_and_strip_subcortical_eval(raw_1, medium=medium)

        wire_frames: list[tuple[int, str, list[dict[str, str]], str]] = [
            (1, prompt_1, [{"type": "audio", "data": f1.wav_base64, "mimeType": "audio/wav"}], raw_1)
        ]
        frames_done = 1
        early_stopped = False
        surprise = 0.45
        resolution = 0.50
        regime = "intriguing_twist"
        narrative_parts = [f"[第 1 拍盲听] {desc_1}"]
        keyframe_card = f1

        if len(cards) >= 2:
            f2 = cards[1]
            prompt_2 = (
                "【第 2 拍原生盲听揭晓（5–10 秒真实原声，仍隐去歌名台标）】\n"
                "对比第 1 拍预期，先用 2~3 句自然中文写出声音变化（如有新听到的人声语种/口音、谈话话题/词句片段、歌词或乐器推进请如实写出，严禁编造），"
                "再按以下标准判定类别：\n"
                "- `bored_flat`（`\"continue\": false` 早停）：仅当确属缺乏音乐或语言信息量的死板机械循环或死寂时才选；\n"
                "- `chaotic_noise`（`\"continue\": false` 早停）：纯静电嘶声或完全听不清的无线电杂音干扰；\n"
                "- `aesthetic_groove`（`\"continue\": true`）：编曲连贯推进的乐曲，或有实质内容的电台人声播报/谈话；\n"
                "- `intriguing_twist`（`\"continue\": true`）：转调、新乐器切入或话题/语气明显转折。\n"
                "文中严禁写小数打分，最后另起一行只附内部 JSON：\n"
                '{"regime":"bored_flat|chaotic_noise|intriguing_twist|aesthetic_groove","surprise":0.0,"resolution":0.0,"continue":true}'
            )
            messages.append(_wav_user_msg(prompt_2, f2))
            resp_2 = await backend.chat_with_audio(messages=messages, temperature=0.2, max_tokens=768)
            raw_2, used_provider, used_model = _extract_reply_text(resp_2)
            audio_calls += 1
            messages.append({"role": "assistant", "content": raw_2})
            frames_done = 2
            wire_frames.append(
                (2, prompt_2, [{"type": "audio", "data": f2.wav_base64, "mimeType": "audio/wav"}], raw_2)
            )
            desc_2, eval_2 = parse_and_strip_subcortical_eval(raw_2, medium=medium)
            surprise = float(eval_2["surprise"])
            resolution = float(eval_2["resolution"])
            regime = str(eval_2["regime"])
            should_continue = bool(eval_2["continue"]) and regime not in ("bored_flat", "chaotic_noise")
            narrative_parts.append(f"[第 2 拍对比] {desc_2}")
            keyframe_card = f2

            if not should_continue:
                early_stopped = True
                narrative_parts.append("[皮层下早停] 第 2 拍确属无内容机械循环或静电杂音，已提前拧走换台，未再消耗第 3 拍。")
            elif len(cards) >= 3:
                f3 = cards[2]
                prompt_3 = (
                    "【第 3 拍原生盲听收束（10–15 秒真实原声）】\n"
                    "请用 2 句自然中文总结这段 15 秒广播最后如何推进、收束或留下余味"
                    "（若有人声继续补充听清的语种与话题/词句片段，严禁编造，严禁写数字打分或 JSON）。"
                )
                messages.append(_wav_user_msg(prompt_3, f3))
                resp_3 = await backend.chat_with_audio(messages=messages, temperature=0.2, max_tokens=512)
                raw_3, used_provider, used_model = _extract_reply_text(resp_3)
                audio_calls += 1
                frames_done = 3
                wire_frames.append(
                    (3, prompt_3, [{"type": "audio", "data": f3.wav_base64, "mimeType": "audio/wav"}], raw_3)
                )
                desc_3, _ = parse_and_strip_subcortical_eval(raw_3, medium=medium)
                narrative_parts.append(f"[第 3 拍收束] {desc_3}")

        if reveal_line:
            narrative_parts.append(f"[盲听后揭晓] {sanitize_untrusted_text(reveal_line)}")

        qualitative_body = "\n".join(p for p in narrative_parts if p.strip())
        xml = build_trusted_sensory_projection_xml(
            qualitative_body=qualitative_body,
            source="waystation_native_audio_subsidy",
            frames_label=f"{frames_done}/{len(cards)}",
            medium=medium,
        )
        wire_log = get_active_wire_logger()
        if wire_log is not None:
            for idx_f, (fi, pr_txt, media_list, raw_r) in enumerate(wire_frames):
                is_last_f = idx_f == len(wire_frames) - 1
                wire_log.log_subcortical_pi_sensory(
                    medium=medium,
                    provider=used_provider,
                    model=used_model,
                    frame_index=fi,
                    total_frames=len(cards),
                    prompt_text=pr_txt,
                    images=media_list,
                    raw_response=raw_r,
                    projection_xml=xml if is_last_f else None,
                    regime=regime if is_last_f else None,
                    early_stopped=early_stopped if is_last_f else False,
                )
        return SensoryProjectionResult(
            qualitative_text=qualitative_body,
            projection_xml=xml,
            surprise=surprise,
            resolution=resolution,
            regime=regime,
            frames_processed=frames_done,
            total_frames=len(cards),
            early_stopped=early_stopped,
            pi_calls_made=audio_calls,
            provider_used=used_provider,
            model_used=used_model,
            medium=medium,
            reveal_line=reveal_line,
            keyframe_data_uri=f"data:image/png;base64,{keyframe_card.png_base64}",
        )

    async def transduce_audio_pcm(
        self,
        samples: Sequence[float],
        *,
        sample_rate_hz: int,
        medium: str = "radio",
        reveal_line: str = "",
    ) -> SensoryProjectionResult:
        """Split PCM into `3 x 5s` blind frames; prefer native `input_audio` ear, fall back to `Pi RPC` PNG cards."""
        cards = self.frame_renderer.render_frames_from_pcm(samples, sample_rate_hz=sample_rate_hz)
        if not cards:
            return self._build_dsp_fallback_audio_result(cards, medium=medium, reveal_line=reveal_line)

        if (
            self.native_audio_backend is not None
            and self.native_audio_backend.is_configured
            and cards[0].wav_bytes
        ):
            try:
                return await self._transduce_audio_via_native_backend(
                    cards,
                    medium=medium,
                    reveal_line=reveal_line,
                )
            except Exception as exc:
                logger.warning(
                    "Native audio ear backend failed; falling back to Pi RPC acoustic frame cards: %s",
                    exc,
                )

        if not self.pi_client.is_configured:
            return self._build_dsp_fallback_audio_result(
                cards,
                medium=medium,
                reveal_line=reveal_line,
                fallback_note="未配置原生音频通道或 PI_SENSORY_BRIDGE_URL/TOKEN",
            )

        def _card_attachment(card: AcousticFrameCard, *, use_audio: bool) -> list[dict[str, str]]:
            if use_audio and card.wav_bytes:
                return [{"type": "image", "data": card.wav_base64, "mimeType": "audio/wav"}]
            return [{"type": "image", "data": card.png_base64, "mimeType": "image/png"}]

        session: PiSensorySessionHandle | None = None
        pi_calls = 0
        try:
            session = await self.pi_client.open_session(system_prompt=_SUBCORTICAL_AUDIO_SYSTEM_PROMPT)
            f1 = cards[0]
            use_inline_audio = bool(self.prefer_inline_audio and f1.wav_bytes)
            prompt_1 = (
                "【第 1 拍盲听（0–5 秒真实广播/电台声音，已隐去任何台标与歌名）】\n"
                "请直接以人耳听感，用 2~3 句自然鲜活的中文描述这 5 秒听见的声音质感（例如鼓点节拍的轻重弹性、"
                "低音贝斯与和弦的冷暖、人声呼吸/语速语气与大致语种感或乐器音色、是否有电台电流沙沙底噪），"
                "并说说耳朵顺着这股劲儿预期接下来第 2 拍（5–10 秒）声音会怎么往下走。"
                "（严禁出现帧卡、频谱、Mel、Chromagram、RMS、包络、条带、上图下图等任何图像渲染工程词！）"
            )
            att_1 = _card_attachment(f1, use_audio=use_inline_audio)
            raw_1 = await self.pi_client.send_prompt(
                session.session_id,
                prompt_1,
                images=att_1,
            )
            pi_calls += 1
            if use_inline_audio and any(
                omitted_kw in raw_1
                for omitted_kw in ("没有听到任何音频", "请提供音频", "未收到音频", "Image omitted", "没有音频")
            ):
                use_inline_audio = False
                att_1 = _card_attachment(f1, use_audio=False)
                raw_1 = await self.pi_client.send_prompt(
                    session.session_id,
                    prompt_1,
                    images=att_1,
                )
                pi_calls += 1
            desc_1, _ = parse_and_strip_subcortical_eval(raw_1, medium=medium)
            wire_frames: list[tuple[int, str, list[dict[str, str]], str]] = [
                (1, prompt_1, att_1, raw_1)
            ]

            frames_done = 1
            early_stopped = False
            surprise = 0.45
            resolution = 0.50
            regime = "intriguing_twist"
            narrative_parts = [f"[第 1 拍盲听] {desc_1}"]
            keyframe_card = f1

            if len(cards) >= 2:
                f2 = cards[1]
                prompt_2 = (
                    "【第 2 拍盲听揭晓（5–10 秒真实声音，仍隐去歌名台标）】\n"
                    "请以人耳听感对比这第 2 拍真实声音与你上一拍的预期，并严格按以下标准判定类别：\n"
                    "- `bored_flat`（`\"continue\": false` 早停）：**仅当**声音确属缺乏音乐或语言信息量的死板机械死循环、平直空洞无内容填充音或死寂时才选此项；\n"
                    "- `chaotic_noise`（`\"continue\": false` 早停）：刺耳纯静电嘶声或完全听不清的无线电杂音干扰；\n"
                    "- `aesthetic_groove`（`\"continue\": true` 继续听第 3 拍）：编曲连贯推进的正常乐曲，或有实质内容的电台人声谈话/播报（**哪怕平稳顺畅地印证了第 1 拍的律动或语流预期，只要有正常音乐/语言内容就应判为 `aesthetic_groove` 并继续听完**）；\n"
                    "- `intriguing_twist`（`\"continue\": true` 继续听第 3 拍）：遇到意外转调、切分留白、新乐器切入或主持人话题/语气突转。\n"
                    "先用 2~3 句纯定性自然中文写下人耳听感变化（文中严禁写任何小数打分，严禁出现帧卡、频谱、包络、条带、Chromagram、RMS 等工程词），最后另起一行只附内部 JSON：\n"
                    '{"regime":"bored_flat|chaotic_noise|intriguing_twist|aesthetic_groove","surprise":0.0,"resolution":0.0,"continue":true}'
                )
                att_2 = _card_attachment(f2, use_audio=use_inline_audio)
                raw_2 = await self.pi_client.send_prompt(
                    session.session_id,
                    prompt_2,
                    images=att_2,
                )
                pi_calls += 1
                frames_done = 2
                wire_frames.append(
                    (2, prompt_2, att_2, raw_2)
                )
                desc_2, eval_2 = parse_and_strip_subcortical_eval(raw_2, medium=medium)
                surprise = float(eval_2["surprise"])
                resolution = float(eval_2["resolution"])
                regime = str(eval_2["regime"])
                should_continue = bool(eval_2["continue"]) and regime not in ("bored_flat", "chaotic_noise")
                narrative_parts.append(f"[第 2 拍对比] {desc_2}")
                keyframe_card = f2

                if not should_continue:
                    early_stopped = True
                    narrative_parts.append("[皮层下早停] 第 2 拍确属无内容机械循环或静电杂音，已提前拧走换台，未再消耗第 3 拍。")
                elif len(cards) >= 3:
                    f3 = cards[2]
                    prompt_3 = (
                        "【第 3 拍盲听收束（10–15 秒真实声音）】\n"
                        "请直接以人耳听感用 2 句自然中文描述这段 15 秒声音最终如何推进、收束或留有余味"
                        "（严禁出现数字打分、JSON，或帧卡、频谱、包络、条带等任何工程词）。"
                    )
                    att_3 = _card_attachment(f3, use_audio=use_inline_audio)
                    raw_3 = await self.pi_client.send_prompt(
                        session.session_id,
                        prompt_3,
                        images=att_3,
                    )
                    pi_calls += 1
                    frames_done = 3
                    wire_frames.append(
                        (3, prompt_3, att_3, raw_3)
                    )
                    desc_3, _ = parse_and_strip_subcortical_eval(raw_3, medium=medium)
                    narrative_parts.append(f"[第 3 拍收束] {desc_3}")

            if reveal_line:
                narrative_parts.append(f"[盲听后揭晓] {sanitize_untrusted_text(reveal_line)}")

            qualitative_body = "\n".join(p for p in narrative_parts if p.strip())
            xml = build_trusted_sensory_projection_xml(
                qualitative_body=qualitative_body,
                source="pi_subcortical_subsidy",
                frames_label=f"{frames_done}/{len(cards)}",
                medium=medium,
            )
            wire_log = get_active_wire_logger()
            if wire_log is not None:
                for idx_f, (fi, pr_txt, imgs_list, raw_r) in enumerate(wire_frames):
                    is_last_f = idx_f == len(wire_frames) - 1
                    wire_log.log_subcortical_pi_sensory(
                        medium=medium,
                        provider=session.provider,
                        model=session.model,
                        frame_index=fi,
                        total_frames=len(cards),
                        prompt_text=pr_txt,
                        images=imgs_list,
                        raw_response=raw_r,
                        projection_xml=xml if is_last_f else None,
                        regime=regime if is_last_f else None,
                        early_stopped=early_stopped if is_last_f else False,
                    )
            return SensoryProjectionResult(
                qualitative_text=qualitative_body,
                projection_xml=xml,
                surprise=surprise,
                resolution=resolution,
                regime=regime,
                frames_processed=frames_done,
                total_frames=len(cards),
                early_stopped=early_stopped,
                pi_calls_made=pi_calls,
                provider_used=session.provider,
                model_used=session.model,
                medium=medium,
                reveal_line=reveal_line,
                keyframe_data_uri=f"data:image/png;base64,{keyframe_card.png_base64}",
            )
        except SensoryBridgeError as exc:
            logger.warning("Pi sensory audio transduction degraded to text fallback: %s", exc)
            return self._build_dsp_fallback_audio_result(
                cards,
                medium=medium,
                reveal_line=reveal_line,
                fallback_note=str(exc),
            )
        finally:
            if session is not None:
                await self.pi_client.close_session(session.session_id)

    async def transduce_audio_bytes(
        self,
        audio_bytes: bytes,
        *,
        medium: str = "radio",
        reveal_line: str = "",
    ) -> SensoryProjectionResult:
        """Decode compressed/WAV stream bytes and run blind multi-frame acoustic transduction."""
        pcm, sr = await asyncio.to_thread(self.frame_renderer.decode_audio_bytes_to_pcm, audio_bytes)
        return await self.transduce_audio_pcm(pcm, sample_rate_hz=sr, medium=medium, reveal_line=reveal_line)

    async def transduce_visual_frames(
        self,
        frames: Sequence[tuple[bytes, str, str]],
        *,
        medium: str = "social",
        reveal_line: str = "",
    ) -> SensoryProjectionResult:
        """Run same-session frame-by-frame blind visual transduction on `(img_bytes, mime_type, caption_snippet)`."""
        valid_frames = [
            (img_b, mime, sanitize_untrusted_text(cap)[:320])
            for img_b, mime, cap in frames[:3]
            if img_b and mime.startswith("image/")
        ]
        if not valid_frames:
            body = f"[视觉感官略过] 本条动态未附可解析图像帧。\n[附注] {sanitize_untrusted_text(reveal_line)}" if reveal_line else "[视觉感官略过] 未附可解析图像帧。"
            return SensoryProjectionResult(
                qualitative_text=body,
                projection_xml=build_trusted_sensory_projection_xml(
                    qualitative_body=body,
                    source="local_dsp_fallback",
                    frames_label="0/0",
                    medium=medium,
                ),
                surprise=0.25,
                resolution=0.45,
                regime="text_fallback",
                frames_processed=0,
                total_frames=0,
                early_stopped=False,
                pi_calls_made=0,
                provider_used="text_fallback",
                medium=medium,
                reveal_line=reveal_line,
            )

        first_b64 = base64.b64encode(valid_frames[0][0]).decode("ascii")
        first_uri = f"data:{valid_frames[0][1]};base64,{first_b64}"

        if not self.pi_client.is_configured:
            body = (
                f"[视觉帧降级] 抓到 {len(valid_frames)} 张配图，但皮层下多模态桥未配置。"
                + (f"\n[附注] {sanitize_untrusted_text(reveal_line)}" if reveal_line else "")
            )
            return SensoryProjectionResult(
                qualitative_text=body,
                projection_xml=build_trusted_sensory_projection_xml(
                    qualitative_body=body,
                    source="local_dsp_fallback",
                    frames_label=f"0/{len(valid_frames)}",
                    medium=medium,
                ),
                surprise=0.30,
                resolution=0.45,
                regime="text_fallback",
                frames_processed=0,
                total_frames=len(valid_frames),
                early_stopped=False,
                pi_calls_made=0,
                provider_used="text_fallback",
                medium=medium,
                reveal_line=reveal_line,
                keyframe_data_uri=first_uri,
            )

        session: PiSensorySessionHandle | None = None
        pi_calls = 0
        try:
            session = await self.pi_client.open_session(system_prompt=_SUBCORTICAL_VISUAL_SYSTEM_PROMPT)
            img1_b, mime1, cap1 = valid_frames[0]
            b64_1 = base64.b64encode(img1_b).decode("ascii")
            prompt_1 = (
                f"【第 1 帧盲看】引子：{cap1 or '(无文字引子)'}\n"
                "请用 2~3 句具体中文描述你在这张图里看到的真实画面主体、细节、商品标价/文字线索与氛围，"
                "并说出你对下一帧或正文发展的预期（禁止寒暄）。"
            )
            raw_1 = await self.pi_client.send_prompt(
                session.session_id,
                prompt_1,
                images=[{"type": "image", "data": b64_1, "mimeType": mime1}],
            )
            pi_calls += 1
            desc_1, _ = parse_and_strip_subcortical_eval(raw_1, medium=medium)
            wire_v_frames: list[tuple[int, str, list[dict[str, str]], str]] = [
                (1, prompt_1, [{"type": "image", "data": b64_1, "mimeType": mime1}], raw_1)
            ]
            narrative_parts = [f"[第 1 帧盲看] {desc_1}"]
            frames_done = 1
            early_stopped = False
            surprise = 0.50
            resolution = 0.55
            regime = "intriguing_twist"

            if len(valid_frames) >= 2:
                img2_b, mime2, cap2 = valid_frames[1]
                b64_2 = base64.b64encode(img2_b).decode("ascii")
                prompt_2 = (
                    f"【第 2 帧揭晓】补充片段：{cap2 or '(无)'}\n"
                    "对比第 1 帧预期与第 2 帧实景，用 2 句纯定性中文写下反差或延伸体感（文中禁止小数或打分），"
                    '最后另起一行只附内部 JSON：{"regime":"bored_flat|chaotic_noise|intriguing_twist|aesthetic_groove","surprise":0.0,"resolution":0.0,"continue":true}'
                )
                raw_2 = await self.pi_client.send_prompt(
                    session.session_id,
                    prompt_2,
                    images=[{"type": "image", "data": b64_2, "mimeType": mime2}],
                )
                pi_calls += 1
                frames_done = 2
                wire_v_frames.append((2, prompt_2, [{"type": "image", "data": b64_2, "mimeType": mime2}], raw_2))
                desc_2, eval_2 = parse_and_strip_subcortical_eval(raw_2, medium=medium)
                surprise = float(eval_2["surprise"])
                resolution = float(eval_2["resolution"])
                regime = str(eval_2["regime"])
                should_continue = bool(eval_2["continue"]) and regime not in ("bored_flat", "chaotic_noise")
                narrative_parts.append(f"[第 2 帧对比] {desc_2}")
                if not should_continue:
                    early_stopped = True
                    narrative_parts.append("[皮层下早停] 后续画面流于平庸重复或杂乱营销，已提前划走。")
                elif len(valid_frames) >= 3:
                    img3_b, mime3, cap3 = valid_frames[2]
                    b64_3 = base64.b64encode(img3_b).decode("ascii")
                    prompt_3 = f"【第 3 帧收束】补充：{cap3 or '(无)'}\n用 2 句纯定性中文总结收尾视觉印象（禁止数字打分与 JSON）。"
                    raw_3 = await self.pi_client.send_prompt(
                        session.session_id,
                        prompt_3,
                        images=[{"type": "image", "data": b64_3, "mimeType": mime3}],
                    )
                    pi_calls += 1
                    frames_done = 3
                    wire_v_frames.append((3, prompt_3, [{"type": "image", "data": b64_3, "mimeType": mime3}], raw_3))
                    desc_3, _ = parse_and_strip_subcortical_eval(raw_3, medium=medium)
                    narrative_parts.append(f"[第 3 帧收束] {desc_3}")

            if reveal_line:
                narrative_parts.append(f"[盲看后揭晓] {sanitize_untrusted_text(reveal_line)}")

            body = "\n".join(p for p in narrative_parts if p.strip())
            xml = build_trusted_sensory_projection_xml(
                qualitative_body=body,
                source="pi_subcortical_subsidy",
                frames_label=f"{frames_done}/{len(valid_frames)}",
                medium=medium,
            )
            wire_log = get_active_wire_logger()
            if wire_log is not None:
                for idx_f, (fi, pr_txt, imgs_list, raw_r) in enumerate(wire_v_frames):
                    is_last_f = idx_f == len(wire_v_frames) - 1
                    wire_log.log_subcortical_pi_sensory(
                        medium=medium,
                        provider=session.provider,
                        model=session.model,
                        frame_index=fi,
                        total_frames=len(valid_frames),
                        prompt_text=pr_txt,
                        images=imgs_list,
                        raw_response=raw_r,
                        projection_xml=xml if is_last_f else None,
                        regime=regime if is_last_f else None,
                        early_stopped=early_stopped if is_last_f else False,
                    )
            return SensoryProjectionResult(
                qualitative_text=body,
                projection_xml=xml,
                surprise=surprise,
                resolution=resolution,
                regime=regime,
                frames_processed=frames_done,
                total_frames=len(valid_frames),
                early_stopped=early_stopped,
                pi_calls_made=pi_calls,
                provider_used=session.provider,
                model_used=session.model,
                medium=medium,
                reveal_line=reveal_line,
                keyframe_data_uri=first_uri,
            )
        except SensoryBridgeError as exc:
            logger.warning("Pi sensory visual transduction degraded: %s", exc)
            body = (
                f"[视觉转导降级] 抓到 {len(valid_frames)} 张配图，但多模态通道暂不可达（{sanitize_untrusted_text(str(exc))[:100]}）。"
                + (f"\n[附注] {sanitize_untrusted_text(reveal_line)}" if reveal_line else "")
            )
            return SensoryProjectionResult(
                qualitative_text=body,
                projection_xml=build_trusted_sensory_projection_xml(
                    qualitative_body=body,
                    source="local_dsp_fallback",
                    frames_label=f"0/{len(valid_frames)}",
                    medium=medium,
                ),
                surprise=0.30,
                resolution=0.45,
                regime="text_fallback",
                frames_processed=0,
                total_frames=len(valid_frames),
                early_stopped=False,
                pi_calls_made=pi_calls,
                provider_used="text_fallback",
                medium=medium,
                reveal_line=reveal_line,
                keyframe_data_uri=first_uri,
            )
        finally:
            if session is not None:
                await self.pi_client.close_session(session.session_id)


__all__ = [
    "AcousticFrameCard",
    "AcousticFrameRenderer",
    "DEFAULT_PI_SENSORY_PROVIDERS",
    "FORBIDDEN_ACOUSTIC_JARGON_MARKERS",
    "LocalRFBroadcastSample",
    "LocalRFBroadcastTuner",
    "NativeAudioSensoryBackend",
    "PiRpcSensoryClient",
    "PiSensoryConfig",
    "PiSensorySessionHandle",
    "SensoryBridgeError",
    "SensoryProjectionResult",
    "SensoryTransducer",
    "VALID_SENSORY_REGIMES",
    "WaystationNativeAudioSensoryBackend",
    "build_trusted_sensory_projection_xml",
    "encode_pcm_16k_wav",
    "iter_strict_lf_bytes",
    "load_pi_sensory_config",
    "parse_and_strip_subcortical_eval",
    "resolve_ffmpeg_binary",
    "scrub_subcortical_acoustic_jargon",
]
