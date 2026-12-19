"""Controlled read-only external text/web fetcher with Retinal Structural Compaction for WAKE mode exploration."""

from __future__ import annotations

from collections.abc import Mapping
import html
import ipaddress
import json
import logging
import re
import socket
from typing import Any
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET
import httpx

from harness.sanitizer import contains_reserved_tags, sanitize_untrusted_text

logger = logging.getLogger("silicendence.external")


class ExternalFetchError(RuntimeError):
    """Raised when an external HTTP fetch violates scheme, host, timeout, or size rules."""


DEFAULT_EXTERNAL_FETCH_MAX_BYTES = 393216  # 384 KiB raw stream buffer ceiling
DEFAULT_EXTERNAL_FETCH_MAX_OUTPUT_CHARS = 12000  # Bounded output ceiling after retinal compaction
MAX_FEED_PREVIEW_ITEMS = 30
MAX_FEED_ITEM_SUMMARY_CHARS = 200
MAX_JSON_PREVIEW_ITEMS = 25
MAX_JSON_DEEP_LIST_ITEMS = 10
MAX_GEOJSON_STR_CHARS = 160
MAX_GENERIC_JSON_STR_CHARS = 200
DEFAULT_ICY_RADIO_PROBE_MAX_BYTES = 32768  # Strict 32 KiB max probe ceiling for live radio metadata
DEFAULT_RADIO_AUDIO_SAMPLE_MAX_BYTES = 524288  # Strict 512 KiB max sample ceiling (~12-15s live radio stream)
DEFAULT_IMAGE_FETCH_MAX_BYTES = 2 * 1024 * 1024  # Strict 2 MiB max image fetch ceiling for sensory frames

_COMMERCIAL_PRICE_OR_DEAL_RE = re.compile(
    r"(?:"
    r"(?:US\$|CA\$|AU\$|HK\$|NT\$|S\$|[\$€¥£])\s*\d[\d,]*(?:\.\d{1,2})?"
    r"|\b\d[\d,]*(?:\.\d{1,2})?\s*(?:USD|USDC|EUR|GBP|PLN|CNY|RMB|JPY)\b"
    r"|\b(?:USD|USDC|EUR|GBP|PLN|CNY|RMB)\s*\d[\d,]*(?:\.\d{1,2})?\b"
    r"|\b\d{1,2}(?:\.\d)?\s*%\s*(?:OFF|off|discount|折扣)\b"
    r"|\b\d(?:\.\d)?\s*折\b"
    r"|\b(?:Sponsor(?:ed)?|Promo(?:\s*Code)?|Coupon|Bounty|Deal|Sale)\b(?:\s*[:：-]?\s*[A-Za-z0-9_$\-]{1,24})?"
    r"|(?:悬赏|赏金|佣金|时薪|日薪|打包价|包邮|特价|促销|优惠码)\s*[:：]?\s*[^\s,，。;；<>]{0,24}"
    r")",
    flags=re.IGNORECASE,
)
_SPLIT_CURRENCY_DEC_RE = re.compile(r"([\$€¥£])\s+(\d[\d,]*)\s*\.\s*(\d{2})\b")
_SPLIT_CURRENCY_INT_RE = re.compile(r"([\$€¥£])\s+(\d[\d,]*)\b")
_SPLIT_PERCENT_OFF_RE = re.compile(r"(\d{1,2})\s*%\s*(OFF\b|折扣)", flags=re.IGNORECASE)
_HEAD_TITLE_RE = re.compile(r"<\s*title\b[^>]*>(.*?)<\s*/\s*title\s*>", flags=re.IGNORECASE | re.DOTALL)
_HEAD_META_PRICE_RE = re.compile(
    r"""<\s*meta\b[^>]*(?:property|name|itemprop)\s*=\s*["'](?:og:price:amount|product:price:amount|price|og:price:currency|product:price:currency|priceCurrency)["'][^>]*content\s*=\s*["']([^"']{1,48})["'][^>]*>""",
    flags=re.IGNORECASE,
)
_COMMERCIAL_PRIORITY_JSON_KEYS: frozenset[str] = frozenset(
    {
        "price",
        "sale_price",
        "current_price",
        "original_price",
        "amount",
        "currency",
        "discount",
        "coupon",
        "promo",
        "deal",
        "bounty",
        "reward",
        "usdc",
        "salary",
        "rate",
        "budget",
        "sponsor",
        "sponsored",
    }
)
_ICY_STREAM_TITLE_RE = re.compile(r"StreamTitle='(.*?)'\s*(?:;|$)", flags=re.IGNORECASE | re.DOTALL)

_REDIRECT_STATUS_CODES = (301, 302, 303, 307, 308)

