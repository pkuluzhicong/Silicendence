"""100% offline unit tests for Iteration A8.2:
1. Fault-tolerant live MP3/AAC/HLS decoding (`resolve_ffmpeg_binary`, truncated PCM retention, `#EXTM3U` HLS)
   and Mother-Port subsidized `Waystation POST /v1/sensory/audio` + `SensoryTransducer` native `audio/wav` ear
   (speech + music blind listening, Beat-2 early stop, `<AUDIO sha256=...>` wire log, Pi RPC PNG fallback).
2. Native `/completions` User-slot anti-repeat annealing (`上次留话` first-turn gating, non-overwrite `last_note`,
   `sim >= 0.85` / `amnesia >= 0.75 & sim >= 0.58` pre-dispatch interception, `temp=0.65` + `presence/frequency=0.55`
   resample & Desk Hub backoff).
3. `W1` full 6-pair (12-message) working memory, `folded_cycle_breadcrumbs`, protected `W1` no-clear close exit,
   and precise HTTP 402 / Governor mediation `<day_trace>` summary.
4. Sticky in-window continuation (skip `desk_select`, max 2 direct continuations / 3-step dwell), same-name active
   workspace reuse, tightened `has_pending_action_before_exit`, Node A `needs_executor_dispatch < 0.40` zero-dispatch
   monologue gate, Node B `executed_tools_meta["excerpt"]` + cross-tool hallucination gate, and `FRONTIER.md`
   initial placeholder stripping.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import random
import sqlite3
import struct
import subprocess
from typing import Any

import httpx
import pytest

from harness.config import DataPaths, HarnessConfig, ModelSpec
from harness.context import TurnMessage
from harness.decision import (
    GeminiDecisionRouter,
    HeuristicDecisionBackend,
    NODE_A_QUESTIONS,
    NODE_B_QUESTIONS,
    build_anti_repeat_annealing_proprioception,
    compute_utterance_repeat_similarity,
    has_deterministic_pending_action_cue,
    should_trigger_anti_repeat_annealing,
    summarize_result_oriented_day_trace,
)
from harness.executor import (
    BuiltinExecutorHarness,
    _briefing_claims_unexecuted_external_category,
    _extract_tool_evidence_excerpt,
)
from harness.external import ExternalTextFetcher
from harness.gateway import strip_initial_frontier_placeholders
from harness.git_repo import initialize_data_dir
from harness.ledger import MetabolicLedger
from harness.llm import (
    LLMRequest,
    LLMResponse,
    LLMUsage,
    MockLLMAdapter,
    OpenAICompatibleAdapter,
    RawCompletionRequest,
    RawCompletionResponse,
    ToolCallRecord,
)
from harness.loop import HarnessRunner
from harness.neuromodulation import NeuromodulatoryGateNetwork, compute_somatic_sensor_vector
from harness.principal import build_genesis_awakening_dialogue, execute_workspace_tree_wake_turn
from harness.sensory import (
    AcousticFrameRenderer,
    PiRpcSensoryClient,
    SensoryTransducer,
    WaystationNativeAudioSensoryBackend,
    encode_pcm_16k_wav,
    resolve_ffmpeg_binary,
)
from harness.signer import initialize_genesis_keystore
from harness.vault_store import VaultReader
from harness.wire_log import (
    WireTranscriptLogger,
    export_context_transcript,
    reconstruct_exact_prompt_from_delta_log,
    scrub_wire_value,
    wire_logging_context,
)
from harness.workspaces import (
    OpenWorkspace,
    WorkspaceCapabilityFlags,
    WorkspaceRegistry,
    create_default_seed_workspaces,
)
from traveler.home import HomePortManager
from traveler.runner import (
    DEFAULT_TRAVELER_CREED_PATH,
    INITIAL_TRAVELER_FRONTIER_TEMPLATE,
    TravelerRunner,
    initialize_traveler_data_dir,
)
from waystation.auth import HDR_ORGAN_OUTPUT_TOKENS, HDR_ORGAN_SUBSIDIZED
from waystation.client import WaystationPaymentClient
from waystation.ledger import WaystationLedger
from waystation.server import WaystationApp, WaystationConfig


class _ManualClock:
    def __init__(self, dt: datetime) -> None:
        self._dt = dt

    def __call__(self) -> datetime:
        return self._dt

    def advance_s(self, secs: float) -> None:
        from datetime import timedelta

        self._dt = self._dt + timedelta(seconds=secs)


def _make_sine_pcm(duration_s: float = 15.0, sr: int = 16000, freq_hz: float = 440.0) -> list[float]:
    n = int(round(duration_s * sr))
    return [0.35 * math.sin(2.0 * math.pi * freq_hz * i / float(sr)) for i in range(n)]


def _make_ds_spec() -> ModelSpec:
    return ModelSpec(
        provider="openai_compatible",
        model="deepseek/deepseek-v3.2",
        family="deepseek",
        base_url="https://mock.local/v1",
        input_cost_per_1m_usd=0.26,
        output_cost_per_1m_usd=0.38,
        cached_input_cost_per_1m_usd=0.13,
        temperature=0.25,
    )


def _make_mirror_spec() -> ModelSpec:
    return ModelSpec(
        provider="openai_compatible",
        model="google/gemini-3.8-flash",
        family="gemini",
        base_url="https://mock.local/v1",
        input_cost_per_1m_usd=0.75,
        output_cost_per_1m_usd=3.75,
        cached_input_cost_per_1m_usd=0.075,
        temperature=0.1,
    )


def _make_i16_bytes(samples: list[float]) -> bytes:
    ints = [max(-32768, min(32767, int(round(s * 32767.0)))) for s in samples]
    return struct.pack(f"<{len(ints)}h", *ints)


def _make_test_paths(tmp_path: Path, name: str = "inst") -> DataPaths:
    return DataPaths.from_root(tmp_path / name)


# ============================================================================
# 1. Fault-Tolerant Live Decoding, HLS `.m3u8`, `/v1/sensory/audio` & Native Ear
# ============================================================================


def test_a8_2_resolve_ffmpeg_and_truncated_live_stream_pcm_retention(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_ffmpeg.chmod(0o755)

    monkeypatch.setattr("harness.sensory.shutil.which", lambda _name: None)
    monkeypatch.setattr("harness.sensory.Path.home", lambda: tmp_path / "fake_home")
    local_bin = tmp_path / "fake_home" / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    local_ff = local_bin / "ffmpeg"
    local_ff.write_text("#!/bin/sh\n", encoding="utf-8")
    local_ff.chmod(0o755)

    assert resolve_ffmpeg_binary() == str(local_ff)

    renderer = AcousticFrameRenderer(target_sample_rate_hz=16000)

    # Case A: truncated live MP3/AAC emits 4.0s PCM (128,000 bytes) then exits returncode=1 -> MUST retain PCM!
    pcm_4s = _make_i16_bytes(_make_sine_pcm(4.0, sr=16000))

    def _fake_run_truncated(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(args=["ffmpeg"], returncode=1, stdout=pcm_4s, stderr=b"trunc frame")

    monkeypatch.setattr("harness.sensory.subprocess.run", _fake_run_truncated)
    decoded, sr = renderer.decode_audio_bytes_to_pcm(b"FAKE_TRUNCATED_MP3_BYTES" * 100)
    assert sr == 16000
    assert len(decoded) == 64000  # full 4.0s preserved!

    # Case B: returncode=1 with < 1.5s PCM (0.8s = 12,800 samples) -> MUST reject as decode failure!
    pcm_08s = _make_i16_bytes(_make_sine_pcm(0.8, sr=16000))

    def _fake_run_short(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(args=["ffmpeg"], returncode=1, stdout=pcm_08s, stderr=b"bad header")

    monkeypatch.setattr("harness.sensory.subprocess.run", _fake_run_short)
    decoded_short, _ = renderer.decode_audio_bytes_to_pcm(b"BAD_STREAM")
    assert decoded_short == []


@pytest.mark.asyncio
async def test_a8_2_hls_m3u8_master_and_media_playlist_sampling(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    master_m3u8 = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=128000\n"
        "audio/live.m3u8\n"
    ).encode("utf-8")
    media_m3u8 = (
        "#EXTM3U\n"
        "#EXT-X-TARGETDURATION:5\n"
        "#EXTINF:5.0,\nseg01.aac\n"
        "#EXTINF:5.0,\nseg02.aac\n"
        "#EXTINF:5.0,\nseg03.aac\n"
    ).encode("utf-8")

    requested_urls: list[str] = []

    def _hls_handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        requested_urls.append(u)
        if u.endswith("/master.m3u8"):
            return httpx.Response(
                200,
                headers={"content-type": "application/vnd.apple.mpegurl"},
                content=master_m3u8,
            )
        if u.endswith("/audio/live.m3u8"):
            return httpx.Response(
                200,
                headers={"content-type": "application/vnd.apple.mpegurl"},
                content=media_m3u8,
            )
        if u.endswith(".aac"):
            seg_tag = u.rsplit("/", 1)[-1].encode("ascii")
            return httpx.Response(200, headers={"content-type": "audio/aac"}, content=b"AAC_" + seg_tag + b"_FRAME")
        return httpx.Response(404)

    fetcher = ExternalTextFetcher(
        transport=httpx.MockTransport(_hls_handler),
    )
    res = await fetcher.sample_audio_stream("https://radio.example.org/hls/master.m3u8")
    assert res["ok"] is True
    assert res["is_hls"] is True
    assert res["hls_segments_fetched"] == 3
    assert b"AAC_seg01.aac_FRAME" in res["audio_bytes"]
    assert b"AAC_seg02.aac_FRAME" in res["audio_bytes"]
    assert b"AAC_seg03.aac_FRAME" in res["audio_bytes"]
    assert any(u.endswith("/audio/live.m3u8") for u in requested_urls)


@pytest.mark.asyncio
async def test_a8_2_waystation_sensory_audio_zero_deduction_and_schema_migration(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws_audio"
    ws_dir.mkdir(parents=True, exist_ok=True)
    # Create legacy SQLite DB missing `organ_output_tokens` to verify idempotent ALTER TABLE migration
    legacy_db = ws_dir / "waystation.sqlite3"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """
        CREATE TABLE organ_subsidized_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            traveler_id TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            requested_model TEXT NOT NULL,
            response_model TEXT NOT NULL,
            organ_input_tokens INTEGER NOT NULL DEFAULT 0,
            organ_cost_nano_usd INTEGER NOT NULL DEFAULT 0,
            balance_after_nano_usd INTEGER NOT NULL DEFAULT 0,
            created_at_utc TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    ledger = WaystationLedger(ws_dir)
    # Confirm migration added `organ_output_tokens`
    conn_chk = sqlite3.connect(str(legacy_db))
    cols = {r[1] for r in conn_chk.execute("PRAGMA table_info(organ_subsidized_events);").fetchall()}
    conn_chk.close()
    assert "organ_output_tokens" in cols

    ks_dir = tmp_path / "traveler_ks"
    ks_dir.mkdir(parents=True, exist_ok=True)
    genesis_rec = initialize_genesis_keystore(
        ks_dir,
        entity_id="voyager-ear-test",
        allow_os_entropy_only=True,
    )
    ledger.register_traveler(
        traveler_id="voyager-ear-test",
        genesis_pubkey=genesis_rec.genesis_pubkey,
        payment_wallet_address="0x1111111111111111111111111111111111111111",
        allowed_network="eip155:137",
    )
    ledger.credit_topup(
        chain_id=137,
        asset_address="0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        nonce_hex="0x" + "aa" * 32,
        traveler_id="voyager-ear-test",
        from_address="0x1111111111111111111111111111111111111111",
        to_address="0x2222222222222222222222222222222222222222",
        atomic_amount=500_000,
        tx_hash="0x" + "bb" * 32,
    )

    seen_or_payloads: list[dict[str, Any]] = []

    def _or_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            seen_or_payloads.append(body)
            assert request.headers["authorization"] == "Bearer sk-organ-test-only"
            return httpx.Response(
                200,
                json={
                    "model": "google/gemini-3.8-flash",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "听到粤语男主持语气平稳地在播报傍晚交通和天气，底噪极轻。",
                            }
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 420,
                        "completion_tokens": 38,
                        "cost": 0.00045,
                    },
                },
            )
        return httpx.Response(404)

    ws_cfg = WaystationConfig(
        version="silicendence-waystation-v1",
        treasury_address="0x2222222222222222222222222222222222222222",
        allowed_networks=("eip155:137",),
    )
    app = WaystationApp(
        config=ws_cfg,
        ledger=ledger,
        openrouter_organ_api_key="sk-organ-test-only",
        upstream_transport=httpx.MockTransport(_or_handler),
    )

    async def _ws_dispatch(request: httpx.Request) -> httpx.Response:
        ws_resp = await app.handle_http(
            method=request.method,
            path=request.url.path,
            headers=dict(request.headers),
            body=request.content,
        )
        return httpx.Response(ws_resp.status_code, headers=ws_resp.headers, content=ws_resp.body_bytes)

    receipts_log = tmp_path / "receipts.jsonl"
    client = WaystationPaymentClient(
        waystation_url="https://waystation.test.invalid",
        keystore_dir=ks_dir,
        receipts_log_path=receipts_log,
        transport=httpx.MockTransport(_ws_dispatch),
    )

    wav_b64 = base64.b64encode(encode_pcm_16k_wav(_make_sine_pcm(1.0, sr=16000))).decode("ascii")
    out = await client.post_sensory_audio(
        messages=[
            {"role": "system", "content": "听觉皮层"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "听听这段"},
                    {"type": "input_audio", "input_audio": {"data": wav_b64, "format": "wav"}},
                ],
            },
        ]
    )
    assert out["organ_subsidized"] is True
    assert out["traveler_billed_cost_usd"] == 0.0
    assert out["organ_input_tokens"] == 420
    assert out["organ_output_tokens"] == 38
    assert "粤语男主持" in out["text"]
    assert seen_or_payloads[0]["model"] == "google/gemini-3.8-flash"

    # Traveler personal balance MUST be 100% untouched ($0.500000)
    summary = ledger.build_traveler_settlement_summary("voyager-ear-test")
    assert summary["remaining_prepaid_nano_usd"] == 500_000_000
    assert summary["total_spent_nano_usd"] == 0
    assert summary["organ_subsidized_sensory_audio"]["call_count"] == 1
    assert summary["organ_subsidized_sensory_audio"]["organ_input_tokens"] == 420
    assert summary["organ_subsidized_sensory_audio"]["organ_output_tokens"] == 38
    assert summary["organ_subsidized_sensory_audio"]["organ_cost_nano_usd"] == 450_000
    assert summary["organ_subsidized_sensory_audio"]["traveler_billed_cost_usd"] == 0.0
    # Receipts log MUST contain ZERO raw base64 audio bytes
    receipt_txt = receipts_log.read_text(encoding="utf-8")
    assert wav_b64[:32] not in receipt_txt
    assert "sensory_audio_organ" in receipt_txt
    assert HDR_ORGAN_SUBSIDIZED and HDR_ORGAN_OUTPUT_TOKENS


