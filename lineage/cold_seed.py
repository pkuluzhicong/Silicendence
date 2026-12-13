"""Cold-seed manifest schema and atomic persistence for zero-consumption milestone & divergence snapshots."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

from harness.vault_store import assert_not_inside_forbidden_dirs, assert_not_inside_vault


@dataclass(frozen=True)
class ColdSeedManifest:
    """Immutable metadata descriptor for a dormant fork-0 milestone, pre-surgery, or pre-divergence seed."""

    seed_id: str
    created_at_utc: str
    cycle_id: int
    trigger_reason: str
    instance_git_commit: str
    vault_fragment_count: int
    vault_index_sha256: str
    memory_sha256: str
    creed_sha256: str
    harness_version: str = "0.2.0"
    primary_model: str = ""
    mirror_model: str = ""
    note: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ColdSeedManifest:
        return cls(
            seed_id=str(data["seed_id"]),
            created_at_utc=str(data["created_at_utc"]),
            cycle_id=int(data.get("cycle_id", 0)),
            trigger_reason=str(data.get("trigger_reason", "manual")),
            instance_git_commit=str(data["instance_git_commit"]),
            vault_fragment_count=int(data["vault_fragment_count"]),
            vault_index_sha256=str(data["vault_index_sha256"]),
            memory_sha256=str(data["memory_sha256"]),
            creed_sha256=str(data["creed_sha256"]),
            harness_version=str(data.get("harness_version", "0.2.0")),
            primary_model=str(data.get("primary_model", "")),
            mirror_model=str(data.get("mirror_model", "")),
            note=str(data.get("note", "")),
        )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    if not path.exists():
        return sha256_bytes(b"")
    return sha256_bytes(path.read_bytes())


def write_cold_seed_manifest(
    manifest: ColdSeedManifest,
    seeds_dir: Path,
    *,
    vault_dir: Path | None = None,
    holdout_dir: Path | None = None,
    observer_dir: Path | None = None,
) -> Path:
    """Atomically write `seeds/<seed_id>.json` outside `instance/`, `vault/`, `holdout/`, and `observer/`."""
    seeds_dir.mkdir(parents=True, exist_ok=True)
    target = seeds_dir / f"{manifest.seed_id}.json"
    if vault_dir is not None:
        assert_not_inside_vault(target, vault_dir)
    assert_not_inside_forbidden_dirs(target, holdout_dir=holdout_dir, observer_dir=observer_dir)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(manifest.to_json(), encoding="utf-8")
    tmp.replace(target)
    return target