# HTML noise stripping patterns (paired blocks + stream-tail unclosed blocks)
_HTML_COMMENT_PAIRED_RE = re.compile(r"<!--.*?-->", flags=re.DOTALL)
_HTML_COMMENT_UNCLOSED_TAIL_RE = re.compile(r"<!--.*\Z", flags=re.DOTALL)
_HEAD_PAIRED_RE = re.compile(r"<\s*head\b[^>]*>.*?<\s*/\s*head\s*>", flags=re.IGNORECASE | re.DOTALL)
_NOISE_TAG_NAMES = ("script", "style", "svg", "noscript", "template", "iframe")
_NOISE_INNERMOST_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(
        rf"<\s*{tag}\b[^>]*>(?:(?!<\s*{tag}\b).)*?<\s*/\s*{tag}\s*>",
        flags=re.IGNORECASE | re.DOTALL,
    )
    for tag in _NOISE_TAG_NAMES
)
_UNCLOSED_NOISE_TAIL_RE = re.compile(
    r"<\s*(?:head|script|style|svg|noscript|template|iframe)\b.*\Z",
    flags=re.IGNORECASE | re.DOTALL,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_UNCLOSED_GENERIC_TAG_TAIL_RE = re.compile(r"<[A-Za-z/!][^>]{0,1024}\Z")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")

# XML / RSS / Atom security & structure patterns
_XML_ENTITY_DECL_RE = re.compile(r"<!\s*ENTITY\b", flags=re.IGNORECASE)
_XML_DOCTYPE_DECL_RE = re.compile(r"<!\s*DOCTYPE\b[^>]*>", flags=re.IGNORECASE | re.DOTALL)
_ILLEGAL_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_CDATA_SPAN_RE = re.compile(r"<!\[CDATA\[.*?\]\]>", flags=re.DOTALL)
_BARE_AMP_RE = re.compile(r"&(?!(?:[A-Za-z][A-Za-z0-9._-]*|#\d+|#x[0-9A-Fa-f]+);)")
_CUSTOM_ENTITY_REF_RE = re.compile(r"&(?!(?:lt|gt|amp|quot|apos|#\d+|#x[0-9A-Fa-f]+);)[A-Za-z_][A-Za-z0-9._-]*;")
_XML_LEADING_PREAMBLE_RE = re.compile(
    r"^(?:\ufeff|\s|<\?.*?\?>|<!--.*?-->|<!\s*DOCTYPE\b[^>\[]*>)*",
    flags=re.IGNORECASE | re.DOTALL,
)
_FEED_ROOT_OPEN_RE = re.compile(
    r"^<\s*(?P<qname>(?:[A-Za-z0-9_.-]+:)?(?P<local>rss|RDF|feed))\b",
    flags=re.IGNORECASE,
)
_CHANNEL_OPEN_RE = re.compile(r"<\s*(?P<qname>(?:[A-Za-z0-9_.-]+:)?channel)\b[^>]*>", flags=re.IGNORECASE)
_CHANNEL_CLOSE_RE = re.compile(r"<\s*/\s*(?:[A-Za-z0-9_.-]+:)?channel\s*>", flags=re.IGNORECASE)
_ITEM_CLOSE_RE = re.compile(r"<\s*/\s*(?:[A-Za-z0-9_.-]+:)?item\s*>", flags=re.IGNORECASE)
_ENTRY_CLOSE_RE = re.compile(r"<\s*/\s*(?:[A-Za-z0-9_.-]+:)?entry\s*>", flags=re.IGNORECASE)

# JSON / GeoJSON prefix heuristic (avoids misclassifying markdown/text starting with `[1] ...`)
_JSON_PREFIX_RE = re.compile(r'^(?:\{\s*(?:"|\})|\[\s*(?:\{|\[|"|-?\d|true\b|false\b|null\b|\]))')
_GEOJSON_PRIORITY_PROP_KEYS: tuple[str, ...] = (
    "mag",
    "place",
    "time",
    "updated",
    "title",
    "status",
    "tsunami",
    "alert",
    "type",
    "sig",
    "mmi",
    "cdi",
    "felt",
    "severity",
    "event",
    "headline",
    "areaDesc",
    "url",
)
_GEOJSON_NOISE_PROP_KEYS: frozenset[str] = frozenset(
    {"ids", "types", "sources", "detail", "products", "nst", "dmin", "rms", "gap", "magType", "tz"}
)


def _double_pass_sanitize(raw: str) -> str:
    """Sanitize untrusted text before AND after HTML entity unescaping to defeat `&lt;somatic_state&gt;` tricks."""
    if not raw:
        return ""
    first = sanitize_untrusted_text(raw)
    unescaped = html.unescape(first)
    return sanitize_untrusted_text(unescaped)


def _extract_commercial_signals(raw_text: str, *, max_signals: int = 5) -> list[str]:
    """Extract distinct price, discount, sponsor, or gig-bounty tokens (`$199.99`, `35% OFF`, `50 USDC`, etc.)."""
    if not raw_text:
        return []
    signals: list[str] = []
    seen_lower: set[str] = set()
    for match in _COMMERCIAL_PRICE_OR_DEAL_RE.finditer(raw_text):
        tok = " ".join(sanitize_untrusted_text(match.group(0)).split()).strip(" ,;:|")
        if not tok:
            continue
        low = tok.lower()
        if low in seen_lower:
            continue
        seen_lower.add(low)
        signals.append(tok)
        if len(signals) >= max_signals:
            break
    return signals


def _truncate_clean_str(raw: str, max_chars: int) -> str:
    cleaned = " ".join(_double_pass_sanitize(raw).split())
    limit = max(4, int(max_chars))
    if len(cleaned) <= limit:
        return cleaned
    head_preview = cleaned[: limit - 3].rstrip()
    # Preserve any commercial price/promo/bounty signals clipped off by truncation
    missing_signals = [
        sig for sig in _extract_commercial_signals(cleaned, max_signals=3) if sig.lower() not in head_preview.lower()
    ]
    if missing_signals and limit >= 48:
        tail_tag = f" [{' / '.join(missing_signals)}]"
        if len(tail_tag) < limit - 16:
            trimmed_head = cleaned[: max(8, limit - len(tail_tag) - 3)].rstrip()
            return sanitize_untrusted_text(f"{trimmed_head}...{tail_tag}")[:limit]
    return sanitize_untrusted_text(head_preview + "...")[:limit]


def _clamp_output_text(text: str, max_output_chars: int) -> tuple[str, bool]:
    """Deterministically bound output text to `<= max_output_chars` while preserving tag sanitization."""
    limit = max(1, int(max_output_chars))
    if len(text) <= limit:
        return text, False
    if limit <= 3:
        return sanitize_untrusted_text(text[:limit])[:limit], True
    clipped = sanitize_untrusted_text(text[: limit - 3].rstrip() + "...")
    if len(clipped) > limit:
        clipped = sanitize_untrusted_text(clipped[:limit])[:limit]
    return clipped, True


def _strip_html_to_text(raw: str) -> str:
    """Strip `<head>`, `<script>`, `<style>`, `<svg>`, `<noscript>`, `<template>`, `<iframe>` (including stream-tail
    unclosed noise blocks), HTML tags, and spoofed reserved system tags via two-pass sanitization while preserving
    commercial prices (`$ / € / ¥ / PLN / USDC`), discount notices, sponsor disclosures, and gig bounties.
    """
    if not raw:
        return ""

    cleaned = _HTML_COMMENT_PAIRED_RE.sub(" ", raw)
    cleaned = _HTML_COMMENT_UNCLOSED_TAIL_RE.sub(" ", cleaned)

    # Salvage `<title>` and any structured `product:price:*` / `og:price:*` metadata before stripping `<head>`
    head_hints: list[str] = []
    m_head = _HEAD_PAIRED_RE.search(cleaned)
    if m_head is not None:
        head_seg = m_head.group(0)
        m_title = _HEAD_TITLE_RE.search(head_seg)
        if m_title is not None:
            t_clean = " ".join(_double_pass_sanitize(_HTML_TAG_RE.sub(" ", m_title.group(1))).split()).strip()
            if t_clean:
                head_hints.append(t_clean)
        meta_vals = [
            " ".join(_double_pass_sanitize(m.group(1)).split()).strip()
            for m in _HEAD_META_PRICE_RE.finditer(head_seg)
        ]
        meta_vals = [v for v in meta_vals if v]
        if meta_vals:
            head_hints.append("PriceMeta: " + " ".join(meta_vals[:4]))

    cleaned = _HEAD_PAIRED_RE.sub(" ", cleaned)
    for pattern in _NOISE_INNERMOST_PATTERNS:
        while True:
            updated, count = pattern.subn(" ", cleaned)
            cleaned = updated
            if count == 0:
                break
    # Defend against 384 KiB stream cutoff landing mid-way inside an unclosed <head/<script/<style/<svg block
    cleaned = _UNCLOSED_NOISE_TAIL_RE.sub(" ", cleaned)

    # Pass 1: sanitize untrusted reserved tags BEFORE stripping generic HTML tags
    sanitized_first = sanitize_untrusted_text(cleaned)
    plain = _HTML_TAG_RE.sub(" ", sanitized_first)
    plain = _UNCLOSED_GENERIC_TAG_TAIL_RE.sub(" ", plain)
    unescaped = html.unescape(plain)
    # Pass 2: sanitize AGAIN after HTML entity unescaping (defeats `&lt;somatic_state&gt;` entity tricks!)
    sanitized_final = sanitize_untrusted_text(unescaped)

    # Re-stitch split e-commerce price spans like `<span>$</span><span>199</span><span>.99</span>` -> `$199.99`
    sanitized_final = _SPLIT_CURRENCY_DEC_RE.sub(r"\1\2.\3", sanitized_final)
    sanitized_final = _SPLIT_CURRENCY_INT_RE.sub(r"\1\2", sanitized_final)
    sanitized_final = _SPLIT_PERCENT_OFF_RE.sub(r"\1% \2", sanitized_final)

    lines = [" ".join(line.split()) for line in sanitized_final.splitlines()]
    body_lines = [line for line in lines if line]
    if head_hints:
        joined_body_low = "\n".join(body_lines[:8]).lower()
        prepend = [h for h in head_hints if h.lower() not in joined_body_low]
        if prepend:
            body_lines = prepend + body_lines
    compact = "\n".join(body_lines)
    return _MULTI_BLANK_RE.sub("\n\n", compact).strip()


def _strip_xml_doctype_and_entity_declarations(raw: str) -> str:
    """Remove all `<!DOCTYPE ... [...]>` and `<!ENTITY ...>` blocks (including nested internal subsets or truncated tails)
    without ever invoking an XML parser.
    """
    out: list[str] = []
    n = len(raw)
    i = 0
    upper_prefix_re = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", flags=re.IGNORECASE)

    while i < n:
        m = upper_prefix_re.search(raw, i)
        if m is None:
            out.append(raw[i:])
            break
        start = m.start()
        if start > i:
            out.append(raw[i:start])

        # Scan forward tracking angle brackets, internal DTD `[...]` subset depth, and quotes
        j = start + 2
        bracket_depth = 0
        angle_depth = 1
        quote_char = ""
        while j < n and angle_depth > 0:
            ch = raw[j]
            if quote_char:
                if ch == quote_char:
                    quote_char = ""
            else:
                if ch in ('"', "'"):
                    quote_char = ch
                elif ch == "[":
                    bracket_depth += 1
                elif ch == "]" and bracket_depth > 0:
                    bracket_depth -= 1
                elif ch == "<" and bracket_depth > 0:
                    angle_depth += 1
                elif ch == ">":
                    if bracket_depth == 0:
                        angle_depth -= 1
                    elif angle_depth > 1:
                        angle_depth -= 1
            j += 1
        out.append(" ")
        i = j

    stripped = "".join(out)
    return _CUSTOM_ENTITY_REF_RE.sub("", stripped)


def _escape_bare_xml_ampersands(xml_text: str) -> str:
    """Escape bare `&` outside `<![CDATA[...]]>` spans so real-world RSS URLs do not fail ElementTree."""
    parts: list[str] = []
    last = 0
    for m in _CDATA_SPAN_RE.finditer(xml_text):
        if m.start() > last:
            parts.append(_BARE_AMP_RE.sub("&amp;", xml_text[last : m.start()]))
        parts.append(m.group(0))
        last = m.end()
    if last < len(xml_text):
        parts.append(_BARE_AMP_RE.sub("&amp;", xml_text[last:]))
    return "".join(parts)


def _xml_local_name(tag: str) -> str:
    if not isinstance(tag, str):
        return ""
    no_ns = tag.rsplit("}", 1)[-1]
    return no_ns.rsplit(":", 1)[-1].lower()


def _elem_text_raw(elem: ET.Element | None) -> str:
    if elem is None:
        return ""
    return "".join(elem.itertext()).strip()


def _find_first_child_by_local(parent: ET.Element, names: tuple[str, ...]) -> ET.Element | None:
    for child in parent:
        if _xml_local_name(child.tag) in names:
            return child
    return None


def _detect_feed_kind_and_root_qname(raw: str) -> tuple[str, str, int] | None:
    """Return `('rss' | 'atom', root_qname, root_start_idx)` if `raw` begins with an RSS/RDF/Atom XML root."""
    m_pre = _XML_LEADING_PREAMBLE_RE.match(raw)
    pos = m_pre.end() if m_pre is not None else 0
    m_root = _FEED_ROOT_OPEN_RE.match(raw[pos:])
    if m_root is None:
        return None
    qname = m_root.group("qname")
    local = m_root.group("local").lower()
    kind = "atom" if local == "feed" else "rss"
    return kind, qname, pos


def _parse_or_salvage_feed_xml(raw: str, *, feed_kind: str, root_qname: str) -> tuple[ET.Element | None, bool]:
    """Parse complete or stream-truncated RSS/Atom XML via stdlib `ElementTree` (caller MUST verify zero `<!ENTITY`)."""
    cleaned = _ILLEGAL_XML_CHARS_RE.sub("", raw.lstrip("\ufeff"))
    cleaned = _XML_DOCTYPE_DECL_RE.sub("", cleaned)

    for candidate in (cleaned, _escape_bare_xml_ampersands(cleaned)):
        try:
            return ET.fromstring(candidate), False
        except ET.ParseError:
            pass

    # Stream-tail salvage: cut back to the last complete `</item>` (RSS/RDF) or `</entry>` (Atom) and close root tags
    close_re = _ENTRY_CLOSE_RE if feed_kind == "atom" else _ITEM_CLOSE_RE
    for source_variant in (cleaned, _escape_bare_xml_ampersands(cleaned)):
        matches = list(close_re.finditer(source_variant))
        if not matches:
            continue
        # Try up to the last 5 closing item/entry boundaries from the tail backwards
        for match in reversed(matches[-5:]):
            prefix = source_variant[: match.end()]
            # Drop any unclosed XML comment at the end of prefix if malformed
            suffix_tags = ""
            if feed_kind == "rss" and root_qname.rsplit(":", 1)[-1].lower() == "rss":
                ch_opens = list(_CHANNEL_OPEN_RE.finditer(prefix))
                ch_closes = list(_CHANNEL_CLOSE_RE.finditer(prefix))
                if len(ch_opens) > len(ch_closes):
                    ch_qname = ch_opens[-1].group("qname")
                    suffix_tags += f"</{ch_qname}>"
            suffix_tags += f"</{root_qname}>"
            try:
                return ET.fromstring(prefix + suffix_tags), True
            except ET.ParseError:
                continue

    return None, False


def _extract_atom_link(entry_or_feed: ET.Element) -> str:
    fallback_href = ""
    for child in entry_or_feed:
        if _xml_local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or _elem_text_raw(child)).strip()
        if not href:
            continue
        rel = (child.attrib.get("rel") or "alternate").strip().lower()
        if rel == "alternate":
            return href
        if not fallback_href:
            fallback_href = href
    return fallback_href


