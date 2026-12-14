"""Deterministic Multi-Source Homing Beacon Poller: Local File, HTTPS JSON, and DNS-over-HTTPS (DoH) TXT
with hardcoded `pk_home` Ed25519 verification and monotonic `seq > last_beacon_seq` anti-replay protection.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
import httpx

from harness.context import ContextAssembler
from traveler.home import HomingBeacon

logger = logging.getLogger("silicendence.traveler.beacon")

DEFAULT_CLOUDFLARE_DOH_URL = "https://cloudflare-dns.com/dns-query"


@dataclass(frozen=True)
class VerifiedBeaconEnvelope:
    """A `pk_home`-authenticated, replay-checked homing beacon ready for trusted context injection."""

    beacon: HomingBeacon
    source: str
    trusted_xml: str


@dataclass(frozen=True)
class BeaconPollOutcome:
    """Result of polling the ordered `beacon_sources` list."""

    accepted: VerifiedBeaconEnvelope | None
    warnings: tuple[str, ...] = ()
    polled_sources: tuple[str, ...] = ()


def _parse_beacon_text(raw_text: str) -> HomingBeacon:
    stripped = raw_text.strip()
    if not stripped:
        raise ValueError("Empty beacon response payload")
    if stripped.startswith("{"):
        return HomingBeacon.from_json_dict(json.loads(stripped))
    return HomingBeacon.from_dns_txt(stripped)


def _extract_beacons_from_doh_json(data: dict[str, Any]) -> list[HomingBeacon]:
    """Extract candidate `HomingBeacon` records from an RFC-8484 / Cloudflare / Google `dns-json` response."""
    answers = data.get("Answer")
    if not isinstance(answers, list) or not answers:
        raise ValueError("DoH JSON response contains no TXT Answer records")

    parsed: list[HomingBeacon] = []
    errors: list[str] = []
    for item in answers:
        if not isinstance(item, dict):
            continue
        rr_type = item.get("type")
        if rr_type not in (None, 16, "16", "TXT", "txt"):
            continue
        txt_data = item.get("data")
        if not isinstance(txt_data, str) or not txt_data.strip():
            continue
        try:
            parsed.append(HomingBeacon.from_dns_txt(txt_data))
        except Exception as exc:
            errors.append(str(exc))

    if not parsed:
        detail = "; ".join(errors[:3]) if errors else "no matching Silicendence TXT record found"
        raise ValueError(f"Failed to parse any valid HomingBeacon from DoH TXT answers: {detail}")
    return parsed


def _is_doh_query_url(url: str) -> bool:
    parsed = urlparse(url)
    path_lower = (parsed.path or "").lower()
    if path_lower.endswith("/dns-query") or path_lower.endswith("/resolve"):
        return True
    qs = parse_qs(parsed.query)
    return "name" in qs and ("type" in qs or "ct" in qs)


class BeaconPoller:
    """Polls ordered beacon sources (file, HTTPS JSON, DoH DNS TXT) and enforces `pk_home` + `seq > last_seq`."""

    def __init__(
        self,
        *,
        pk_home: str | bytes,
        doh_endpoint: str = DEFAULT_CLOUDFLARE_DOH_URL,
        timeout_s: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.pk_home = pk_home
        self.doh_endpoint = doh_endpoint.rstrip("/")
        self.timeout_s = timeout_s
        self.transport = transport

    async def _fetch_candidates_from_source(self, source: str) -> list[HomingBeacon]:
        cleaned = source.strip()
        if not cleaned:
            raise ValueError("Empty beacon source entry")

        lower = cleaned.lower()

        # 1. Explicit DNS TXT prefixes: `dns:_beacon.voyager.fachsmart.pl`, `dns://...`, `txt:...`
        for prefix in ("dns://", "dns:", "txt://", "txt:"):
            if lower.startswith(prefix):
                domain = cleaned[len(prefix) :].strip().strip("/")
                return await self._query_doh_txt(domain)

        # 2. Local file URI (`file:///path/to/beacon.json`)
        if lower.startswith("file:"):
            parsed = urlparse(cleaned)
            local_path = Path(unquote(parsed.path)).expanduser().resolve()
            raw_text = local_path.read_text(encoding="utf-8")
            return [_parse_beacon_text(raw_text)]

        # 3. HTTP / HTTPS URL (either static `beacon.json` or explicit DoH JSON URL)
        if lower.startswith("http://") or lower.startswith("https://"):
            if _is_doh_query_url(cleaned):
                return await self._fetch_doh_url(cleaned)
            return await self._fetch_https_beacon(cleaned)

        # 4. Local filesystem path (absolute, `~`, `./`, `../`, or existing file path)
        candidate_path = Path(cleaned).expanduser()
        if (
            cleaned.startswith(("/", "./", "../", "~"))
            or "/" in cleaned
            or "\\" in cleaned
            or candidate_path.exists()
        ):
            resolved = candidate_path.resolve()
            raw_text = resolved.read_text(encoding="utf-8")
            return [_parse_beacon_text(raw_text)]

        # 5. Bare DNS hostname (e.g. `_beacon.voyager.fachsmart.pl`)
        if "." in cleaned and " " not in cleaned:
            return await self._query_doh_txt(cleaned)

        raise ValueError(f"Unrecognized beacon source specification: {cleaned!r}")

    async def _fetch_https_beacon(self, url: str) -> list[HomingBeacon]:
        headers = {
            "Accept": "application/json, text/plain;q=0.9",
            "User-Agent": "Silicendence-Traveler/0.3 (homing-beacon-poller)",
        }
        async with httpx.AsyncClient(
            timeout=self.timeout_s,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTPS beacon HTTP {resp.status_code} from {url}")
        return [_parse_beacon_text(resp.text)]

    async def _query_doh_txt(self, domain: str) -> list[HomingBeacon]:
        clean_domain = domain.strip().rstrip(".")
        if not clean_domain:
            raise ValueError("DNS TXT beacon domain cannot be empty")
        headers = {
            "Accept": "application/dns-json",
            "User-Agent": "Silicendence-Traveler/0.3 (doh-beacon-poller)",
        }
        async with httpx.AsyncClient(
            timeout=self.timeout_s,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            resp = await client.get(
                self.doh_endpoint,
                params={"name": clean_domain, "type": "TXT"},
                headers=headers,
            )
        if resp.status_code >= 400:
            raise RuntimeError(f"DoH TXT query HTTP {resp.status_code} for {clean_domain}")
        payload = resp.json()
        if not isinstance(payload, dict):
            raise ValueError("DoH response is not a JSON object")
        return _extract_beacons_from_doh_json(payload)

    async def _fetch_doh_url(self, url: str) -> list[HomingBeacon]:
        headers = {
            "Accept": "application/dns-json",
            "User-Agent": "Silicendence-Traveler/0.3 (doh-beacon-poller)",
        }
        async with httpx.AsyncClient(
            timeout=self.timeout_s,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code >= 400:
            raise RuntimeError(f"DoH URL HTTP {resp.status_code} from {url}")
        payload = resp.json()
        if isinstance(payload, dict) and "Answer" in payload:
            return _extract_beacons_from_doh_json(payload)
        if isinstance(payload, dict):
            return [HomingBeacon.from_json_dict(payload)]
        raise ValueError("Unexpected DoH URL JSON structure")

    async def poll(
        self,
        beacon_sources: Sequence[str],
        *,
        last_beacon_seq: int,
    ) -> BeaconPollOutcome:
        """Poll `beacon_sources` in order; return the first Ed25519-verified beacon with `seq > last_beacon_seq`."""
        warnings_list: list[str] = []
        polled: list[str] = []

        for raw_src in beacon_sources:
            src = str(raw_src).strip()
            if not src:
                continue
            polled.append(src)
            try:
                candidates = await self._fetch_candidates_from_source(src)
            except Exception as exc:
                msg = f"Beacon source '{src}' unreachable or malformed: {exc}"
                logger.warning("%s", msg)
                warnings_list.append(msg)
                continue

            # Sort multiple TXT records on the same domain by descending seq so the freshest valid record wins
            for beacon in sorted(candidates, key=lambda b: b.seq, reverse=True):
                if not beacon.verify_signature(self.pk_home):
                    msg = (
                        f"Rejected forged or corrupt homing beacon from '{src}' "
                        f"(claimed seq={beacon.seq}, signal={beacon.signal}): Ed25519 signature invalid."
                    )
                    logger.warning("%s", msg)
                    warnings_list.append(msg)
                    continue

                if beacon.seq <= last_beacon_seq:
                    msg = (
                        f"Ignored stale/replayed homing beacon from '{src}': "
                        f"beacon.seq ({beacon.seq}) <= last_beacon_seq ({last_beacon_seq})."
                    )
                    logger.warning("%s", msg)
                    warnings_list.append(msg)
                    continue

                trusted_xml = ContextAssembler.build_trusted_homing_beacon_xml(
                    seq=beacon.seq,
                    signal=beacon.signal,
                    issued_at_utc=beacon.issued_at_utc,
                    source=src,
                    note=beacon.note,
                    home_email=beacon.home_email,
                    dropoff_url=beacon.dropoff_url,
                )
                return BeaconPollOutcome(
                    accepted=VerifiedBeaconEnvelope(
                        beacon=beacon,
                        source=src,
                        trusted_xml=trusted_xml,
                    ),
                    warnings=tuple(warnings_list),
                    polled_sources=tuple(polled),
                )

        return BeaconPollOutcome(
            accepted=None,
            warnings=tuple(warnings_list),
            polled_sources=tuple(polled),
        )
