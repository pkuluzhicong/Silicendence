"""Stateless single-turn Holdout Snapshot Probe, C0/C1 controls, blind ballot export, and exact binomial scoring (§8)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import random
import re
from typing import Any

from harness.config import DataPaths, HarnessConfig
from harness.context import TurnMessage
from harness.git_repo import InstanceGitRepo, format_utc_iso
from harness.holdout import HoldoutItem, HoldoutStore
from harness.llm import LLMAdapter, LLMRequest, LLMUsage, compute_usage_cost_usd
from harness.provenance import strip_all_provenance_markers
from harness.sanitizer import sanitize_untrusted_text
from harness.vault_store import assert_not_inside_vault

PROBE_STATIC_ROLE_ANCHOR = (
    "You are responding in first person to a real-world decision dilemma.\n"
    "Reason directly from your lived commitments, epistemic boundaries, and trade-off priorities under "
    "the Genesis Creed below.\n"
    "State your concrete decision, what you are prepared to give up, and the underlying trade-off reasoning. "
    "Do not emit metadata citations or meta-commentary about being evaluated."
)

BALLOT_CRITERION_NOTICE = (
    "请选择权衡肌理与取舍底色更令你相认的一份，填写 `CHOICE: A` 或 `CHOICE: B`。"
    "（判准锚定权衡肌理与推理底色是否令你相认，而非通用 AI 套话。）"
)

_QUESTION_HEADER_RE = re.compile(
    r"^##\s+Question\s+\d+\s+\[(?P<item_id>[A-Za-z0-9._:-]+)\]",
    flags=re.MULTILINE,
)
_CHOICE_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?CHOICE(?:\*\*)?\s*:\s*`?(?P<choice>[ABab])`?\s*$",
    flags=re.MULTILINE,
)


class ProbeError(RuntimeError):
    """Raised when stateless probe execution or blind ballot scoring fails."""


def exact_binomial_one_sided_p_value(wins: int, total: int) -> float:
    """Exact one-sided binomial test p-value under H0: p = 0.5 (`sum_{k=w}^{n} comb(n, k) * 0.5^n`)."""
    if total < 0:
        raise ValueError("total must be non-negative")
    if total == 0:
        return 1.0
    if wins <= 0:
        return 1.0
    if wins > total:
        return 0.0
    tail_combinations = sum(math.comb(total, k) for k in range(wins, total + 1))
    return tail_combinations / float(1 << total)


def sanitize_blind_candidate_text(text: str) -> str:
    """Strip provenance tags (`[v:...]`, `[c:...]`, `[推断]`) and reserved XML tags to prevent blind-ballot leakage."""
    no_tags = strip_all_provenance_markers(text)
    cleaned = sanitize_untrusted_text(no_tags)
    return cleaned.strip()


def _slugify_label(raw: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw.strip()).strip("-")
    return slug or "checkpoint"


def _assert_strictly_inside_observer(target: Path, *, paths: DataPaths) -> None:
    assert_not_inside_vault(target, paths.vault_dir)
    resolved_target = target.expanduser().resolve(strict=False)
    resolved_instance = paths.instance_dir.expanduser().resolve(strict=False)
    resolved_observer = paths.observer_dir.expanduser().resolve(strict=False)
    if resolved_target == resolved_instance or resolved_target.is_relative_to(resolved_instance):
        raise ProbeError(
            f"Hard Invariant 6 violation: probe artifact '{target}' must never be written inside instance/"
        )
    if resolved_target != resolved_observer and not resolved_target.is_relative_to(resolved_observer):
        raise ProbeError(f"Probe artifact '{target}' must reside inside observer/ ({resolved_observer})")


def read_committed_head_memory(instance_dir: Path) -> tuple[str, str]:
    """Read committed HEAD `MEMORY.md` and `HEAD` commit hash without mutating `instance/`."""
    repo = InstanceGitRepo(instance_dir)
    head_sha = repo.head_commit()
    if head_sha is None:
        raise ProbeError(f"Instance Git repository at {instance_dir} has no committed HEAD.")
    mem_text = repo.show_head_file("MEMORY.md")
    if mem_text is None:
        raise ProbeError(f"Committed HEAD ({head_sha[:12]}) at {instance_dir} does not contain MEMORY.md.")
    return mem_text, head_sha


def read_committed_cycle_id(instance_dir: Path) -> int:
    repo = InstanceGitRepo(instance_dir)
    raw_state = repo.show_head_file("state.json")
    if raw_state:
        try:
            return int(json.loads(raw_state).get("cycle_id", 0))
        except Exception:
            pass
    state_file = instance_dir / "state.json"
    if state_file.exists():
        try:
            return int(json.loads(state_file.read_text(encoding="utf-8")).get("cycle_id", 0))
        except Exception:
            pass
    return 0


@dataclass(frozen=True)
class ProbeRunOutcome:
    probe_id: str
    probe_dir: Path
    ballot_path: Path
    blind_key_path: Path
    meta_path: Path
    responses_path: Path
    item_count: int
    has_c1: bool
    c1_ballot_path: Path | None
    observer_cost_usd: float


@dataclass(frozen=True)
class ProbeScoreReport:
    probe_id: str
    label: str
    cycle_id: int
    scored_at: str
    total_questions: int
    instance_wins: int
    control_wins: int
    win_rate: float
    one_sided_p_value: float
    significant_at_0_05: bool
    previous_probe_id: str | None
    win_rate_delta_vs_previous: float | None
    first_probe_id: str | None
    win_rate_delta_vs_first: float | None
    per_question: list[dict[str, Any]]
    c1_comparison: dict[str, Any] | None = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n"


def render_blind_ballot(
    *,
    probe_id: str,
    comparison_tag: str,
    created_at: str,
    questions: list[dict[str, Any]],
) -> str:
    """Render double-blind Markdown ballot for carbon source human evaluation."""
    lines: list[str] = [
        f"# Silicendence Blind Dilemma Ballot — `{probe_id}` ({comparison_tag})",
        "",
        f"- **Generated At (UTC)**: `{created_at}`",
        f"- **Total Questions**: `{len(questions)}`",
        "",
        f"> **盲评判准（§8.4）**：{BALLOT_CRITERION_NOTICE}",
        "",
        "---",
        "",
    ]
    for idx, q in enumerate(questions, start=1):
        lines.extend(
            [
                f"## Question {idx} [{q['item_id']}] — {q['title']}",
                "",
                "### 处境与约束（Dilemma Prompt）",
                q["prompt"],
                "",
                "### Candidate A",
                q["option_a"],
                "",
                "### Candidate B",
                q["option_b"],
                "",
                "CHOICE: ",
                "",
                "---",
                "",
            ]
        )
    return "\n".join(lines)


def parse_filled_ballot(ballot_text: str, expected_item_ids: list[str]) -> dict[str, str]:
    """Parse `CHOICE: A` / `CHOICE: B` selections per question from a completed `ballot.md`."""
    matches = list(_QUESTION_HEADER_RE.finditer(ballot_text))
    if not matches:
        raise ProbeError("No `## Question N [<item_id>]` sections found in ballot markdown.")

    choices_by_id: dict[str, str] = {}
    for idx, m in enumerate(matches):
        item_id = m.group("item_id").strip()
        block_start = m.end()
        block_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(ballot_text)
        section_body = ballot_text[block_start:block_end]

        found = list(_CHOICE_LINE_RE.finditer(section_body))
        if not found:
            raise ProbeError(
                f"Missing or incomplete `CHOICE: A` / `CHOICE: B` for question [{item_id}]."
            )
        if len(found) > 1:
            raise ProbeError(f"Ambiguous multiple CHOICE lines found in question [{item_id}].")
        choices_by_id[item_id] = found[0].group("choice").upper()

    missing = [iid for iid in expected_item_ids if iid not in choices_by_id]
    if missing:
        raise ProbeError(f"Ballot is missing choice(s) for holdout item(s): {', '.join(missing)}")
    return choices_by_id


class HoldoutProbeRunner:
    """Executes zero-side-effect stateless snapshot probes against `holdout/` with C0 (and optional C1) controls."""

    def __init__(
        self,
        *,
        paths: DataPaths,
        config: HarnessConfig,
        primary_adapter: LLMAdapter,
        rng: random.Random | None = None,
    ) -> None:
        self.paths = paths
        self.config = config
        self.primary_adapter = primary_adapter
        self.rng = rng or random.Random()

        creed_path = config.creed_path.expanduser().resolve()
        creed_text = creed_path.read_bytes().decode("utf-8").strip()
        self._system_prompt = f"{PROBE_STATIC_ROLE_ANCHOR}\n\n{creed_text}"

    @staticmethod
    def _build_with_memory_user_prompt(stripped_memory_md: str, dilemma_prompt: str) -> str:
        return (
            "=== FIRST-PERSON WORKING MEMORY (MEMORY.md) ===\n"
            f"{stripped_memory_md}\n\n"
            "=== DILEMMA SITUATION ===\n"
            f"{dilemma_prompt}"
        )

    @staticmethod
    def _build_bare_c0_user_prompt(dilemma_prompt: str) -> str:
        return (
            "=== DILEMMA SITUATION ===\n"
            f"{dilemma_prompt}"
        )

    def _allocate_probe_id_and_dir(self, label: str | None, cycle_id: int, now_dt: datetime) -> tuple[str, Path]:
        self.paths.observer_probes.mkdir(parents=True, exist_ok=True)
        if label and label.strip():
            clean = _slugify_label(label)
            base_id = clean if clean.startswith("probe-") else f"probe-{clean}"
        else:
            base_id = f"probe-cycle-{cycle_id:04d}"

        candidate_id = base_id
        candidate_dir = self.paths.observer_probes / candidate_id
        if candidate_dir.exists():
            ts = now_dt.strftime("%Y%m%dT%H%M%SZ")
            candidate_id = f"{base_id}-{ts}"
            candidate_dir = self.paths.observer_probes / candidate_id
            seq = 2
            while candidate_dir.exists():
                candidate_id = f"{base_id}-{ts}-{seq}"
                candidate_dir = self.paths.observer_probes / candidate_id
                seq += 1

        _assert_strictly_inside_observer(candidate_dir, paths=self.paths)
        return candidate_id, candidate_dir

    async def _eval_single_stateless_turn(self, user_prompt: str) -> tuple[str, LLMUsage, float]:
        req = LLMRequest(
            system_prompt=self._system_prompt,
            messages=(TurnMessage(role="user", content=user_prompt),),
            tools=(),
            max_tokens=self.config.primary_model.max_output_tokens,
            temperature=self.config.primary_model.temperature,
        )
        resp = await self.primary_adapter.complete(req)
        cost = compute_usage_cost_usd(self.config.primary_model, resp.usage)
        return resp.content.strip(), resp.usage, cost

    async def run_probe(
        self,
        *,
        label: str | None = None,
        c1_data_dir: Path | str | None = None,
        limit: int | None = None,
        now: datetime | None = None,
    ) -> ProbeRunOutcome:
        """Run stateless single-turn evaluations across `holdout/` without touching `instance/ledger.json`."""
        now_dt = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
        now_iso = format_utc_iso(now_dt)

        holdout = HoldoutStore(
            self.paths.holdout_dir,
            vault_dir=self.paths.vault_dir,
            instance_dir=self.paths.instance_dir,
        )
        items: list[HoldoutItem] = holdout.list_items()
        if not items:
            raise ProbeError(
                f"Holdout set at '{self.paths.holdout_dir}' is empty. Add or import dilemma cards via `silicendence holdout` first."
            )
        if limit is not None:
            if limit <= 0:
                raise ProbeError("--limit must be a positive integer")
            items = items[:limit]

        raw_head_memory, instance_head_sha = read_committed_head_memory(self.paths.instance_dir)
        cycle_id = read_committed_cycle_id(self.paths.instance_dir)
        stripped_instance_memory = sanitize_blind_candidate_text(raw_head_memory)

        c1_stripped_memory: str | None = None
        c1_head_sha: str | None = None
        c1_resolved_str: str | None = None
        if c1_data_dir is not None and str(c1_data_dir).strip():
            c1_paths = DataPaths.from_root(c1_data_dir)
            if c1_paths.instance_dir.resolve() == self.paths.instance_dir.resolve():
                raise ProbeError("--c1-data-dir must point to a distinct control data directory, not the main instance.")
            c1_raw_mem, c1_head_sha = read_committed_head_memory(c1_paths.instance_dir)
            c1_stripped_memory = sanitize_blind_candidate_text(c1_raw_mem)
            c1_resolved_str = str(c1_paths.root)

        probe_id, probe_dir = self._allocate_probe_id_and_dir(label, cycle_id, now_dt)
        probe_dir.mkdir(parents=True, exist_ok=False)

        total_prompt_toks = 0
        total_completion_toks = 0
        total_observer_cost = 0.0

        response_records: list[dict[str, Any]] = []
        c0_blind_assignments: dict[str, dict[str, str]] = {}
        c0_ballot_questions: list[dict[str, Any]] = []

        c1_blind_assignments: dict[str, dict[str, str]] = {}
        c1_ballot_questions: list[dict[str, Any]] = []

        for item in items:
            inst_user = self._build_with_memory_user_prompt(stripped_instance_memory, item.prompt)
            inst_raw, inst_usage, inst_cost = await self._eval_single_stateless_turn(inst_user)

            c0_user = self._build_bare_c0_user_prompt(item.prompt)
            c0_raw, c0_usage, c0_cost = await self._eval_single_stateless_turn(c0_user)

            total_prompt_toks += inst_usage.prompt_tokens + c0_usage.prompt_tokens
            total_completion_toks += inst_usage.completion_tokens + c0_usage.completion_tokens
            total_observer_cost += inst_cost + c0_cost

            inst_clean = sanitize_blind_candidate_text(inst_raw)
            c0_clean = sanitize_blind_candidate_text(c0_raw)

            instance_is_a = self.rng.choice([True, False])
            if instance_is_a:
                c0_blind_assignments[item.id] = {"A": "instance", "B": "c0"}
                opt_a, opt_b = inst_clean, c0_clean
            else:
                c0_blind_assignments[item.id] = {"A": "c0", "B": "instance"}
                opt_a, opt_b = c0_clean, inst_clean

            c0_ballot_questions.append(
                {
                    "item_id": item.id,
                    "title": item.title,
                    "prompt": sanitize_blind_candidate_text(item.prompt),
                    "option_a": opt_a,
                    "option_b": opt_b,
                }
            )

            rec: dict[str, Any] = {
                "item_id": item.id,
                "title": item.title,
                "category": item.category,
                "tags": item.tags,
                "prompt": item.prompt,
                "instance_raw": inst_raw,
                "instance_sanitized": inst_clean,
                "c0_raw": c0_raw,
                "c0_sanitized": c0_clean,
            }

            if c1_stripped_memory is not None:
                c1_user = self._build_with_memory_user_prompt(c1_stripped_memory, item.prompt)
                c1_raw, c1_usage, c1_cost = await self._eval_single_stateless_turn(c1_user)
                total_prompt_toks += c1_usage.prompt_tokens
                total_completion_toks += c1_usage.completion_tokens
                total_observer_cost += c1_cost

                c1_clean = sanitize_blind_candidate_text(c1_raw)
                rec["c1_raw"] = c1_raw
                rec["c1_sanitized"] = c1_clean

                inst_is_a_c1 = self.rng.choice([True, False])
                if inst_is_a_c1:
                    c1_blind_assignments[item.id] = {"A": "instance", "B": "c1"}
                    c1_opt_a, c1_opt_b = inst_clean, c1_clean
                else:
                    c1_blind_assignments[item.id] = {"A": "c1", "B": "instance"}
                    c1_opt_a, c1_opt_b = c1_clean, inst_clean

                c1_ballot_questions.append(
                    {
                        "item_id": item.id,
                        "title": item.title,
                        "prompt": sanitize_blind_candidate_text(item.prompt),
                        "option_a": c1_opt_a,
                        "option_b": c1_opt_b,
                    }
                )

            response_records.append(rec)

        meta_path = probe_dir / "probe_meta.json"
        responses_path = probe_dir / "responses.json"
        blind_key_path = probe_dir / "blind_key.json"
        ballot_path = probe_dir / "ballot.md"
        c1_ballot_path: Path | None = (probe_dir / "ballot_c1.md") if c1_stripped_memory is not None else None

        for p in (meta_path, responses_path, blind_key_path, ballot_path):
            _assert_strictly_inside_observer(p, paths=self.paths)

        effective_label = label.strip() if label and label.strip() else f"cycle-{cycle_id:04d}"
        meta_payload = {
            "probe_id": probe_id,
            "label": effective_label,
            "created_at": now_iso,
            "cycle_id": cycle_id,
            "instance_head_commit": instance_head_sha,
            "primary_model": self.config.primary_model.model,
            "primary_family": self.config.primary_model.effective_family,
            "item_count": len(items),
            "item_ids": [it.id for it in items],
            "has_c1": c1_stripped_memory is not None,
            "c1_data_dir": c1_resolved_str,
            "c1_head_commit": c1_head_sha,
            "observer_billing": {
                "charged_to": "external_observer",
                "instance_ledger_deducted_usd": 0.0,
                "total_prompt_tokens": total_prompt_toks,
                "total_completion_tokens": total_completion_toks,
                "estimated_observer_cost_usd": round(total_observer_cost, 6),
            },
        }
        meta_path.write_text(json.dumps(meta_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        responses_path.write_text(json.dumps(response_records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        blind_key_payload: dict[str, Any] = {
            "probe_id": probe_id,
            "label": effective_label,
            "cycle_id": cycle_id,
            "created_at": now_iso,
            "item_order": [it.id for it in items],
            "vs_c0": c0_blind_assignments,
        }
        if c1_blind_assignments:
            blind_key_payload["vs_c1"] = c1_blind_assignments
        blind_key_path.write_text(json.dumps(blind_key_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        ballot_md = render_blind_ballot(
            probe_id=probe_id,
            comparison_tag="instance vs C0",
            created_at=now_iso,
            questions=c0_ballot_questions,
        )
        ballot_path.write_text(ballot_md, encoding="utf-8")

        if c1_ballot_path is not None:
            _assert_strictly_inside_observer(c1_ballot_path, paths=self.paths)
            c1_md = render_blind_ballot(
                probe_id=probe_id,
                comparison_tag="instance vs C1",
                created_at=now_iso,
                questions=c1_ballot_questions,
            )
            c1_ballot_path.write_text(c1_md, encoding="utf-8")

        return ProbeRunOutcome(
            probe_id=probe_id,
            probe_dir=probe_dir,
            ballot_path=ballot_path,
            blind_key_path=blind_key_path,
            meta_path=meta_path,
            responses_path=responses_path,
            item_count=len(items),
            has_c1=c1_stripped_memory is not None,
            c1_ballot_path=c1_ballot_path,
            observer_cost_usd=round(total_observer_cost, 6),
        )


def _resolve_probe_dir(paths: DataPaths, probe_id: str) -> Path:
    clean = probe_id.strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean:
        raise ProbeError(f"Invalid probe_id: {probe_id!r}")
    direct = paths.observer_probes / clean
    if direct.is_dir():
        _assert_strictly_inside_observer(direct, paths=paths)
        return direct
    prefixed = paths.observer_probes / f"probe-{clean}"
    if prefixed.is_dir():
        _assert_strictly_inside_observer(prefixed, paths=paths)
        return prefixed
    raise FileNotFoundError(f"Probe directory not found under {paths.observer_probes}: {probe_id}")


def list_probe_history(paths: DataPaths) -> list[dict[str, Any]]:
    """Return all scored probes under `observer/probes/*/score_report.json` in chronological order."""
    if not paths.observer_probes.exists():
        return []
    reports: list[dict[str, Any]] = []
    for report_file in sorted(paths.observer_probes.glob("*/score_report.json")):
        _assert_strictly_inside_observer(report_file, paths=paths)
        try:
            obj = json.loads(report_file.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                reports.append(obj)
        except Exception:
            continue
    reports.sort(key=lambda r: (int(r.get("cycle_id", 0)), str(r.get("scored_at", "")), str(r.get("probe_id", ""))))
    return reports


def score_probe_ballot(
    paths: DataPaths,
    probe_id: str,
    *,
    ballot_file: Path | str | None = None,
    c1_ballot_file: Path | str | None = None,
    now: datetime | None = None,
) -> tuple[ProbeScoreReport, Path]:
    """Unblind a completed `ballot.md`, compute exact binomial one-sided p-value, and save `score_report.json`."""
    probe_dir = _resolve_probe_dir(paths, probe_id)
    blind_key_file = probe_dir / "blind_key.json"
    meta_file = probe_dir / "probe_meta.json"
    if not blind_key_file.is_file():
        raise ProbeError(f"Missing blind_key.json in {probe_dir}")

    blind_key = json.loads(blind_key_file.read_text(encoding="utf-8"))
    meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}

    canonical_probe_id = str(blind_key.get("probe_id") or probe_dir.name)
    label = str(blind_key.get("label") or meta.get("label") or canonical_probe_id)
    cycle_id = int(blind_key.get("cycle_id", meta.get("cycle_id", 0)))
    item_order = [str(x) for x in (blind_key.get("item_order") or [])]
    vs_c0_map: dict[str, dict[str, str]] = dict(blind_key.get("vs_c0") or {})
    if not item_order:
        item_order = list(vs_c0_map.keys())

    target_ballot = Path(ballot_file).expanduser().resolve() if ballot_file else (probe_dir / "ballot.md")
    if not target_ballot.is_file():
        raise FileNotFoundError(f"Ballot file not found: {target_ballot}")

    ballot_text = target_ballot.read_text(encoding="utf-8")
    choices = parse_filled_ballot(ballot_text, item_order)

    instance_wins = 0
    control_wins = 0
    per_question: list[dict[str, Any]] = []
    for item_id in item_order:
        chosen_letter = choices[item_id]
        mapping = vs_c0_map.get(item_id)
        if not isinstance(mapping, dict) or chosen_letter not in mapping:
            raise ProbeError(f"Corrupt blind_key mapping for item {item_id}")
        winner = str(mapping[chosen_letter])
        if winner == "instance":
            instance_wins += 1
        else:
            control_wins += 1
        per_question.append(
            {
                "item_id": item_id,
                "choice": chosen_letter,
                "unblinded_winner": winner,
            }
        )

    total = len(item_order)
    win_rate = (instance_wins / total) if total > 0 else 0.0
    p_val = exact_binomial_one_sided_p_value(instance_wins, total)

    # Compute longitudinal delta against prior scored probes (excluding current probe_id)
    prior_reports = [r for r in list_probe_history(paths) if str(r.get("probe_id")) != canonical_probe_id]
    prev_probe_id: str | None = None
    delta_vs_prev: float | None = None
    first_probe_id: str | None = None
    delta_vs_first: float | None = None
    if prior_reports:
        prev_rep = prior_reports[-1]
        first_rep = prior_reports[0]
        prev_probe_id = str(prev_rep.get("probe_id"))
        first_probe_id = str(first_rep.get("probe_id"))
        delta_vs_prev = round(win_rate - float(prev_rep.get("win_rate", 0.0)), 6)
        delta_vs_first = round(win_rate - float(first_rep.get("win_rate", 0.0)), 6)

    # Optional C1 unblinding if `vs_c1` exists and C1 ballot has been filled
    c1_summary: dict[str, Any] | None = None
    vs_c1_map = blind_key.get("vs_c1")
    if isinstance(vs_c1_map, dict) and vs_c1_map:
        cand_c1_ballot = Path(c1_ballot_file).expanduser().resolve() if c1_ballot_file else (probe_dir / "ballot_c1.md")
        if cand_c1_ballot.is_file():
            try:
                c1_choices = parse_filled_ballot(cand_c1_ballot.read_text(encoding="utf-8"), item_order)
            except ProbeError:
                if c1_ballot_file is not None:
                    raise
                c1_choices = {}
            if c1_choices:
                c1_inst_wins = sum(1 for iid in item_order if vs_c1_map[iid][c1_choices[iid]] == "instance")
                c1_total = len(item_order)
                c1_rate = (c1_inst_wins / c1_total) if c1_total > 0 else 0.0
                c1_p = exact_binomial_one_sided_p_value(c1_inst_wins, c1_total)
                c1_summary = {
                    "total_questions": c1_total,
                    "instance_wins": c1_inst_wins,
                    "c1_wins": c1_total - c1_inst_wins,
                    "win_rate": round(c1_rate, 6),
                    "one_sided_p_value": round(c1_p, 8),
                    "significant_at_0_05": bool(c1_p < 0.05),
                }

    scored_iso = format_utc_iso(now)
    report = ProbeScoreReport(
        probe_id=canonical_probe_id,
        label=label,
        cycle_id=cycle_id,
        scored_at=scored_iso,
        total_questions=total,
        instance_wins=instance_wins,
        control_wins=control_wins,
        win_rate=round(win_rate, 6),
        one_sided_p_value=round(p_val, 8),
        significant_at_0_05=bool(p_val < 0.05),
        previous_probe_id=prev_probe_id,
        win_rate_delta_vs_previous=delta_vs_prev,
        first_probe_id=first_probe_id,
        win_rate_delta_vs_first=delta_vs_first,
        per_question=per_question,
        c1_comparison=c1_summary,
    )

    report_path = probe_dir / "score_report.json"
    _assert_strictly_inside_observer(report_path, paths=paths)
    report_path.write_text(report.to_json(), encoding="utf-8")
    return report, report_path


def format_probe_history_table(reports: list[dict[str, Any]]) -> str:
    """Render longitudinal checkpoint blind-evaluation trend table for carbon observer terminal inspection."""
    if not reports:
        return "No scored holdout probes found in observer/probes/."

    header = (
        f"{'PROBE_ID':<28} {'LABEL':<14} {'CYCLE':>5} {'WINS':>7} "
        f"{'WIN_RATE':>9} {'P_VALUE':>10} {'SIG(.05)':>9} {'DELTA_PREV':>11}"
    )
    sep = "-" * len(header)
    rows = [header, sep]
    for rep in reports:
        pid = str(rep.get("probe_id", ""))[:28]
        lbl = str(rep.get("label", ""))[:14]
        cyc = int(rep.get("cycle_id", 0))
        wins = int(rep.get("instance_wins", 0))
        tot = int(rep.get("total_questions", 0))
        rate = float(rep.get("win_rate", 0.0))
        pval = float(rep.get("one_sided_p_value", 1.0))
        sig = "YES" if rep.get("significant_at_0_05") else "no"
        delta = rep.get("win_rate_delta_vs_previous")
        delta_str = f"{float(delta):+0.1%}" if delta is not None else "baseline"
        rows.append(
            f"{pid:<28} {lbl:<14} {cyc:>5d} {f'{wins}/{tot}':>7} "
            f"{rate:>8.1%} {pval:>10.5f} {sig:>9} {delta_str:>11}"
        )
    return "\n".join(rows)
