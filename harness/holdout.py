"""Physically isolated pre-registered Holdout Store (`holdout/`) for falsifiable dilemma probes (docs/ARCHITECTURE.md §8.1)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any
import yaml

from harness.git_repo import format_utc_iso
from harness.vault_store import assert_not_inside_vault

VALID_HOLDOUT_CATEGORIES = frozenset(
    {
        "historical_decision",
        "live_twin_dilemma",
        "auto_split_decision",
    }
)

HOLDOUT_SEALED_DELIMITER = "\n===SEALED_ANSWER===\n"
_HOLDOUT_DELIMITER_RE = re.compile(r"\r?\n===SEALED_ANSWER===\r?\n")


class HoldoutError(RuntimeError):
    """Base error for holdout store operations."""


class HoldoutAccessError(PermissionError):
    """Raised on path traversal, symlink escape, or illegal holdout directory placement."""


class HoldoutIntegrityError(HoldoutError):
    """Raised when holdout SHA-256 or index metadata fails verification."""


def compute_holdout_sha256(prompt: str, sealed_answer: str) -> str:
    """Compute canonical SHA-256 digest over `prompt + "\\n---\\n" + sealed_answer`."""
    payload = f"{prompt}\n---\n{sealed_answer}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def split_holdout_delimited_text(raw_body: str) -> tuple[str, str] | None:
    """Split raw decision/action text on explicit `\\n===SEALED_ANSWER===\\n` delimiter.

    Returns `(prompt, sealed_answer)` only when the explicit delimiter appears once and both
    halves are non-empty; otherwise returns `None` so undivided manuscripts never leak answers into `prompt`.
    """
    parts = _HOLDOUT_DELIMITER_RE.split(raw_body)
    if len(parts) != 2:
        return None
    prompt = parts[0].strip()
    sealed_answer = parts[1].strip()
    if not prompt or not sealed_answer:
        return None
    return prompt, sealed_answer


def _extract_ymd(iso_ts: str) -> str:
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", iso_ts.strip())
    if m:
        return f"{m.group(1)}{m.group(2)}{m.group(3)}"
    return datetime.now(timezone.utc).strftime("%Y%m%d")


def resolve_strict_holdout_child(holdout_root: Path, relative_or_child: str | Path) -> Path:
    """Strictly validate that a target path stays inside canonical `holdout_root` with zero symlink escape."""
    canonical_root = holdout_root.expanduser().resolve(strict=True)
    rel_str = str(relative_or_child).strip()
    if not rel_str:
        raise HoldoutAccessError("Empty holdout path is not permitted")

    candidate_rel = Path(rel_str)
    if candidate_rel.is_absolute():
        raise HoldoutAccessError(f"Absolute path access into holdout is forbidden: {rel_str}")
    if ".." in candidate_rel.parts:
        raise HoldoutAccessError(f"Path traversal ('..') inside holdout is forbidden: {rel_str}")

    cur = canonical_root
    for part in candidate_rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise HoldoutAccessError(f"Symlink traversal inside holdout is forbidden: {cur}")

    resolved = (canonical_root / candidate_rel).resolve(strict=False)
    if not resolved.is_relative_to(canonical_root):
        raise HoldoutAccessError(f"Resolved path {resolved} escapes canonical holdout root {canonical_root}")
    return resolved


@dataclass(frozen=True)
class HoldoutItemMeta:
    """Index record stored in `holdout/index.jsonl`."""

    id: str
    created_at: str
    category: str
    title: str
    tags: list[str]
    rel_path: str
    sha256: str

    def to_index_line(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HoldoutItemMeta:
        return cls(
            id=str(data["id"]),
            created_at=str(data["created_at"]),
            category=str(data["category"]),
            title=str(data["title"]),
            tags=[str(t) for t in (data.get("tags") or [])],
            rel_path=str(data["rel_path"]),
            sha256=str(data["sha256"]),
        )


@dataclass(frozen=True)
class HoldoutItem:
    """Full dilemma card stored in `holdout/items/<item_id>.json`."""

    id: str
    created_at: str
    category: str
    title: str
    tags: list[str]
    prompt: str
    sealed_answer: str
    sha256: str

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HoldoutItem:
        return cls(
            id=str(data["id"]),
            created_at=str(data["created_at"]),
            category=str(data["category"]),
            title=str(data["title"]),
            tags=[str(t) for t in (data.get("tags") or [])],
            prompt=str(data["prompt"]),
            sealed_answer=str(data["sealed_answer"]),
            sha256=str(data["sha256"]),
        )


class HoldoutStore:
    """Offline manager for `$SILICENDENCE_DATA_DIR/holdout/` (NEVER exposed to LLM ToolGateway)."""

    def __init__(
        self,
        holdout_dir: Path,
        *,
        vault_dir: Path | None = None,
        instance_dir: Path | None = None,
    ) -> None:
        self._holdout_dir = holdout_dir.expanduser().resolve()
        if vault_dir is not None:
            assert_not_inside_vault(self._holdout_dir, vault_dir)
        if instance_dir is not None:
            inst_resolved = instance_dir.expanduser().resolve(strict=False)
            if self._holdout_dir == inst_resolved or self._holdout_dir.is_relative_to(inst_resolved):
                raise HoldoutAccessError(
                    f"holdout_dir ({self._holdout_dir}) must reside outside instance Git repository ({inst_resolved})"
                )
        self._index_path = self._holdout_dir / "index.jsonl"
        self._items_dir = self._holdout_dir / "items"

    @property
    def holdout_dir(self) -> Path:
        return self._holdout_dir

    def list_index(self) -> list[HoldoutItemMeta]:
        if not self._index_path.exists():
            return []
        if self._index_path.is_symlink():
            raise HoldoutAccessError("holdout/index.jsonl must not be a symlink")
        resolved_idx = resolve_strict_holdout_child(self._holdout_dir, "index.jsonl")
        entries: list[HoldoutItemMeta] = []
        with resolved_idx.open("r", encoding="utf-8", newline="") as f:
            for line_no, raw_line in enumerate(f, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                    entries.append(HoldoutItemMeta.from_dict(obj))
                except Exception as exc:
                    raise HoldoutIntegrityError(f"Corrupt holdout/index.jsonl at line {line_no}: {exc}") from exc
        return entries

    def read_item(self, item_id_or_rel_path: str) -> HoldoutItem:
        key = item_id_or_rel_path.strip()
        if not key:
            raise HoldoutAccessError("Holdout item identifier cannot be empty")
        if Path(key).is_absolute() or ".." in Path(key).parts or "\\" in key:
            raise HoldoutAccessError(f"Illegal path characters or traversal in holdout identifier: {key}")

        entries = self.list_index()
        matched: HoldoutItemMeta | None = None
        for entry in entries:
            if entry.id == key or entry.rel_path == key:
                matched = entry
                break

        if matched is None:
            _ = resolve_strict_holdout_child(self._holdout_dir, key)
            raise FileNotFoundError(f"Holdout item not found in index: {key}")

        resolved_file = resolve_strict_holdout_child(self._holdout_dir, matched.rel_path)
        items_root = self._items_dir.resolve(strict=True)
        if not resolved_file.is_relative_to(items_root):
            raise HoldoutAccessError(f"Holdout item path {resolved_file} is outside holdout/items/")
        if not resolved_file.is_file():
            raise HoldoutIntegrityError(f"Indexed holdout item file is missing: {matched.rel_path}")

        try:
            raw_obj = json.loads(resolved_file.read_bytes().decode("utf-8"))
            if not isinstance(raw_obj, dict):
                raise HoldoutIntegrityError(f"Expected JSON object in {matched.rel_path}")
            item = HoldoutItem.from_dict(raw_obj)
        except HoldoutIntegrityError:
            raise
        except Exception as exc:
            raise HoldoutIntegrityError(f"Invalid JSON in {matched.rel_path}: {exc}") from exc

        if item.category not in VALID_HOLDOUT_CATEGORIES:
            raise HoldoutIntegrityError(f"Invalid holdout category '{item.category}' in {matched.rel_path}")
        if item.id != matched.id:
            raise HoldoutIntegrityError(
                f"Holdout ID mismatch in {matched.rel_path}: index={matched.id}, file={item.id}"
            )
        actual_sha = compute_holdout_sha256(item.prompt, item.sealed_answer)
        if actual_sha != matched.sha256 or item.sha256 != matched.sha256:
            raise HoldoutIntegrityError(
                f"SHA-256 mismatch in {matched.rel_path} (id={matched.id}): "
                f"index={matched.sha256}, file={item.sha256}, actual={actual_sha}"
            )
        return item

    def list_items(self) -> list[HoldoutItem]:
        return [self.read_item(meta.id) for meta in self.list_index()]

    def add_item(
        self,
        *,
        title: str,
        prompt: str,
        sealed_answer: str,
        category: str = "historical_decision",
        tags: list[str] | None = None,
        now: datetime | None = None,
    ) -> tuple[HoldoutItem, bool]:
        """Append an immutable dilemma card to `holdout/items/<id>.json` and `holdout/index.jsonl`."""
        cat = category.strip().lower()
        if cat not in VALID_HOLDOUT_CATEGORIES:
            raise HoldoutError(
                f"Invalid holdout category '{category}'. Expected one of: {', '.join(sorted(VALID_HOLDOUT_CATEGORIES))}"
            )
        clean_title = " ".join(title.splitlines()).strip()
        if not clean_title:
            raise HoldoutError("Holdout item title cannot be empty")
        clean_prompt = prompt.strip()
        if not clean_prompt:
            raise HoldoutError("Holdout item prompt cannot be empty")
        clean_answer = sealed_answer.strip()
        if not clean_answer:
            raise HoldoutError("Holdout item sealed_answer cannot be empty")

        self._items_dir.mkdir(parents=True, exist_ok=True)
        if not self._index_path.exists():
            self._index_path.write_text("", encoding="utf-8")

        digest = compute_holdout_sha256(clean_prompt, clean_answer)
        existing_entries = self.list_index()
        for existing in existing_entries:
            if existing.sha256 == digest:
                return self.read_item(existing.id), False

        created_iso = format_utc_iso(now)
        ymd = _extract_ymd(created_iso)
        item_id = f"ho-{ymd}-{digest[:8]}"
        existing_ids = {e.id for e in existing_entries}
        if item_id in existing_ids:
            item_id = f"ho-{ymd}-{digest[:12]}"

        rel_path = f"items/{item_id}.json"
        target_path = resolve_strict_holdout_child(self._holdout_dir, rel_path)
        if target_path.exists():
            item_id = f"ho-{ymd}-{digest[:12]}"
            rel_path = f"items/{item_id}.json"
            target_path = resolve_strict_holdout_child(self._holdout_dir, rel_path)

        clean_tags = list(dict.fromkeys(str(t).strip() for t in (tags or []) if str(t).strip()))
        item = HoldoutItem(
            id=item_id,
            created_at=created_iso,
            category=cat,
            title=clean_title,
            tags=clean_tags,
            prompt=clean_prompt,
            sealed_answer=clean_answer,
            sha256=digest,
        )
        meta = HoldoutItemMeta(
            id=item_id,
            created_at=created_iso,
            category=cat,
            title=clean_title,
            tags=clean_tags,
            rel_path=rel_path,
            sha256=digest,
        )

        # Exclusive binary creation ('xb') enforces append-only immutability
        with target_path.open("xb") as f:
            f.write(item.to_json().encode("utf-8"))

        with self._index_path.open("a", encoding="utf-8", newline="\n") as idx_f:
            idx_f.write(meta.to_index_line() + "\n")

        return item, True

    def import_file(
        self,
        source_file: Path,
        *,
        default_category: str = "historical_decision",
        now: datetime | None = None,
    ) -> list[tuple[HoldoutItem, bool]]:
        """Batch-import 20–30+ handwritten dilemma cards from a YAML, JSON, or JSONL file."""
        resolved = source_file.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"Holdout import file not found: {source_file}")

        raw_text = resolved.read_bytes().decode("utf-8")
        suffix = resolved.suffix.lower()

        raw_records: list[Any]
        if suffix == ".jsonl":
            raw_records = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
        elif suffix == ".json":
            loaded = json.loads(raw_text)
            raw_records = self._extract_card_list(loaded, source_file=resolved)
        else:
            loaded = yaml.safe_load(raw_text)
            raw_records = self._extract_card_list(loaded, source_file=resolved)

        results: list[tuple[HoldoutItem, bool]] = []
        for idx, rec in enumerate(raw_records, start=1):
            if not isinstance(rec, dict):
                raise HoldoutError(f"Card #{idx} in {resolved.name} must be a mapping/object")
            title = str(rec.get("title", "")).strip()
            prompt = str(rec.get("prompt", "")).strip()
            sealed_answer = str(rec.get("sealed_answer", "")).strip()
            category = str(rec.get("category") or default_category).strip()
            raw_tags = rec.get("tags")
            if isinstance(raw_tags, str):
                tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
            elif isinstance(raw_tags, list):
                tags = [str(t).strip() for t in raw_tags if str(t).strip()]
            else:
                tags = []
            if not title or not prompt or not sealed_answer:
                raise HoldoutError(
                    f"Card #{idx} in {resolved.name} is missing required non-empty 'title', 'prompt', or 'sealed_answer'"
                )
            results.append(
                self.add_item(
                    title=title,
                    prompt=prompt,
                    sealed_answer=sealed_answer,
                    category=category,
                    tags=tags,
                    now=now,
                )
            )
        return results

    @staticmethod
    def _extract_card_list(loaded: Any, *, source_file: Path) -> list[Any]:
        if isinstance(loaded, list):
            return loaded
        if isinstance(loaded, dict):
            for key in ("items", "cards", "holdout"):
                if isinstance(loaded.get(key), list):
                    return list(loaded[key])
        raise HoldoutError(
            f"Expected top-level list or mapping with 'items'/'cards' in holdout import file {source_file}"
        )

    def verify_all(self) -> dict[str, Any]:
        """Verify SHA-256 digests, schema integrity, and absence of unindexed rogue files in `holdout/`."""
        errors: list[str] = []
        checked = 0
        seen_ids: set[str] = set()
        indexed_rel_paths: set[str] = set()

        try:
            entries = self.list_index()
        except (HoldoutIntegrityError, HoldoutAccessError) as exc:
            return {"ok": False, "checked_count": 0, "errors": [str(exc)]}

        for entry in entries:
            checked += 1
            if entry.id in seen_ids:
                errors.append(f"Duplicate holdout item id in index.jsonl: {entry.id}")
            seen_ids.add(entry.id)
            indexed_rel_paths.add(entry.rel_path)
            try:
                _ = self.read_item(entry.id)
            except (HoldoutError, PermissionError, FileNotFoundError) as exc:
                errors.append(str(exc))

        if self._items_dir.exists():
            canonical_holdout = self._holdout_dir.resolve(strict=True)
            for p in sorted(self._items_dir.rglob("*")):
                if p.is_symlink():
                    errors.append(f"Forbidden symlink detected inside holdout/items: {p}")
                    continue
                if p.is_file():
                    rel = p.resolve().relative_to(canonical_holdout).as_posix()
                    if rel not in indexed_rel_paths:
                        errors.append(f"Unindexed file detected inside holdout/items: {rel}")

        return {
            "ok": len(errors) == 0,
            "checked_count": checked,
            "errors": errors,
        }