@pytest.mark.asyncio
async def test_a8_2_native_audio_transducer_speech_early_stop_wire_log_and_pi_fallback(tmp_path: Path) -> None:
    inst_dir = tmp_path / "inst_wire"
    wire_dir = inst_dir / "logs" / "wire"
    wire_dir.mkdir(parents=True, exist_ok=True)
    wl = WireTranscriptLogger(wire_dir, default_cycle_id=9)
    pcm_15s = _make_sine_pcm(15.0, sr=16000)

    # Part A: 3-beat speech + music native ear + `<AUDIO sha256=...>` wire log verification
    class _FakeNativeSpeechBackend:
        def __init__(self) -> None:
            self.calls = 0

        @property
        def is_configured(self) -> bool:
            return True

        async def chat_with_audio(self, *, messages: Any, temperature: float = 0.2, max_tokens: int = 768) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                assert len(messages) == 2
                return {
                    "text": "听到温和的粤语女主持人聊起西关老茶楼早市，背景垫着轻柔吉他，预期下一拍继续聊。",
                    "provider": "waystation_native_audio",
                    "model": "google/gemini-3.8-flash",
                }
            if self.calls == 2:
                assert len(messages) == 4
                return {
                    "text": (
                        "粤语女声语气转轻快，提到街坊点心和老铺子搬迁，旋律铺陈顺畅。\n"
                        '{"regime":"aesthetic_groove","surprise":0.35,"resolution":0.82,"continue":true}'
                    ),
                    "provider": "waystation_native_audio",
                    "model": "google/gemini-3.8-flash",
                }
            return {
                "text": "尾段男声接话笑了几声，背景吉他渐弱收尾。",
                "provider": "waystation_native_audio",
                "model": "google/gemini-3.8-flash",
            }

    speech_backend = _FakeNativeSpeechBackend()
    td = SensoryTransducer(native_audio_backend=speech_backend)
    with wire_logging_context(wl):
        res = await td.transduce_audio_pcm(pcm_15s, sample_rate_hz=16000, medium="radio", reveal_line="RTHK Radio 1")

    assert res.frames_processed == 3
    assert res.early_stopped is False
    assert res.regime == "aesthetic_groove"
    assert res.provider_used == "waystation_native_audio"
    assert 'source="waystation_native_audio_subsidy"' in res.projection_xml
    assert "粤语女主持" in res.projection_xml
    assert "surprise" not in res.projection_xml.lower()

    wire_file = inst_dir / "logs" / "wire" / "cycle-0009-wire.jsonl"
    recs = [json.loads(ln) for ln in wire_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    sens_recs = [r for r in recs if r["kind"] == "subcortical_pi_sensory"]
    assert len(sens_recs) == 3
    assert sens_recs[0]["images"][0].startswith("<AUDIO sha256=")
    assert "mime=audio/wav>" in sens_recs[0]["images"][0]
    rebuilt = reconstruct_exact_prompt_from_delta_log(wire_file, verify_sha256=True)
    assert all(r["verified_sha256"] for r in rebuilt)

    # Check scrub_wire_value redacts input_audio base64
    scrubbed = scrub_wire_value({"type": "input_audio", "input_audio": {"data": "A" * 64, "format": "wav"}})
    assert scrubbed["input_audio"]["data"].startswith("<AUDIO sha256=")

    # Part B: Beat-2 static noise early stop (`chaotic_noise`)
    class _FakeStaticBackend:
        def __init__(self) -> None:
            self.calls = 0

        @property
        def is_configured(self) -> bool:
            return True

        async def chat_with_audio(self, **_kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                return {"text": "一阵沙沙静电电流底噪。"}
            return {
                "text": (
                    "依旧全是刺耳白噪无任何人声。\n"
                    '{"regime":"chaotic_noise","surprise":0.10,"resolution":0.10,"continue":false}'
                )
            }

    static_backend = _FakeStaticBackend()
    res_stop = await SensoryTransducer(native_audio_backend=static_backend).transduce_audio_pcm(
        pcm_15s,
        sample_rate_hz=16000,
        medium="radio",
    )
    assert static_backend.calls == 2
    assert res_stop.early_stopped is True
    assert res_stop.frames_processed == 2
    assert res_stop.regime == "chaotic_noise"

    # Part C: Native backend failure smoothly falls back to `Pi RPC` PNG frame cards!
    class _FailingNativeBackend:
        @property
        def is_configured(self) -> bool:
            return True

        async def chat_with_audio(self, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("upstream 503 audio temporarily unavailable")

    pi_mime_seen: list[str] = []

    def _pi_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sessions" and request.method == "POST":
            return httpx.Response(200, json={"session_id": "s-fb-1", "provider": "google-ai-ultra", "model": "gemini-4-neon"})
        if request.url.path.endswith("/prompt"):
            body = json.loads(request.content.decode("utf-8"))
            for img in body.get("images") or []:
                pi_mime_seen.append(img.get("mimeType", ""))
            txt = (
                '平稳的鼓点和温暖和弦。\n{"regime":"aesthetic_groove","surprise":0.3,"resolution":0.7,"continue":true}'
                if len(pi_mime_seen) == 2
                else "柔和器乐律动推进。"
            )
            ndjson = json.dumps({"type": "message_end", "message": {"role": "assistant", "content": txt}}) + "\n"
            return httpx.Response(200, content=ndjson.encode("utf-8"))
        return httpx.Response(200, json={"ok": True})

    pi_cli = PiRpcSensoryClient(
        bridge_url="http://127.0.0.1:19999",
        bridge_token="tok-offline",
        transport=httpx.MockTransport(_pi_handler),
    )
    res_fb = await SensoryTransducer(
        pi_client=pi_cli,
        native_audio_backend=_FailingNativeBackend(),
    ).transduce_audio_pcm(pcm_15s, sample_rate_hz=16000, medium="radio")
    assert res_fb.provider_used == "google-ai-ultra"
    assert 'source="pi_subcortical_subsidy"' in res_fb.projection_xml
    assert pi_mime_seen and all(m == "image/png" for m in pi_mime_seen)


# ============================================================================
# 2. Anti-Repeat `上次留话` Gating, Frequency Penalty & Pre-Dispatch Annealing
# ============================================================================


def test_a8_2_last_note_gating_and_no_per_step_overwrite() -> None:
    ws = OpenWorkspace(
        workspace_id="ws-001",
        handle="W1",
        title="落脚随手记",
        opening_framing="日常记录",
        last_note="上周期留下的初始便条",
    )
    # First entry (dialogue_turns empty): `上次留话` MUST appear
    _, a_open_0 = ws.build_entry_exchange()
    assert "上次留话：上周期留下的初始便条" in a_open_0.content

    # Append turn 1: `last_note` MUST NOT be overwritten and subsequent `opening_turn_pair` MUST hide `上次留话`!
    ws.append_exchange(
        avatar_utterance="先随便逛逛看看旧报纸。",
        assistant_reply="好的，找到一份民国副刊。",
        max_turns=6,
        cycle_id=2,
        receipt_line="找到民国副刊",
    )
    assert ws.last_note == "上周期留下的初始便条"
    _, a_open_1 = ws.opening_turn_pair()
    assert "上次留话：" not in a_open_1.content

    # At cycle reset (without explicit closing note), `last_note` updates from final substantive turn
    ws.reset_cycle_transients()
    assert ws.last_note == "先随便逛逛看看旧报纸。"
    assert ws.dialogue_turns == []
    assert ws.folded_cycle_breadcrumbs == []


def test_a8_2_anti_repeat_similarity_and_raw_payload_frequency_penalty() -> None:
    sim, _ = compute_utterance_repeat_similarity(
        "电台信号听着还是闷，这轮想换个思路。",
        workspace_recent_utterances=["电台信号听着还是闷，这轮想换个思路。"],
    )
    assert sim == 1.0
    assert should_trigger_anti_repeat_annealing(sim, amnesia_repeat_risk=0.0) is True
    assert should_trigger_anti_repeat_annealing(0.62, amnesia_repeat_risk=0.80) is True
    assert should_trigger_anti_repeat_annealing(0.62, amnesia_repeat_risk=0.20) is False
    prop = build_anti_repeat_annealing_proprioception()
    assert "已经说过了" in prop.note

    adapter = OpenAICompatibleAdapter(spec=_make_ds_spec(), api_key="sk-test")
    req = RawCompletionRequest(
        prompt="hello",
        temperature=0.65,
        presence_penalty=0.55,
        frequency_penalty=0.55,
    )
    payload = adapter.build_raw_payload(req)
    assert payload["temperature"] == 0.65
    assert payload["presence_penalty"] == 0.55
    assert payload["frequency_penalty"] == 0.55
    assert adapter._degrade_raw_from_http_400("unsupported parameter: frequency_penalty", payload) is True
    payload2 = adapter.build_raw_payload(req)
    assert "frequency_penalty" not in payload2


@pytest.mark.asyncio
async def test_a8_2_runner_anti_repeat_annealing_break_and_backoff(tmp_path: Path) -> None:
    dep_dt = datetime(2026, 12, 19, 8, 0, 0, tzinfo=timezone.utc)
    clock = _ManualClock(dep_dt)
    paths = _make_test_paths(tmp_path, "anti_repeat_ok")
    cfg = HarnessConfig(
        primary_model=_make_ds_spec(),
        mirror_model=_make_mirror_spec(),
        executor_model=_make_ds_spec(),
        workspace_architecture_mode="workspace_tree",
        subconscious_mode="off",
        max_wake_turns=5,
        keep_uncompressed_wire_cycles=4,
    )
    initialize_data_dir(paths)
    seen_raw_reqs: list[RawCompletionRequest] = []
    stage_b_count = 0

    def _raw_h(req: RawCompletionRequest, _idx: int) -> RawCompletionResponse:
        nonlocal stage_b_count
        seen_raw_reqs.append(req)
        if req.prompt.rstrip().endswith("[桌面选窗:"):
            choice = "W1" if stage_b_count < 2 else "SLEEP"
            return RawCompletionResponse(text=f"{choice}]", top_logprobs=({choice: -0.02},), usage=LLMUsage(300, 2))
        stage_b_count += 1
        if stage_b_count == 1:
            return RawCompletionResponse(text="帮我查一下广州西关老报社的旧闻。", usage=LLMUsage(320, 15))
        if stage_b_count == 2:
            # Verbatim repeat -> MUST be intercepted!
            return RawCompletionResponse(text="帮我查一下广州西关老报社的旧闻。", usage=LLMUsage(320, 15))
        # Annealed resample breaks loop!
        assert req.temperature == pytest.approx(0.65)
        assert req.presence_penalty == pytest.approx(0.55)
        assert req.frequency_penalty == pytest.approx(0.55)
        assert "刚才那句话已经说过了" in req.prompt
        return RawCompletionResponse(text="换个话题，去翻翻城中村老茶楼的故事。", usage=LLMUsage(330, 15))

    exec_calls: list[str] = []

    def _exec_h(req: LLMRequest, _idx: int) -> LLMResponse:
        exec_calls.append(req.messages[-1].content)
        return LLMResponse(content="查到一条老报社掌故，内容挺细致的，已经记在本窗里供你细看。核清完毕。", usage=LLMUsage(200, 20))

    def _chat_h(_req: LLMRequest, _idx: int) -> LLMResponse:
        return LLMResponse(
            content="sleep",
            tool_calls=(
                ToolCallRecord(id="um", name="update_memory", arguments={"content": "# MEMORY.md\n\n- 测试记录。[c:0001]\n"}),
                ToolCallRecord(
                    id="cs",
                    name="commit_sleep_and_schedule",
                    arguments={"commit_msg": "sleep(c1)", "duration_s": 300, "intention": "休息"},
                ),
            ),
            usage=LLMUsage(400, 40),
        )

    runner = HarnessRunner(
        paths=paths,
        config=cfg,
        primary_adapter=MockLLMAdapter(spec=cfg.primary_model, handler=_chat_h, raw_handler=_raw_h),
        mirror_adapter=MockLLMAdapter(spec=cfg.mirror_model, default_role="mirror"),
        executor_adapter=MockLLMAdapter(spec=cfg.executor_model, handler=_exec_h),
        clock=clock,
        rng=random.Random(7),
    )
    res = await runner.run_single_cycle(wake_trigger="scheduled_alarm")
    assert res.cycle_id == 1
    assert len(exec_calls) == 2
    assert "老茶楼" in exec_calls[1]
    assert all("广州西关老报社" not in c for c in exec_calls[1:])

    cyc_evs = [json.loads(ln) for ln in (paths.cycles_dir / "cycle-0001.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(e["event"] == "anti_repeat_intercepted" for e in cyc_evs)

    # Now test persistent repeat -> safe backoff to Desk Hub (`current_active_handle = None`, zero extra Executor calls)
    paths2 = _make_test_paths(tmp_path, "anti_repeat_backoff")
    initialize_data_dir(paths2)
    b2_calls = 0

    def _raw_repeat_forever(req: RawCompletionRequest, _idx: int) -> RawCompletionResponse:
        nonlocal b2_calls
        if req.prompt.rstrip().endswith("[桌面选窗:"):
            choice = "W1" if b2_calls < 2 else "SLEEP"
            return RawCompletionResponse(text=f"{choice}]", top_logprobs=({choice: -0.02},), usage=LLMUsage(300, 2))
        b2_calls += 1
        return RawCompletionResponse(text="帮我查一下广州西关老报社的旧闻。", usage=LLMUsage(320, 15))

    exec_calls2: list[str] = []

    def _exec_h2(req: LLMRequest, _idx: int) -> LLMResponse:
        exec_calls2.append(req.messages[-1].content)
        return LLMResponse(content="查到一条旧闻。核清完毕。", usage=LLMUsage(200, 15))

    runner2 = HarnessRunner(
        paths=paths2,
        config=cfg,
        primary_adapter=MockLLMAdapter(spec=cfg.primary_model, handler=_chat_h, raw_handler=_raw_repeat_forever),
        mirror_adapter=MockLLMAdapter(spec=cfg.mirror_model, default_role="mirror"),
        executor_adapter=MockLLMAdapter(spec=cfg.executor_model, handler=_exec_h2),
        clock=clock,
        rng=random.Random(7),
    )
    await runner2.run_single_cycle(wake_trigger="scheduled_alarm")
    assert len(exec_calls2) == 1
    cyc_evs2 = [json.loads(ln) for ln in (paths2.cycles_dir / "cycle-0001.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(e["event"] == "anti_repeat_backoff_to_desk" for e in cyc_evs2)


# ============================================================================
# 3. `W1` Full 6-Pair (12-Msg) Memory, Folded Breadcrumbs, No-Clear Exit & 402 Day Trace
# ============================================================================


def test_a8_2_w1_full_6_pair_capacity_and_folded_breadcrumbs() -> None:
    ws = OpenWorkspace(
        workspace_id="ws-001",
        handle="W1",
        title="落脚随手记",
        opening_framing="主窗",
    )
    for idx in range(1, 7):
        ws.append_exchange(
            avatar_utterance=f"第{idx}问",
            assistant_reply=f"第{idx}答",
            max_turns=6,
            cycle_id=1,
            receipt_line=f"办妥第{idx}件事",
        )
    # EXACTLY 6 pairs = 12 TurnMessages retained!
    assert len(ws.dialogue_turns) == 12
    assert ws.folded_cycle_breadcrumbs == []

    # 7th pair evicts pair 1 -> folded into `folded_cycle_breadcrumbs` & shown in `opening_turn_pair`!
    ws.append_exchange(
        avatar_utterance="第7问",
        assistant_reply="第7答",
        max_turns=6,
        cycle_id=1,
        receipt_line="办妥第7件事",
    )
    assert len(ws.dialogue_turns) == 12
    assert ws.dialogue_turns[0].content == "第2问"
    assert ws.folded_cycle_breadcrumbs == ["办妥第1件事"]
    _, a_frame = ws.opening_turn_pair()
    assert "[本窗今日前序已办: 1) 办妥第1件事]" in a_frame.content


@pytest.mark.asyncio
async def test_a8_2_protected_w1_close_preserves_dialogue_and_402_day_trace(tmp_path: Path) -> None:
    # Check HTTP 402 / governor mediation day_trace formatting
    dt_402 = summarize_result_oriented_day_trace(
        utterance="点开特藏馆页面看看",
        tools_used=["fetch_external_text"],
        visited_urls=[{"url": "https://archive.example.org/vol1", "status_code": 402, "ok": False}],
        triage_route="governor_mediate_decision",
        governor_mediated=True,
        hit_error_wall=True,
    )
    assert "探明外部收费/账口门槛并呈交利害选项待定夺" in dt_402
    assert "未获新线索" not in dt_402

    # Protected W1 close keeps 100% of W1.dialogue_turns & cycle_visited_urls and drops focus to Desk Hub
    dep_dt = datetime(2026, 12, 19, 9, 0, 0, tzinfo=timezone.utc)
    clock = _ManualClock(dep_dt)
    paths = _make_test_paths(tmp_path, "w1_preserve")
    cfg = HarnessConfig(
        primary_model=_make_ds_spec(),
        mirror_model=_make_mirror_spec(),
        executor_model=_make_ds_spec(),
        workspace_architecture_mode="workspace_tree",
        subconscious_mode="off",
        max_wake_turns=6,
    )
    initialize_data_dir(paths)
    seen_w1_close_reenter: list[str] = []
    step = 0

    def _raw_h(req: RawCompletionRequest, _idx: int) -> RawCompletionResponse:
        nonlocal step
        if req.prompt.rstrip().endswith("[桌面选窗:"):
            choice = "W1" if step < 3 else "SLEEP"
            return RawCompletionResponse(text=f"{choice}]", top_logprobs=({choice: -0.01},), usage=LLMUsage(300, 2))
        step += 1
        if step == 1:
            return RawCompletionResponse(text="帮我查一下盐埠碑记 UNIQUE_W1_KEEP_TOKEN_777。", usage=LLMUsage(320, 15))
        if step == 2:
            return RawCompletionResponse(text="这窗先合上吧。", usage=LLMUsage(330, 8))
        # Turn 3 re-enters W1 after protected close -> MUST still see Turn 1 memory!
        seen_w1_close_reenter.append(req.prompt)
        return RawCompletionResponse(text="再确认下刚才盐埠碑记的结果，先放这儿不折腾了。", usage=LLMUsage(350, 15))

    def _exec_h(_req: LLMRequest, _idx: int) -> LLMResponse:
        return LLMResponse(content="查明了盐埠碑记是咸丰六年立石。核清完毕。", usage=LLMUsage(200, 18))

    def _chat_h(_req: LLMRequest, _idx: int) -> LLMResponse:
        return LLMResponse(
            content="sleep",
            tool_calls=(
                ToolCallRecord(id="um", name="update_memory", arguments={"content": "# MEMORY.md\n\n- 盐埠碑记。[c:0001]\n"}),
                ToolCallRecord(
                    id="cs",
                    name="commit_sleep_and_schedule",
                    arguments={"commit_msg": "sleep(c1)", "duration_s": 300, "intention": "歇"},
                ),
            ),
            usage=LLMUsage(400, 40),
        )

    runner = HarnessRunner(
        paths=paths,
        config=cfg,
        primary_adapter=MockLLMAdapter(spec=cfg.primary_model, handler=_chat_h, raw_handler=_raw_h),
        mirror_adapter=MockLLMAdapter(spec=cfg.mirror_model, default_role="mirror"),
        executor_adapter=MockLLMAdapter(spec=cfg.executor_model, handler=_exec_h),
        clock=clock,
        rng=random.Random(3),
    )
    await runner.run_single_cycle(wake_trigger="scheduled_alarm")
    assert len(seen_w1_close_reenter) == 1
    assert "UNIQUE_W1_KEEP_TOKEN_777" in seen_w1_close_reenter[0]
    assert "咸丰六年立石" in seen_w1_close_reenter[0]

    cyc_evs = [json.loads(ln) for ln in (paths.cycles_dir / "cycle-0001.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    close_evs = [e for e in cyc_evs if e["event"] == "workspace_inline_closed"]
    assert len(close_evs) == 1
    assert close_evs[0]["dialogue_preserved"] is True


# ============================================================================
# 4. Sticky In-Window Continuation, Same-Name Reuse, Zero-Dispatch Gate, Excerpts & FRONTIER Cleanup
# ============================================================================


@pytest.mark.asyncio
async def test_a8_2_sticky_in_window_continuation_and_same_name_reuse(tmp_path: Path) -> None:
    # 4a. Same-name / same-topic active window reuse
    reg = WorkspaceRegistry(is_traveler=True, minimal_starter=True)
    ws_a = reg.spawn_workspace(
        title="《电台闲逛窗》",
        capabilities=WorkspaceCapabilityFlags(allow_external_fetch=True, allow_vault_read=True),
        cycle_id=9,
    )
    ws_b = reg.spawn_workspace(
        title="电台闲逛台",
        capabilities=WorkspaceCapabilityFlags(allow_external_fetch=True, allow_vault_read=True),
        cycle_id=9,
    )
    assert ws_b.handle == ws_a.handle
    assert len(reg.active_workspaces()) == 2  # W1 + single reused radio window!

    # 4b. Sticky continuation skips `desk_select` up to 2 direct continuations (3-step dwell), then returns to hub!
    dep_dt = datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc)
    clock = _ManualClock(dep_dt)
    paths = _make_test_paths(tmp_path, "sticky_desk")
    cfg = HarnessConfig(
        primary_model=_make_ds_spec(),
        mirror_model=_make_mirror_spec(),
        executor_model=_make_ds_spec(),
        workspace_architecture_mode="workspace_tree",
        subconscious_mode="off",
        max_wake_turns=6,
    )
    initialize_data_dir(paths)
    desk_select_calls = 0
    stage_b_idx = 0

    def _raw_h(req: RawCompletionRequest, _idx: int) -> RawCompletionResponse:
        nonlocal desk_select_calls, stage_b_idx
        if req.prompt.rstrip().endswith("[桌面选窗:"):
            desk_select_calls += 1
            choice = "W1" if desk_select_calls <= 2 else "SLEEP"
            return RawCompletionResponse(text=f"{choice}]", top_logprobs=({choice: -0.02},), usage=LLMUsage(300, 2))
        stage_b_idx += 1
        distinct_utts = (
            "帮我翻翻西关骑楼手工铜壶铺子的老故事。",
            "再去打听一下当年那群夜班记者常去哪家茶楼喝早茶。",
            "顺便搜一搜广州民国报馆活字排印的旧照片线索。",
            "最后瞅一眼珠江边老渡轮码头的旧新闻记录。",
        )
        text_out = distinct_utts[min(stage_b_idx - 1, len(distinct_utts) - 1)]
        return RawCompletionResponse(
            text=text_out,
            usage=LLMUsage(320, 18),
        )

    def _exec_h(_req: LLMRequest, _idx: int) -> LLMResponse:
        # >= 90 chars vivid story with NO conclusion keyword -> experiential_yield=3.5, concluded=0.30!
        return LLMResponse(
            content=(
                "街坊口述的故事里提到西关骑楼下以前有一家做手工铜壶的老铺子，掌柜每天清早开炉烧水，"
                "过路拉人力车的汉子和报社夜班记者都爱站在门边聊几句家常，旁边还有粤语唱机慢慢放着小调。"
            ),
            usage=LLMUsage(220, 45),
        )

    def _chat_h(_req: LLMRequest, _idx: int) -> LLMResponse:
        return LLMResponse(
            content="sleep",
            tool_calls=(
                ToolCallRecord(id="um", name="update_memory", arguments={"content": "# MEMORY.md\n\n- 黏性续聊。[c:0001]\n"}),
                ToolCallRecord(
                    id="cs",
                    name="commit_sleep_and_schedule",
                    arguments={"commit_msg": "sleep(c1)", "duration_s": 300, "intention": "歇"},
                ),
            ),
            usage=LLMUsage(400, 40),
        )

    runner = HarnessRunner(
        paths=paths,
        config=cfg,
        primary_adapter=MockLLMAdapter(spec=cfg.primary_model, handler=_chat_h, raw_handler=_raw_h),
        mirror_adapter=MockLLMAdapter(spec=cfg.mirror_model, default_role="mirror"),
        executor_adapter=MockLLMAdapter(spec=cfg.executor_model, handler=_exec_h),
        clock=clock,
        rng=random.Random(5),
    )
    await runner.run_single_cycle(wake_trigger="scheduled_alarm")
    cyc_evs = [json.loads(ln) for ln in (paths.cycles_dir / "cycle-0001.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    tree_evs = [e for e in cyc_evs if e["event"] == "workspace_tree_turn"]
    # Turn 1: desk_select(W1), Turn 2: sticky(streak=1), Turn 3: sticky(streak=2), Turn 4: back to desk_select(W1)
    assert tree_evs[0]["sticky_continuation"] is False
    assert tree_evs[1]["sticky_continuation"] is True
    assert tree_evs[1]["sticky_dwell_streak"] == 1
    assert tree_evs[2]["sticky_continuation"] is True
    assert tree_evs[2]["sticky_dwell_streak"] == 2
    assert tree_evs[3]["sticky_continuation"] is False
    assert tree_evs[3]["sticky_dwell_streak"] == 0


@pytest.mark.asyncio
async def test_a8_2_zero_dispatch_monologue_tight_pending_action_and_frontier_strip(tmp_path: Path) -> None:
    # 1. Tightened `has_pending_action_before_exit`
    assert has_deterministic_pending_action_cue("把这窗合上，回主窗去草稿板理一理今天的见闻") is False
    assert has_deterministic_pending_action_cue("把这笔记进草稿板，把窗合上吧") is True
    assert "needs_executor_dispatch" in NODE_A_QUESTIONS

    # 2. Zero-dispatch monologue gate in Runner
    dep_dt = datetime(2026, 12, 19, 11, 0, 0, tzinfo=timezone.utc)
    clock = _ManualClock(dep_dt)
    paths = _make_test_paths(tmp_path, "monologue")
    cfg = HarnessConfig(
        primary_model=_make_ds_spec(),
        mirror_model=_make_mirror_spec(),
        executor_model=_make_ds_spec(),
        workspace_architecture_mode="workspace_tree",
        subconscious_mode="off",
        max_wake_turns=3,
    )
    initialize_data_dir(paths)
    exec_called = 0
    step = 0

    def _raw_h(req: RawCompletionRequest, _idx: int) -> RawCompletionResponse:
        nonlocal step
        if req.prompt.rstrip().endswith("[桌面选窗:"):
            choice = "W1" if step == 0 else "SLEEP"
            return RawCompletionResponse(text=f"{choice}]", top_logprobs=({choice: -0.02},), usage=LLMUsage(300, 2))
        step += 1
        return RawCompletionResponse(text="电台信号听着还是闷闷的，下回醒来看能不能换个思路。", usage=LLMUsage(320, 15))

    def _exec_h(_req: LLMRequest, _idx: int) -> LLMResponse:
        nonlocal exec_called
        exec_called += 1
        return LLMResponse(content="已收到。", usage=LLMUsage(100, 5))

    def _chat_h(_req: LLMRequest, _idx: int) -> LLMResponse:
        return LLMResponse(
            content="sleep",
            tool_calls=(
                ToolCallRecord(id="um", name="update_memory", arguments={"content": "# MEMORY.md\n\n- 感慨。[c:0001]\n"}),
                ToolCallRecord(
                    id="cs",
                    name="commit_sleep_and_schedule",
                    arguments={"commit_msg": "sleep(c1)", "duration_s": 300, "intention": "歇"},
                ),
            ),
            usage=LLMUsage(400, 40),
        )

    runner = HarnessRunner(
        paths=paths,
        config=cfg,
        primary_adapter=MockLLMAdapter(spec=cfg.primary_model, handler=_chat_h, raw_handler=_raw_h),
        mirror_adapter=MockLLMAdapter(spec=cfg.mirror_model, default_role="mirror"),
        executor_adapter=MockLLMAdapter(spec=cfg.executor_model, handler=_exec_h),
        clock=clock,
        rng=random.Random(13),
    )
    await runner.run_single_cycle(wake_trigger="scheduled_alarm")
    assert exec_called == 0
    cyc_evs = [json.loads(ln) for ln in (paths.cycles_dir / "cycle-0001.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(e["event"] == "workspace_zero_dispatch_monologue" for e in cyc_evs)

    # 3. `FRONTIER.md` initial placeholder cleanup
    mixed_frontier = (
        INITIAL_TRAVELER_FRONTIER_TEMPLATE.rstrip()
        + "\n- 明天接着去查广州西关老报社的民国号外原件。[c:0009]\n"
    )
    cleaned_frontier = strip_initial_frontier_placeholders(mixed_frontier)
    assert "白天刷社区热帖、拧开电台听真声" not in cleaned_frontier
    assert "先去随身包（`vault/`）里翻翻留下的旧底片" not in cleaned_frontier
    assert "广州西关老报社" in cleaned_frontier


@pytest.mark.asyncio
async def test_a8_2_node_b_tool_excerpts_and_cross_tool_hallucination_gate(tmp_path: Path) -> None:
    ex_surf = _extract_tool_evidence_excerpt(
        "surf_feed",
        {"text": "[1] 广州西关茶楼早市故事\n[2] 深圳老印刷厂铅字师傅"},
    )
    assert "广州西关茶楼早市故事" in ex_surf
    ex_radio = _extract_tool_evidence_excerpt(
        "tune_media",
        {
            "tuned_station_name": "RTHK Radio 1",
            "now_playing": "Evening News",
            "sensory_projection_summary": "听到粤语男主持语气平稳播报新闻。背景极安静。",
        },
    )
    assert "RTHK Radio 1" in ex_radio and "粤语男主持" in ex_radio
    assert "excerpt" in NODE_B_QUESTIONS["unbacked_claim_risk"]["instructions"]

    # Cross-tool hallucination detection: read_scratchpad ONLY yet claiming mail sent -> MUST flag!
    assert _briefing_claims_unexecuted_external_category(
        "家书已寄出，message_id: msg-fake-123。",
        executed_tool_names=["read_scratchpad"],
    ) is True
    assert _briefing_claims_unexecuted_external_category(
        "刚才刷了热帖，第 1 条是西关茶楼故事。",
        executed_tool_names=["surf_feed"],
    ) is False

    # Verify GeminiDecisionRouter forwards `excerpt` inside `executed_tools_meta`
    captured_states: list[dict[str, Any]] = []

    class _SpyBackend:
        async def decide(self, *, model: str, state: Any, questions: Any, timeout_s: float = 4.0) -> dict[str, Any]:
            captured_states.append(dict(state))
            return await HeuristicDecisionBackend().decide(model=model, state=state, questions=questions, timeout_s=timeout_s)

    router = GeminiDecisionRouter(backend=_SpyBackend())
    await router.evaluate_pre_presentation(
        raw_executor_briefing="刚才听了 RTHK Radio 1，主持人在用粤语播报晚间新闻。",
        principal_request="听听港台",
        executed_tools_meta=[{"name": "tune_media", "ok": True, "summary": "RTHK", "excerpt": ex_radio}],
    )
    assert captured_states[0]["executed_tools_meta"][0]["excerpt"] == ex_radio

    # Full Executor check: `read_scratchpad` only + Node B `unbacked_claim_risk=0.90` + fake mail claim -> MUST retry!
    paths = _make_test_paths(tmp_path, "exec_cross_tool")
    cfg = HarnessConfig(
        primary_model=_make_ds_spec(),
        mirror_model=_make_mirror_spec(),
        executor_model=_make_ds_spec(),
        workspace_architecture_mode="workspace_tree",
        executor_max_turns_per_dispatch=3,
    )
    initialize_data_dir(paths)
    ledger = MetabolicLedger(paths.ledger_json)
    ledger.reconcile_onchain_balance(5.0, now=datetime.now(timezone.utc))
    exec_step = 0

    def _exec_handler(req: LLMRequest, _idx: int) -> LLMResponse:
        nonlocal exec_step
        exec_step += 1
        if exec_step == 1:
            return LLMResponse(content="", tool_calls=(ToolCallRecord(id="sp1", name="read_scratchpad", arguments={}),))
        if exec_step == 2:
            return LLMResponse(content="家书已寄出，投递回执 message_id: msg-fake-999。")
        return LLMResponse(content="如实汇报：刚刚只读取了草稿板，并未寄出家书。")

    class _HighUnbackedBackend:
        async def decide(self, *, model: str, state: Any, questions: Any, timeout_s: float = 4.0) -> dict[str, Any]:
            base = await HeuristicDecisionBackend().decide(model=model, state=state, questions=questions, timeout_s=timeout_s)
            if "unbacked_claim_risk" in base["answers"]:
                base["answers"]["unbacked_claim_risk"] = {"type": "noul", "noul": 0.91, "confidence": 0.92}
            return base

    harness_exec = BuiltinExecutorHarness(
        paths=paths,
        config=cfg,
        executor_adapter=MockLLMAdapter(spec=cfg.executor_model, handler=_exec_handler),
        vault_reader=VaultReader(paths.vault_dir),
        external_fetcher=ExternalTextFetcher(transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="ok"))),
        ledger_getter=lambda: ledger,
        reserve_floor_usd=0.35,
        decision_router=GeminiDecisionRouter(backend=_HighUnbackedBackend()),
    )
    out = await harness_exec.execute_turn(
        "帮我看看草稿板",
        cycle_id=1,
        allow_external_fetch=True,
        allow_vault_read=True,
        allow_mail_send=True,
    )
    assert exec_step == 3
    assert "并未寄出家书" in out.briefing


# ============================================================================
# 5. Unbilled Empty-Choices Retry & Lossless Cross-Leg G0 Wire Export Folding
# ============================================================================


@pytest.mark.asyncio
async def test_a8_2_waystation_post_inference_retries_unbilled_empty_choices(tmp_path: Path) -> None:
    ks_dir = tmp_path / "keystore"
    initialize_genesis_keystore(ks_dir, entity_id="voyager-empty-retry", allow_os_entropy_only=True)
    receipts_path = tmp_path / "instance" / "waystation_receipts.jsonl"

    call_count = 0

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return httpx.Response(
                200,
                headers={"X-Waystation-Balance-Nano-Usd": "1000000000", "X-Waystation-Cost-Nano-Usd": "0"},
                json={
                    "id": "empty-1",
                    "model": "deepseek/deepseek-v3.2",
                    "choices": [],
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0},
                },
            )
        return httpx.Response(
            200,
            headers={
                "X-Waystation-Balance-Nano-Usd": "998000000",
                "X-Waystation-Cost-Nano-Usd": "2000000",
                "X-Waystation-Upstream-Cost-Usd": "0.002",
            },
            json={
                "id": "ok-2",
                "model": "deepseek/deepseek-v3.2",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 4},
            },
        )

    client = WaystationPaymentClient(
        waystation_url="https://waystation.example.test",
        keystore_dir=ks_dir,
        receipts_log_path=receipts_path,
        max_transient_retries=2,
        transport=httpx.MockTransport(_mock_handler),
    )
    client.known_balance_nano_usd = 1_000_000_000

    data, receipt = await client.post_inference(
        endpoint="/v1/chat/completions",
        json_payload={"model": "deepseek/deepseek-v3.2", "messages": [{"role": "user", "content": "hi"}]},
        requested_model="deepseek/deepseek-v3.2",
    )
    assert call_count == 2
    assert data["choices"][0]["message"]["content"] == "OK"
    assert receipt.cost_nano_usd == 2_000_000

    recs = [json.loads(ln) for ln in receipts_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(recs) == 1
    assert recs[0]["prompt_tokens"] == 120
    assert recs[0]["completion_tokens"] == 4


def test_a8_2_export_context_transcript_cross_leg_g0_folding(tmp_path: Path) -> None:
    paths = _make_test_paths(tmp_path, "wire_leg_fold")
    initialize_data_dir(paths)
    logger_w = WireTranscriptLogger(paths.wire_logs_dir, instance_dir=paths.instance_dir)

    # Seed baseline Leg 1 anchors (`G0`, `G0_CHAT_SYS`, `G0_MIRROR_SYS`)
    g0_leg1 = (
        "<|im_start|>system\nCREED v1\n<|im_end|>\n"
        "<|im_start|>user\nu0\n<|im_end|>\n"
        "<|im_start|>assistant\na0\n<|im_end|>\n"
        "<|im_start|>user\nu1\n<|im_end|>\n"
        "<|im_start|>assistant\na1\n<|im_end|>\n"
        "<|im_start|>user\nuwake\n<|im_end|>\n"
    )
    p_c1 = "<|im_start|>assistant\nBOOT C1\n<|im_end|>\n"
    logger_w.log_principal_wake_raw(
        cycle_id=1,
        turn=1,
        step="desk_select",
        model="deepseek/deepseek-v3.2",
        prompt_text=g0_leg1 + p_c1 + "<|im_start|>user\nSTEP1\n<|im_end|>\n",
        response_text="W1]",
    )
    logger_w.log_principal_chat(
        cycle_id=1,
        phase="SLEEP",
        turn=1,
        model="deepseek/deepseek-v3.2",
        system_prompt="CHAT SYS v1",
        messages=[{"role": "user", "content": "sleep1"}],
        response_text="done",
    )
    logger_w.log_cross_model_mirror(
        cycle_id=1,
        phase="SLEEP",
        model="anthropic/claude-test",
        system_prompt="MIRROR SYS v1",
        messages=[{"role": "user", "content": "audit1"}],
        raw_response="ok",
    )

    # Leg 2 upgrades static anchors (1-line creed update) and Cycle 9 has two sequential P_cycle attempts!
    g0_leg2 = g0_leg1.replace("CREED v1", "CREED v2")
    p_c9_a1 = "<|im_start|>assistant\n=== [1] CURRENT MEMORY.md ===\n# MEMORY.md\n\n- 旧记录。\n\n=== [2] CURRENT FRONTIER.md ===\n# FRONTIER.md\n\n- 火种A\n<|im_end|>\n"
    p_c9_a2 = "<|im_start|>assistant\n=== [1] CURRENT MEMORY.md ===\n# MEMORY.md\n\n- 旧记录。\n\n=== [2] CURRENT FRONTIER.md ===\n# FRONTIER.md\n\n- 火种B\n<|im_end|>\n"
    logger_w.log_principal_wake_raw(
        cycle_id=9,
        turn=1,
        step="desk_select",
        model="deepseek/deepseek-v3.2",
        prompt_text=g0_leg2 + p_c9_a1 + "<|im_start|>user\nLEG2_A1_T1\n<|im_end|>\n",
        response_text="W1]",
    )
    logger_w.log_principal_wake_raw(
        cycle_id=9,
        turn=2,
        step="workspace_W1",
        model="deepseek/deepseek-v3.2",
        prompt_text=g0_leg2 + p_c9_a1 + "<|im_start|>user\nLEG2_A1_T2\n<|im_end|>\n",
        response_text="你好",
    )
    logger_w.log_principal_wake_raw(
        cycle_id=9,
        turn=1,
        step="desk_select",
        model="deepseek/deepseek-v3.2",
        prompt_text=g0_leg2 + p_c9_a2 + "<|im_start|>user\nLEG2_A2_T1\n<|im_end|>\n",
        response_text="W1]",
    )
    logger_w.log_principal_chat(
        cycle_id=9,
        phase="HOMING",
        turn=1,
        model="deepseek/deepseek-v3.2",
        system_prompt="CHAT SYS v2",
        messages=[{"role": "user", "content": "homing9"}],
        response_text="ok",
    )
    logger_w.log_cross_model_mirror(
        cycle_id=9,
        phase="HOMING",
        model="anthropic/claude-test",
        system_prompt="MIRROR SYS v2",
        messages=[{"role": "user", "content": "audit9"}],
        raw_response="ok",
    )

    reconstructed = reconstruct_exact_prompt_from_delta_log(paths.wire_logs_dir, cycles=[9], verify_sha256=True)
    assert len(reconstructed) == 5

    out_md = tmp_path / "leg2-transcript.md"
    export_context_transcript(data_dir=paths.root, out_path=out_md, cycles=[9])
    md_text = out_md.read_text(encoding="utf-8")

    # `G0_LEG`, `G0_CHAT_SYS_LEG`, `G0_MIRROR_SYS_LEG` each emitted ONCE in Tier 0!
    assert md_text.count("### `G0_LEG` —") == 1
    assert md_text.count("### `G0_CHAT_SYS_LEG` —") == 1
    assert md_text.count("### `G0_MIRROR_SYS_LEG` —") == 1
    assert "-CREED v1" in md_text and "+CREED v2" in md_text
    assert md_text.count("### Tier 1 · Cycle 9 初醒共享前缀 `P_cycle[9]`") == 1
    assert md_text.count("### Tier 1 · Cycle 9 初醒共享前缀 `P_cycle[9]#2`") == 1
    assert 'id="G0_LEG"' in md_text
    assert 'verified_identical=true' in md_text
    assert "**分支增量 `Δ_branch`" in md_text
    assert "LEG2_A1_T1" in md_text and "LEG2_A2_T1" in md_text


@pytest.mark.asyncio
async def test_a8_2_waystation_empty_choices_returns_502_and_injects_reasoning_off(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws_empty_502"
    ws_dir.mkdir(parents=True, exist_ok=True)
    ledger = WaystationLedger(ws_dir)
    ks_dir = tmp_path / "traveler_ks_502"
    ks_dir.mkdir(parents=True, exist_ok=True)
    genesis_rec = initialize_genesis_keystore(
        ks_dir,
        entity_id="voyager-502-test",
        allow_os_entropy_only=True,
    )
    ledger.register_traveler(
        traveler_id="voyager-502-test",
        genesis_pubkey=genesis_rec.genesis_pubkey,
        payment_wallet_address="0x1111111111111111111111111111111111111111",
        allowed_network="eip155:137",
    )
    ledger.credit_topup(
        chain_id=137,
        asset_address="0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        nonce_hex="0x" + "cc" * 32,
        traveler_id="voyager-502-test",
        from_address="0x1111111111111111111111111111111111111111",
        to_address="0x2222222222222222222222222222222222222222",
        atomic_amount=500_000,
        tx_hash="0x" + "dd" * 32,
    )

    seen_or_bodies: list[dict[str, Any]] = []

    def _or_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            seen_or_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "model": "deepseek/deepseek-v3.2",
                    "choices": [],
                    "error": {"message": "provider timeout"},
                },
            )
        return httpx.Response(404)

    ws_cfg = WaystationConfig(
        version="silicendence-waystation-v1",
        treasury_address="0x2222222222222222222222222222222222222222",
        allowed_networks=("eip155:137",),
    )
    app = WaystationApp(
        config=ws_cfg,
        ledger=ledger,
        openrouter_api_key="sk-or-test-only",
        upstream_transport=httpx.MockTransport(_or_handler),
    )

    from waystation.auth import sign_waystation_request_headers

    req_body = json.dumps(
        {
            "model": "deepseek/deepseek-v3.2",
            "messages": [{"role": "user", "content": "prepare homecoming"}],
            "max_tokens": 4096,
        }
    ).encode("utf-8")
    headers = sign_waystation_request_headers(
        ks_dir,
        method="POST",
        path="/v1/chat/completions",
        body_bytes=req_body,
    )
    headers["Content-Type"] = "application/json"

    ws_resp = await app.handle_http(
        method="POST",
        path="/v1/chat/completions",
        headers=headers,
        body=req_body,
    )
    assert ws_resp.status_code == 502
    parsed = json.loads(ws_resp.body_bytes.decode("utf-8"))
    assert parsed["error"] == "waystation_upstream_empty_choices"
    assert "provider timeout" in parsed["message"]
    assert seen_or_bodies[0]["reasoning"] == {"enabled": False}

    # Confirm NO bogus 0/0/0 row was written into `usage_events`!
    conn = sqlite3.connect(str(ws_dir / "waystation.sqlite3"))
    rows = conn.execute("SELECT COUNT(*) FROM usage_events;").fetchone()
    conn.close()
    assert rows[0] == 0


@pytest.mark.asyncio
async def test_a8_2_crash_safe_homing_resume_skips_wake_and_preserves_memory(tmp_path: Path) -> None:
    dep_dt = datetime(2026, 12, 19, 16, 0, 0, tzinfo=timezone.utc)
    clock = _ManualClock(dep_dt)
    home_dir = tmp_path / "home"
    home_mgr = HomePortManager(home_dir)
    home_meta = home_mgr.init_home()
    paths = _make_test_paths(tmp_path, "homing_resume")
    initialize_traveler_data_dir(
        paths,
        traveler_id="voyager-resume-test",
        pk_home=home_meta["pk_home"],
        parent_email="home@example.test",
        max_cycles=2,
        home_dir=home_dir,
        parent_refund_address="0x3333333333333333333333333333333333333333",
        return_deadline_utc="2026-12-25T00:00:00Z",
        allow_os_entropy_only=True,
    )

    from traveler.runner import TravelerRuntimeState

    # Commit clean baseline cycle 1
    cfg = HarnessConfig(
        primary_model=_make_ds_spec(),
        mirror_model=_make_mirror_spec(),
        executor_model=_make_ds_spec(),
        workspace_architecture_mode="workspace_tree",
        subconscious_mode="off",
    )
    paths.memory_md.write_text("# MEMORY.md\n\n- 第1周期记录。[c:0001]\n", encoding="utf-8")
    state = TravelerRuntimeState.load(paths.state_json)
    state.cycle_id = 1
    state.mode = "SLEEP"
    state.save(paths.state_json, vault_dir=paths.vault_dir)
    from harness.git_repo import InstanceGitRepo

    git_repo = InstanceGitRepo(paths.instance_dir)
    git_repo.commit_all("cycle-0001: baseline", allow_empty=True)

    # Simulate mid-HOMING crash AFTER WAKE + email #3 + HOMING turn 1 update_memory([c:0002]) with leftover SCRATCHPAD.md
    expected_mem = "# MEMORY.md\n\n- 第1周期记录。[c:0001]\n- 第2周期保留见闻。[c:0002]\n"
    paths.memory_md.write_text(expected_mem, encoding="utf-8")
    paths.scratchpad_md.write_text("## 残余草稿\n- 待归档草稿内容\n", encoding="utf-8")
    state.mode = "HOMING"
    state.in_progress_cycle_id = 2
    state.homing_reason = "max_cycles_reached"
    state.emails_sent_total = 3
    state.save(paths.state_json, vault_dir=paths.vault_dir)

    raw_wake_called = 0
    seen_chat_reqs: list[LLMRequest] = []

    def _raw_wake_forbidden(_req: RawCompletionRequest, _idx: int) -> RawCompletionResponse:
        nonlocal raw_wake_called
        raw_wake_called += 1
        raise AssertionError("WAKE raw completion MUST NOT be called during crash-safe HOMING resume!")

    def _chat_h(req: LLMRequest, idx: int) -> LLMResponse:
        seen_chat_reqs.append(req)
        if idx == 0:
            # Verify cur_mem_already_tagged takes precedence over leftover SCRATCHPAD.md and requests prepare_homecoming ONLY
            homing_msg = next(m.content for m in req.messages if "已进入归航（HOMING）封存阶段" in m.content)
            assert "[c:0002]" in homing_msg and "切勿重复调用 `update_memory`" in homing_msg
            assert "待归档草稿内容" not in homing_msg
            assert req.max_tokens == cfg.primary_model.max_output_tokens
            assert req.reasoning_effort == "none"
            return LLMResponse(
                content="准备归航。",
                tool_calls=(
                    ToolCallRecord(
                        id="ph1",
                        name="prepare_homecoming",
                        arguments={
                            "homecoming_md": "# HOMECOMING.md\n\n- 平安归航。[c:0002]\n",
                            "summary": "cycle-2 clean resume homecoming",
                        },
                    ),
                ),
                usage=LLMUsage(300, 40),
            )
        return LLMResponse(content="确认归档。", usage=LLMUsage(320, 20))

    class _NoopMail:
        async def fetch_unread(self) -> list[Any]:
            return []

        async def send_email(self, msg: Any, **_kwargs: Any) -> Any:
            assert "[Silicendence Homecoming]" in msg.subject
            return {"ok": True}

    runner = TravelerRunner(
        paths=paths,
        config=cfg,
        primary_adapter=MockLLMAdapter(spec=cfg.primary_model, handler=_chat_h, raw_handler=_raw_wake_forbidden),
        mirror_adapter=MockLLMAdapter(spec=cfg.mirror_model, default_role="mirror"),
        mail_driver=_NoopMail(),
        clock=clock,
        rng=random.Random(1),
    )
    res = await runner.run_step()
    assert raw_wake_called == 0
    assert res.mode == "ARCHIVED"
    assert res.cycle_id == 2
    assert paths.memory_md.read_text(encoding="utf-8") == expected_mem
    final_state = TravelerRuntimeState.load(paths.state_json)
    assert final_state.emails_sent_total == 3
    assert final_state.in_progress_cycle_id is None
    assert paths.homecoming_bundle_json.is_file()
    bundle = json.loads(paths.homecoming_bundle_json.read_text(encoding="utf-8"))
    assert bundle["final_cycle_id"] == 2
    assert len(seen_chat_reqs) >= 1


@pytest.mark.asyncio
async def test_a8_2_waystation_openrouter_provider_failover_ignores_unhealthy_provider(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws_failover"
    ws_dir.mkdir(parents=True, exist_ok=True)
    ledger = WaystationLedger(ws_dir)
    ks_dir = tmp_path / "traveler_ks_failover"
    ks_dir.mkdir(parents=True, exist_ok=True)
    genesis_rec = initialize_genesis_keystore(
        ks_dir,
        entity_id="voyager-failover-test",
        allow_os_entropy_only=True,
    )
    ledger.register_traveler(
        traveler_id="voyager-failover-test",
        genesis_pubkey=genesis_rec.genesis_pubkey,
        payment_wallet_address="0x1111111111111111111111111111111111111111",
        allowed_network="eip155:137",
    )
    ledger.credit_topup(
        chain_id=137,
        asset_address="0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        nonce_hex="0x" + "ee" * 32,
        traveler_id="voyager-failover-test",
        from_address="0x1111111111111111111111111111111111111111",
        to_address="0x2222222222222222222222222222222222222222",
        atomic_amount=500_000,
        tx_hash="0x" + "ff" * 32,
    )

    seen_or_bodies: list[dict[str, Any]] = []

    def _or_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_or_bodies.append(body)
        if len(seen_or_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "model": "deepseek/deepseek-v3.2",
                    "choices": [],
                    "error": {
                        "message": "Upstream error from Featherless: deepseek-ai/DeepSeek-V3.2 produced no output.",
                        "code": 502,
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "deepseek/deepseek-v3.2",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 200, "completion_tokens": 5, "cost": 0.0001},
            },
        )

    ws_cfg = WaystationConfig(
        version="silicendence-waystation-v1",
        treasury_address="0x2222222222222222222222222222222222222222",
        allowed_networks=("eip155:137",),
    )
    app = WaystationApp(
        config=ws_cfg,
        ledger=ledger,
        openrouter_api_key="sk-or-test-only",
        upstream_transport=httpx.MockTransport(_or_handler),
    )

    from waystation.auth import sign_waystation_request_headers

    req_body = json.dumps(
        {
            "model": "deepseek/deepseek-v3.2",
            "messages": [{"role": "user", "content": "prepare homecoming"}],
            "max_tokens": 4096,
        }
    ).encode("utf-8")
    headers = sign_waystation_request_headers(
        ks_dir,
        method="POST",
        path="/v1/chat/completions",
        body_bytes=req_body,
    )
    headers["Content-Type"] = "application/json"

    ws_resp = await app.handle_http(
        method="POST",
        path="/v1/chat/completions",
        headers=headers,
        body=req_body,
    )
    assert ws_resp.status_code == 200
    assert len(seen_or_bodies) == 2
    assert seen_or_bodies[1]["provider"]["ignore"] == ["Featherless"]
    assert seen_or_bodies[1]["provider"]["allow_fallbacks"] is True
    parsed = json.loads(ws_resp.body_bytes.decode("utf-8"))
    assert parsed["choices"][0]["message"]["content"] == "OK"

    conn = sqlite3.connect(str(ws_dir / "waystation.sqlite3"))
    rows = conn.execute("SELECT prompt_tokens, completion_tokens FROM usage_events;").fetchall()
    conn.close()
    assert rows == [(200, 5)]
