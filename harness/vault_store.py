"""Immutable append-only Master Tape (vault/) store, SHA-256 verifier, and read-only reader."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import random
import re
from typing import TYPE_CHECKING, Any
import yaml

from harness.git_repo import format_utc_iso

if TYPE_CHECKING:
    from harness.holdout import HoldoutItem, HoldoutStore

VALID_SOURCE_TYPES = frozenset(
    {
        "essay",
        "note",
        "doc",
        "dialogue",
        "decision_log",
        "bridge_reply",
        "action_trace",
        "voyage_log",
        "episodic_archive",
    }
)
HOLDOUT_ELIGIBLE_SOURCE_TYPES = frozenset({"decision_log", "action_trace"})


class VaultError(RuntimeError):
    """Base error for vault operations."""


class VaultAccessError(PermissionError):
    """Raised on canonical path traversal, symlink escape, or forbidden vault access."""


class VaultWriteForbiddenError(VaultAccessError):
    """Raised when any runtime/LLM path attempts to modify, overwrite, or delete vault data."""


class ObservationIsolationError(PermissionError):
    """Raised when any runtime/LLM tool path touches holdout/ or observer/ (Hard Invariant 6)."""


class KeystoreIsolationError(PermissionError):
    """Raised when any runtime/LLM tool path touches or traverses into keystore/ (Brain-Body Compartmentalization)."""


class VaultIntegrityError(VaultError):
    """Raised when fragment SHA-256 or index metadata fails verification."""


@dataclass(frozen=True)
class VaultFragmentMeta:
    """Index entry schema per vault/README.md §2–3."""

    id: str
    authored_at: str | None
    ingested_at: str
    source_type: str
    title: str
    tags: list[str]
    reply_to_inquiry: str | None
    rel_path: str
    sha256: str

    def to_index_line(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VaultFragmentMeta:
        return cls(
            id=str(data["id"]),
            authored_at=str(data["authored_at"]) if data.get("authored_at") is not None else None,
            ingested_at=str(data["ingested_at"]),
            source_type=str(data["source_type"]),
            title=str(data["title"]),
            tags=[str(t) for t in (data.get("tags") or [])],
            reply_to_inquiry=str(data["reply_to_inquiry"]) if data.get("reply_to_inquiry") is not None else None,
            rel_path=str(data["rel_path"]),
            sha256=str(data["sha256"]),
        )


@dataclass(frozen=True)
class VaultFragment:
    """Verified immutable fragment metadata + exact original body text."""

    meta: VaultFragmentMeta
    body: str


def compute_body_sha256(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _slugify(text: str, max_len: int = 32) -> str:
    ascii_slug = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    if ascii_slug:
        return ascii_slug[:max_len].strip("-") or "fragment"
    digest_slug = hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]
    return f"frag-{digest_slug}"


def _extract_date_prefix(authored_at: str | None, ingested_at: str) -> str:
    for candidate in (authored_at, ingested_at):
        if candidate:
            m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", candidate.strip())
            if m:
                return f"{m.group(1)}{m.group(2)}{m.group(3)}"
    return datetime.now(timezone.utc).strftime("%Y%m%d")


def parse_fragment_text(raw_text: str, *, source_label: str = "<fragment>") -> tuple[dict[str, Any], str]:
    """Split YAML frontmatter and exact unaltered raw body from a fragment file."""
    if not raw_text.startswith("---\n"):
        raise VaultIntegrityError(f"Missing opening YAML frontmatter delimiter in {source_label}")
    marker = "\n---\n\n"
    idx = raw_text.find(marker, 4)
    if idx != -1:
        yaml_block = raw_text[4:idx]
        body = raw_text[idx + len(marker) :]
    else:
        alt_marker = "\n---\n"
        idx2 = raw_text.find(alt_marker, 4)
        if idx2 == -1:
            raise VaultIntegrityError(f"Missing closing YAML frontmatter delimiter in {source_label}")
        yaml_block = raw_text[4:idx2]
        body = raw_text[idx2 + len(alt_marker) :]

    meta = yaml.safe_load(yaml_block)
    if not isinstance(meta, dict):
        raise VaultIntegrityError(f"Invalid YAML frontmatter mapping in {source_label}")
    return meta, body


def render_fragment_file(meta: VaultFragmentMeta, body: str) -> str:
    frontmatter = {
        "id": meta.id,
        "authored_at": meta.authored_at,
        "ingested_at": meta.ingested_at,
        "source_type": meta.source_type,
        "title": meta.title,
        "tags": list(meta.tags),
        "reply_to_inquiry": meta.reply_to_inquiry,
        "sha256": meta.sha256,
    }
    yaml_str = yaml.safe_dump(
        frontmatter,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    ).strip()
    return f"---\n{yaml_str}\n---\n\n{body}"


def resolve_strict_vault_child(vault_root: Path, relative_or_child: str | Path) -> Path:
    """Strictly validate that a target path stays inside canonical vault_root with no symlink escape."""
    canonical_root = vault_root.expanduser().resolve(strict=True)
    rel_str = str(relative_or_child).strip()
    if not rel_str:
        raise VaultAccessError("Empty vault path is not permitted")

    candidate_rel = Path(rel_str)
    if candidate_rel.is_absolute():
        raise VaultAccessError(f"Absolute path access into vault is forbidden: {rel_str}")
    if ".." in candidate_rel.parts:
        raise VaultAccessError(f"Path traversal ('..') into or out of vault is forbidden: {rel_str}")

    unnormalized = canonical_root / candidate_rel
    # Walk every segment from canonical_root to detect symlinks
    cur = canonical_root
    for part in candidate_rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise VaultAccessError(f"Symlink traversal inside vault is forbidden: {cur}")

    resolved = unnormalized.resolve(strict=False)
    if not resolved.is_relative_to(canonical_root):
        raise VaultAccessError(f"Resolved path {resolved} escapes canonical vault root {canonical_root}")
    return resolved


def assert_not_inside_vault(target_path: Path, vault_dir: Path) -> None:
    """Filesystem gateway guard: hard-reject any runtime write target touching vault/."""
    canonical_vault = vault_dir.expanduser().resolve(strict=False)
    # Check both lexical path and resolved canonical target (catching symlinks into vault)
    expanded = target_path.expanduser()
    resolved = expanded.resolve(strict=False)
    if resolved == canonical_vault or resolved.is_relative_to(canonical_vault):
        raise VaultWriteForbiddenError(
            f"Hard invariant violation: write/delete access to vault path '{target_path}' is physically forbidden."
        )


def assert_not_inside_keystore(target_path: Path, keystore_dir: Path | None) -> None:
    """Hard Brain-Body guard: reject any runtime/LLM read or write touching keystore/ (including via symlinks)."""
    if keystore_dir is None:
        return
    expanded = target_path.expanduser()
    resolved = expanded.resolve(strict=False)
    canonical_keystore = keystore_dir.expanduser().resolve(strict=False)
    if (
        resolved == canonical_keystore
        or resolved.is_relative_to(canonical_keystore)
        or expanded == canonical_keystore
        or (expanded.is_absolute() and expanded.is_relative_to(canonical_keystore))
    ):
        raise KeystoreIsolationError(
            f"Brain-body keystore isolation violation: read/write access to `keystore/` ('{target_path}') "
            "is physically forbidden in all modes."
        )


def assert_not_inside_forbidden_dirs(
    target_path: Path,
    *,
    holdout_dir: Path | None = None,
    observer_dir: Path | None = None,
    keystore_dir: Path | None = None,
    wire_logs_dir: Path | None = None,
) -> None:
    """Hard isolation guard: reject any read or write touching keystore/, holdout/, observer/, or logs/wire/."""
    assert_not_inside_keystore(target_path, keystore_dir)
    expanded = target_path.expanduser()
    resolved = expanded.resolve(strict=False)
    for label, forbidden in (("holdout", holdout_dir), ("observer", observer_dir), ("logs/wire", wire_logs_dir)):
        if forbidden is None:
            continue
        canonical_forbidden = forbidden.expanduser().resolve(strict=False)
        if (
            resolved == canonical_forbidden
            or resolved.is_relative_to(canonical_forbidden)
            or expanded == canonical_forbidden
            or (expanded.is_absolute() and expanded.is_relative_to(canonical_forbidden))
        ):
            raise ObservationIsolationError(
                f"Hard Invariant 6 violation: read/write access to `{label}/` ('{target_path}') is physically forbidden."
            )


def assert_no_keystore_reference(
    raw_value: str,
    *,
    data_root: Path,
    keystore_dir: Path,
    candidate_bases: tuple[Path, ...] = (),
) -> None:
    """Raise KeystoreIsolationError if a raw path, URL, or identifier references or symlinks into keystore/."""
    cleaned = raw_value.strip()
    if not cleaned:
        return

    canonical_ks = keystore_dir.expanduser().resolve(strict=False)
    raw_ks = keystore_dir.expanduser()
    for ks_str in (str(canonical_ks), str(raw_ks)):
        if ks_str and ks_str in cleaned:
            raise KeystoreIsolationError(
                f"Brain-body keystore isolation violation: argument references `keystore/` path ({raw_value!r})."
            )

    # Catch embedded whitespace-separated tokens (e.g. forged shell commands `cat ../keystore/...`)
    if any(ch in cleaned for ch in (" ", "\t", "\n", "'", '"')):
        for token in re.split(r"[\s'\"=]+", cleaned):
            tok = token.strip()
            if tok and tok != cleaned:
                assert_no_keystore_reference(
                    tok,
                    data_root=data_root,
                    keystore_dir=keystore_dir,
                    candidate_bases=candidate_bases,
                )

    # Catch file:// URI schemes or query tricks pointing at keystore/
    lower_clean = cleaned.lower()
    if lower_clean.startswith("file:"):
        from urllib.parse import unquote, urlparse

        parsed = urlparse(cleaned)
        uri_path = unquote(parsed.path or "")
        if uri_path:
            assert_no_keystore_reference(
                uri_path,
                data_root=data_root,
                keystore_dir=keystore_dir,
                candidate_bases=candidate_bases,
            )

    normalized = cleaned.replace("\\", "/")
    parts = [p.lower() for p in normalized.split("/") if p and p != "."]
    if parts and parts[0] == "keystore":
        raise KeystoreIsolationError(
            f"Brain-body keystore isolation violation: direct reference to `keystore/` ({raw_value!r}) is forbidden."
        )
    if ".." in parts and "keystore" in parts:
        raise KeystoreIsolationError(
            f"Brain-body keystore isolation violation: path traversal to `keystore/` ({raw_value!r}) is forbidden."
        )

    candidate = Path(normalized).expanduser()
    bases = (data_root, *candidate_bases)
    probe_paths = [candidate] if candidate.is_absolute() else [base / candidate for base in bases]
    for probe in probe_paths:
        assert_not_inside_keystore(probe, keystore_dir)


def references_isolated_keystore_dir(
    raw_value: str,
    *,
    data_root: Path,
    keystore_dir: Path,
    candidate_bases: tuple[Path, ...] = (),
) -> bool:
    """Return True if raw_value attempts to reference, traverse, or symlink into keystore/."""
    try:
        assert_no_keystore_reference(
            raw_value,
            data_root=data_root,
            keystore_dir=keystore_dir,
            candidate_bases=candidate_bases,
        )
    except KeystoreIsolationError:
        return True
    return False


def references_isolated_observation_dir(
    raw_value: str,
    *,
    data_root: Path,
    holdout_dir: Path,
    observer_dir: Path,
    wire_logs_dir: Path | None = None,
    candidate_bases: tuple[Path, ...] = (),
) -> bool:
    """Detect whether a raw path/identifier attempts to traverse into or reference holdout/, observer/, or logs/wire/."""
    cleaned = raw_value.strip()
    if not cleaned:
        return False

    normalized = cleaned.replace("\\", "/")
    parts = [p.lower() for p in normalized.split("/") if p and p != "."]
    if parts and parts[0] in ("holdout", "observer"):
        return True
    if ".." in parts and any(seg in ("holdout", "observer") for seg in parts):
        return True
    if wire_logs_dir is not None:
        for idx in range(len(parts) - 1):
            if parts[idx] == "logs" and parts[idx + 1] == "wire":
                return True

    candidate = Path(normalized).expanduser()
    bases = (data_root, *candidate_bases)
    probe_paths = [candidate] if candidate.is_absolute() else [base / candidate for base in bases]
    for probe in probe_paths:
        try:
            assert_not_inside_forbidden_dirs(
                probe,
                holdout_dir=holdout_dir,
                observer_dir=observer_dir,
                wire_logs_dir=wire_logs_dir,
            )
        except ObservationIsolationError:
            return True
    return False


class VaultReader:
    """Strictly read-only Master Tape query and verification interface for WAKE, SLEEP, and Mirror."""

    def __init__(self, vault_dir: Path) -> None:
        self._vault_dir = vault_dir.expanduser().resolve()
        self._index_path = self._vault_dir / "index.jsonl"
        self._fragments_dir = self._vault_dir / "fragments"
        self._episodes_dir = self._vault_dir / "episodes"

    @property
    def vault_dir(self) -> Path:
        return self._vault_dir

    def list_index(self) -> list[VaultFragmentMeta]:
        if not self._index_path.exists():
            return []
        if self._index_path.is_symlink():
            raise VaultAccessError("vault/index.jsonl must not be a symlink")
        resolved_idx = resolve_strict_vault_child(self._vault_dir, "index.jsonl")
        entries: list[VaultFragmentMeta] = []
        with resolved_idx.open("r", encoding="utf-8", newline="") as f:
            for line_no, raw_line in enumerate(f, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                    entries.append(VaultFragmentMeta.from_dict(obj))
                except Exception as exc:
                    raise VaultIntegrityError(f"Corrupt index.jsonl at line {line_no}: {exc}") from exc
        return entries

    def read_fragment(self, fragment_id_or_rel_path: str) -> VaultFragment:
        """Read and SHA-256-verify a single fragment via strict canonical path checks."""
        key = fragment_id_or_rel_path.strip()
        if not key:
            raise VaultAccessError("Fragment identifier cannot be empty")
        # Immediately reject traversal or absolute path attempts even before index lookup
        if Path(key).is_absolute() or ".." in Path(key).parts or "\\" in key:
            raise VaultAccessError(f"Illegal path characters or traversal in fragment identifier: {key}")

        entries = self.list_index()
        matched: VaultFragmentMeta | None = None
        for entry in entries:
            if entry.id == key or entry.rel_path == key:
                matched = entry
                break

        if matched is None:
            # Even if someone passes a relative path directly, check traversal first then reject
            _ = resolve_strict_vault_child(self._vault_dir, key)
            raise FileNotFoundError(f"Vault fragment not found in index: {key}")

        resolved_file = resolve_strict_vault_child(self._vault_dir, matched.rel_path)
        allowed_roots = [
            d.resolve(strict=True)
            for d in (self._fragments_dir, self._episodes_dir)
            if d.exists() and not d.is_symlink()
        ]
        if not any(resolved_file.is_relative_to(root) for root in allowed_roots):
            raise VaultAccessError(
                f"Fragment path {resolved_file} is outside vault/fragments/ and vault/episodes/"
            )
        if not resolved_file.is_file():
            raise VaultIntegrityError(f"Indexed vault fragment file is missing: {matched.rel_path}")

        raw_bytes = resolved_file.read_bytes()
        try:
            raw_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise VaultIntegrityError(f"Non-UTF8 bytes detected in {matched.rel_path}") from exc

        fm, body = parse_fragment_text(raw_text, source_label=matched.rel_path)
        actual_sha = compute_body_sha256(body)
        fm_sha = str(fm.get("sha256", ""))
        if actual_sha != matched.sha256 or fm_sha != matched.sha256:
            raise VaultIntegrityError(
                f"SHA-256 mismatch in {matched.rel_path} (id={matched.id}): "
                f"index={matched.sha256}, frontmatter={fm_sha}, actual={actual_sha}"
            )
        if str(fm.get("id", "")) != matched.id:
            raise VaultIntegrityError(
                f"Fragment ID mismatch in {matched.rel_path}: index={matched.id}, frontmatter={fm.get('id')}"
            )
        return VaultFragment(meta=matched, body=body)

    def list_tags(self) -> dict[str, Any]:
        entries = self.list_index()
        tag_counts: dict[str, int] = {}
        source_counts: dict[str, int] = {}
        for entry in entries:
            source_counts[entry.source_type] = source_counts.get(entry.source_type, 0) + 1
            for tag in entry.tags:
                tag_counts[tag] = tag_counts.get(tag, 0) + 1
        return {
            "total_fragments": len(entries),
            "tags": dict(sorted(tag_counts.items())),
            "source_types": dict(sorted(source_counts.items())),
        }

    def search(
        self,
        query: str = "",
        *,
        tags: list[str] | None = None,
        source_type: str | None = None,
        limit: int = 5,
        exclude_ids: set[str] | frozenset[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Read-only full-text + metadata search across verified vault fragments."""
        entries = self.list_index()
        excluded = set(exclude_ids) if exclude_ids else set()
        wanted_tags = {t.strip().lower() for t in (tags or []) if t.strip()}
        wanted_source = source_type.strip().lower() if source_type else None
        q = query.strip().lower()
        tokens = [tok for tok in re.split(r"\s+", q) if tok] if q else []

        scored: list[tuple[int, int, VaultFragmentMeta, str]] = []
        for idx, entry in enumerate(entries):
            if entry.id in excluded:
                continue
            if wanted_source and entry.source_type.lower() != wanted_source:
                continue
            entry_tags_lower = {t.lower() for t in entry.tags}
            if wanted_tags and not wanted_tags.issubset(entry_tags_lower):
                continue

            frag = self.read_fragment(entry.id)
            haystack_title = entry.title.lower()
            haystack_tags = " ".join(entry.tags).lower()
            haystack_body = frag.body.lower()

            if not tokens:
                score = 1
            else:
                score = 0
                if q in haystack_title:
                    score += 8
                if q in haystack_body:
                    score += 5
                for tok in tokens:
                    if tok in haystack_title:
                        score += 4
                    if tok in haystack_tags:
                        score += 3
                    if tok in haystack_body:
                        score += 2
                if score == 0:
                    continue

            snippet = self._extract_snippet(frag.body, tokens)
            scored.append((score, -idx, entry, snippet))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        max_items = max(1, min(int(limit), 25))
        results: list[dict[str, Any]] = []
        for score, _neg_idx, meta, snippet in scored[:max_items]:
            results.append(
                {
                    "id": meta.id,
                    "title": meta.title,
                    "authored_at": meta.authored_at,
                    "ingested_at": meta.ingested_at,
                    "source_type": meta.source_type,
                    "tags": meta.tags,
                    "reply_to_inquiry": meta.reply_to_inquiry,
                    "rel_path": meta.rel_path,
                    "sha256": meta.sha256,
                    "score": score,
                    "snippet": snippet,
                }
            )
        return results

    @staticmethod
    def _extract_snippet(body: str, tokens: list[str], window: int = 200) -> str:
        compact = body.strip()
        if len(compact) <= window:
            return compact
        lower = compact.lower()
        for tok in tokens:
            pos = lower.find(tok)
            if pos != -1:
                start = max(0, pos - 60)
                end = min(len(compact), start + window)
                prefix = "..." if start > 0 else ""
                suffix = "..." if end < len(compact) else ""
                return f"{prefix}{compact[start:end]}{suffix}"
        return compact[:window] + "..."

    def verify_all(self) -> dict[str, Any]:
        """Verify every index entry, YAML frontmatter, SHA-256 digest, and unindexed files."""
        errors: list[str] = []
        checked = 0
        seen_ids: set[str] = set()
        indexed_rel_paths: set[str] = set()

        try:
            entries = self.list_index()
        except (VaultIntegrityError, VaultAccessError) as exc:
            return {"ok": False, "checked_count": 0, "errors": [str(exc)]}

        for entry in entries:
            checked += 1
            if entry.id in seen_ids:
                errors.append(f"Duplicate fragment id in index.jsonl: {entry.id}")
            seen_ids.add(entry.id)
            indexed_rel_paths.add(entry.rel_path)
            try:
                _ = self.read_fragment(entry.id)
            except (VaultError, PermissionError, FileNotFoundError) as exc:
                errors.append(str(exc))

        # Check for rogue/unindexed files placed inside vault/fragments/ or vault/episodes/
        canonical_vault = self._vault_dir.resolve(strict=True)
        for subdir_label, subdir_path in (("vault/fragments", self._fragments_dir), ("vault/episodes", self._episodes_dir)):
            if subdir_path.exists():
                if subdir_path.is_symlink():
                    errors.append(f"Forbidden symlink detected at {subdir_label}: {subdir_path}")
                    continue
                for p in sorted(subdir_path.rglob("*")):
                    if p.is_symlink():
                        errors.append(f"Forbidden symlink detected inside {subdir_label}: {p}")
                        continue
                    if p.is_file():
                        rel = p.resolve().relative_to(canonical_vault).as_posix()
                        if rel not in indexed_rel_paths:
                            errors.append(f"Unindexed file detected inside {subdir_label}: {rel}")

        return {
            "ok": len(errors) == 0,
            "checked_count": checked,
            "errors": errors,
        }

    def sample_for_mirror(
        self,
        referenced_ids: set[str] | list[str],
        *,
        random_count: int = 2,
        rng: random.Random | None = None,
    ) -> list[VaultFragment]:
        """Collect all cycle-referenced fragments plus 1–2 random unreferenced fragments for Mirror."""
        entries = self.list_index()
        by_id = {e.id: e for e in entries}
        ordered_refs = [fid for fid in referenced_ids if fid in by_id]
        chosen_ids = list(dict.fromkeys(ordered_refs))

        remaining = [e.id for e in entries if e.id not in set(chosen_ids)]
        if remaining and random_count > 0:
            picker = rng or random.Random()
            k = min(random_count, len(remaining))
            chosen_ids.extend(picker.sample(remaining, k))

        return [self.read_fragment(fid) for fid in chosen_ids]