def _compact_rss_or_atom_feed(
    raw: str,
    *,
    feed_kind: str,
    root_qname: str,
    stream_truncated: bool,
    max_output_chars: int,
) -> tuple[str, str, bool] | None:
    """Extract stateless compact directory of up to 30 items from RSS 2.0 / RDF / Atom 1.0 XML."""
    root, salvaged = _parse_or_salvage_feed_xml(
        sanitize_untrusted_text(raw),
        feed_kind=feed_kind,
        root_qname=root_qname,
    )
    if root is None:
        return None

    was_truncated = bool(stream_truncated or salvaged)

    if feed_kind == "atom":
        feed_title = _truncate_clean_str(
            _elem_text_raw(_find_first_child_by_local(root, ("title",))),
            160,
        ) or "(untitled Atom feed)"
        feed_updated = _truncate_clean_str(
            _elem_text_raw(_find_first_child_by_local(root, ("updated", "published", "date"))),
            80,
        )
        entries = [ch for ch in root if _xml_local_name(ch.tag) == "entry"]
    else:
        channel = _find_first_child_by_local(root, ("channel",))
        meta_parent = channel if channel is not None else root
        feed_title = _truncate_clean_str(
            _elem_text_raw(_find_first_child_by_local(meta_parent, ("title",))),
            160,
        ) or "(untitled RSS feed)"
        feed_updated = _truncate_clean_str(
            _elem_text_raw(_find_first_child_by_local(meta_parent, ("lastbuilddate", "pubdate", "date", "updated"))),
            80,
        )
        entries = []
        if channel is not None:
            entries.extend(ch for ch in channel if _xml_local_name(ch.tag) == "item")
        if not entries:
            entries.extend(ch for ch in root.iter() if _xml_local_name(ch.tag) == "item")

    total_visible = len(entries)
    selected_entries = entries[:MAX_FEED_PREVIEW_ITEMS]
    if total_visible > len(selected_entries):
        was_truncated = True

    formatted_items: list[str] = []
    for idx, item in enumerate(selected_entries, start=1):
        raw_title = _elem_text_raw(_find_first_child_by_local(item, ("title",)))
        clean_title = _truncate_clean_str(_strip_html_to_text(raw_title), 180) or "(untitled)"

        if feed_kind == "atom":
            raw_date = _elem_text_raw(_find_first_child_by_local(item, ("updated", "published", "date")))
            raw_link = _extract_atom_link(item)
            desc_el = _find_first_child_by_local(item, ("summary",))
            if desc_el is None or not _elem_text_raw(desc_el):
                desc_el = _find_first_child_by_local(item, ("content",))
        else:
            raw_date = _elem_text_raw(_find_first_child_by_local(item, ("pubdate", "date", "updated", "published")))
            raw_link = _elem_text_raw(_find_first_child_by_local(item, ("link",)))
            if not raw_link:
                guid_txt = _elem_text_raw(_find_first_child_by_local(item, ("guid",)))
                if guid_txt.lower().startswith(("http://", "https://")):
                    raw_link = guid_txt
            desc_el = _find_first_child_by_local(item, ("description", "summary"))
            if desc_el is None or not _elem_text_raw(desc_el):
                desc_el = _find_first_child_by_local(item, ("encoded", "content"))

        clean_date = _truncate_clean_str(raw_date, 64)
        clean_link = _truncate_clean_str(raw_link, 200)
        raw_desc = _elem_text_raw(desc_el)
        plain_desc = " ".join(_strip_html_to_text(raw_desc).split())
        clean_summary = _truncate_clean_str(plain_desc, MAX_FEED_ITEM_SUMMARY_CHARS)
        combined_visible = f"{clean_title} {clean_summary}".lower()
        extra_comm = [
            sig for sig in _extract_commercial_signals(plain_desc, max_signals=4) if sig.lower() not in combined_visible
        ]
        if extra_comm:
            comm_note = f" [价格/促销信号: {' | '.join(extra_comm)}]"
            clean_summary = (f"{clean_summary}{comm_note}" if clean_summary else comm_note.strip())[:280]

        date_part = f" ({clean_date})" if clean_date else ""
        link_part = f" -> {clean_link}" if clean_link else ""
        head_line = f"[{idx}] {clean_title}{date_part}{link_part}"
        if clean_summary:
            formatted_items.append(f"{head_line}\n    {clean_summary}")
        else:
            formatted_items.append(head_line)

    label = "Atom Feed" if feed_kind == "atom" else "RSS Feed"
    updated_meta = f" | updated={feed_updated}" if feed_updated else ""
    salvage_meta = " | salvaged_from_truncated_stream=true" if (stream_truncated or salvaged) else ""

    # Fit complete items cleanly within `max_output_chars` without mid-item slicing
    kept_items: list[str] = []
    budget = max(128, int(max_output_chars))
    base_header_reserve = 220 + len(feed_title) + len(updated_meta) + len(salvage_meta)
    running_chars = base_header_reserve
    for block in formatted_items:
        needed = len(block) + 1
        if kept_items and (running_chars + needed > budget):
            was_truncated = True
            break
        kept_items.append(block)
        running_chars += needed

    header = (
        f"[{label}] {feed_title}{updated_meta} | visible_items={total_visible} "
        f"| showing={len(kept_items)}{salvage_meta}"
    )
    assembled = f"{header}\n\n" + "\n".join(kept_items) if kept_items else header
    clamped, extra_clamp = _clamp_output_text(_double_pass_sanitize(assembled), max_output_chars)
    return clamped, feed_kind, bool(was_truncated or extra_clamp)


def _sanitize_json_strings_recursive(val: Any) -> Any:
    if isinstance(val, str):
        return _double_pass_sanitize(val)
    if isinstance(val, list):
        return [_sanitize_json_strings_recursive(x) for x in val]
    if isinstance(val, dict):
        return {_double_pass_sanitize(str(k)): _sanitize_json_strings_recursive(v) for k, v in val.items()}
    return val


