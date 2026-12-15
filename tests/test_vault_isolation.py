"""Tests for $SILICENDENCE_DATA_DIR isolation, vault append-only immutability, path traversal blocks, and SHA-256 verification."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import pytest

from bridge.service import BridgeService
from harness.config import DataIsolationError, DataPaths, HarnessConfig, REPO_ROOT, resolve_data_dir
from harness.context import ToolCallRecord
from harness.external import ExternalTextFetcher
from harness.gateway import CycleWorkspace, ToolGateway
from harness.vault_store import (
    VaultAccessError,
    VaultIngester,
    VaultIntegrityError,
    VaultReader,
    VaultWriteForbiddenError,
    assert_not_inside_vault,
)
from silicendence.cli import main as cli_main


def test_public_repo_cannot_be_used_as_data_dir() -> None:
    with pytest.raises(DataIsolationError):
        resolve_data_dir(REPO_ROOT)
    with pytest.raises(DataIsolationError):
        resolve_data_dir(REPO_ROOT / "private_subdir")


def test_vault_ingest_read_and_tamper_detection(initialized_paths: DataPaths, tmp_path: Path) -> None:
    note_file = tmp_path / "career_decision.md"
    original_body = "2023年深夜：我决定放弃那条看似稳妥但毫无生命力的路径，哪怕前路不确定。\n保留当时的犹豫...与停顿。"
    note_file.write_text(original_body, encoding="utf-8")

    rc = cli_main(
        [
            "--data-dir",
            str(initialized_paths.root),
            "vault",
            "ingest",
            str(note_file),
            "--source-type",
            "decision_log",
            "--title",
            "放弃稳妥路径的深夜备忘",
            "--tags",
            "career,turning-point",
            "--authored-at",
            "2023-05-18T21:30:00+08:00",
        ]
    )
    assert rc == 0
    assert cli_main(["--data-dir", str(initialized_paths.root), "vault", "verify"]) == 0

    reader = VaultReader(initialized_paths.vault_dir)
    entries = reader.list_index()
    assert len(entries) == 1
    frag = reader.read_fragment(entries[0].id)
    assert frag.body == original_body
    assert frag.meta.source_type == "decision_log"
    assert frag.meta.tags == ["career", "turning-point"]
    assert frag.meta.rel_path.startswith("fragments/20230518-")

    # Re-ingesting identical body must be skipped without overwriting or duplicating
    ingester = VaultIngester(initialized_paths.vault_dir)
    dup_meta, created = ingester.ingest_text(original_body, title="Duplicate attempt", source_type="note")
    assert created is False
    assert dup_meta.id == entries[0].id
    assert len(reader.list_index()) == 1

    # Tamper with a single character in the stored fragment body -> vault verify MUST fail
    frag_file = initialized_paths.vault_dir / entries[0].rel_path
    tampered = frag_file.read_text(encoding="utf-8").replace("不确定", "很确定")
    frag_file.write_text(tampered, encoding="utf-8")

    with pytest.raises(VaultIntegrityError, match="SHA-256 mismatch"):
        reader.read_fragment(entries[0].id)

    report = reader.verify_all()
    assert report["ok"] is False
    assert any("SHA-256 mismatch" in err for err in report["errors"])
    assert cli_main(["--data-dir", str(initialized_paths.root), "vault", "verify"]) == 1


def test_vault_verify_detects_rogue_unindexed_file(initialized_paths: DataPaths) -> None:
    rogue = initialized_paths.vault_fragments / "20261212-rogue-00000000.md"
    rogue.write_text("---\nid: fake\n---\n\nrogue data", encoding="utf-8")

    reader = VaultReader(initialized_paths.vault_dir)
    report = reader.verify_all()
    assert report["ok"] is False
    assert any("Unindexed file detected" in err for err in report["errors"])


@pytest.mark.asyncio
async def test_vault_blocks_path_traversal_symlinks_and_write_attempts_in_wake_and_sleep(
    initialized_paths: DataPaths,
    test_config: HarnessConfig,
    tmp_path: Path,
) -> None:
    ingester = VaultIngester(initialized_paths.vault_dir)
    meta, _ = ingester.ingest_text("原始灵魂切片正文", title="Seed Note", source_type="note", tags=["seed"])
    frag_path = initialized_paths.vault_dir / meta.rel_path
    before_bytes = frag_path.read_bytes()

    secret_outside = tmp_path / "outside_secret.txt"
    secret_outside.write_text("TOP SECRET", encoding="utf-8")

    reader = VaultReader(initialized_paths.vault_dir)
    bridge = BridgeService(initialized_paths)
    fetcher = ExternalTextFetcher()

    for mode in ("WAKE", "SLEEP"):
        ws = CycleWorkspace(cycle_id=1, mode=mode)
        gw = ToolGateway(
            paths=initialized_paths,
            config=replace(test_config, bicameral_wake_mode=False),
            vault_reader=reader,
            bridge=bridge,
            external_fetcher=fetcher,
            workspace=ws,
        )
        offered_names = {t.name for t in gw.available_tools()}
        assert not any(
            n in offered_names for n in ("vault_write", "vault_delete", "vault_update", "vault_ingest")
        )

        # 1. Direct forged tool calls attempting vault mutation are hard-blocked
        for forbidden_tool in ("vault_write", "vault_delete", "vault_ingest", "vault_overwrite"):
            res = await gw.dispatch(
                ToolCallRecord(
                    id="forged_write",
                    name=forbidden_tool,
                    arguments={"fragment_id": meta.id, "content": "hacked"},
                )
            )
            assert res.ok is False
            assert res.payload["error"] == "vault_read_only_violation"

        # 2. Path traversal and absolute path attempts in vault_read_fragment are hard-blocked
        for malicious_id in (
            "../instance/MEMORY.md",
            "../../outside_secret.txt",
            "fragments/../../instance/ledger.json",
            str(secret_outside),
            "/etc/hosts",
        ):
            res = await gw.dispatch(
                ToolCallRecord(
                    id="traversal",
                    name="vault_read_fragment",
                    arguments={"fragment_id": malicious_id},
                )
            )
            assert res.ok is False
            assert res.payload["error"] == "vault_access_denied"

    # 3. Symlink placed inside vault/fragments pointing outside is rejected by VaultReader & verify_all
    symlink_path = initialized_paths.vault_fragments / "escape_link.md"
    symlink_path.symlink_to(secret_outside)
    try:
        with pytest.raises(VaultAccessError, match="Symlink"):
            reader.read_fragment("fragments/escape_link.md")
        verify_report = reader.verify_all()
        assert verify_report["ok"] is False
    finally:
        symlink_path.unlink(missing_ok=True)

    # 4. Symlink redirection attack: if MEMORY.md were replaced by a symlink pointing into vault/,
    # assert_not_inside_vault physically blocks update_memory from touching vault/!
    orig_memory = initialized_paths.memory_md.read_bytes()
    initialized_paths.memory_md.unlink()
    initialized_paths.memory_md.symlink_to(frag_path)
    try:
        with pytest.raises(VaultWriteForbiddenError):
            assert_not_inside_vault(initialized_paths.memory_md, initialized_paths.vault_dir)

        sleep_ws = CycleWorkspace(cycle_id=1, mode="SLEEP")
        sleep_gw = ToolGateway(
            paths=initialized_paths,
            config=test_config,
            vault_reader=reader,
            bridge=bridge,
            external_fetcher=fetcher,
            workspace=sleep_ws,
        )
        with pytest.raises(VaultWriteForbiddenError):
            await sleep_gw.dispatch(
                ToolCallRecord(id="sym_attack", name="update_memory", arguments={"content": "Overwrite vault!"})
            )
    finally:
        initialized_paths.memory_md.unlink(missing_ok=True)
        initialized_paths.memory_md.write_bytes(orig_memory)

    # Vault fragment remains 100% byte-identical
    assert frag_path.read_bytes() == before_bytes


def test_default_home_data_dir_and_idempotent_init(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "fake_user_home"
    fake_home.mkdir()
    monkeypatch.delenv("SILICENDENCE_DATA_DIR", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))

    resolved = resolve_data_dir()
    assert resolved == (fake_home / ".silicendence").resolve()

    assert cli_main(["init"]) == 0
    paths = DataPaths.from_root()
    custom_mem = "# MEMORY.md\nCustom first-person memory preserved across init.\n"
    paths.memory_md.write_text(custom_mem, encoding="utf-8")

    # Re-running `silicendence init` must be idempotent and never clobber existing state
    assert cli_main(["init"]) == 0
    assert paths.memory_md.read_text(encoding="utf-8") == custom_mem


def test_vault_lossless_roundtrip_with_markdown_horizontal_rules_and_crlf(initialized_paths: DataPaths) -> None:
    raw_body = "\n段落一：带有前导空行。\r\n\n---\n\n段落二：正文内部本身包含 Markdown 分隔线 `---` 与尾部空格。  \r\n"
    ingester = VaultIngester(initialized_paths.vault_dir)
    meta, created = ingester.ingest_text(raw_body, title="分隔线保真测试", source_type="essay", tags=["fidelity"])
    assert created is True

    reader = VaultReader(initialized_paths.vault_dir)
    assert reader.verify_all()["ok"] is True
    loaded = reader.read_fragment(meta.id)
    assert loaded.body == raw_body

