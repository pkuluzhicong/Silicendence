"""Configuration, data-directory isolation, and heterogeneous model-family validation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import logging
import os
from pathlib import Path
from typing import Any
import warnings
import yaml

logger = logging.getLogger("silicendence.config")

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CREED_PATH = REPO_ROOT / "docs" / "CREED.md"
DEFAULT_TRAVELER_CREED_PATH = REPO_ROOT / "docs" / "TRAVELER_CREED.md"


class DataIsolationError(RuntimeError):
    """Raised when SILICENDENCE_DATA_DIR violates hard public/private separation."""


class HeterogeneousMirrorError(ValueError):
    """Raised when primary_model and mirror_model belong to the same model family."""


def resolve_data_dir(explicit_dir: str | Path | None = None) -> Path:
    """Resolve $SILICENDENCE_DATA_DIR (default ~/.silicendence) with repo-isolation guard."""
    if explicit_dir is not None and str(explicit_dir).strip():
        raw = Path(explicit_dir)
    else:
        env_val = os.environ.get("SILICENDENCE_DATA_DIR", "").strip()
        raw = Path(env_val) if env_val else (Path.home() / ".silicendence")

    resolved = raw.expanduser().resolve()
    repo_resolved = REPO_ROOT.resolve()
    if resolved == repo_resolved or repo_resolved in resolved.parents:
        raise DataIsolationError(
            f"SILICENDENCE_DATA_DIR ({resolved}) must reside outside the public code "
            f"repository ({repo_resolved}) to enforce hard soul-data isolation."
        )
    return resolved


@dataclass(frozen=True)
class DataPaths:
    """Canonical filesystem layout under $SILICENDENCE_DATA_DIR."""

    root: Path

    @classmethod
    def from_root(cls, explicit_dir: str | Path | None = None) -> DataPaths:
        return cls(root=resolve_data_dir(explicit_dir))

    @property
    def config_file(self) -> Path:
        return self.root / "config.yaml"

    @property
    def vault_dir(self) -> Path:
        return self.root / "vault"

    @property
    def vault_index(self) -> Path:
        return self.vault_dir / "index.jsonl"

    @property
    def vault_fragments(self) -> Path:
        return self.vault_dir / "fragments"

    @property
    def vault_episodes(self) -> Path:
        return self.vault_dir / "episodes"

    @property
    def holdout_dir(self) -> Path:
        return self.root / "holdout"

    @property
    def holdout_index(self) -> Path:
        return self.holdout_dir / "index.jsonl"

    @property
    def holdout_items(self) -> Path:
        return self.holdout_dir / "items"

    @property
    def observer_dir(self) -> Path:
        return self.root / "observer"

    @property
    def observer_probes(self) -> Path:
        return self.observer_dir / "probes"

    @property
    def observer_discrimination(self) -> Path:
        return self.observer_dir / "discrimination.jsonl"

    @property
    def observer_migrations(self) -> Path:
        return self.observer_dir / "migrations"

    @property
    def keystore_dir(self) -> Path:
        return self.root / "keystore"

    @property
    def keystore_active_key(self) -> Path:
        return self.keystore_dir / "active_ed25519.key"

    @property
    def keystore_active_evm_key(self) -> Path:
        return self.keystore_dir / "active_evm.key"

    @property
    def keystore_genesis_receipt(self) -> Path:
        return self.keystore_dir / "genesis_receipt.json"

    @property
    def traveler_charter_json(self) -> Path:
        return self.root / "traveler_charter.json"

    @property
    def traveler_config_file(self) -> Path:
        return self.root / "traveler.yaml"

    @property
    def homecoming_dir(self) -> Path:
        return self.root / "homecoming"

    @property
    def homecoming_bundle_json(self) -> Path:
        return self.homecoming_dir / "homecoming_bundle.json"

    @property
    def cold_seed_recovery_json(self) -> Path:
        return self.homecoming_dir / "cold_seed_recovery.json"

    @property
    def maildir_root(self) -> Path:
        return self.root / "maildir"

    @property
    def seeds_dir(self) -> Path:
        return self.root / "seeds"

    @property
    def bridge_dir(self) -> Path:
        return self.root / "bridge"

    @property
    def bridge_outbox(self) -> Path:
        return self.bridge_dir / "outbox_to_carbon"

    @property
    def bridge_inbox(self) -> Path:
        return self.bridge_dir / "inbox_from_carbon"

    @property
    def bridge_inbox_processed(self) -> Path:
        return self.bridge_inbox / "processed"

    @property
    def bridge_wakeup_signal(self) -> Path:
        return self.bridge_dir / ".wakeup_signal"

    @property
    def instance_dir(self) -> Path:
        return self.root / "instance"

    @property
    def memory_md(self) -> Path:
        return self.instance_dir / "MEMORY.md"

    @property
    def frontier_md(self) -> Path:
        return self.instance_dir / "FRONTIER.md"

    @property
    def scratchpad_md(self) -> Path:
        return self.instance_dir / "SCRATCHPAD.md"

    @property
    def homecoming_md(self) -> Path:
        return self.instance_dir / "HOMECOMING.md"

    @property
    def ledger_json(self) -> Path:
        return self.instance_dir / "ledger.json"

    @property
    def x402_receipts_jsonl(self) -> Path:
        return self.instance_dir / "x402_receipts.jsonl"

    @property
    def waystation_receipts_jsonl(self) -> Path:
        return self.instance_dir / "waystation_receipts.jsonl"

    @property
    def state_json(self) -> Path:
        return self.instance_dir / "state.json"

    @property
    def mail_api_state_json(self) -> Path:
        return self.instance_dir / "mail_api_state.json"

    @property
    def pid_file(self) -> Path:
        return self.instance_dir / ".harness.pid"

    @property
    def logs_dir(self) -> Path:
        return self.instance_dir / "logs"

    @property
    def traveler_verbose_log(self) -> Path:
        return self.logs_dir / "traveler-verbose.log"

    @property
    def cycles_dir(self) -> Path:
        return self.logs_dir / "cycles"

    @property
    def mirrors_dir(self) -> Path:
        return self.logs_dir / "mirrors"

    @property
    def mirrors_coverage_json(self) -> Path:
        return self.mirrors_dir / "coverage.json"

    @property
    def recompile_dir(self) -> Path:
        return self.logs_dir / "recompile"

    @property
    def wire_logs_dir(self) -> Path:
        return self.logs_dir / "wire"


def infer_model_family(provider: str, model: str, explicit_family: str | None = None) -> str:
    """Normalize or infer canonical model lineage family for cross-model mirror validation."""
    if explicit_family and explicit_family.strip():
        fam = explicit_family.strip().lower()
    else:
        m = model.strip().lower()
        m_tail = m.split("/", 1)[-1]
        p = provider.strip().lower()
        if "claude" in m or p in ("anthropic", "x402_anthropic"):
            fam = "claude"
        elif any(
            candidate.startswith(prefix)
            for candidate in (m, m_tail)
            for prefix in ("gpt-", "gpt4", "gpt5", "o1", "o3", "o4", "chatgpt")
        ):
            fam = "gpt"
        elif (
            "gemini" in m
            or p == "gemini"
            or (p == "pi_rpc" and any(tok in m for tok in ("gemini", "neon", "carbon", "hydrogen", "flash")))
        ):
            fam = "gemini"
        elif "deepseek" in m:
            fam = "deepseek"
        elif "qwen" in m:
            fam = "qwen"
        elif "grok" in m or m.startswith("xai/"):
            fam = "grok"
        elif "glm" in m or m.startswith("zai/"):
            fam = "glm"
        elif "kimi" in m or m.startswith("moonshot/"):
            fam = "kimi"
        elif "minimax" in m:
            fam = "minimax"
        elif "mistral" in m:
            fam = "mistral"
        elif "llama" in m:
            fam = "llama"
        else:
            fam = f"{p}:{m}" if m else p

    aliases = {
        "anthropic": "claude",
        "anthropic-claude": "claude",
        "claude": "claude",
        "openai": "gpt",
        "openai-gpt": "gpt",
        "gpt": "gpt",
        "google": "gemini",
        "google-gemini": "gemini",
        "gemini": "gemini",
    }
    return aliases.get(fam, fam)


@dataclass(frozen=True)
class ModelSpec:
    """Configuration for an LLM endpoint (Primary or Mirror)."""

    provider: str
    model: str
    family: str = ""
    base_url: str | None = None
    api_key_env: str | None = None
    input_cost_per_1m_usd: float = 3.0
    output_cost_per_1m_usd: float = 15.0
    cached_input_cost_per_1m_usd: float | None = None
    max_output_tokens: int = 4096
    temperature: float = 0.2
    merge_consecutive_user_messages: bool = False

    @property
    def effective_family(self) -> str:
        return infer_model_family(self.provider, self.model, self.family or None)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ModelSpec:
        return cls(
            provider=str(data.get("provider", "openai_compatible")),
            model=str(data.get("model", "gpt-4.1")),
            family=str(data.get("family", "")),
            base_url=data.get("base_url"),
            api_key_env=data.get("api_key_env"),
            input_cost_per_1m_usd=float(data.get("input_cost_per_1m_usd", 3.0)),
            output_cost_per_1m_usd=float(data.get("output_cost_per_1m_usd", 15.0)),
            cached_input_cost_per_1m_usd=(
                float(data["cached_input_cost_per_1m_usd"])
                if data.get("cached_input_cost_per_1m_usd") is not None
                else None
            ),
            max_output_tokens=int(data.get("max_output_tokens", 4096)),
            temperature=float(data.get("temperature", 0.2)),
            merge_consecutive_user_messages=bool(data.get("merge_consecutive_user_messages", False)),
        )


def validate_heterogeneous_models(
    primary: ModelSpec,
    mirror: ModelSpec,
    *,
    allow_same_family: bool = False,
) -> None:
    """Ensure Cross-Model Mirror uses a distinct model family from Primary Model."""
    p_fam = primary.effective_family
    m_fam = mirror.effective_family
    if p_fam == m_fam:
        msg = (
            f"Cross-Model Mirror violation: primary_model ({primary.model}, family='{p_fam}') "
            f"and mirror_model ({mirror.model}, family='{m_fam}') share the same model family."
        )
        if not allow_same_family:
            raise HeterogeneousMirrorError(
                msg + " Configure a distinct model family or set allow_same_model_family=true exclusively for testing."
            )
        warnings.warn(msg + " Proceeding only because allow_same_model_family=True.", UserWarning, stacklevel=2)
        logger.warning("%s Proceeding under explicit test exemption.", msg)


def default_primary_model() -> ModelSpec:
    return ModelSpec(
        provider="anthropic",
        model="claude-sonnet-4-20250514",
        family="claude",
        base_url="https://api.anthropic.com/v1",
        api_key_env="ANTHROPIC_API_KEY",
        input_cost_per_1m_usd=3.0,
        output_cost_per_1m_usd=15.0,
        cached_input_cost_per_1m_usd=0.30,
        max_output_tokens=4096,
        temperature=0.2,
    )


def default_mirror_model() -> ModelSpec:
    return ModelSpec(
        provider="openai_compatible",
        model="gpt-4.1",
        family="gpt",
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
        input_cost_per_1m_usd=2.0,
        output_cost_per_1m_usd=8.0,
        cached_input_cost_per_1m_usd=0.50,
        max_output_tokens=4096,
        temperature=0.1,
    )


def default_x402_primary_model() -> ModelSpec:
    return ModelSpec(
        provider="x402_openai",
        model="deepseek/deepseek-v4.1-flash",
        family="deepseek",
        base_url="https://blockrun.ai/api/v1",
        api_key_env=None,
        input_cost_per_1m_usd=0.093,
        output_cost_per_1m_usd=0.186,
        cached_input_cost_per_1m_usd=0.005,
        max_output_tokens=2048,
        temperature=0.2,
    )


def default_x402_mirror_model() -> ModelSpec:
    return ModelSpec(
        provider="x402_openai",
        model="google/gemini-4-hydrogen",
        family="gemini",
        base_url="https://blockrun.ai/api/v1",
        api_key_env=None,
        input_cost_per_1m_usd=1.50,
        output_cost_per_1m_usd=7.50,
        cached_input_cost_per_1m_usd=0.075,
        max_output_tokens=2048,
        temperature=0.1,
    )


def default_x402_scout_model() -> ModelSpec:
    return ModelSpec(
        provider="x402_openai",
        model="deepseek/deepseek-v4.1-flash",
        family="deepseek",
        base_url="https://blockrun.ai/api/v1",
        api_key_env=None,
        input_cost_per_1m_usd=0.093,
        output_cost_per_1m_usd=0.186,
        cached_input_cost_per_1m_usd=0.005,
        max_output_tokens=1536,
        temperature=0.1,
    )


def default_x402_executor_model() -> ModelSpec:
    return default_x402_scout_model()


VALID_EXECUTOR_BACKENDS = frozenset({"builtin", "pi"})
VALID_EXECUTOR_REASONING_MODES = frozenset({"disabled", "low", "auto"})
VALID_PRINCIPAL_INFERENCE_MODES = frozenset({"auto", "native_user_slot", "chat_fallback"})
VALID_SUBCONSCIOUS_MODES = frozenset({"off", "gated_uncertainty", "always"})
VALID_AWAKENING_STANCES = frozenset({"pragmatic", "skeptical", "curious", "calm"})
VALID_PAYMENT_RAILS = frozenset({"waystation", "x402", "dual"})
VALID_WORKSPACE_ARCHITECTURE_MODES = frozenset({"workspace_tree", "legacy_flat_moves"})
VALID_EPISTEMIC_PROFILES = frozenset({"everyday_human", "technical_creator"})
MIN_PASSIVE_STREAM_EPSILON_FLOOR = 0.35

DEFAULT_PI_RPC_BRIDGE_URL_ENV = "SILICENDENCE_PI_BRIDGE_URL"
DEFAULT_PI_RPC_BRIDGE_TOKEN_ENV = "SILICENDENCE_PI_BRIDGE_TOKEN"
DEFAULT_PI_ORGAN_MODEL = "gemini-4-neon"
PI_RPC_MODEL_ALIASES: dict[str, str] = {
    "neon": "gemini-4-neon",
    "google-ai-ultra/neon": "gemini-4-neon",
    "google-ai-ultra/gemini-4-neon": "gemini-4-neon",
    "google/gemini-4-neon": "gemini-4-neon",
    "carbon": "gemini-4-carbon",
    "google-ai-ultra/gemini-4-carbon": "gemini-4-carbon",
    "hydrogen": "gemini-4-hydrogen",
    "google-ai-ultra/gemini-4-hydrogen": "gemini-4-hydrogen",
    "flash-lite": "gemini-3.5-flash-lite",
    "flash_lite": "gemini-3.5-flash-lite",
    "google-ai-ultra/gemini-3.5-flash-lite": "gemini-3.5-flash-lite",
}


def normalize_pi_rpc_model_slug(model: str | None) -> str:
    """Normalize a Pi RPC `google-ai-ultra` model identifier (e.g. `'neon'` -> `'gemini-4-neon'`)."""
    clean = str(model or "").strip()
    if not clean:
        return DEFAULT_PI_ORGAN_MODEL
    low = clean.lower()
    if low in PI_RPC_MODEL_ALIASES:
        return PI_RPC_MODEL_ALIASES[low]
    if low.startswith("google-ai-ultra/"):
        tail = clean.split("/", 1)[1].strip()
        return PI_RPC_MODEL_ALIASES.get(tail.lower(), tail or DEFAULT_PI_ORGAN_MODEL)
    return clean


def build_pi_rpc_model_spec(
    model_id: str | None = DEFAULT_PI_ORGAN_MODEL,
    *,
    base_url: str | None = None,
    api_key_env: str = DEFAULT_PI_RPC_BRIDGE_TOKEN_ENV,
    role: str = "executor",
    max_output_tokens: int | None = None,
    temperature: float | None = None,
) -> ModelSpec:
    """Build a `$0.00` `pi_rpc` `ModelSpec` backed by host `Pi RPC Bridge -> Google AI Ultra`."""
    resolved_model = normalize_pi_rpc_model_slug(model_id)
    clean_base = str(base_url).strip().rstrip("/") if (base_url is not None and str(base_url).strip()) else None
    clean_env = str(api_key_env or DEFAULT_PI_RPC_BRIDGE_TOKEN_ENV).strip() or DEFAULT_PI_RPC_BRIDGE_TOKEN_ENV
    if role == "governor":
        default_max_out, default_temp = 1024, 0.2
    elif role == "mirror":
        default_max_out, default_temp = 4096, 0.1
    else:
        default_max_out, default_temp = 2048, 0.1
    return ModelSpec(
        provider="pi_rpc",
        model=resolved_model,
        family=infer_model_family("pi_rpc", resolved_model, "gemini"),
        base_url=clean_base,
        api_key_env=clean_env,
        input_cost_per_1m_usd=0.0,
        output_cost_per_1m_usd=0.0,
        cached_input_cost_per_1m_usd=0.0,
        max_output_tokens=int(max_output_tokens) if max_output_tokens is not None else default_max_out,
        temperature=float(temperature) if temperature is not None else default_temp,
    )


_KNOWN_X402_PRICING_USD_PER_1M: dict[str, tuple[float, float, float | None]] = {
    "deepseek/deepseek-v4.1-flash-1214": (0.034, 0.46, 0.009),
    "~deepseek/deepseek-flash-latest": (0.034, 0.46, 0.009),
    "deepseek/deepseek-flash-latest": (0.034, 0.46, 0.009),
    "deepseek/deepseek-v4.1-flash": (0.093, 0.186, 0.005),
    "deepseek/deepseek-chat": (0.093, 0.186, 0.005),
    "deepseek/deepseek-v4-pro": (1.32, 3.96, 0.132),
    "google/gemini-4-hydrogen": (1.50, 7.50, 0.075),
    "google/gemini-4-neon": (3.00, 15.00, 0.30),
    "google/gemini-3.8-flash": (0.75, 3.75, 0.075),
    "google/gemini-3.1-pro": (2.00, 12.00, 0.20),
    "anthropic/claude-sonnet-5.5": (2.00, 10.00, 0.20),
    "anthropic/claude-sonnet-4.5": (3.00, 15.00, 0.30),
    "anthropic/claude-haiku-5.5": (0.10, 0.50, 0.01),
    "openai/gpt-6.1-terra": (1.00, 5.00, 0.10),
    "openai/gpt-6-luna": (0.10, 0.50, 0.01),
    "openai/gpt-4.1": (2.00, 8.00, 0.50),
    "openai/gpt-4.1-mini": (0.40, 1.60, 0.10),
    "qwen/qwen3.8-flash": (0.15, 0.47, 0.015),
    "qwen/qwen4-35b-a3b": (0.024, 0.144, 0.0012),
}


def lookup_known_pricing_usd_per_1m(
    model_id: str,
) -> tuple[float, float, float | None] | None:
    """Resolve `(input_per_1m, output_per_1m, cached_per_1m)` across canonical IDs, `~` aliases, and `:variant` tags."""
    low = str(model_id or "").strip().lower()
    if not low:
        return None
    if low in _KNOWN_X402_PRICING_USD_PER_1M:
        return _KNOWN_X402_PRICING_USD_PER_1M[low]
    base = low.split(":", 1)[0]
    if base in _KNOWN_X402_PRICING_USD_PER_1M:
        return _KNOWN_X402_PRICING_USD_PER_1M[base]
    stripped = base.lstrip("~")
    if stripped in _KNOWN_X402_PRICING_USD_PER_1M:
        return _KNOWN_X402_PRICING_USD_PER_1M[stripped]
    return None


def is_native_vlm_model(model_id: str) -> bool:
    """Return True if `model_id` is a native Vision-Language Model capable of direct keyframe thumbnails."""
    low = str(model_id or "").strip().lower()
    if not low:
        return False
    return any(
        marker in low
        for marker in (
            "deepseek-v4.1",
            "deepseek-v4-flash-vision",
            "deepseek-flash-latest",
            "qwen4",
            "qwen-vl",
            "qwen2.5-vl",
            "qwen3.5-vl",
            "gemini",
            "claude-3",
            "claude-4",
            "claude-sonnet",
            "claude-haiku",
            "claude-opus",
            "gpt-4o",
            "gpt-4.1",
            "gpt-5",
            "gpt-6",
        )
    )


def build_x402_model_spec(model_id: str, *, role: str = "primary") -> ModelSpec:
    """Build an API-keyless x402 `ModelSpec` for a BlockRun model identifier."""
    clean = str(model_id or "").strip()
    if not clean:
        raise ValueError("x402 model identifier cannot be empty")
    lower = clean.lower()
    is_anthropic = lower.startswith("anthropic/") or "claude" in lower
    provider = "x402_anthropic" if is_anthropic else "x402_openai"
    base_url = "https://blockrun.ai/api" if is_anthropic else "https://blockrun.ai/api/v1"
    family = infer_model_family(provider, clean)
    in_cost, out_cost, cached_cost = lookup_known_pricing_usd_per_1m(lower) or (
        (2.0, 10.0, 0.20) if is_anthropic else (1.0, 4.0, 0.10)
    )
    if role in ("scout", "executor"):
        max_out, temp = 1536, 0.1
    elif role == "governor":
        max_out, temp = 1024, 0.2
    elif role == "mirror":
        max_out, temp = 2048, 0.1
    else:
        max_out, temp = 2048, 0.2
    return ModelSpec(
        provider=provider,
        model=clean,
        family=family,
        base_url=base_url,
        api_key_env=None,
        input_cost_per_1m_usd=in_cost,
        output_cost_per_1m_usd=out_cost,
        cached_input_cost_per_1m_usd=cached_cost,
        max_output_tokens=max_out,
        temperature=temp,
    )


def build_waystation_model_spec(
    model_id: str,
    *,
    waystation_url: str,
    role: str = "primary",
) -> ModelSpec:
    """Build an API-keyless `waystation_openai` `ModelSpec` proxied through a whitelisted Waystation."""
    clean_model = str(model_id or "").strip()
    if not clean_model:
        raise ValueError("Waystation model identifier cannot be empty")
    clean_url = str(waystation_url or "").strip().rstrip("/")
    if not clean_url:
        raise ValueError("waystation_url cannot be empty when building a Waystation ModelSpec")
    base_url = clean_url if clean_url.endswith("/v1") else f"{clean_url}/v1"

    provider = "waystation_openai"
    lower = clean_model.lower()
    is_anthropic = lower.startswith("anthropic/") or "claude" in lower
    family = infer_model_family(provider, clean_model)
    in_cost, out_cost, cached_cost = lookup_known_pricing_usd_per_1m(lower) or (
        (2.0, 10.0, 0.20) if is_anthropic else (1.0, 4.0, 0.10)
    )
    if role in ("scout", "executor"):
        max_out, temp = 1536, 0.1
    elif role == "governor":
        max_out, temp = 1024, 0.2
    elif role == "mirror":
        max_out, temp = 2048, 0.1
    else:
        max_out, temp = 4096, 0.2
    return ModelSpec(
        provider=provider,
        model=clean_model,
        family=family,
        base_url=base_url,
        api_key_env=None,
        input_cost_per_1m_usd=in_cost,
        output_cost_per_1m_usd=out_cost,
        cached_input_cost_per_1m_usd=cached_cost,
        max_output_tokens=max_out,
        temperature=temp,
    )


def default_waystation_primary_model(waystation_url: str) -> ModelSpec:
    return build_waystation_model_spec(
        "deepseek/deepseek-v4.1-flash",
        waystation_url=waystation_url,
        role="primary",
    )


def default_waystation_mirror_model(waystation_url: str) -> ModelSpec:
    return build_waystation_model_spec(
        "google/gemini-4-hydrogen",
        waystation_url=waystation_url,
        role="mirror",
    )


def default_waystation_executor_model(waystation_url: str) -> ModelSpec:
    return build_waystation_model_spec(
        "deepseek/deepseek-v4.1-flash",
        waystation_url=waystation_url,
        role="executor",
    )


@dataclass(frozen=True)
class HarnessConfig:
    """Deterministic physical limits, metabolic parameters, and model specifications."""

    harness_version: str = "0.2.0"
    primary_model: ModelSpec = field(default_factory=default_primary_model)
    mirror_model: ModelSpec = field(default_factory=default_mirror_model)
    scout_model: ModelSpec | None = None
    executor_model: ModelSpec | None = None
    governor_model: ModelSpec | None = None
    allow_same_model_family: bool = False

    # Bicameral Mind & pluggable dual-harness parameters (ARCHITECTURE.md §3.3 & TRAVELER_EXPERIMENT.md §2.5)
    bicameral_wake_mode: bool = True
    executor_backend: str = "builtin"
    executor_reasoning_mode: str = "disabled"
    principal_inference_mode: str = "auto"
    subconscious_mode: str = "gated_uncertainty"
    subconscious_uncertainty_margin: float = 0.25
    subconscious_max_chars: int = 80
    awakening_stance: str = "pragmatic"
    stopping_hazard_step_growth: float = 0.55
    stopping_hazard_no_gap_bonus: float = 0.75
    enable_peripheral_cues: bool = True
    principal_wake_max_tokens: int = 640
    max_consecutive_idle_wake_ticks: int = 2
    max_cycle_note_chars: int = 360
    executor_max_turns_per_dispatch: int = 6
    executor_max_fetches_per_dispatch: int = 8
    executor_max_dispatches_per_cycle: int = 8
    executor_max_briefing_chars: int = 3200
    executor_max_folded_dispatches: int = 4
    pi_binary: str = "pi"
    pi_timeout_s: float = 90.0

    # Iteration A6/A7.8: Open Shared-Prefix Workspace Tree, Idle TTL, Neuromodulatory Gate, Passive Feed Stream & Governor
    workspace_architecture_mode: str = "workspace_tree"
    max_active_workspaces: int = 6
    max_turns_per_workspace_context: int = 6
    workspace_idle_ttl_cycles: int = 5
    max_archived_workspace_tombstones: int = 16
    neuromod_semantic_beta: float = 1.0
    neuromod_drive_alpha: float = 0.45
    max_external_fetches_per_cycle: int = 10
    passive_stream_feeds_per_cycle: int = 4
    passive_stream_epsilon_floor: float = 0.40
    passive_stream_max_chars: int = 2000
    governor_enabled: bool = True
    governor_cadence_cycles: int = 1
    epistemic_profile: str = "everyday_human"
    max_mid_wake_governor_pulses: int = 2
    mid_wake_governor_min_step_gap: int = 3
    mid_wake_governor_routine_cadence_dispatches: int = 6

    # Iteration A7.5 / A8.0: Subcortical Pi RPC Multimodal Sensory Transduction, VLM Vision, Scratchpad & Linger
    enable_subcortical_sensory: bool = True
    principal_direct_vision: bool = False
    max_scratchpad_chars: int = 8000
    max_lingers_per_cycle: int = 3

    # Metabolic ledger defaults
    initial_balance_usd: float = 5.00
    daily_allowance_usd: float = 1.50
    max_buffer_usd: float = 15.00
    sleep_reserve_floor_usd: float = 0.35
    max_persisted_cost_events: int = 64

    # Cognitive, memory metabolism & context exit limits (ARCHITECTURE.md §3.3.7 & §5.1)
    sleep_trigger_ceiling_tokens: int = 32000
    max_memory_chars: int = 6000
    max_frontier_chars: int = 2500
    memory_soft_compaction_chars: int | None = None
    max_episodic_archive_chars: int = 8000
    max_inbound_mails_per_cycle: int = 3
    max_inbound_mail_chars_per_cycle: int = 4000
    max_outbound_mails_per_cycle: int = 1
    keep_uncompressed_wire_cycles: int = 4
    max_verbose_log_bytes: int = 5 * 1024 * 1024

    # Sleep duration bounds (ARCHITECTURE.md §5.1: 300s <= duration_s <= 7 * 86400s)
    min_sleep_duration_s: int = 300
    max_sleep_duration_s: int = 7 * 86400

    # Execution guardrails
    max_wake_turns: int = 24
    max_sleep_turns: int = 16
    external_fetch_timeout_s: float = 10.0
    external_fetch_max_bytes: int = 393216
    mirror_random_vault_samples: int = 2
    mirror_topic_vault_samples: int = 2
    discrimination_interval_n: int = 5

    # Holdout auto-split protection (ARCHITECTURE.md §8.1)
    holdout_auto_split_min_vault: int = 50
    holdout_auto_split_ratio: float = 0.20

    # Stateless recompilation parameters (ARCHITECTURE.md §5.2)
    recompile_interval_k: int = 10
    recompile_max_source_chars: int = 48000

    # Dual-rail on-chain USDC & Waystation prepaid settlement parameters (TRAVELER_EXPERIMENT.md §2.3)
    payment_rail: str = "x402"
    waystation_url: str | None = None
    waystation_topup_tranche_usd: float = 0.25
    waystation_low_watermark_usd: float = 0.05
    x402_network: str = "eip155:8453"
    x402_asset_address: str = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
    x402_rpc_url: str = "https://mainnet.base.org"
    max_x402_payment_per_call_usd: float = 0.50
    x402_sync_onchain_balance: bool = True

    creed_path: Path = DEFAULT_CREED_PATH

    def __post_init__(self) -> None:
        clean_backend = str(self.executor_backend or "builtin").strip().lower()
        if clean_backend != self.executor_backend:
            object.__setattr__(self, "executor_backend", clean_backend)
        clean_exec_reasoning = str(self.executor_reasoning_mode or "disabled").strip().lower()
        if clean_exec_reasoning != self.executor_reasoning_mode:
            object.__setattr__(self, "executor_reasoning_mode", clean_exec_reasoning)
        clean_inf_mode = str(self.principal_inference_mode or "auto").strip().lower()
        if clean_inf_mode != self.principal_inference_mode:
            object.__setattr__(self, "principal_inference_mode", clean_inf_mode)
        clean_sub_mode = str(self.subconscious_mode or "gated_uncertainty").strip().lower()
        if clean_sub_mode != self.subconscious_mode:
            object.__setattr__(self, "subconscious_mode", clean_sub_mode)
        clean_stance = str(self.awakening_stance or "pragmatic").strip().lower()
        if clean_stance != self.awakening_stance:
            object.__setattr__(self, "awakening_stance", clean_stance)
        clean_ws_arch = str(self.workspace_architecture_mode or "workspace_tree").strip().lower()
        if clean_ws_arch != self.workspace_architecture_mode:
            object.__setattr__(self, "workspace_architecture_mode", clean_ws_arch)
        clean_epistemic = str(self.epistemic_profile or "everyday_human").strip().lower()
        if clean_epistemic != self.epistemic_profile:
            object.__setattr__(self, "epistemic_profile", clean_epistemic)
        clamped_alpha = max(0.35, min(0.55, float(self.neuromod_drive_alpha)))
        if clamped_alpha != self.neuromod_drive_alpha:
            object.__setattr__(self, "neuromod_drive_alpha", clamped_alpha)
        clamped_eps = max(MIN_PASSIVE_STREAM_EPSILON_FLOOR, min(1.0, float(self.passive_stream_epsilon_floor)))
        if clamped_eps != self.passive_stream_epsilon_floor:
            object.__setattr__(self, "passive_stream_epsilon_floor", clamped_eps)
        clean_ws_url = str(self.waystation_url).strip() if self.waystation_url is not None else ""
        norm_ws_url = clean_ws_url or None
        if norm_ws_url != self.waystation_url:
            object.__setattr__(self, "waystation_url", norm_ws_url)
        clean_rail = str(self.payment_rail or ("waystation" if norm_ws_url else "x402")).strip().lower()
        if clean_rail != self.payment_rail:
            object.__setattr__(self, "payment_rail", clean_rail)
        if self.executor_model is None and self.scout_model is not None:
            object.__setattr__(self, "executor_model", self.scout_model)
        elif self.scout_model is None and self.executor_model is not None:
            object.__setattr__(self, "scout_model", self.executor_model)

    @property
    def effective_executor_model(self) -> ModelSpec:
        """Resolve lower-chamber Executor model (`executor_model` -> `scout_model` -> `primary_model`)."""
        return self.executor_model or self.scout_model or self.primary_model

    @property
    def effective_governor_model(self) -> ModelSpec:
        """Resolve slow/mid-wake Governor model (`governor_model` -> `effective_executor_model`)."""
        return self.governor_model or self.effective_executor_model

    def resolve_organ_billing_split(self) -> str:
        """Describe Principal vs lower-chamber/sensory/governor billing topology for `<organ_billing_split>`."""
        exec_free = self.effective_executor_model.provider == "pi_rpc" or (
            float(self.effective_executor_model.input_cost_per_1m_usd) == 0.0
            and float(self.effective_executor_model.output_cost_per_1m_usd) == 0.0
        )
        gov_free = self.effective_governor_model.provider == "pi_rpc" or (
            float(self.effective_governor_model.input_cost_per_1m_usd) == 0.0
            and float(self.effective_governor_model.output_cost_per_1m_usd) == 0.0
        )
        sensory_free = bool(self.enable_subcortical_sensory)
        if exec_free and gov_free and sensory_free:
            return "principal_mind_self_paid; executor_sensory_governor_free_host_ultra"
        if exec_free and gov_free:
            return "principal_mind_self_paid; executor_governor_free_host_ultra"
        if exec_free:
            return "principal_mind_self_paid; executor_free_host_ultra; governor_self_paid"
        if gov_free:
            return "principal_mind_executor_self_paid; governor_sensory_free_host_ultra"
        if sensory_free:
            return "principal_mind_executor_governor_self_paid; subcortical_sensory_free_host_ultra"
        return "all_organs_self_paid"

    @property
    def effective_memory_soft_compaction_chars(self) -> int:
        """Resolve soft compaction watermark for `MEMORY.md` (defaults to `int(max_memory_chars * 0.50)`)."""
        if self.memory_soft_compaction_chars is not None and int(self.memory_soft_compaction_chars) > 0:
            return min(int(self.max_memory_chars), int(self.memory_soft_compaction_chars))
        return max(1, int(int(self.max_memory_chars) * 0.50))

    def validate(self) -> None:
        if not str(self.harness_version).strip():
            raise ValueError("harness_version cannot be empty")
        validate_heterogeneous_models(
            self.primary_model,
            self.mirror_model,
            allow_same_family=self.allow_same_model_family,
        )
        if self.scout_model is not None and not str(self.scout_model.model).strip():
            raise ValueError("scout_model.model cannot be empty when scout_model is configured")
        if self.executor_model is not None and not str(self.executor_model.model).strip():
            raise ValueError("executor_model.model cannot be empty when executor_model is configured")
        if self.governor_model is not None and not str(self.governor_model.model).strip():
            raise ValueError("governor_model.model cannot be empty when governor_model is configured")
        if self.executor_backend not in VALID_EXECUTOR_BACKENDS:
            raise ValueError(
                f"executor_backend must be one of {sorted(VALID_EXECUTOR_BACKENDS)} (got {self.executor_backend!r})"
            )
        if self.executor_reasoning_mode not in VALID_EXECUTOR_REASONING_MODES:
            raise ValueError(
                f"executor_reasoning_mode must be one of {sorted(VALID_EXECUTOR_REASONING_MODES)} "
                f"(got {self.executor_reasoning_mode!r})"
            )
        if self.principal_inference_mode not in VALID_PRINCIPAL_INFERENCE_MODES:
            raise ValueError(
                f"principal_inference_mode must be one of {sorted(VALID_PRINCIPAL_INFERENCE_MODES)} "
                f"(got {self.principal_inference_mode!r})"
            )
        if self.subconscious_mode not in VALID_SUBCONSCIOUS_MODES:
            raise ValueError(
                f"subconscious_mode must be one of {sorted(VALID_SUBCONSCIOUS_MODES)} "
                f"(got {self.subconscious_mode!r})"
            )
        if not (0.0 <= float(self.subconscious_uncertainty_margin) <= 1.0):
            raise ValueError(
                f"subconscious_uncertainty_margin must lie within [0.0, 1.0] "
                f"(got {self.subconscious_uncertainty_margin!r})"
            )
        if int(self.subconscious_max_chars) <= 0:
            raise ValueError("subconscious_max_chars must be positive")
        if self.awakening_stance not in VALID_AWAKENING_STANCES:
            raise ValueError(
                f"awakening_stance must be one of {sorted(VALID_AWAKENING_STANCES)} "
                f"(got {self.awakening_stance!r})"
            )
        if self.stopping_hazard_step_growth < 0.0:
            raise ValueError("stopping_hazard_step_growth must be >= 0.0")
        if self.stopping_hazard_no_gap_bonus < 0.0:
            raise ValueError("stopping_hazard_no_gap_bonus must be >= 0.0")
        if self.principal_wake_max_tokens <= 0:
            raise ValueError("principal_wake_max_tokens must be positive")
        if self.max_consecutive_idle_wake_ticks < 1:
            raise ValueError("max_consecutive_idle_wake_ticks must be >= 1")
        if self.max_cycle_note_chars <= 0:
            raise ValueError("max_cycle_note_chars must be positive")
        if self.executor_max_turns_per_dispatch <= 0:
            raise ValueError("executor_max_turns_per_dispatch must be positive")
        if self.executor_max_fetches_per_dispatch <= 0:
            raise ValueError("executor_max_fetches_per_dispatch must be positive")
        if self.executor_max_dispatches_per_cycle <= 0:
            raise ValueError("executor_max_dispatches_per_cycle must be positive")
        if self.executor_max_briefing_chars <= 0:
            raise ValueError("executor_max_briefing_chars must be positive")
        if int(self.executor_max_folded_dispatches) < 1:
            raise ValueError("executor_max_folded_dispatches must be >= 1")
        if self.workspace_architecture_mode not in VALID_WORKSPACE_ARCHITECTURE_MODES:
            raise ValueError(
                f"workspace_architecture_mode must be one of {sorted(VALID_WORKSPACE_ARCHITECTURE_MODES)} "
                f"(got {self.workspace_architecture_mode!r})"
            )
        if int(self.max_active_workspaces) < 1:
            raise ValueError("max_active_workspaces must be >= 1")
        if int(self.max_turns_per_workspace_context) < 2:
            raise ValueError("max_turns_per_workspace_context must be >= 2")
        if int(self.workspace_idle_ttl_cycles) < 1:
            raise ValueError("workspace_idle_ttl_cycles must be >= 1")
        if int(self.max_archived_workspace_tombstones) < 0:
            raise ValueError("max_archived_workspace_tombstones must be >= 0")
        if float(self.neuromod_semantic_beta) < 0.0:
            raise ValueError("neuromod_semantic_beta must be >= 0.0")
        if not (0.35 <= float(self.neuromod_drive_alpha) <= 0.55):
            raise ValueError("neuromod_drive_alpha must lie within [0.35, 0.55]")
        if int(self.max_external_fetches_per_cycle) < 1:
            raise ValueError("max_external_fetches_per_cycle must be >= 1")
        if int(self.passive_stream_feeds_per_cycle) < 0:
            raise ValueError("passive_stream_feeds_per_cycle must be >= 0")
        if not (MIN_PASSIVE_STREAM_EPSILON_FLOOR <= float(self.passive_stream_epsilon_floor) <= 1.0):
            raise ValueError(
                f"passive_stream_epsilon_floor must lie within [{MIN_PASSIVE_STREAM_EPSILON_FLOOR}, 1.0] "
                f"(got {self.passive_stream_epsilon_floor!r})"
            )
        if int(self.passive_stream_max_chars) < 128:
            raise ValueError("passive_stream_max_chars must be >= 128")
        if int(self.governor_cadence_cycles) < 1:
            raise ValueError("governor_cadence_cycles must be >= 1")
        if self.epistemic_profile not in VALID_EPISTEMIC_PROFILES:
            raise ValueError(
                f"epistemic_profile must be one of {sorted(VALID_EPISTEMIC_PROFILES)} "
                f"(got {self.epistemic_profile!r})"
            )
        if int(self.max_mid_wake_governor_pulses) < 0:
            raise ValueError("max_mid_wake_governor_pulses must be >= 0")
        if int(self.mid_wake_governor_min_step_gap) < 1:
            raise ValueError("mid_wake_governor_min_step_gap must be >= 1")
        if int(self.mid_wake_governor_routine_cadence_dispatches) < 1:
            raise ValueError("mid_wake_governor_routine_cadence_dispatches must be >= 1")
        if int(self.max_scratchpad_chars) < 256:
            raise ValueError("max_scratchpad_chars must be >= 256")
        if int(self.max_lingers_per_cycle) < 0:
            raise ValueError("max_lingers_per_cycle must be >= 0")
        if not str(self.pi_binary).strip():
            raise ValueError("pi_binary cannot be empty")
        if self.pi_timeout_s <= 0:
            raise ValueError("pi_timeout_s must be positive")
        if self.daily_allowance_usd < 0:
            raise ValueError("daily_allowance_usd must be non-negative")
        if self.max_buffer_usd <= self.sleep_reserve_floor_usd:
            raise ValueError("max_buffer_usd must exceed sleep_reserve_floor_usd")
        if self.max_memory_chars <= 0 or self.max_frontier_chars <= 0:
            raise ValueError("character limits must be positive")
        if self.memory_soft_compaction_chars is not None and int(self.memory_soft_compaction_chars) <= 0:
            raise ValueError("memory_soft_compaction_chars must be positive when specified")
        if int(self.max_episodic_archive_chars) <= 0:
            raise ValueError("max_episodic_archive_chars must be positive")
        if int(self.max_inbound_mails_per_cycle) < 1:
            raise ValueError("max_inbound_mails_per_cycle must be >= 1")
        if int(self.max_inbound_mail_chars_per_cycle) < 256:
            raise ValueError("max_inbound_mail_chars_per_cycle must be >= 256")
        if int(self.max_outbound_mails_per_cycle) < 1:
            raise ValueError("max_outbound_mails_per_cycle must be >= 1")
        if int(self.max_persisted_cost_events) < 1:
            raise ValueError("max_persisted_cost_events must be >= 1")
        if int(self.keep_uncompressed_wire_cycles) < 1:
            raise ValueError("keep_uncompressed_wire_cycles must be >= 1")
        if int(self.max_verbose_log_bytes) < 1024:
            raise ValueError("max_verbose_log_bytes must be >= 1024")
        if self.min_sleep_duration_s <= 0 or self.max_sleep_duration_s < self.min_sleep_duration_s:
            raise ValueError("invalid sleep duration bounds")
        if self.external_fetch_timeout_s <= 0:
            raise ValueError("external_fetch_timeout_s must be positive")
        if self.external_fetch_max_bytes <= 0:
            raise ValueError("external_fetch_max_bytes must be positive")
        if self.holdout_auto_split_min_vault < 0:
            raise ValueError("holdout_auto_split_min_vault must be non-negative")
        if not (0.0 <= self.holdout_auto_split_ratio <= 1.0):
            raise ValueError("holdout_auto_split_ratio must lie within [0.0, 1.0]")
        if self.recompile_interval_k < 0:
            raise ValueError("recompile_interval_k must be non-negative")
        if self.recompile_max_source_chars <= 0:
            raise ValueError("recompile_max_source_chars must be positive")
        if self.mirror_random_vault_samples < 0 or self.mirror_topic_vault_samples < 0:
            raise ValueError("mirror vault sample counts must be non-negative")
        if self.discrimination_interval_n < 0:
            raise ValueError("discrimination_interval_n must be non-negative")
        if not str(self.x402_network).strip():
            raise ValueError("x402_network cannot be empty")
        if not str(self.x402_asset_address).strip():
            raise ValueError("x402_asset_address cannot be empty")
        if not str(self.x402_rpc_url).strip():
            raise ValueError("x402_rpc_url cannot be empty")
        if self.max_x402_payment_per_call_usd <= 0:
            raise ValueError("max_x402_payment_per_call_usd must be positive")
        if self.payment_rail not in VALID_PAYMENT_RAILS:
            raise ValueError(
                f"payment_rail must be one of {sorted(VALID_PAYMENT_RAILS)} (got {self.payment_rail!r})"
            )
        if self.payment_rail in ("waystation", "dual") and not self.waystation_url:
            raise ValueError(f"waystation_url is required when payment_rail='{self.payment_rail}'")
        if self.waystation_topup_tranche_usd <= 0:
            raise ValueError("waystation_topup_tranche_usd must be positive")
        if self.waystation_low_watermark_usd < 0:
            raise ValueError("waystation_low_watermark_usd must be non-negative")

    def to_yaml_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        raw["creed_path"] = str(self.creed_path)
        return raw

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HarnessConfig:
        primary = (
            ModelSpec.from_dict(data["primary_model"])
            if isinstance(data.get("primary_model"), dict)
            else default_primary_model()
        )
        mirror = (
            ModelSpec.from_dict(data["mirror_model"])
            if isinstance(data.get("mirror_model"), dict)
            else default_mirror_model()
        )
        scout = (
            ModelSpec.from_dict(data["scout_model"])
            if isinstance(data.get("scout_model"), dict)
            else None
        )
        executor = (
            ModelSpec.from_dict(data["executor_model"])
            if isinstance(data.get("executor_model"), dict)
            else None
        )
        governor = (
            ModelSpec.from_dict(data["governor_model"])
            if isinstance(data.get("governor_model"), dict)
            else None
        )
        resolved_executor = executor or scout
        resolved_scout = scout or executor
        creed_path = Path(data["creed_path"]).expanduser().resolve() if data.get("creed_path") else DEFAULT_CREED_PATH
        raw_ws_url = data.get("waystation_url")
        clean_ws_url = str(raw_ws_url).strip() if (raw_ws_url is not None and str(raw_ws_url).strip()) else None
        raw_rail = data.get("payment_rail")
        resolved_rail = (
            str(raw_rail).strip().lower()
            if (raw_rail is not None and str(raw_rail).strip())
            else ("waystation" if clean_ws_url else "x402")
        )
        cfg = cls(
            harness_version=str(data.get("harness_version", "0.2.0")).strip() or "0.2.0",
            primary_model=primary,
            mirror_model=mirror,
            scout_model=resolved_scout,
            executor_model=resolved_executor,
            governor_model=governor,
            allow_same_model_family=bool(data.get("allow_same_model_family", False)),
            bicameral_wake_mode=bool(data.get("bicameral_wake_mode", True)),
            executor_backend=str(data.get("executor_backend", "builtin")).strip().lower() or "builtin",
            executor_reasoning_mode=str(data.get("executor_reasoning_mode", "disabled")).strip().lower() or "disabled",
            principal_inference_mode=str(data.get("principal_inference_mode", "auto")).strip().lower() or "auto",
            subconscious_mode=str(data.get("subconscious_mode", "gated_uncertainty")).strip().lower()
            or "gated_uncertainty",
            subconscious_uncertainty_margin=float(data.get("subconscious_uncertainty_margin", 0.25)),
            subconscious_max_chars=int(data.get("subconscious_max_chars", 80)),
            awakening_stance=str(data.get("awakening_stance", "pragmatic")).strip().lower() or "pragmatic",
            stopping_hazard_step_growth=float(data.get("stopping_hazard_step_growth", 0.55)),
            stopping_hazard_no_gap_bonus=float(data.get("stopping_hazard_no_gap_bonus", 0.75)),
            enable_peripheral_cues=bool(data.get("enable_peripheral_cues", True)),
            principal_wake_max_tokens=int(data.get("principal_wake_max_tokens", 640)),
            max_consecutive_idle_wake_ticks=int(data.get("max_consecutive_idle_wake_ticks", 2)),
            max_cycle_note_chars=int(data.get("max_cycle_note_chars", 360)),
            executor_max_turns_per_dispatch=int(data.get("executor_max_turns_per_dispatch", 6)),
            executor_max_fetches_per_dispatch=int(data.get("executor_max_fetches_per_dispatch", 8)),
            executor_max_dispatches_per_cycle=int(data.get("executor_max_dispatches_per_cycle", 8)),
            executor_max_briefing_chars=int(data.get("executor_max_briefing_chars", 3200)),
            executor_max_folded_dispatches=int(data.get("executor_max_folded_dispatches", 4)),
            pi_binary=str(data.get("pi_binary", "pi")).strip() or "pi",
            pi_timeout_s=float(data.get("pi_timeout_s", 90.0)),
            workspace_architecture_mode=(
                str(data.get("workspace_architecture_mode", "workspace_tree")).strip().lower() or "workspace_tree"
            ),
            max_active_workspaces=int(data.get("max_active_workspaces", 6)),
            max_turns_per_workspace_context=int(data.get("max_turns_per_workspace_context", 6)),
            workspace_idle_ttl_cycles=int(data.get("workspace_idle_ttl_cycles", 5)),
            max_archived_workspace_tombstones=int(data.get("max_archived_workspace_tombstones", 16)),
            neuromod_semantic_beta=float(data.get("neuromod_semantic_beta", 1.0)),
            neuromod_drive_alpha=max(0.35, min(0.55, float(data.get("neuromod_drive_alpha", 0.45)))),
            max_external_fetches_per_cycle=int(data.get("max_external_fetches_per_cycle", 10)),
            passive_stream_feeds_per_cycle=int(data.get("passive_stream_feeds_per_cycle", 4)),
            passive_stream_epsilon_floor=max(
                MIN_PASSIVE_STREAM_EPSILON_FLOOR,
                min(1.0, float(data.get("passive_stream_epsilon_floor", 0.40))),
            ),
            passive_stream_max_chars=int(data.get("passive_stream_max_chars", 2000)),
            governor_enabled=bool(data.get("governor_enabled", True)),
            governor_cadence_cycles=int(data.get("governor_cadence_cycles", 1)),
            epistemic_profile=(
                str(data.get("epistemic_profile", "everyday_human")).strip().lower() or "everyday_human"
            ),
            max_mid_wake_governor_pulses=int(data.get("max_mid_wake_governor_pulses", 2)),
            mid_wake_governor_min_step_gap=int(data.get("mid_wake_governor_min_step_gap", 3)),
            mid_wake_governor_routine_cadence_dispatches=int(
                data.get("mid_wake_governor_routine_cadence_dispatches", 6)
            ),
            enable_subcortical_sensory=bool(data.get("enable_subcortical_sensory", True)),
            principal_direct_vision=bool(data.get("principal_direct_vision", False)),
            max_scratchpad_chars=int(data.get("max_scratchpad_chars", 8000)),
            max_lingers_per_cycle=int(data.get("max_lingers_per_cycle", 3)),
            initial_balance_usd=float(data.get("initial_balance_usd", 5.00)),
            daily_allowance_usd=float(data.get("daily_allowance_usd", 1.50)),
            max_buffer_usd=float(data.get("max_buffer_usd", 15.00)),
            sleep_reserve_floor_usd=float(data.get("sleep_reserve_floor_usd", 0.35)),
            max_persisted_cost_events=int(data.get("max_persisted_cost_events", 64)),
            sleep_trigger_ceiling_tokens=int(data.get("sleep_trigger_ceiling_tokens", 32000)),
            max_memory_chars=int(data.get("max_memory_chars", 6000)),
            max_frontier_chars=int(data.get("max_frontier_chars", 2500)),
            memory_soft_compaction_chars=(
                int(data["memory_soft_compaction_chars"])
                if data.get("memory_soft_compaction_chars") is not None
                else None
            ),
            max_episodic_archive_chars=int(data.get("max_episodic_archive_chars", 8000)),
            max_inbound_mails_per_cycle=int(data.get("max_inbound_mails_per_cycle", 3)),
            max_inbound_mail_chars_per_cycle=int(data.get("max_inbound_mail_chars_per_cycle", 4000)),
            max_outbound_mails_per_cycle=int(data.get("max_outbound_mails_per_cycle", 1)),
            keep_uncompressed_wire_cycles=int(data.get("keep_uncompressed_wire_cycles", 4)),
            max_verbose_log_bytes=int(data.get("max_verbose_log_bytes", 5 * 1024 * 1024)),
            min_sleep_duration_s=int(data.get("min_sleep_duration_s", 300)),
            max_sleep_duration_s=int(data.get("max_sleep_duration_s", 7 * 86400)),
            max_wake_turns=int(data.get("max_wake_turns", 24)),
            max_sleep_turns=int(data.get("max_sleep_turns", 16)),
            external_fetch_timeout_s=float(data.get("external_fetch_timeout_s", 10.0)),
            external_fetch_max_bytes=int(data.get("external_fetch_max_bytes", 393216)),
            mirror_random_vault_samples=int(data.get("mirror_random_vault_samples", 2)),
            mirror_topic_vault_samples=int(data.get("mirror_topic_vault_samples", 2)),
            discrimination_interval_n=int(data.get("discrimination_interval_n", 5)),
            holdout_auto_split_min_vault=int(data.get("holdout_auto_split_min_vault", 50)),
            holdout_auto_split_ratio=float(data.get("holdout_auto_split_ratio", 0.20)),
            recompile_interval_k=int(data.get("recompile_interval_k", 10)),
            recompile_max_source_chars=int(data.get("recompile_max_source_chars", 48000)),
            payment_rail=resolved_rail,
            waystation_url=clean_ws_url,
            waystation_topup_tranche_usd=float(data.get("waystation_topup_tranche_usd", 0.25)),
            waystation_low_watermark_usd=float(data.get("waystation_low_watermark_usd", 0.05)),
            x402_network=str(data.get("x402_network", "eip155:8453")).strip() or "eip155:8453",
            x402_asset_address=(
                str(data.get("x402_asset_address", "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913")).strip()
                or "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
            ),
            x402_rpc_url=str(data.get("x402_rpc_url", "https://mainnet.base.org")).strip() or "https://mainnet.base.org",
            max_x402_payment_per_call_usd=float(data.get("max_x402_payment_per_call_usd", 0.50)),
            x402_sync_onchain_balance=bool(data.get("x402_sync_onchain_balance", True)),
            creed_path=creed_path,
        )
        cfg.validate()
        return cfg

    @classmethod
    def load(cls, config_path: Path | None = None) -> HarnessConfig:
        if config_path is not None and config_path.exists():
            data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict):
                raise ValueError(f"Expected YAML mapping in {config_path}")
            return cls.from_dict(data)
        cfg = cls()
        cfg.validate()
        return cfg