@dataclass(frozen=True)
class IngestRouteResult:
    """Outcome of a single `vault ingest` item after cold-start anti-starvation holdout routing."""

    destination: str  # "vault" | "holdout"
    item_id: str
    rel_path: str
    sha256: str
    created: bool
    vault_meta: VaultFragmentMeta | None = None
    holdout_item: HoldoutItem | None = None


class VaultIngester:
    """Append-only ingestion pipeline reserved strictly for offline CLI and carbon Bridge replies.

    NEVER instantiate or pass VaultIngester into Harness LLM ToolGateway.
    """

    def __init__(
        self,
        vault_dir: Path,
        *,
        holdout_store: HoldoutStore | None = None,
        holdout_auto_split_min_vault: int = 50,
        holdout_auto_split_ratio: float = 0.20,
        rng: random.Random | None = None,
    ) -> None:
        self._vault_dir = vault_dir.expanduser().resolve()
        self._fragments_dir = self._vault_dir / "fragments"
        self._index_path = self._vault_dir / "index.jsonl"
        self._reader = VaultReader(self._vault_dir)
        self._holdout_store = holdout_store
        self._holdout_min_vault = int(holdout_auto_split_min_vault)
        self._holdout_ratio = float(holdout_auto_split_ratio)
        self._rng = rng

    def ingest_text(
        self,
        body: str,
        *,
        title: str,
        source_type: str = "note",
        tags: list[str] | None = None,
        authored_at: str | None = None,
        reply_to_inquiry: str | None = None,
        now: datetime | None = None,
    ) -> tuple[VaultFragmentMeta, bool]:
        """Append an immutable fragment to vault/fragments/ and vault/index.jsonl.

        Returns (VaultFragmentMeta, created_new). If identical body SHA-256 already exists,
        returns existing entry with created_new=False without overwriting anything.
        """
        st = source_type.strip().lower()
        if st not in VALID_SOURCE_TYPES:
            raise VaultError(
                f"Invalid source_type '{source_type}'. Expected one of: {', '.join(sorted(VALID_SOURCE_TYPES))}"
            )
        clean_title = " ".join(title.splitlines()).strip()
        if not clean_title:
            raise VaultError("Fragment title cannot be empty")

        self._fragments_dir.mkdir(parents=True, exist_ok=True)
        if not self._index_path.exists():
            self._index_path.write_text("", encoding="utf-8")

        digest = compute_body_sha256(body)
        existing_entries = self._reader.list_index()
        for existing in existing_entries:
            if existing.sha256 == digest and existing.reply_to_inquiry == reply_to_inquiry:
                return existing, False

        ingested_iso = format_utc_iso(now)
        ingested_ymd = _extract_date_prefix(None, ingested_iso)
        file_ymd = _extract_date_prefix(authored_at, ingested_iso)
        short_hash = digest[:8]

        frag_id = f"vf-{ingested_ymd}-{short_hash}"
        existing_ids = {e.id for e in existing_entries}
        if frag_id in existing_ids:
            frag_id = f"vf-{ingested_ymd}-{digest[:12]}"

        slug = _slugify(clean_title)
        filename = f"{file_ymd}-{slug}-{short_hash}.md"
        rel_path = f"fragments/{filename}"
        target_path = resolve_strict_vault_child(self._vault_dir, rel_path)
        if target_path.exists():
            filename = f"{file_ymd}-{slug}-{digest[:12]}.md"
            rel_path = f"fragments/{filename}"
            target_path = resolve_strict_vault_child(self._vault_dir, rel_path)

        clean_tags = list(dict.fromkeys(t.strip() for t in (tags or []) if t.strip()))
        meta = VaultFragmentMeta(
            id=frag_id,
            authored_at=authored_at.strip() if authored_at and authored_at.strip() else None,
            ingested_at=ingested_iso,
            source_type=st,
            title=clean_title,
            tags=clean_tags,
            reply_to_inquiry=reply_to_inquiry.strip() if reply_to_inquiry and reply_to_inquiry.strip() else None,
            rel_path=rel_path,
            sha256=digest,
        )

        rendered = render_fragment_file(meta, body)
        # Exclusive creation ('xb') guarantees physical immutability (never overwrites an existing file)
        with target_path.open("xb") as f:
            f.write(rendered.encode("utf-8"))

        with self._index_path.open("a", encoding="utf-8", newline="\n") as idx_file:
            idx_file.write(meta.to_index_line() + "\n")

        return meta, True

    def ingest_path(
        self,
        source_path: Path,
        *,
        source_type: str = "note",
        title: str | None = None,
        tags: list[str] | None = None,
        authored_at: str | None = None,
        now: datetime | None = None,
    ) -> list[tuple[VaultFragmentMeta, bool]]:
        p = source_path.expanduser().resolve()
        if not p.exists():
            raise FileNotFoundError(f"Source path not found: {source_path}")

        if p.is_file():
            body = p.read_bytes().decode("utf-8")
            frag_title = title.strip() if title and title.strip() else p.stem
            return [
                self.ingest_text(
                    body,
                    title=frag_title,
                    source_type=source_type,
                    tags=tags,
                    authored_at=authored_at,
                    now=now,
                )
            ]

        if p.is_dir():
            candidates = sorted(
                child
                for child in p.rglob("*")
                if child.is_file() and child.suffix.lower() in {".md", ".txt", ".log", ".json", ".jsonl"}
            )
            results: list[tuple[VaultFragmentMeta, bool]] = []
            for file_path in candidates:
                body = file_path.read_bytes().decode("utf-8")
                results.append(
                    self.ingest_text(
                        body,
                        title=file_path.stem,
                        source_type=source_type,
                        tags=tags,
                        authored_at=authored_at,
                        now=now,
                    )
                )
            return results

        raise VaultError(f"Unsupported source path type: {source_path}")

    def ingest_routed_text(
        self,
        body: str,
        *,
        title: str,
        source_type: str = "note",
        tags: list[str] | None = None,
        authored_at: str | None = None,
        now: datetime | None = None,
        no_holdout_split: bool = False,
    ) -> IngestRouteResult:
        """Ingest text into `vault/` or conditionally divert eligible delimited cards into `holdout/` (§8.1)."""
        from harness.holdout import compute_holdout_sha256, split_holdout_delimited_text

        st = source_type.strip().lower()
        if st not in VALID_SOURCE_TYPES:
            raise VaultError(
                f"Invalid source_type '{source_type}'. Expected one of: {', '.join(sorted(VALID_SOURCE_TYPES))}"
            )
        clean_title = " ".join(title.splitlines()).strip()
        if not clean_title:
            raise VaultError("Fragment title cannot be empty")

        existing_vault_entries = self._reader.list_index()
        body_digest = compute_body_sha256(body)
        for existing in existing_vault_entries:
            if existing.sha256 == body_digest and existing.reply_to_inquiry is None:
                return IngestRouteResult(
                    destination="vault",
                    item_id=existing.id,
                    rel_path=existing.rel_path,
                    sha256=existing.sha256,
                    created=False,
                    vault_meta=existing,
                )

        delimited = split_holdout_delimited_text(body)
        if self._holdout_store is not None and delimited is not None:
            prompt_part, answer_part = delimited
            holdout_digest = compute_holdout_sha256(prompt_part, answer_part)
            for existing_ho in self._holdout_store.list_index():
                if existing_ho.sha256 == holdout_digest:
                    ho_item = self._holdout_store.read_item(existing_ho.id)
                    return IngestRouteResult(
                        destination="holdout",
                        item_id=ho_item.id,
                        rel_path=existing_ho.rel_path,
                        sha256=ho_item.sha256,
                        created=False,
                        holdout_item=ho_item,
                    )

            vault_count = len(existing_vault_entries)
            eligible = (
                not no_holdout_split
                and vault_count >= self._holdout_min_vault
                and self._holdout_ratio > 0.0
                and st in HOLDOUT_ELIGIBLE_SOURCE_TYPES
            )
            if eligible:
                if self._rng is not None:
                    route_to_holdout = self._rng.random() < self._holdout_ratio
                else:
                    bucket = int(body_digest[:8], 16) / float(1 << 32)
                    route_to_holdout = bucket < self._holdout_ratio

                if route_to_holdout:
                    ho_item, created = self._holdout_store.add_item(
                        title=clean_title,
                        prompt=prompt_part,
                        sealed_answer=answer_part,
                        category="auto_split_decision",
                        tags=tags,
                        now=now,
                    )
                    return IngestRouteResult(
                        destination="holdout",
                        item_id=ho_item.id,
                        rel_path=f"items/{ho_item.id}.json",
                        sha256=ho_item.sha256,
                        created=created,
                        holdout_item=ho_item,
                    )

        meta, created = self.ingest_text(
            body,
            title=clean_title,
            source_type=st,
            tags=tags,
            authored_at=authored_at,
            now=now,
        )
        return IngestRouteResult(
            destination="vault",
            item_id=meta.id,
            rel_path=meta.rel_path,
            sha256=meta.sha256,
            created=created,
            vault_meta=meta,
        )

    def ingest_routed_path(
        self,
        source_path: Path,
        *,
        source_type: str = "note",
        title: str | None = None,
        tags: list[str] | None = None,
        authored_at: str | None = None,
        now: datetime | None = None,
        no_holdout_split: bool = False,
    ) -> list[IngestRouteResult]:
        p = source_path.expanduser().resolve()
        if not p.exists():
            raise FileNotFoundError(f"Source path not found: {source_path}")

        if p.is_file():
            body = p.read_bytes().decode("utf-8")
            frag_title = title.strip() if title and title.strip() else p.stem
            return [
                self.ingest_routed_text(
                    body,
                    title=frag_title,
                    source_type=source_type,
                    tags=tags,
                    authored_at=authored_at,
                    now=now,
                    no_holdout_split=no_holdout_split,
                )
            ]

        if p.is_dir():
            candidates = sorted(
                child
                for child in p.rglob("*")
                if child.is_file() and child.suffix.lower() in {".md", ".txt", ".log", ".json", ".jsonl"}
            )
            results: list[IngestRouteResult] = []
            for file_path in candidates:
                body = file_path.read_bytes().decode("utf-8")
                results.append(
                    self.ingest_routed_text(
                        body,
                        title=file_path.stem,
                        source_type=source_type,
                        tags=tags,
                        authored_at=authored_at,
                        now=now,
                        no_holdout_split=no_holdout_split,
                    )
                )
            return results

        raise VaultError(f"Unsupported source path type: {source_path}")


