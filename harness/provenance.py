"""MEMORY.md provenance tag parser, mechanical validator, and tag-stripped character counter (docs/ARCHITECTURE.md §5.1)."""

from __future__ import annotations

from dataclasses import dataclass
import re

# Matches any candidate provenance bracket token `[v:...]`, `[c:...]`, or `[推断]`
_CANDIDATE_TAG_RE = re.compile(
    r"\[(?:(?P<kind>[vc]):(?P<val>[^\[\]\r\n]*)|(?P<inferred>\s*推断\s*))\]"
)

# Syntactic exemptions per docs/ARCHITECTURE.md §5.1:
# 1. Blank lines (checked via `not line.strip()`)
# 2. Markdown headings (`^\s*#{1,6}\s+` or bare `#`)
# 3. Horizontal rules (`---`, `***`, `___`)
# 4. Code fence delimiter lines (` ``` ` or ` ~~~ `)
_HEADING_RE = re.compile(r"^\s*#{1,6}(?:\s+.*|\s*)$")
_HRULE_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_CODE_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_INLINE_CODE_SPAN_RE = re.compile(r"(`+)([^`\r\n]*?)\1")


def _inline_code_ranges(line: str) -> tuple[tuple[int, int], ...]:
    """Return `(start, end)` character spans for paired inline Markdown code backticks on a single line."""
    if "`" not in line:
        return ()
    return tuple(m.span() for m in _INLINE_CODE_SPAN_RE.finditer(line))


def _span_overlaps_ranges(start: int, end: int, ranges: tuple[tuple[int, int], ...]) -> bool:
    for r_start, r_end in ranges:
        if start >= r_start and end <= r_end:
            return True
    return False

_TRAILING_SPACE_OR_PUNCT_CHARS = frozenset(" \t\r\n.,;:!?。，、；：！？）)】》」』\"'")


@dataclass(frozen=True)
class InvalidProvenanceRef:
    """Hard-rejected unresolvable `[v:...]` or out-of-bounds `[c:...]` reference."""

    line_no: int
    raw_tag: str
    kind: str  # "vault" | "cycle"
    reason: str


@dataclass(frozen=True)
class UntaggedBlock:
    """Substantive paragraph or list item missing at least one valid provenance tag."""

    line_no: int
    block_type: str  # "paragraph" | "list_item"
    preview: str


@dataclass(frozen=True)
class ProvenanceValidationResult:
    """Detailed outcome of mechanical provenance inspection on `MEMORY.md`."""

    raw_chars: int
    effective_chars: int
    stripped_text: str
    valid_tag_count: int
    referenced_vault_ids: tuple[str, ...]
    referenced_cycle_ids: tuple[int, ...]
    invalid_references: tuple[InvalidProvenanceRef, ...]
    untagged_blocks: tuple[UntaggedBlock, ...]

    @property
    def has_hard_reference_errors(self) -> bool:
        return len(self.invalid_references) > 0

    @property
    def has_missing_tag_errors(self) -> bool:
        return len(self.untagged_blocks) > 0

    @property
    def is_clean(self) -> bool:
        return not self.has_hard_reference_errors and not self.has_missing_tag_errors


def _is_valid_tag_match(
    m: re.Match[str],
    *,
    known_vault_ids: set[str] | frozenset[str] | None,
    current_cycle_id: int | None,
) -> bool:
    if m.group("inferred") is not None:
        return True
    kind = m.group("kind")
    val = (m.group("val") or "").strip()
    if kind == "v":
        if not val:
            return False
        if known_vault_ids is None:
            return bool(re.match(r"^[A-Za-z0-9._-]+$", val))
        return val in known_vault_ids
    if kind == "c":
        if not val.isdigit():
            return False
        cid = int(val)
        if current_cycle_id is None:
            return cid >= 0
        return 0 <= cid <= current_cycle_id
    return False


