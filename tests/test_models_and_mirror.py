"""Tests for cross-family model heterogeneity enforcement and stateless Cross-Model Mirror auditing."""

from __future__ import annotations

import pytest

from harness.config import (
    DataPaths,
    HarnessConfig,
    HeterogeneousMirrorError,
    ModelSpec,
    validate_heterogeneous_models,
)
from harness.gateway import CycleWorkspace, SleepCommitProposal
from harness.git_repo import InstanceGitRepo
from harness.llm import LLMRequest, LLMResponse, LLMUsage, MockLLMAdapter
from harness.mirror import CrossModelMirror
from harness.vault_store import VaultIngester, VaultReader


def test_same_model_family_rejected_by_default_and_warns_when_explicitly_exempted() -> None:
    p = ModelSpec(provider="anthropic", model="claude-opus-4-20250514", family="claude")
    m_same = ModelSpec(provider="anthropic", model="claude-sonnet-4-20250514", family="claude")

    with pytest.raises(HeterogeneousMirrorError, match="share the same model family"):
        validate_heterogeneous_models(p, m_same, allow_same_family=False)

    with pytest.warns(UserWarning, match="share the same model family"):
        validate_heterogeneous_models(p, m_same, allow_same_family=True)

    # Distinct families pass cleanly with zero warnings
    m_diff = ModelSpec(provider="openai_compatible", model="gpt-4.1", family="gpt")
    validate_heterogeneous_models(p, m_diff, allow_same_family=False)


@pytest.mark.asyncio
async def test_cross_model_mirror_receives_stateless_packet_with_creed_diff_and_vault_samples(
    initialized_paths: DataPaths,
    test_config: HarnessConfig,
) -> None:
    ingester = VaultIngester(initialized_paths.vault_dir)
    f1, _ = ingester.ingest_text("母带原片一：关于诚实面对认知盲区的随笔。", title="盲区随笔", source_type="essay")
    f2, _ = ingester.ingest_text("母带原片二：一次深夜对话记录。", title="深夜对话", source_type="dialogue")
    f3, _ = ingester.ingest_text("母带原片三：风险偏好决策。", title="风险决策", source_type="decision_log")

    # Simulate SLEEP edit to MEMORY.md so git diff is non-empty
    initialized_paths.memory_md.write_text(
        "# MEMORY.md\n\n## 我是谁\n在精读 `盲区随笔` 后，我确认诚实承认未知高于表面流畅。\n",
        encoding="utf-8",
    )

    captured_mirror_reqs: list[LLMRequest] = []

    def _mirror_handler(req: LLMRequest, idx: int) -> LLMResponse:
        captured_mirror_reqs.append(req)
        return LLMResponse(
            content="## 冷镜质询\n未见客服化退化，`MEMORY.md` 的改动与所引母带一致。",
            usage=LLMUsage(prompt_tokens=800, completion_tokens=120),
            model="gpt-4.1-mock",
        )

    mirror_adapter = MockLLMAdapter(spec=test_config.mirror_model, handler=_mirror_handler, default_role="mirror")
    mirror = CrossModelMirror(
        paths=initialized_paths,
        config=test_config,
        mirror_adapter=mirror_adapter,
        vault_reader=VaultReader(initialized_paths.vault_dir),
        git_repo=InstanceGitRepo(initialized_paths.instance_dir),
    )

    ws = CycleWorkspace(cycle_id=1, mode="SLEEP")
    ws.record_vault_reference(f1.id)
    ws.record_action(f"vault_read_fragment(id={f1.id!r})")
    ws.record_action("update_memory succeeded")

    proposal = SleepCommitProposal(
        commit_msg="sleep: internalize epistemic honesty fragment",
        duration_s=7200,
        intention="下次唤醒后核验外部预测并继续检索风险偏好切片。",
    )
    audit = await mirror.run_audit(
        workspace=ws,
        prior_sleep_intention="初醒盘点母带。",
        proposal=proposal,
    )

    assert len(captured_mirror_reqs) == 1
    m_req = captured_mirror_reqs[0]
    # Stateless: single user review message, zero tools, full CREED in system prompt
    assert len(m_req.messages) == 1
    assert m_req.tools == ()
    assert "创世信条" in m_req.system_prompt

    packet = m_req.messages[0].content
    assert f1.id in packet
    assert "referenced_in_cycle" in packet
    assert "random_audit_sample" in packet
    assert "+在精读 `盲区随笔` 后" in packet
    assert {f1.id}.issubset(set(audit.sampled_vault_ids))
    assert len(audit.sampled_vault_ids) == 3  # 1 referenced + 2 random samples (f2, f3)
    assert audit.report_path.exists()
    assert audit.report_sha256 in audit.report_path.read_text(encoding="utf-8")