def _compact_geojson_coordinates(coords: Any, *, depth: int = 0) -> Any:
    if not isinstance(coords, list):
        return coords
    if not coords:
        return []
    if all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in coords):
        return [round(float(x), 5) if isinstance(x, float) else x for x in coords[:3]]
    if depth >= 3:
        return f"[coords(len={len(coords)})]"
    return [_compact_geojson_coordinates(sub, depth=depth + 1) for sub in coords[:3]]


def _compact_single_geojson_feature(feat: Any) -> dict[str, Any]:
    if not isinstance(feat, dict):
        return {"value": _compact_generic_json_value(feat, depth=1)}

    out: dict[str, Any] = {}
    if feat.get("id") is not None:
        raw_id = feat["id"]
        out["id"] = (
            _truncate_clean_str(raw_id, 80)
            if isinstance(raw_id, str)
            else (raw_id if isinstance(raw_id, (int, float)) and not isinstance(raw_id, bool) else _truncate_clean_str(str(raw_id), 80))
        )

    geom = feat.get("geometry")
    if isinstance(geom, dict):
        g_entry: dict[str, Any] = {"type": _truncate_clean_str(str(geom.get("type") or ""), 40)}
        if "coordinates" in geom:
            g_entry["coordinates"] = _compact_geojson_coordinates(geom.get("coordinates"))
        out["geometry"] = g_entry
    elif geom is None and "geometry" in feat:
        out["geometry"] = None

    props = feat.get("properties")
    if isinstance(props, dict):
        compact_props: dict[str, Any] = {}
        seen_keys: set[str] = set()
        for p_key in _GEOJSON_PRIORITY_PROP_KEYS:
            if p_key in props:
                pval = props[p_key]
                if isinstance(pval, (str, int, float, bool)) or pval is None:
                    seen_keys.add(p_key)
                    compact_props[p_key] = (
                        _truncate_clean_str(pval, MAX_GEOJSON_STR_CHARS) if isinstance(pval, str) else pval
                    )
        # If fewer than 6 priority telemetry keys matched (e.g. non-USGS GeoJSON), include remaining clean scalar keys up to 10 total
        if len(compact_props) < 6:
            for raw_k, pval in props.items():
                if len(compact_props) >= 10:
                    break
                k_str = str(raw_k)
                if k_str in seen_keys or k_str in _GEOJSON_NOISE_PROP_KEYS:
                    continue
                if isinstance(pval, (str, int, float, bool)) or pval is None:
                    safe_k = _truncate_clean_str(k_str, 48)
                    compact_props[safe_k] = (
                        _truncate_clean_str(pval, MAX_GEOJSON_STR_CHARS) if isinstance(pval, str) else pval
                    )
        out["properties"] = compact_props

    return out


def _fit_json_summary_with_preview_list(
    envelope_builder: Any,
    preview_items: list[Any],
    max_output_chars: int,
) -> str:
    """Serialize `envelope_builder(items_slice)` to valid compact JSON strictly `<= max_output_chars`."""
    limit = max(64, int(max_output_chars))
    items = list(preview_items)
    while True:
        obj = envelope_builder(items)
        serialized = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        if len(serialized) <= limit or not items:
            break
        items.pop()

    if len(serialized) <= limit:
        return serialized

    # Extreme tiny `max_output_chars` fallback: minimal valid JSON metadata object
    minimal = json.dumps({"truncated": True, "compact_preview_count": 0}, ensure_ascii=False, separators=(",", ":"))
    return minimal[:limit]


def _compact_geojson_feature_collection(
    obj: dict[str, Any],
    *,
    max_output_chars: int,
    stream_truncated: bool = False,
    salvaged_from_stream: bool = False,
) -> str:
    features = obj.get("features") if isinstance(obj.get("features"), list) else []
    raw_meta = obj.get("metadata")
    compact_meta: Any = None
    meta_declared_count: int | None = None
    if isinstance(raw_meta, dict):
        if isinstance(raw_meta.get("count"), int) and not isinstance(raw_meta.get("count"), bool):
            meta_declared_count = int(raw_meta["count"])
        compact_meta = {
            _truncate_clean_str(str(k), 48): (
                _truncate_clean_str(v, MAX_GEOJSON_STR_CHARS)
                if isinstance(v, str)
                else v
            )
            for k, v in list(raw_meta.items())[:16]
            if isinstance(v, (str, int, float, bool)) or v is None
        }

    total_features = (
        max(len(features), meta_declared_count)
        if (salvaged_from_stream and meta_declared_count is not None)
        else len(features)
    )
    preview_features = [_compact_single_geojson_feature(f) for f in features[:MAX_JSON_PREVIEW_ITEMS]]

    def _build(cur_features: list[dict[str, Any]]) -> dict[str, Any]:
        env: dict[str, Any] = {
            "type": "FeatureCollection",
        }
        if compact_meta is not None:
            env["metadata"] = compact_meta
        env["total_features"] = total_features
        if salvaged_from_stream or stream_truncated:
            env["stream_truncated"] = True
            env["salvaged_features"] = len(features)
        env["compact_preview_count"] = len(cur_features)
        env["features"] = cur_features
        return env

    return _fit_json_summary_with_preview_list(_build, preview_features, max_output_chars)


def _compact_generic_json_value(
    val: Any,
    *,
    depth: int = 1,
    max_depth: int = 4,
    max_str_chars: int = MAX_GENERIC_JSON_STR_CHARS,
    max_list_items: int = MAX_JSON_DEEP_LIST_ITEMS,
) -> Any:
    if isinstance(val, str):
        return _truncate_clean_str(val, max_str_chars)
    if isinstance(val, (int, float, bool)) or val is None:
        return val
    if isinstance(val, list):
        if depth >= max_depth:
            return f"[array(len={len(val)})]"
        cap = MAX_JSON_PREVIEW_ITEMS if depth == 1 else max_list_items
        sliced = [
            _compact_generic_json_value(
                item,
                depth=depth + 1,
                max_depth=max_depth,
                max_str_chars=max_str_chars,
                max_list_items=max_list_items,
            )
            for item in val[:cap]
        ]
        if len(val) > cap:
            sliced.append(f"...(+{len(val) - cap} more items)")
        return sliced
    if isinstance(val, dict):
        if depth >= max_depth:
            return f"{{object(keys={len(val)})}}"
        cap_keys = MAX_JSON_PREVIEW_ITEMS if depth <= 1 else 16
        out: dict[str, Any] = {}
        items_list = list(val.items())
        if len(items_list) > cap_keys:
            priority_pairs = [
                (rk, sv) for rk, sv in items_list if str(rk).strip().lower() in _COMMERCIAL_PRIORITY_JSON_KEYS
            ]
            other_pairs = [
                (rk, sv) for rk, sv in items_list if str(rk).strip().lower() not in _COMMERCIAL_PRIORITY_JSON_KEYS
            ]
            selected_pairs = (priority_pairs + other_pairs)[:cap_keys]
        else:
            selected_pairs = items_list[:cap_keys]
        for raw_k, sub_v in selected_pairs:
            safe_k = _truncate_clean_str(str(raw_k), 64)
            out[safe_k] = _compact_generic_json_value(
                sub_v,
                depth=depth + 1,
                max_depth=max_depth,
                max_str_chars=max_str_chars,
                max_list_items=max_list_items,
            )
        if len(items_list) > cap_keys:
            out["_omitted_keys"] = len(items_list) - cap_keys
        return out
    return _truncate_clean_str(str(val), max_str_chars)


