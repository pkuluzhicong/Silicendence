"""Cold-seed manifest schema for zero-consumption milestone snapshots."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path


@dataclass(frozen=True)
class ColdSeedManifest:
    """Immutable metadata descriptor for a dormant fork-0 milestone seed."""

    seed_id: str
    created_at_utc: str
    instance_git_commit: str
    vault_fragment_count: int
    vault_index_sha256: str
    memory_sha256: str
    creed_sha256: str
    note: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n"


def sha256_file(path: Path) -> str:
    if not path.exists():
        return hashlib.sha256(b"").hexdigest()
    return hashlib.sha256(path.read_bytes()).hexdigest()