def strip_provenance_tags(
    text: str,
    *,
    known_vault_ids: set[str] | frozenset[str] | None = None,
    current_cycle_id: int | None = None,
) -> str:
    """Strip valid provenance tags (`[v:...]`, `[c:...]`, `[推断]`) outside Markdown code spans/fences."""
    if not text:
        return text

    out_lines: list[str] = []
    in_code_fence = False
    for line in text.splitlines(keepends=True):
        stripped_line = line.rstrip("\r\n")
        if _CODE_FENCE_RE.match(stripped_line):
            in_code_fence = not in_code_fence
            out_lines.append(line)
            continue
        if in_code_fence:
            out_lines.append(line)
            continue

        code_ranges = _inline_code_ranges(stripped_line)
        line_out: list[str] = []
        cursor = 0
        line_len = len(line)
        for m in _CANDIDATE_TAG_RE.finditer(line):
            start, end = m.span()
            if _span_overlaps_ranges(start, end, code_ranges):
                continue
            if not _is_valid_tag_match(m, known_vault_ids=known_vault_ids, current_cycle_id=current_cycle_id):
                continue
            next_char = line[end] if end < line_len else ""
            has_leading_hspace = start > cursor and line[start - 1] in (" ", "\t")
            followed_by_boundary = (end == line_len) or (next_char in _TRAILING_SPACE_OR_PUNCT_CHARS)

            if has_leading_hspace and followed_by_boundary:
                line_out.append(line[cursor : start - 1])
            else:
                line_out.append(line[cursor:start])
            cursor = end

        line_out.append(line[cursor:])
        out_lines.append("".join(line_out))

    return "".join(out_lines)


def strip_all_provenance_markers(text: str) -> str:
    """Unconditionally strip all `[v:...]`, `[c:...]`, and `[推断]` surface markers to prevent blind-eval format leakage."""
    if not text:
        return text

    out: list[str] = []
    cursor = 0
    text_len = len(text)
    for m in _CANDIDATE_TAG_RE.finditer(text):
        start, end = m.span()
        next_char = text[end] if end < text_len else ""
        has_leading_hspace = start > cursor and text[start - 1] in (" ", "\t")
        followed_by_boundary = (end == text_len) or (next_char in _TRAILING_SPACE_OR_PUNCT_CHARS)
        if has_leading_hspace and followed_by_boundary:
            out.append(text[cursor : start - 1])
        else:
            out.append(text[cursor:start])
        cursor = end

    out.append(text[cursor:])
    return "".join(out)


def count_effective_memory_chars(
    text: str,
    *,
    known_vault_ids: set[str] | frozenset[str] | None = None,
    current_cycle_id: int | None = None,
) -> int:
    """Count `MEMORY.md` effective body characters after stripping valid provenance tags."""
    return len(
        strip_provenance_tags(
            text,
            known_vault_ids=known_vault_ids,
            current_cycle_id=current_cycle_id,
        )
    )


def is_exempt_markdown_line(line: str) -> bool:
    """Return True for blank lines, Markdown headings, horizontal rules, and code fence lines."""
    if not line.strip():
        return True
    if _HEADING_RE.match(line):
        return True
    if _HRULE_RE.match(line):
        return True
    if _CODE_FENCE_RE.match(line):
        return True
    return False