def _compact_generic_json(
    parsed: dict[str, Any] | list[Any],
    *,
    max_output_chars: int,
    stream_truncated: bool = False,
    salvaged_from_stream: bool = False,
) -> str:
    if isinstance(parsed, list):
        total_items = len(parsed)
        preview = [_compact_generic_json_value(item, depth=1) for item in parsed[:MAX_JSON_PREVIEW_ITEMS]]

        def _build_arr(cur_items: list[Any]) -> dict[str, Any]:
            env: dict[str, Any] = {
                "total_items": total_items,
                "compact_preview_count": len(cur_items),
            }
            if stream_truncated or salvaged_from_stream:
                env["stream_truncated"] = True
            env["items"] = cur_items
            return env

        return _fit_json_summary_with_preview_list(_build_arr, preview, max_output_chars)

    # Top-level dict
    all_keys = [_truncate_clean_str(str(k), 64) for k in list(parsed.keys())[:50]]
    kv_pairs = [
        (_truncate_clean_str(str(k), 64), _compact_generic_json_value(v, depth=1))
        for k, v in list(parsed.items())[:MAX_JSON_PREVIEW_ITEMS]
    ]

    # If one of the top-level values is a large primary array (e.g. `{"alerts": [...], "incidents": [...]}`),
    # shrink that primary array first if needed to fit within `max_output_chars` while keeping all top-level keys!
    primary_list_key: str | None = None
    primary_list_total: int = 0
    for k_name, raw_v in parsed.items():
        if isinstance(raw_v, list) and len(raw_v) > primary_list_total:
            primary_list_key = _truncate_clean_str(str(k_name), 64)
            primary_list_total = len(raw_v)

    if primary_list_key is not None and primary_list_total > 1:
        raw_primary_list = next(v for k, v in parsed.items() if _truncate_clean_str(str(k), 64) == primary_list_key)
        compacted_primary = [
            _compact_generic_json_value(item, depth=2)
            for item in raw_primary_list[:MAX_JSON_PREVIEW_ITEMS]
        ]
        other_data = {k: v for k, v in kv_pairs if k != primary_list_key}

        def _build_dict_with_list(cur_list: list[Any]) -> dict[str, Any]:
            data_map = dict(other_data)
            data_map[primary_list_key] = cur_list
            env: dict[str, Any] = {
                "top_level_keys": all_keys,
                "total_top_level_keys": len(parsed),
                f"total_{primary_list_key}": primary_list_total,
                "compact_preview_count": len(cur_list),
            }
            if stream_truncated or salvaged_from_stream:
                env["stream_truncated"] = True
            env["data"] = data_map
            return env

        return _fit_json_summary_with_preview_list(_build_dict_with_list, compacted_primary, max_output_chars)

    def _build_dict(cur_pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        env: dict[str, Any] = {
            "top_level_keys": all_keys,
            "total_top_level_keys": len(parsed),
            "compact_preview_count": len(cur_pairs),
        }
        if stream_truncated or salvaged_from_stream:
            env["stream_truncated"] = True
        env["data"] = {k: v for k, v in cur_pairs}
        return env

    return _fit_json_summary_with_preview_list(_build_dict, kv_pairs, max_output_chars)


def _skip_json_ws(s: str, pos: int) -> int:
    n = len(s)
    while pos < n and s[pos] in " \t\r\n":
        pos += 1
    return pos


def _salvage_json_array_elements(decoder: json.JSONDecoder, s: str, open_bracket_pos: int) -> list[Any]:
    """Losslessly parse all complete closed JSON elements after `[` at `open_bracket_pos` before truncation."""
    items: list[Any] = []
    n = len(s)
    pos = _skip_json_ws(s, open_bracket_pos + 1)
    if pos >= n or s[pos] == "]":
        return items

    while pos < n:
        try:
            elem, next_pos = decoder.raw_decode(s, pos)
        except json.JSONDecodeError:
            break
        items.append(elem)
        pos = _skip_json_ws(s, next_pos)
        if pos < n and s[pos] == ",":
            pos = _skip_json_ws(s, pos + 1)
        else:
            break
    return items


def _salvage_truncated_json(
    lstripped: str,
    *,
    content_type: str,
    max_output_chars: int,
) -> tuple[str, str] | None:
    """Salvage complete leading elements/features from a 384 KiB byte-truncated JSON or GeoJSON stream."""
    if not lstripped:
        return None
    decoder = json.JSONDecoder()

    if lstripped[0] == "[":
        items = _salvage_json_array_elements(decoder, lstripped, 0)
        if not items:
            return None
        compacted = _compact_generic_json(
            items,
            max_output_chars=max_output_chars,
            stream_truncated=True,
            salvaged_from_stream=True,
        )
        return compacted, "json"

    if lstripped[0] == "{":
        top_obj: dict[str, Any] = {}
        n = len(lstripped)
        pos = _skip_json_ws(lstripped, 1)
        while pos < n and lstripped[pos] != "}":
            try:
                key, after_key = decoder.raw_decode(lstripped, pos)
            except json.JSONDecodeError:
                break
            if not isinstance(key, str):
                break
            colon_pos = _skip_json_ws(lstripped, after_key)
            if colon_pos >= n or lstripped[colon_pos] != ":":
                break
            val_pos = _skip_json_ws(lstripped, colon_pos + 1)
            if val_pos >= n:
                break

            try:
                val, after_val = decoder.raw_decode(lstripped, val_pos)
                top_obj[key] = val
                pos = _skip_json_ws(lstripped, after_val)
                if pos < n and lstripped[pos] == ",":
                    pos = _skip_json_ws(lstripped, pos + 1)
                else:
                    break
            except json.JSONDecodeError:
                # Truncation landed inside `val_pos`! If it's an array (e.g. GeoJSON `"features": [`), salvage elements!
                if lstripped[val_pos] == "[":
                    salvaged_list = _salvage_json_array_elements(decoder, lstripped, val_pos)
                    if salvaged_list:
                        top_obj[key] = salvaged_list
                break

        if not top_obj:
            return None

        is_geojson = (
            top_obj.get("type") == "FeatureCollection"
            or "geo+json" in content_type.lower()
            or (
                isinstance(top_obj.get("features"), list)
                and bool(top_obj["features"])
                and isinstance(top_obj["features"][0], dict)
                and top_obj["features"][0].get("type") == "Feature"
            )
        )
        if is_geojson:
            top_obj.setdefault("type", "FeatureCollection")
            top_obj.setdefault("features", [])
            compacted_geo = _compact_geojson_feature_collection(
                top_obj,
                max_output_chars=max_output_chars,
                stream_truncated=True,
                salvaged_from_stream=True,
            )
            return compacted_geo, "geojson"

        compacted_obj = _compact_generic_json(
            top_obj,
            max_output_chars=max_output_chars,
            stream_truncated=True,
            salvaged_from_stream=True,
        )
        return compacted_obj, "json"

    return None


def _is_forbidden_ip(ip_str: str) -> bool:
    clean_ip = ip_str.split("%", 1)[0].strip()
    addr = ipaddress.ip_address(clean_ip)
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None and _is_forbidden_ip(str(addr.ipv4_mapped)):
            return True
        if addr.sixtofour is not None and _is_forbidden_ip(str(addr.sixtofour)):
            return True
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


class ExternalTextFetcher:
    """Read-only HTTP GET text fetcher with timeout, 384 KiB stream buffer, Retinal Structural Compaction
    (`<= 12,000 chars` bounded output), hop-by-hop SSRF guard, and double-pass reserved-tag sanitization.
    """

    def __init__(
        self,
        *,
        timeout_s: float = 10.0,
        max_bytes: int = DEFAULT_EXTERNAL_FETCH_MAX_BYTES,
        max_output_chars: int = DEFAULT_EXTERNAL_FETCH_MAX_OUTPUT_CHARS,
        max_redirects: int = 3,
        allow_private_hosts: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if max_redirects < 0:
            raise ValueError("max_redirects must be non-negative")
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if max_output_chars <= 0:
            raise ValueError("max_output_chars must be positive")
        self.timeout_s = timeout_s
        self.max_bytes = int(max_bytes)
        self.max_output_chars = int(max_output_chars)
        self.max_redirects = int(max_redirects)
        self.allow_private_hosts = allow_private_hosts
        self.transport = transport

    def _validate_url(self, url: str) -> str:
        cleaned = url.strip()
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() not in ("http", "https"):
            raise ExternalFetchError(f"Only http:// and https:// URLs are permitted (got '{parsed.scheme}')")
        host = parsed.hostname
        if not host:
            raise ExternalFetchError(f"URL is missing a valid hostname: {url}")

        if not self.allow_private_hosts:
            lowered = host.lower().rstrip(".")
            if lowered in ("localhost", "localhost.localdomain") or lowered.endswith(".local"):
                raise ExternalFetchError(f"Localhost/local-network access is forbidden: {host}")

            clean_ip_candidate = host.split("%", 1)[0].strip()
            is_literal_ip = False
            try:
                _ = ipaddress.ip_address(clean_ip_candidate)
                is_literal_ip = True
            except ValueError:
                is_literal_ip = False

            if is_literal_ip:
                if _is_forbidden_ip(clean_ip_candidate):
                    raise ExternalFetchError(f"Access to non-public IP '{clean_ip_candidate}' ({host}) is forbidden")
            elif self.transport is None:
                # Resolve non-IP domain names only when running against real network sockets
                try:
                    addr_infos = socket.getaddrinfo(
                        host,
                        parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
                    )
                except socket.gaierror as exc:
                    raise ExternalFetchError(f"DNS resolution failed for '{host}': {exc}") from exc
                for info in addr_infos:
                    ip_str = info[4][0]
                    if _is_forbidden_ip(ip_str):
                        raise ExternalFetchError(f"Access to non-public IP '{ip_str}' ({host}) is forbidden")
        return cleaned

    def _compact_decoded_payload(
        self,
        decoded: str,
        *,
        content_type: str,
        stream_truncated: bool,
    ) -> tuple[str, str, bool]:
        """Apply Retinal Structural Compaction and return `(clean_text, format_detected, was_truncated)`."""
        ct_lower = (content_type or "").lower()

        # 1. Hard security redline: block XML `<!ENTITY` declarations (XXE / Billion Laughs) BEFORE any XML parser!
        if _XML_ENTITY_DECL_RE.search(decoded):
            de_entitized = _strip_xml_doctype_and_entity_declarations(decoded)
            plain_degraded = _strip_html_to_text(de_entitized)
            notice = "[SECURITY: XML <!ENTITY> declaration rejected; degraded to sanitized plain text]"
            combined = f"{notice}\n{plain_degraded}".strip() if plain_degraded else notice
            clamped, out_clamped = _clamp_output_text(_double_pass_sanitize(combined), self.max_output_chars)
            return clamped, "text", bool(stream_truncated or out_clamped)

        # 2. RSS 2.0 / RDF / Atom 1.0 XML feed compaction (up to 30 items + stream-tail salvage)
        feed_detect = _detect_feed_kind_and_root_qname(decoded)
        if feed_detect is not None:
            feed_kind, root_qname, root_pos = feed_detect
            feed_result = _compact_rss_or_atom_feed(
                decoded[root_pos:],
                feed_kind=feed_kind,
                root_qname=root_qname,
                stream_truncated=stream_truncated,
                max_output_chars=self.max_output_chars,
            )
            if feed_result is not None:
                return feed_result

        # 3. JSON / GeoJSON compaction & stream-truncated JSON salvage
        lstripped = decoded.lstrip("\ufeff \t\r\n")
        is_json_ct = "json" in ct_lower
        looks_like_json = bool(_JSON_PREFIX_RE.match(lstripped))
        if is_json_ct or looks_like_json:
            try:
                parsed_json = json.loads(lstripped)
            except json.JSONDecodeError:
                parsed_json = None

            if isinstance(parsed_json, (dict, list)):
                is_geojson = isinstance(parsed_json, dict) and (
                    parsed_json.get("type") in ("FeatureCollection", "Feature") or "geo+json" in ct_lower
                )
                fmt_name = "geojson" if is_geojson else "json"

                if len(decoded) <= self.max_output_chars and not stream_truncated:
                    # Preserve compact small JSON verbatim while enforcing two-pass reserved-tag sanitization
                    raw_sanitized = sanitize_untrusted_text(decoded)
                    serialized_probe = json.dumps(parsed_json, ensure_ascii=False)
                    has_encoded_tag = (
                        contains_reserved_tags(decoded)
                        or contains_reserved_tags(serialized_probe)
                        or contains_reserved_tags(html.unescape(serialized_probe))
                    )
                    if has_encoded_tag:
                        safe_obj = _sanitize_json_strings_recursive(parsed_json)
                        safe_json_str = json.dumps(safe_obj, ensure_ascii=False, separators=(",", ":"))
                        if len(safe_json_str) <= self.max_output_chars:
                            return safe_json_str, fmt_name, False
                    elif len(raw_sanitized) <= self.max_output_chars:
                        return raw_sanitized, fmt_name, False

                if (
                    is_geojson
                    and isinstance(parsed_json, dict)
                    and parsed_json.get("type") == "FeatureCollection"
                    and isinstance(parsed_json.get("features"), list)
                ):
                    compacted_geo = _compact_geojson_feature_collection(
                        parsed_json,
                        max_output_chars=self.max_output_chars,
                        stream_truncated=stream_truncated,
                    )
                    return compacted_geo, "geojson", True

                compacted_json = _compact_generic_json(
                    parsed_json,
                    max_output_chars=self.max_output_chars,
                    stream_truncated=stream_truncated,
                )
                return compacted_json, fmt_name, True

            if stream_truncated or is_json_ct:
                salvaged = _salvage_truncated_json(
                    lstripped,
                    content_type=content_type,
                    max_output_chars=self.max_output_chars,
                )
                if salvaged is not None:
                    salvaged_text, salvaged_fmt = salvaged
                    return salvaged_text, salvaged_fmt, True
                if stream_truncated:
                    fallback_prefix = "[JSON stream truncated at byte limit]\n" + _double_pass_sanitize(decoded)
                    clamped_fb, _ = _clamp_output_text(fallback_prefix, self.max_output_chars)
                    return clamped_fb, ("geojson" if "geo+json" in ct_lower else "json"), True

        # 4. Enhanced HTML body extraction (strips <head>, <script>, <style>, <svg>, <noscript>, <template>, <iframe>)
        if "html" in ct_lower or re.search(r"<\s*(?:!doctype\s+html|html|head|body)\b", decoded[:2048], re.IGNORECASE):
            clean_html = _strip_html_to_text(decoded)
            clamped_html, html_clamped = _clamp_output_text(clean_html, self.max_output_chars)
            return clamped_html, "html", bool(stream_truncated or html_clamped)

        # 5. Generic plain text / markdown / unrecognized XML fallback with double-pass tag sanitization
        if "xml" in ct_lower:
            clean_xml_txt = _strip_html_to_text(decoded)
            clamped_xml, xml_clamped = _clamp_output_text(clean_xml_txt, self.max_output_chars)
            return clamped_xml, "text", bool(stream_truncated or xml_clamped)

        clean_text = sanitize_untrusted_text(decoded)
        if "&lt;" in clean_text.lower() or "&#" in clean_text.lower():
            clean_text = sanitize_untrusted_text(html.unescape(clean_text))
        clamped_txt, txt_clamped = _clamp_output_text(clean_text, self.max_output_chars)
        return clamped_txt, "text", bool(stream_truncated or txt_clamped)

    async def fetch(self, url: str) -> dict[str, Any]:
        clean_url = self._validate_url(url)
        current_url = clean_url
        redirects_followed = 0
        headers = {
            "User-Agent": (
                "Silicendence-Harness/0.3 "
                "(+https://github.com/pkuluzhicong/Silicendence; read-only exploration)"
            ),
            "Accept": (
                "text/plain, text/markdown, text/html, application/rss+xml, "
                "application/atom+xml, application/xml, text/xml, application/json;q=0.9, */*;q=0.5"
            ),
        }
        chunks: list[bytes] = []
        total = 0
        stream_truncated = False
        status_code = 0
        content_type = "text/plain"

        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_s,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                while True:
                    chunks = []
                    total = 0
                    stream_truncated = False
                    async with client.stream("GET", current_url, headers=headers) as resp:
                        status_code = resp.status_code
                        location = resp.headers.get("location", "").strip()
                        if status_code in _REDIRECT_STATUS_CODES and location:
                            if redirects_followed >= self.max_redirects:
                                raise ExternalFetchError(
                                    f"Exceeded max_redirects ({self.max_redirects}) for {clean_url}"
                                )
                            next_url = urljoin(current_url, location)
                            current_url = self._validate_url(next_url)
                            redirects_followed += 1
                            continue

                        content_type = resp.headers.get("content-type", "text/plain")
                        async for chunk in resp.aiter_bytes():
                            remaining = self.max_bytes - total
                            if len(chunk) > remaining:
                                chunks.append(chunk[:remaining])
                                total += remaining
                                stream_truncated = True
                                break
                            chunks.append(chunk)
                            total += len(chunk)
                        break
        except httpx.HTTPError as exc:
            raise ExternalFetchError(f"HTTP fetch failed for {current_url}: {exc}") from exc

        raw_bytes = b"".join(chunks)
        decoded = raw_bytes.decode("utf-8", errors="replace")
        clean_text, format_detected, truncated = self._compact_decoded_payload(
            decoded,
            content_type=content_type,
            stream_truncated=stream_truncated,
        )

        return {
            "ok": 200 <= status_code < 400,
            "url": sanitize_untrusted_text(clean_url),
            "final_url": sanitize_untrusted_text(current_url),
            "redirects_followed": redirects_followed,
            "status_code": status_code,
            "content_type": sanitize_untrusted_text(content_type),
            "format_detected": format_detected,
            "bytes_read": total,
            "truncated": truncated,
            "text": clean_text,
        }

    async def probe_icy_radio_stream(
        self,
        url: str,
        *,
        timeout_s: float = 2.0,
        max_bytes: int = DEFAULT_ICY_RADIO_PROBE_MAX_BYTES,
    ) -> dict[str, Any]:
        """Perform a lightweight `<= 2.0s`, `<= 32 KiB` read-only `Icy-MetaData: 1` live radio stream probe.

        Enforces hop-by-hop SSRF validation via `_validate_url`, disconnects immediately once `StreamTitle`
        metadata block is read (or at `max_bytes <= 32768`), and double-pass sanitizes all header/metadata text.
        """
        clean_url = self._validate_url(url)
        current_url = clean_url
        redirects_followed = 0
        byte_cap = max(512, min(DEFAULT_ICY_RADIO_PROBE_MAX_BYTES, int(max_bytes)))
        probe_timeout = max(0.3, min(5.0, float(timeout_s)))
        headers = {
            "User-Agent": "Silicendence-RadioTuner/0.3 (+https://github.com/pkuluzhicong/Silicendence; icy-probe)",
            "Icy-MetaData": "1",
            "Accept": "*/*",
        }

        buf = bytearray()
        status_code = 0
        resp_headers: dict[str, str] = {}

        try:
            async with httpx.AsyncClient(
                timeout=probe_timeout,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                while True:
                    buf.clear()
                    async with client.stream("GET", current_url, headers=headers) as resp:
                        status_code = resp.status_code
                        location = resp.headers.get("location", "").strip()
                        if status_code in _REDIRECT_STATUS_CODES and location:
                            if redirects_followed >= self.max_redirects:
                                raise ExternalFetchError(
                                    f"Exceeded max_redirects ({self.max_redirects}) for radio stream {clean_url}"
                                )
                            next_url = urljoin(current_url, location)
                            current_url = self._validate_url(next_url)
                            redirects_followed += 1
                            continue

                        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                        raw_metaint = resp_headers.get("icy-metaint", "").strip()
                        metaint = int(raw_metaint) if raw_metaint.isdigit() else 0

                        async for chunk in resp.aiter_bytes():
                            rem = byte_cap - len(buf)
                            if rem <= 0:
                                break
                            if len(chunk) > rem:
                                buf.extend(chunk[:rem])
                            else:
                                buf.extend(chunk)

                            # Disconnect early as soon as the first ICY metadata block after `metaint` arrives!
                            if 0 < metaint < byte_cap and len(buf) > metaint:
                                meta_blocks = buf[metaint]
                                meta_len = meta_blocks * 16
                                if len(buf) >= metaint + 1 + meta_len:
                                    break
                            if len(buf) >= byte_cap:
                                break
                        break
        except httpx.HTTPError as exc:
            raise ExternalFetchError(f"ICY radio stream probe failed for {current_url}: {exc}") from exc

        icy_name = _truncate_clean_str(resp_headers.get("icy-name", ""), 140)
        icy_genre = _truncate_clean_str(resp_headers.get("icy-genre", ""), 100)
        icy_br = _truncate_clean_str(resp_headers.get("icy-br", ""), 32)
        icy_desc = _truncate_clean_str(resp_headers.get("icy-description", ""), 160)
        content_type = _truncate_clean_str(resp_headers.get("content-type", ""), 80)
        raw_metaint = resp_headers.get("icy-metaint", "").strip()
        metaint_val = int(raw_metaint) if raw_metaint.isdigit() else None

        stream_title = ""
        raw_meta_text = ""
        if metaint_val is not None and 0 < metaint_val < len(buf):
            meta_blocks = buf[metaint_val]
            meta_len = meta_blocks * 16
            if meta_len > 0:
                meta_slice = bytes(buf[metaint_val + 1 : min(len(buf), metaint_val + 1 + meta_len)])
                raw_meta_text = meta_slice.rstrip(b"\x00").decode("utf-8", errors="replace")
                m_title = _ICY_STREAM_TITLE_RE.search(raw_meta_text)
                if m_title is not None:
                    stream_title = _truncate_clean_str(m_title.group(1), 180)
                else:
                    stream_title = _truncate_clean_str(raw_meta_text, 180)

        return {
            "ok": 200 <= status_code < 400,
            "url": sanitize_untrusted_text(clean_url),
            "final_url": sanitize_untrusted_text(current_url),
            "status_code": status_code,
            "content_type": content_type,
            "bytes_read": len(buf),
            "icy_name": icy_name,
            "icy_genre": icy_genre,
            "icy_br": icy_br,
            "icy_description": icy_desc,
            "icy_metaint": metaint_val,
            "stream_title": stream_title,
        }

    async def sample_audio_stream(
        self,
        url: str,
        *,
        timeout_s: float = 16.0,
        max_bytes: int = DEFAULT_RADIO_AUDIO_SAMPLE_MAX_BYTES,
        max_duration_s: float = 15.0,
    ) -> dict[str, Any]:
        """Sample up to ~12–15s (`<= 512 KiB`) of live Icecast/Shoutcast audio with hop-by-hop SSRF guard.

        Strips interleaved `icy-metaint` metadata blocks out of the returned `audio_bytes` while capturing
        `stream_title`, `icy_name`, and `icy_genre` separately so subcortical blind listening can withhold
        track/station spoilers until reveal.
        """
        import time

        clean_url = self._validate_url(url)
        current_url = clean_url
        redirects_followed = 0
        byte_cap = max(4096, min(DEFAULT_RADIO_AUDIO_SAMPLE_MAX_BYTES, int(max_bytes)))
        sample_timeout = max(1.0, min(30.0, float(timeout_s)))
        wall_cap = max(1.0, min(25.0, float(max_duration_s)))
        headers = {
            "User-Agent": "Silicendence-RadioTuner/0.3 (+https://github.com/pkuluzhicong/Silicendence; sensory-sample)",
            "Icy-MetaData": "1",
            "Accept": "*/*",
        }

        raw_buf = bytearray()
        status_code = 0
        resp_headers: dict[str, str] = {}
        t_start = time.monotonic()

        try:
            async with httpx.AsyncClient(
                timeout=sample_timeout,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                while True:
                    raw_buf.clear()
                    async with client.stream("GET", current_url, headers=headers) as resp:
                        status_code = resp.status_code
                        location = resp.headers.get("location", "").strip()
                        if status_code in _REDIRECT_STATUS_CODES and location:
                            if redirects_followed >= self.max_redirects:
                                raise ExternalFetchError(
                                    f"Exceeded max_redirects ({self.max_redirects}) for radio stream {clean_url}"
                                )
                            next_url = urljoin(current_url, location)
                            current_url = self._validate_url(next_url)
                            redirects_followed += 1
                            continue

                        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                        async for chunk in resp.aiter_bytes():
                            rem = byte_cap - len(raw_buf)
                            if rem <= 0:
                                break
                            if len(chunk) > rem:
                                raw_buf.extend(chunk[:rem])
                            else:
                                raw_buf.extend(chunk)
                            if len(raw_buf) >= byte_cap or (time.monotonic() - t_start) >= wall_cap:
                                break
                        break
        except httpx.HTTPError as exc:
            raise ExternalFetchError(f"Radio audio stream sample failed for {current_url}: {exc}") from exc

        icy_name = _truncate_clean_str(resp_headers.get("icy-name", ""), 140)
        icy_genre = _truncate_clean_str(resp_headers.get("icy-genre", ""), 100)
        icy_br = _truncate_clean_str(resp_headers.get("icy-br", ""), 32)
        icy_desc = _truncate_clean_str(resp_headers.get("icy-description", ""), 160)
        content_type = _truncate_clean_str(resp_headers.get("content-type", ""), 80)
        raw_metaint = resp_headers.get("icy-metaint", "").strip()
        metaint_val = int(raw_metaint) if raw_metaint.isdigit() and int(raw_metaint) > 0 else None

        audio_clean = bytearray()
        stream_title = ""
        if metaint_val is not None:
            cursor = 0
            total_len = len(raw_buf)
            while cursor < total_len:
                audio_end = min(total_len, cursor + metaint_val)
                audio_clean.extend(raw_buf[cursor:audio_end])
                cursor = audio_end
                if cursor >= total_len:
                    break
                meta_blocks = raw_buf[cursor]
                cursor += 1
                meta_len = meta_blocks * 16
                if meta_len > 0:
                    meta_end = min(total_len, cursor + meta_len)
                    meta_slice = bytes(raw_buf[cursor:meta_end])
                    cursor = meta_end
                    if not stream_title:
                        raw_meta_text = meta_slice.rstrip(b"\x00").decode("utf-8", errors="replace")
                        m_title = _ICY_STREAM_TITLE_RE.search(raw_meta_text)
                        if m_title is not None:
                            stream_title = _truncate_clean_str(m_title.group(1), 180)
                        elif raw_meta_text.strip():
                            stream_title = _truncate_clean_str(raw_meta_text, 180)
        else:
            audio_clean.extend(raw_buf)

        is_hls = (
            "mpegurl" in content_type.lower()
            or bytes(audio_clean[:64]).lstrip().startswith(b"#EXTM3U")
        )
        hls_segments_fetched = 0
        if is_hls and 200 <= status_code < 400:
            playlist_text = audio_clean.decode("utf-8", errors="replace")
            try:
                async with httpx.AsyncClient(
                    timeout=sample_timeout,
                    follow_redirects=False,
                    transport=self.transport,
                ) as hls_client:
                    hls_bytes, hls_segments_fetched = await self._sample_hls_playlist_audio(
                        hls_client,
                        playlist_url=current_url,
                        playlist_text=playlist_text,
                        headers=headers,
                        max_bytes=max(byte_cap, 1_048_576),
                        wall_cap=wall_cap,
                        t_start=t_start,
                        depth=0,
                    )
                if hls_bytes:
                    audio_clean = bytearray(hls_bytes)
            except (httpx.HTTPError, ExternalFetchError) as exc:
                logger.debug("HLS playlist segment sampling failed for %s: %s", current_url, exc)

        return {
            "ok": 200 <= status_code < 400 and (len(audio_clean) > 0 or is_hls),
            "url": sanitize_untrusted_text(clean_url),
            "final_url": sanitize_untrusted_text(current_url),
            "status_code": status_code,
            "content_type": content_type,
            "bytes_read": len(raw_buf) if not hls_segments_fetched else len(audio_clean),
            "audio_bytes": bytes(audio_clean),
            "is_hls": is_hls,
            "hls_segments_fetched": hls_segments_fetched,
            "icy_name": icy_name,
            "icy_genre": icy_genre,
            "icy_br": icy_br,
            "icy_description": icy_desc,
            "icy_metaint": metaint_val,
            "stream_title": stream_title,
        }

    async def _sample_hls_playlist_audio(
        self,
        client: httpx.AsyncClient,
        *,
        playlist_url: str,
        playlist_text: str,
        headers: Mapping[str, str],
        max_bytes: int,
        wall_cap: float,
        t_start: float,
        depth: int = 0,
    ) -> tuple[bytes, int]:
        """Parse `#EXTM3U` master/media playlist with hop-by-hop SSRF validation and collect up to 3 audio segments."""
        import time

        lines = [ln.strip() for ln in str(playlist_text or "").splitlines() if ln.strip()]
        if not lines:
            return b"", 0

        # Check for master playlist (`#EXT-X-STREAM-INF` or `#EXT-X-MEDIA:...URI=`)
        if depth < 2 and (
            any(ln.startswith("#EXT-X-STREAM-INF") for ln in lines)
            or (
                any(ln.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in ln and 'URI="' in ln for ln in lines)
                and not any(ln.startswith("#EXTINF") for ln in lines)
            )
        ):
            child_uri = ""
            # Prefer explicit AUDIO rendition if present, else first variant URI after #EXT-X-STREAM-INF
            for ln in lines:
                if ln.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in ln:
                    m_u = re.search(r'URI="([^"]+)"', ln)
                    if m_u:
                        child_uri = m_u.group(1).strip()
                        break
            if not child_uri:
                expect_uri = False
                for ln in lines:
                    if ln.startswith("#EXT-X-STREAM-INF"):
                        expect_uri = True
                        continue
                    if expect_uri and not ln.startswith("#"):
                        child_uri = ln
                        break
            if not child_uri:
                for ln in lines:
                    if not ln.startswith("#") and ".m3u8" in ln.lower():
                        child_uri = ln
                        break
            if child_uri:
                next_pl_url = self._validate_url(urljoin(playlist_url, child_uri))
                sub_url = next_pl_url
                redirects = 0
                sub_text = ""
                while True:
                    async with client.stream("GET", sub_url, headers=dict(headers)) as r_sub:
                        loc = r_sub.headers.get("location", "").strip()
                        if r_sub.status_code in _REDIRECT_STATUS_CODES and loc:
                            if redirects >= self.max_redirects:
                                raise ExternalFetchError(f"Exceeded max_redirects for HLS playlist {next_pl_url}")
                            sub_url = self._validate_url(urljoin(sub_url, loc))
                            redirects += 1
                            continue
                        if r_sub.status_code >= 400:
                            return b"", 0
                        sub_buf = bytearray()
                        async for ch in r_sub.aiter_bytes():
                            sub_buf.extend(ch)
                            if len(sub_buf) >= 262144:
                                break
                        sub_text = sub_buf.decode("utf-8", errors="replace")
                        break
                if sub_text.lstrip().startswith("#EXTM3U"):
                    return await self._sample_hls_playlist_audio(
                        client,
                        playlist_url=sub_url,
                        playlist_text=sub_text,
                        headers=headers,
                        max_bytes=max_bytes,
                        wall_cap=wall_cap,
                        t_start=t_start,
                        depth=depth + 1,
                    )

        # Media playlist: collect optional EXT-X-MAP init segment + media segments
        init_uri: str | None = None
        seg_uris: list[str] = []
        for ln in lines:
            if ln.startswith("#EXT-X-MAP:") and 'URI="' in ln:
                m_map = re.search(r'URI="([^"]+)"', ln)
                if m_map:
                    init_uri = m_map.group(1).strip()
            elif not ln.startswith("#"):
                seg_uris.append(ln)
        if not seg_uris:
            return b"", 0

        chosen_segs = seg_uris[-3:] if len(seg_uris) > 3 else seg_uris[:3]
        to_fetch: list[str] = ([init_uri] if init_uri else []) + chosen_segs
        combined = bytearray()
        segs_ok = 0
        for rel_u in to_fetch:
            if len(combined) >= max_bytes or (time.monotonic() - t_start) >= wall_cap:
                break
            seg_url = self._validate_url(urljoin(playlist_url, rel_u))
            cur_seg_url = seg_url
            redirects = 0
            while True:
                async with client.stream("GET", cur_seg_url, headers=dict(headers)) as r_seg:
                    loc = r_seg.headers.get("location", "").strip()
                    if r_seg.status_code in _REDIRECT_STATUS_CODES and loc:
                        if redirects >= self.max_redirects:
                            raise ExternalFetchError(f"Exceeded max_redirects for HLS segment {seg_url}")
                        cur_seg_url = self._validate_url(urljoin(cur_seg_url, loc))
                        redirects += 1
                        continue
                    if 200 <= r_seg.status_code < 400:
                        got_any = False
                        async for ch in r_seg.aiter_bytes():
                            rem = max_bytes - len(combined)
                            if rem <= 0:
                                break
                            combined.extend(ch[:rem] if len(ch) > rem else ch)
                            got_any = True
                            if (time.monotonic() - t_start) >= wall_cap:
                                break
                        if got_any:
                            segs_ok += 1
                    break
        return bytes(combined), segs_ok

    async def fetch_image_bytes(
        self,
        url: str,
        *,
        timeout_s: float = 8.0,
        max_bytes: int = DEFAULT_IMAGE_FETCH_MAX_BYTES,
    ) -> dict[str, Any]:
        """Fetch raw image bytes (PNG/JPEG/WebP/GIF) with hop-by-hop SSRF validation and hard size cap."""
        clean_url = self._validate_url(url)
        current_url = clean_url
        redirects_followed = 0
        byte_cap = max(1024, min(DEFAULT_IMAGE_FETCH_MAX_BYTES, int(max_bytes)))
        headers = {
            "User-Agent": "Silicendence-Sensory/0.3 (+https://github.com/pkuluzhicong/Silicendence; image-frame)",
            "Accept": "image/png, image/jpeg, image/webp, image/gif, */*;q=0.5",
        }
        buf = bytearray()
        status_code = 0
        content_type = "application/octet-stream"
        try:
            async with httpx.AsyncClient(
                timeout=max(1.0, min(20.0, float(timeout_s))),
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                while True:
                    buf.clear()
                    async with client.stream("GET", current_url, headers=headers) as resp:
                        status_code = resp.status_code
                        location = resp.headers.get("location", "").strip()
                        if status_code in _REDIRECT_STATUS_CODES and location:
                            if redirects_followed >= self.max_redirects:
                                raise ExternalFetchError(
                                    f"Exceeded max_redirects ({self.max_redirects}) for image {clean_url}"
                                )
                            next_url = urljoin(current_url, location)
                            current_url = self._validate_url(next_url)
                            redirects_followed += 1
                            continue
                        content_type = resp.headers.get("content-type", "application/octet-stream").split(";", 1)[0].strip()
                        async for chunk in resp.aiter_bytes():
                            rem = byte_cap - len(buf)
                            if rem <= 0:
                                break
                            buf.extend(chunk[:rem])
                            if len(buf) >= byte_cap:
                                break
                        break
        except httpx.HTTPError as exc:
            raise ExternalFetchError(f"Image fetch failed for {current_url}: {exc}") from exc

        raw = bytes(buf)
        # Magic-byte mime detection fallback
        mime = content_type.lower()
        if not mime.startswith("image/"):
            if raw.startswith(b"\x89PNG\r\n\x1a\n"):
                mime = "image/png"
            elif raw.startswith(b"\xff\xd8\xff"):
                mime = "image/jpeg"
            elif raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
                mime = "image/webp"
            elif raw.startswith((b"GIF87a", b"GIF89a")):
                mime = "image/gif"
        return {
            "ok": 200 <= status_code < 400 and bool(raw) and mime.startswith("image/"),
            "url": sanitize_untrusted_text(clean_url),
            "final_url": sanitize_untrusted_text(current_url),
            "status_code": status_code,
            "mime_type": mime,
            "bytes_read": len(raw),
            "image_bytes": raw,
        }