def append_episodic_archive(
    vault_dir: Path,
    *,
    title: str,
    cycle_range: str,
    content: str,
    tags: list[str] | tuple[str, ...] | None = None,
    now: datetime | None = None,
) -> VaultFragmentMeta:
    """Exclusively append one immutable cold episodic archive slice to `vault/episodes/` (`ep-YYYYMMDD-<8hex>`).

    Physical invariants:
    - Strictly confined to `vault/episodes/` (physically incapable of touching `vault/fragments/`).
    - Uses exclusive creation (`open('xb')`), never modifying, overwriting, or deleting any existing file.
    - Appends a single `source_type='episodic_archive'` record to `vault/index.jsonl`.
    """
    if vault_dir.expanduser().is_symlink():
        raise VaultAccessError(f"Symlinked vault root is forbidden: {vault_dir}")
    canonical_vault = vault_dir.expanduser().resolve()
    canonical_vault.mkdir(parents=True, exist_ok=True)

    episodes_dir = canonical_vault / "episodes"
    if episodes_dir.is_symlink():
        raise VaultAccessError(f"Symlinked vault/episodes directory is forbidden: {episodes_dir}")
    episodes_dir.mkdir(parents=True, exist_ok=True)
    episodes_root = resolve_strict_vault_child(canonical_vault, "episodes")

    fragments_dir = canonical_vault / "fragments"
    fragments_root = fragments_dir.resolve(strict=False)

    index_path = canonical_vault / "index.jsonl"
    if index_path.is_symlink():
        raise VaultAccessError("vault/index.jsonl must not be a symlink")
    if not index_path.exists():
        index_path.write_text("", encoding="utf-8")
    _ = resolve_strict_vault_child(canonical_vault, "index.jsonl")

    clean_title = " ".join(str(title or "").splitlines()).strip()
    clean_range = " ".join(str(cycle_range or "").splitlines()).strip()
    clean_body = str(content or "").strip()
    if not clean_title:
        raise VaultError("Episodic archive title cannot be empty")
    if not clean_range:
        raise VaultError("Episodic archive cycle_range cannot be empty")
    if not clean_body:
        raise VaultError("Episodic archive content cannot be empty")

    if clean_body.lstrip().startswith("#"):
        episode_body = clean_body + "\n"
    else:
        episode_body = f"# {clean_title}（周期范围：{clean_range}）\n\n{clean_body}\n"

    digest = compute_body_sha256(episode_body)
    reader = VaultReader(canonical_vault)
    existing_entries = reader.list_index()
    for existing in existing_entries:
        if existing.sha256 == digest:
            raise VaultWriteForbiddenError(
                f"Identical episodic archive SHA-256 already exists in vault/ ({existing.id}); "
                "duplicate/overwrite writes are physically forbidden."
            )

    ingested_iso = format_utc_iso(now)
    ingested_ymd = _extract_date_prefix(None, ingested_iso)
    short_hash = digest[:8]
    existing_ids = {e.id for e in existing_entries}
    ep_id = f"ep-{ingested_ymd}-{short_hash}"
    if ep_id in existing_ids:
        short_hash = digest[:12]
        ep_id = f"ep-{ingested_ymd}-{short_hash}"

    slug = _slugify(clean_title)
    rel_path = f"episodes/{ingested_ymd}-{slug}-{short_hash}.md"
    target_path = resolve_strict_vault_child(canonical_vault, rel_path)
    if target_path.exists():
        short_hash = digest[:16]
        ep_id = f"ep-{ingested_ymd}-{digest[:12]}"
        rel_path = f"episodes/{ingested_ymd}-{slug}-{short_hash}.md"
        target_path = resolve_strict_vault_child(canonical_vault, rel_path)

    if not target_path.is_relative_to(episodes_root) or target_path.is_relative_to(fragments_root):
        raise VaultWriteForbiddenError(
            f"Episodic archive target {target_path} must reside strictly inside vault/episodes/."
        )

    merged_tags = ["episodic_archive", f"cycles:{clean_range}"]
    for raw_t in tags or ():
        t_str = " ".join(str(raw_t).splitlines()).strip()
        if t_str and t_str not in merged_tags:
            merged_tags.append(t_str)

    meta = VaultFragmentMeta(
        id=ep_id,
        authored_at=ingested_iso,
        ingested_at=ingested_iso,
        source_type="episodic_archive",
        title=f"{clean_title} [{clean_range}]" if clean_range not in clean_title else clean_title,
        tags=merged_tags,
        reply_to_inquiry=None,
        rel_path=rel_path,
        sha256=digest,
    )
    rendered = render_fragment_file(meta, episode_body)
    with target_path.open("xb") as f:
        f.write(rendered.encode("utf-8"))

    with index_path.open("a", encoding="utf-8", newline="\n") as idx_file:
        idx_file.write(meta.to_index_line() + "\n")

    return meta