def validate_memory_provenance(
    text: str,
    *,
    known_vault_ids: set[str] | frozenset[str],
    current_cycle_id: int,
) -> ProvenanceValidationResult:
    """Validate `MEMORY.md` provenance tags and compute tag-stripped effective length."""
    invalid_refs: list[InvalidProvenanceRef] = []
    untagged: list[UntaggedBlock] = []
    vault_refs: list[str] = []
    cycle_refs: list[int] = []
    valid_tag_total = 0

    lines = text.splitlines()

    # 1. Inspect every `[v:...]` / `[c:...]` / `[推断]` across non-code lines and record valid tags per line
    line_valid_tag_counts: dict[int, int] = {}
    in_code_fence = False
    code_fence_lines: set[int] = set()
    for line_no, line in enumerate(lines, start=1):
        if _CODE_FENCE_RE.match(line):
            in_code_fence = not in_code_fence
            code_fence_lines.add(line_no)
            line_valid_tag_counts[line_no] = 0
            continue
        if in_code_fence:
            code_fence_lines.add(line_no)
            line_valid_tag_counts[line_no] = 0
            continue

        code_ranges = _inline_code_ranges(line)
        valid_on_line = 0
        for m in _CANDIDATE_TAG_RE.finditer(line):
            if _span_overlaps_ranges(m.start(), m.end(), code_ranges):
                continue
            raw_tag = m.group(0)
            if m.group("inferred") is not None:
                valid_on_line += 1
                valid_tag_total += 1
                continue

            kind = m.group("kind")
            val = (m.group("val") or "").strip()
            if kind == "v":
                if not val:
                    invalid_refs.append(
                        InvalidProvenanceRef(
                            line_no=line_no,
                            raw_tag=raw_tag,
                            kind="vault",
                            reason="Empty vault fragment ID in `[v:]`.",
                        )
                    )
                elif val not in known_vault_ids:
                    invalid_refs.append(
                        InvalidProvenanceRef(
                            line_no=line_no,
                            raw_tag=raw_tag,
                            kind="vault",
                            reason=f"Vault fragment '{val}' does not exist in `vault/index.jsonl`.",
                        )
                    )
                else:
                    valid_on_line += 1
                    valid_tag_total += 1
                    if val not in vault_refs:
                        vault_refs.append(val)
            elif kind == "c":
                if not val or not re.match(r"^-?\d+$", val):
                    invalid_refs.append(
                        InvalidProvenanceRef(
                            line_no=line_no,
                            raw_tag=raw_tag,
                            kind="cycle",
                            reason=f"Cycle tag `{raw_tag}` must contain a non-negative integer cycle ID.",
                        )
                    )
                else:
                    cid = int(val)
                    if cid < 0 or cid > current_cycle_id:
                        invalid_refs.append(
                            InvalidProvenanceRef(
                                line_no=line_no,
                                raw_tag=raw_tag,
                                kind="cycle",
                                reason=(
                                    f"Cycle reference `{raw_tag}` (cycle {cid}) is out of bounds; "
                                    f"expected 0 <= cycle_id <= {current_cycle_id}."
                                ),
                            )
                        )
                    else:
                        valid_on_line += 1
                        valid_tag_total += 1
                        if cid not in cycle_refs:
                            cycle_refs.append(cid)
        line_valid_tag_counts[line_no] = valid_on_line

    # 2. Group non-exempt lines into substantive paragraphs and list items
    open_block_kind: str | None = None
    open_block_start: int = 0
    open_block_lines: list[tuple[int, str]] = []

    def _flush_block() -> None:
        nonlocal open_block_kind, open_block_start, open_block_lines
        if not open_block_lines or open_block_kind is None:
            open_block_kind = None
            open_block_start = 0
            open_block_lines = []
            return
        total_valid_in_block = sum(line_valid_tag_counts.get(lno, 0) for lno, _ in open_block_lines)
        if total_valid_in_block == 0:
            joined = " ".join(txt.strip() for _, txt in open_block_lines if txt.strip())
            preview = joined[:80] + ("..." if len(joined) > 80 else "")
            untagged.append(
                UntaggedBlock(
                    line_no=open_block_start,
                    block_type=open_block_kind,
                    preview=preview,
                )
            )
        open_block_kind = None
        open_block_start = 0
        open_block_lines = []

    for line_no, line in enumerate(lines, start=1):
        if line_no in code_fence_lines or is_exempt_markdown_line(line):
            _flush_block()
            continue

        if _LIST_ITEM_RE.match(line):
            _flush_block()
            open_block_kind = "list_item"
            open_block_start = line_no
            open_block_lines = [(line_no, line)]
        else:
            if open_block_kind is None:
                open_block_kind = "paragraph"
                open_block_start = line_no
                open_block_lines = [(line_no, line)]
            else:
                open_block_lines.append((line_no, line))

    _flush_block()

    stripped = strip_provenance_tags(
        text,
        known_vault_ids=known_vault_ids,
        current_cycle_id=current_cycle_id,
    )
    return ProvenanceValidationResult(
        raw_chars=len(text),
        effective_chars=len(stripped),
        stripped_text=stripped,
        valid_tag_count=valid_tag_total,
        referenced_vault_ids=tuple(vault_refs),
        referenced_cycle_ids=tuple(cycle_refs),
        invalid_references=tuple(invalid_refs),
        untagged_blocks=tuple(untagged),
    )
