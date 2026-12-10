#!/usr/bin/env python3
"""Monitor XMLTV EPG feeds (epg.ovh) and send email + .ics alerts for matching TV broadcasts."""

from __future__ import annotations

import argparse
import dataclasses
import gzip
import hashlib
import html
import io
import json
import os
import re
import smtplib
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

DEFAULT_WATCHLIST_PATH = Path("watchlist.json")
DEFAULT_STATE_PATH = Path("state/notified.json")
DEFAULT_TIMEZONE = "Europe/Warsaw"
DEFAULT_RETENTION_DAYS = 30
DEFAULT_HEARTBEAT_DAYS = 7
DEDUP_TIME_TOLERANCE = timedelta(minutes=15)
USER_AGENT = "Joe-EPG-Notifier/1.0 (+https://github.com/hawas82/Joe)"

POLISH_WEEKDAYS = ("pon.", "wt.", "śr.", "czw.", "pt.", "sob.", "ndz.")

NON_NFKD_TRANS = str.maketrans(
    {
        "ł": "l",
        "Ł": "l",
        "đ": "d",
        "Đ": "d",
        "ø": "o",
        "Ø": "o",
        "ß": "ss",
        "ẞ": "ss",
    }
)

XMLTV_TS_RE = re.compile(
    r"^\s*(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})?(?:\s*([Zz]|[+-]\d{4}))?\s*$"
)
DATE_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
DESC_YEAR_RE = re.compile(r"\bR:\s*(19\d{2}|20\d{2})\b", re.IGNORECASE)


@dataclasses.dataclass(frozen=True)
class WatchItem:
    id: str
    name: str
    title_patterns: tuple[str, ...]
    desc_keywords: tuple[str, ...]
    years: tuple[int, ...]
    channels: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class WatchlistConfig:
    epg_url: str
    timezone_name: str
    retention_days: int
    items: tuple[WatchItem, ...]
    heartbeat_days: int = DEFAULT_HEARTBEAT_DAYS


@dataclasses.dataclass(frozen=True)
class BroadcastMatch:
    item_id: str
    item_name: str
    channel_id: str
    channel_name: str
    title: str
    matched_title: str
    start_utc: datetime
    stop_utc: datetime
    year: int | None
    category: str
    country: str
    desc: str
    match_reason: str  # "title" or "description"

    @property
    def dedup_key(self) -> str:
        return build_dedup_key(self.item_id, self.channel_name, self.start_utc)


@dataclasses.dataclass(frozen=True)
class EpgStats:
    source: str
    channels_count: int
    programmes_count: int
    min_start_utc: datetime | None
    max_start_utc: datetime | None
    last_modified: str | None = None


@dataclasses.dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    user: str
    password: str
    email_from: str
    email_to: tuple[str, ...]


def normalize_text(text: str) -> str:
    """Normalize text for diacritic/case-insensitive matching (including Polish ł/Ł)."""
    if not text:
        return ""
    translated = text.translate(NON_NFKD_TRANS)
    decomposed = unicodedata.normalize("NFKD", translated)
    without_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    collapsed = " ".join(without_marks.casefold().split())
    return collapsed


def contains_phrase(norm_text: str, norm_pattern: str) -> bool:
    """Return True if norm_pattern occurs in norm_text on word boundaries."""
    if not norm_text or not norm_pattern:
        return False
    pattern = rf"(?<!\w){re.escape(norm_pattern)}(?!\w)"
    return re.search(pattern, norm_text) is not None


def build_dedup_key(item_id: str, channel_name: str, start_utc: datetime) -> str:
    utc_dt = start_utc.astimezone(timezone.utc)
    return f"{item_id}|{normalize_text(channel_name)}|{utc_dt:%Y%m%dT%H%MZ}"


def parse_xmltv_time(
    raw: str, default_tz: ZoneInfo | timezone = timezone.utc
) -> datetime:
    """Parse XMLTV timestamp (e.g. '20261209011500 +0100' or '-0230') into UTC datetime."""
    match = XMLTV_TS_RE.match(raw or "")
    if not match:
        raise ValueError(f"Unsupported XMLTV timestamp format: {raw!r}")

    year, month, day, hour, minute = (int(match.group(i)) for i in range(1, 6))
    second = int(match.group(6)) if match.group(6) is not None else 0
    tz_token = match.group(7)

    if tz_token is None:
        tzinfo: ZoneInfo | timezone = default_tz
    elif tz_token.upper() == "Z":
        tzinfo = timezone.utc
    else:
        sign = -1 if tz_token[0] == "-" else 1
        off_hours = int(tz_token[1:3])
        off_minutes = int(tz_token[3:5])
        total_minutes = sign * (off_hours * 60 + off_minutes)
        tzinfo = timezone(timedelta(minutes=total_minutes))

    dt = datetime(year, month, day, hour, minute, second, tzinfo=tzinfo)
    return dt.astimezone(timezone.utc)


def extract_year(date_text: str | None, desc_text: str | None) -> int | None:
    """Extract 4-digit release year from <date> or 'R: YYYY' inside <desc>."""
    if date_text:
        m = DATE_YEAR_RE.search(date_text)
        if m:
            return int(m.group(1))
    if desc_text:
        m = DESC_YEAR_RE.search(desc_text)
        if m:
            return int(m.group(1))
    return None


def load_watchlist(path: Path) -> WatchlistConfig:
    data = json.loads(path.read_text(encoding="utf-8"))
    epg_url = str(data.get("epg_url") or "https://epg.ovh/pltv.gz")
    timezone_name = str(data.get("timezone") or DEFAULT_TIMEZONE)
    retention_days = int(data.get("retention_days") or DEFAULT_RETENTION_DAYS)

    raw_heartbeat = data.get("heartbeat_days")
    if raw_heartbeat is None:
        heartbeat_days = DEFAULT_HEARTBEAT_DAYS
    elif isinstance(raw_heartbeat, bool):
        raise ValueError("heartbeat_days must be a non-negative integer.")
    else:
        heartbeat_days = int(raw_heartbeat)
    if heartbeat_days < 0:
        raise ValueError("heartbeat_days must be >= 0.")

    items: list[WatchItem] = []
    for raw_item in data.get("items", []):
        raw_years = raw_item.get("years")
        if raw_years is None and raw_item.get("year") is not None:
            raw_years = raw_item.get("year")
        if isinstance(raw_years, int):
            years = (raw_years,)
        elif isinstance(raw_years, list):
            years = tuple(int(y) for y in raw_years)
        else:
            years = ()

        items.append(
            WatchItem(
                id=str(raw_item["id"]),
                name=str(raw_item.get("name") or raw_item["id"]),
                title_patterns=tuple(
                    normalize_text(p)
                    for p in raw_item.get("title_patterns", [])
                    if normalize_text(p)
                ),
                desc_keywords=tuple(
                    normalize_text(k)
                    for k in raw_item.get("desc_keywords", [])
                    if normalize_text(k)
                ),
                years=years,
                channels=tuple(
                    normalize_text(c)
                    for c in raw_item.get("channels", [])
                    if normalize_text(c)
                ),
            )
        )

    if not items:
        raise ValueError(f"Watchlist {path} contains no items.")

    return WatchlistConfig(
        epg_url=epg_url,
        timezone_name=timezone_name,
        retention_days=retention_days,
        items=tuple(items),
        heartbeat_days=heartbeat_days,
    )


def download_epg(
    url: str,
    timeout: int = 60,
    retries: int = 3,
    backoffs: tuple[int, ...] = (5, 15),
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bytes, str | None]:
    """Download EPG payload with retry/backoff for transient HTTP and network failures."""
    last_err: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = resp.read()
                last_modified = resp.headers.get("Last-Modified")
                return payload, last_modified
        except urllib.error.HTTPError as err:
            last_err = err
            retryable = err.code == 429 or 500 <= err.code < 600
            if not retryable or attempt >= retries - 1:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            last_err = err
            if attempt >= retries - 1:
                raise

        delay = backoffs[min(attempt, len(backoffs) - 1)]
        print(
            f"EPG download attempt {attempt + 1}/{retries} failed ({last_err}); "
            f"retrying in {delay}s...",
            file=sys.stderr,
        )
        sleep_fn(delay)

    assert last_err is not None
    raise last_err


def open_epg_stream(raw_bytes: bytes) -> io.BufferedReader | gzip.GzipFile:
    """Open raw XML or gzipped XMLTV bytes as a readable binary stream."""
    bio = io.BytesIO(raw_bytes)
    if raw_bytes[:2] == b"\x1f\x8b":
        return gzip.GzipFile(fileobj=bio, mode="rb")
    return io.BufferedReader(bio)


def _match_channel(item: WatchItem, channel_id: str, channel_name: str) -> bool:
    if not item.channels:
        return True
    norm_id = normalize_text(channel_id)
    norm_name = normalize_text(channel_name)
    return norm_id in item.channels or norm_name in item.channels


def _clean_desc_preview(desc: str, max_len: int = 500) -> str:
    cleaned = " ".join(desc.split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def scan_epg(
    raw_bytes: bytes,
    config: WatchlistConfig,
    *,
    now_utc: datetime | None = None,
    source: str = "",
    last_modified: str | None = None,
) -> tuple[list[BroadcastMatch], EpgStats]:
    """Stream-parse XMLTV payload and return matching upcoming/ongoing broadcasts."""
    current_utc = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    default_tz = ZoneInfo(config.timezone_name)

    channels: dict[str, str] = {}
    programmes_count = 0
    min_start_utc: datetime | None = None
    max_start_utc: datetime | None = None
    seen_in_feed: set[str] = set()
    matches: list[BroadcastMatch] = []

    with open_epg_stream(raw_bytes) as stream:
        for _, elem in ET.iterparse(stream, events=("end",)):
            if elem.tag == "channel":
                cid = elem.attrib.get("id", "")
                display_name = ""
                for dn in elem.findall("display-name"):
                    if dn.text and dn.text.strip():
                        display_name = dn.text.strip()
                        break
                if cid:
                    channels[cid] = display_name or cid
                elem.clear()
                continue

            if elem.tag != "programme":
                continue

            programmes_count += 1
            start_raw = elem.attrib.get("start", "")
            stop_raw = elem.attrib.get("stop", "")
            channel_id = elem.attrib.get("channel", "")
            channel_name = channels.get(channel_id, channel_id) or "Nieznany kanał"

            try:
                start_utc = parse_xmltv_time(start_raw, default_tz=default_tz)
            except ValueError:
                elem.clear()
                continue

            if min_start_utc is None or start_utc < min_start_utc:
                min_start_utc = start_utc
            if max_start_utc is None or start_utc > max_start_utc:
                max_start_utc = start_utc

            stop_utc: datetime | None = None
            if stop_raw:
                try:
                    stop_utc = parse_xmltv_time(stop_raw, default_tz=default_tz)
                except ValueError:
                    stop_utc = None
            effective_stop = stop_utc if stop_utc is not None else (start_utc + timedelta(hours=2))

            if effective_stop <= current_utc:
                elem.clear()
                continue

            title_elems = elem.findall("title")
            subtitle_elems = elem.findall("sub-title")
            titles_raw = [
                (el.attrib.get("lang", ""), el.text.strip())
                for el in title_elems
                if el.text and el.text.strip()
            ]
            subtitles_raw = [
                (el.attrib.get("lang", ""), el.text.strip())
                for el in subtitle_elems
                if el.text and el.text.strip()
            ]

            primary_title = ""
            for lang, txt in titles_raw:
                if lang.lower() == "pl":
                    primary_title = txt
                    break
            if not primary_title and titles_raw:
                primary_title = titles_raw[0][1]

            desc_raw = (elem.findtext("desc") or "").strip()
            date_raw = (elem.findtext("date") or "").strip()
            category_raw = (elem.findtext("category") or "").strip()
            country_raw = (elem.findtext("country") or "").strip().strip('"')
            year = extract_year(date_raw, desc_raw)

            norm_titles = [(txt, normalize_text(txt)) for _, txt in (titles_raw + subtitles_raw)]
            norm_desc: str | None = None

            for item in config.items:
                if not _match_channel(item, channel_id, channel_name):
                    continue
                if item.years and year is not None and year not in item.years:
                    continue

                matched_reason: str | None = None
                matched_title_text = primary_title

                for orig_txt, norm_txt in norm_titles:
                    if any(contains_phrase(norm_txt, pat) for pat in item.title_patterns):
                        matched_reason = "title"
                        matched_title_text = orig_txt
                        break

                if matched_reason is None and item.desc_keywords and desc_raw:
                    if norm_desc is None:
                        norm_desc = normalize_text(desc_raw)
                    if any(contains_phrase(norm_desc, kw) for kw in item.desc_keywords):
                        matched_reason = "description"

                if matched_reason is None:
                    continue

                dedup_key = build_dedup_key(item.id, channel_name, start_utc)
                if dedup_key in seen_in_feed:
                    continue
                seen_in_feed.add(dedup_key)

                display_title = primary_title or matched_title_text or item.name
                if (
                    matched_title_text
                    and primary_title
                    and normalize_text(matched_title_text) != normalize_text(primary_title)
                ):
                    display_title = f"{primary_title} ({matched_title_text})"

                matches.append(
                    BroadcastMatch(
                        item_id=item.id,
                        item_name=item.name,
                        channel_id=channel_id,
                        channel_name=channel_name,
                        title=display_title,
                        matched_title=matched_title_text,
                        start_utc=start_utc,
                        stop_utc=effective_stop,
                        year=year,
                        category=category_raw,
                        country=country_raw,
                        desc=_clean_desc_preview(desc_raw),
                        match_reason=matched_reason,
                    )
                )

            elem.clear()

    matches.sort(key=lambda m: (m.start_utc, m.channel_name, m.title))
    stats = EpgStats(
        source=source or config.epg_url,
        channels_count=len(channels),
        programmes_count=programmes_count,
        min_start_utc=min_start_utc,
        max_start_utc=max_start_utc,
        last_modified=last_modified,
    )
    return matches, stats


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "version": 1,
            "last_alert_at": None,
            "last_heartbeat_at": None,
            "notified": {},
        }
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {
            "version": 1,
            "last_alert_at": None,
            "last_heartbeat_at": None,
            "notified": {},
        }
    notified = data.get("notified")
    if not isinstance(notified, dict):
        notified = {}
    return {
        "version": int(data.get("version") or 1),
        "last_alert_at": data.get("last_alert_at"),
        "last_heartbeat_at": data.get("last_heartbeat_at"),
        "notified": dict(notified),
    }


def _parse_optional_utc(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_last_contact_utc(state: dict[str, Any]) -> datetime | None:
    """Return the newer of last_heartbeat_at and last_alert_at as UTC datetime."""
    candidates = [
        dt
        for dt in (
            _parse_optional_utc(state.get("last_heartbeat_at")),
            _parse_optional_utc(state.get("last_alert_at")),
        )
        if dt is not None
    ]
    return max(candidates) if candidates else None


def days_since_last_contact(
    state: dict[str, Any],
    *,
    now_utc: datetime,
    tz_name: str,
) -> int | None:
    """Calendar days elapsed in tz_name since last alert or heartbeat email."""
    last_contact = get_last_contact_utc(state)
    if last_contact is None:
        return None
    tz = ZoneInfo(tz_name)
    now_local = now_utc.astimezone(tz)
    last_local = last_contact.astimezone(tz)
    return (now_local.date() - last_local.date()).days


def is_heartbeat_due(
    state: dict[str, Any],
    *,
    now_utc: datetime,
    tz_name: str,
    heartbeat_days: int,
) -> bool:
    """Return True when heartbeat is enabled and due by calendar date difference."""
    if heartbeat_days <= 0:
        return False
    elapsed = days_since_last_contact(state, now_utc=now_utc, tz_name=tz_name)
    if elapsed is None:
        return True
    return elapsed >= heartbeat_days


def is_already_notified(match: BroadcastMatch, state: dict[str, Any]) -> bool:
    notified: dict[str, Any] = state.get("notified", {})
    if match.dedup_key in notified:
        return True

    norm_channel = normalize_text(match.channel_name)
    for entry in notified.values():
        if not isinstance(entry, dict):
            continue
        if entry.get("item_id") != match.item_id:
            continue
        entry_ch = entry.get("channel_norm") or normalize_text(str(entry.get("channel", "")))
        if entry_ch != norm_channel:
            continue
        start_iso = entry.get("start_utc")
        if not start_iso:
            continue
        try:
            prev_start = datetime.fromisoformat(str(start_iso)).astimezone(timezone.utc)
        except ValueError:
            continue
        if abs(match.start_utc - prev_start) <= DEDUP_TIME_TOLERANCE:
            return True

    return False


def _prune_notified(
    notified: dict[str, Any],
    *,
    now_utc: datetime,
    retention_days: int,
) -> dict[str, Any]:
    cutoff = now_utc.astimezone(timezone.utc) - timedelta(days=retention_days)
    pruned: dict[str, Any] = {}
    for key, entry in notified.items():
        if not isinstance(entry, dict):
            continue
        start_iso = entry.get("start_utc")
        if not start_iso:
            pruned[key] = entry
            continue
        try:
            entry_start = datetime.fromisoformat(str(start_iso)).astimezone(timezone.utc)
        except ValueError:
            pruned[key] = entry
            continue
        if entry_start >= cutoff:
            pruned[key] = entry
    return pruned


def record_notified(
    state: dict[str, Any],
    matches: Iterable[BroadcastMatch],
    *,
    now_utc: datetime,
    retention_days: int,
) -> dict[str, Any]:
    """Return updated state with newly notified matches, last_alert_at, and pruned old entries."""
    updated_notified = dict(state.get("notified", {}))
    now_iso = now_utc.astimezone(timezone.utc).isoformat()

    for m in matches:
        updated_notified[m.dedup_key] = {
            "item_id": m.item_id,
            "channel": m.channel_name,
            "channel_norm": normalize_text(m.channel_name),
            "start_utc": m.start_utc.astimezone(timezone.utc).isoformat(),
            "stop_utc": m.stop_utc.astimezone(timezone.utc).isoformat(),
            "title": m.title,
            "notified_at": now_iso,
        }

    pruned = _prune_notified(updated_notified, now_utc=now_utc, retention_days=retention_days)
    return {
        "version": int(state.get("version") or 1),
        "last_alert_at": now_iso,
        "last_heartbeat_at": state.get("last_heartbeat_at"),
        "notified": pruned,
    }


def record_heartbeat(
    state: dict[str, Any],
    *,
    now_utc: datetime,
    retention_days: int,
) -> dict[str, Any]:
    """Return updated state with last_heartbeat_at recorded and expired entries pruned."""
    now_iso = now_utc.astimezone(timezone.utc).isoformat()
    pruned = _prune_notified(
        dict(state.get("notified", {})),
        now_utc=now_utc,
        retention_days=retention_days,
    )
    return {
        "version": int(state.get("version") or 1),
        "last_alert_at": state.get("last_alert_at"),
        "last_heartbeat_at": now_iso,
        "notified": pruned,
    }


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    path.write_text(content, encoding="utf-8")


def escape_ics_text(value: str) -> str:
    """Escape text per RFC 5545 section 3.3.11."""
    normalized_nl = value.replace("\r\n", "\n").replace("\r", "\n")
    escaped = (
        normalized_nl.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\n", "\\n")
    )
    return escaped


def fold_ics_line(line: str, max_octets: int = 75) -> str:
    """Fold a single ICS content line at <= 75 UTF-8 bytes without splitting code points."""
    if len(line.encode("utf-8")) <= max_octets:
        return line

    chunks: list[str] = []
    current_chars: list[str] = []
    current_bytes = 0
    limit = max_octets

    for ch in line:
        ch_bytes = len(ch.encode("utf-8"))
        if current_bytes + ch_bytes > limit and current_chars:
            chunks.append("".join(current_chars))
            current_chars = [" ", ch]
            current_bytes = 1 + ch_bytes
            limit = max_octets
        else:
            current_chars.append(ch)
            current_bytes += ch_bytes

    if current_chars:
        chunks.append("".join(current_chars))
    return "\r\n".join(chunks)


def build_ics(
    matches: Iterable[BroadcastMatch],
    *,
    now_utc: datetime | None = None,
    prod_id: str = "-//hawas82//Joe EPG Notifier//PL",
) -> bytes:
    """Build RFC 5545 iCalendar payload with one VEVENT (and 30m VALARM) per broadcast."""
    stamp_utc = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    dtstamp = f"{stamp_utc:%Y%m%dT%H%M%SZ}"

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{escape_ics_text(prod_id)}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]

    for m in matches:
        uid_hash = hashlib.sha256(m.dedup_key.encode("utf-8")).hexdigest()[:24]
        uid = f"{uid_hash}@joe-epg-notifier"
        dtstart = f"{m.start_utc.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}"
        dtend = f"{m.stop_utc.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}"
        summary = f"TV: {m.title} ({m.channel_name})"
        desc_parts = [f"Kanał: {m.channel_name}", f"Tytuł: {m.title}"]
        if m.year:
            desc_parts.append(f"Rok: {m.year}")
        if m.category:
            desc_parts.append(f"Kategoria: {m.category}")
        if m.desc:
            desc_parts.append("")
            desc_parts.append(m.desc)

        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"DTSTAMP:{dtstamp}",
                f"DTSTART:{dtstart}",
                f"DTEND:{dtend}",
                f"SUMMARY:{escape_ics_text(summary)}",
                f"LOCATION:{escape_ics_text(m.channel_name)}",
                f"DESCRIPTION:{escape_ics_text(chr(10).join(desc_parts))}",
                "STATUS:CONFIRMED",
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                "DESCRIPTION:Za 30 minut emisja TV",
                "TRIGGER:-PT30M",
                "END:VALARM",
                "END:VEVENT",
            ]
        )

    lines.append("END:VCALENDAR")
    folded = [fold_ics_line(line) for line in lines]
    return ("\r\n".join(folded) + "\r\n").encode("utf-8")


def format_polish_dt(dt_utc: datetime, tz: ZoneInfo) -> str:
    local_dt = dt_utc.astimezone(tz)
    weekday = POLISH_WEEKDAYS[local_dt.weekday()]
    tz_abbr = local_dt.tzname() or ""
    suffix = f" ({tz_abbr})" if tz_abbr else ""
    return f"{weekday} {local_dt:%d.%m.%Y, %H:%M}{suffix}"


def format_polish_time(dt_utc: datetime, tz: ZoneInfo) -> str:
    local_dt = dt_utc.astimezone(tz)
    return f"{local_dt:%H:%M}"


def parse_recipients(raw: str) -> tuple[str, ...]:
    parts = [p.strip() for p in re.split(r"[,;]+", raw) if p.strip()]
    return tuple(parts)


def load_smtp_config(env: dict[str, str] | None = None) -> SmtpConfig:
    source = os.environ if env is None else env
    host = (source.get("SMTP_HOST") or "smtp.gmail.com").strip()
    port_raw = (source.get("SMTP_PORT") or "465").strip()
    try:
        port = int(port_raw)
    except ValueError as err:
        raise ValueError(f"Invalid SMTP_PORT value: {port_raw!r}") from err

    user = (source.get("SMTP_USER") or "").strip()
    password = source.get("SMTP_PASSWORD") or ""
    if not user or not password:
        raise ValueError(
            "Brak wymaganych sekretów SMTP_USER / SMTP_PASSWORD. "
            "Ustaw je w GitHub Settings -> Secrets and variables -> Actions."
        )

    raw_to = (source.get("EMAIL_TO") or "").strip()
    recipients = parse_recipients(raw_to) if raw_to else (user,)
    email_from = (source.get("EMAIL_FROM") or "").strip() or f"TV Alert (EPG) <{user}>"

    return SmtpConfig(
        host=host,
        port=port,
        user=user,
        password=password,
        email_from=email_from,
        email_to=recipients,
    )


def build_alert_email(
    matches: list[BroadcastMatch],
    *,
    smtp: SmtpConfig,
    tz_name: str = DEFAULT_TIMEZONE,
    now_utc: datetime | None = None,
) -> EmailMessage:
    """Build multipart plain + HTML + .ics notification email for detected broadcasts."""
    tz = ZoneInfo(tz_name)
    first = matches[0]
    if len(matches) == 1:
        subject = (
            f"[TV Alert] {first.title} — {first.channel_name} "
            f"({format_polish_dt(first.start_utc, tz)})"
        )
    else:
        subject = f"[TV Alert] Znaleziono {len(matches)} emisje ({first.title})"

    plain_lines = [
        f"Wykryto nowe zaplanowane emisje w programie TV (epg.ovh):",
        "",
    ]
    html_cards: list[str] = []

    for m in matches:
        start_str = format_polish_dt(m.start_utc, tz)
        stop_time = format_polish_time(m.stop_utc, tz)
        meta_parts = []
        if m.year:
            meta_parts.append(f"Rok: {m.year}")
        if m.category:
            meta_parts.append(m.category)
        if m.country:
            meta_parts.append(m.country)
        meta_line = " • ".join(meta_parts)

        plain_lines.append(f"• {m.title}")
        plain_lines.append(f"  Kanał: {m.channel_name}")
        plain_lines.append(f"  Kiedy: {start_str} – {stop_time}")
        if meta_line:
            plain_lines.append(f"  Info:  {meta_line}")
        if m.desc:
            plain_lines.append(f"  Opis:  {m.desc}")
        plain_lines.append("")

        meta_html = (
            f"<p style='margin:4px 0;color:#555;font-size:13px;'>{html.escape(meta_line)}</p>"
            if meta_line
            else ""
        )
        desc_html = (
            f"<p style='margin:8px 0 0;color:#333;font-size:14px;line-height:1.45;'>"
            f"{html.escape(m.desc)}</p>"
            if m.desc
            else ""
        )
        html_cards.append(
            "<div style='border:1px solid #e2e8f0;border-radius:8px;padding:14px 16px;"
            "margin:12px 0;background:#f8fafc;'>"
            f"<div style='font-size:17px;font-weight:700;color:#0f172a;'>{html.escape(m.title)}</div>"
            f"<div style='margin-top:6px;font-size:15px;color:#1e293b;'>"
            f"<strong>Kanał:</strong> {html.escape(m.channel_name)}<br>"
            f"<strong>Emisja:</strong> {html.escape(start_str)} – {html.escape(stop_time)}"
            f"</div>"
            f"{meta_html}"
            f"{desc_html}"
            "</div>"
        )

    plain_lines.append(
        "W załączniku znajduje się plik emisje-tv.ics — kliknij go, aby dodać emisję do kalendarza."
    )

    html_body = (
        "<!DOCTYPE html><html><body style='font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;"
        "color:#0f172a;max-width:640px;margin:0 auto;padding:16px;'>"
        "<h2 style='margin:0 0 8px;color:#0f172a;'>Wykryto emisję w programie TV</h2>"
        "<p style='margin:0 0 12px;color:#475569;'>Źródło: epg.ovh/pltv.gz</p>"
        f"{''.join(html_cards)}"
        "<p style='margin-top:16px;font-size:13px;color:#475569;'>"
        "W załączniku znajduje się plik <strong>emisje-tv.ics</strong> z przypomnieniem 30 min przed startem."
        "</p></body></html>"
    )

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp.email_from
    msg["To"] = ", ".join(smtp.email_to)
    msg.set_content("\n".join(plain_lines), charset="utf-8")
    msg.add_alternative(html_body, subtype="html", charset="utf-8")

    ics_bytes = build_ics(matches, now_utc=now_utc)
    msg.add_attachment(
        ics_bytes,
        maintype="text",
        subtype="calendar",
        filename="emisje-tv.ics",
    )
    return msg


def build_test_email(
    stats: EpgStats,
    config: WatchlistConfig,
    *,
    smtp: SmtpConfig,
    now_utc: datetime | None = None,
) -> EmailMessage:
    """Build verification email confirming live EPG parsing and SMTP + .ics delivery."""
    current_utc = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tz = ZoneInfo(config.timezone_name)
    range_start = (
        format_polish_dt(stats.min_start_utc, tz) if stats.min_start_utc else "brak danych"
    )
    range_end = (
        format_polish_dt(stats.max_start_utc, tz) if stats.max_start_utc else "brak danych"
    )
    watchlist_names = ", ".join(item.name for item in config.items)

    sample_start = (current_utc + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
    sample_match = BroadcastMatch(
        item_id="test-sample",
        item_name="Test powiadomienia",
        channel_id="Test Channel",
        channel_name="Film Mania (TEST)",
        title="Test powiadomienia — Czekając na Joe",
        matched_title="Czekając na Joe",
        start_utc=sample_start,
        stop_utc=sample_start + timedelta(minutes=110),
        year=2003,
        category="film dokumentalny",
        country="Wielka Brytania",
        desc="To jest testowa wiadomość weryfikująca działanie powiadomień e-mail i załącznika .ics.",
        match_reason="title",
    )

    subject = "[TEST] Powiadomienia TV EPG (epg.ovh) działają poprawnie"
    plain_body = "\n".join(
        [
            "Test konfiguracji monitora EPG zakończył się pomyślnie.",
            "",
            f"Źródło EPG:       {stats.source}",
            f"Last-Modified:    {stats.last_modified or 'n/d'}",
            f"Kanały w pliku:   {stats.channels_count}",
            f"Audycje w pliku:  {stats.programmes_count}",
            f"Zakres ramówki:   {range_start}  ->  {range_end}",
            f"Monitorowane:     {watchlist_names}",
            "",
            "Stan state/notified.json nie został zmodyfikowany.",
            "W załączniku znajduje się przykładowy plik emisje-tv.ics do przetestowania kalendarza.",
        ]
    )
    html_body = (
        "<!DOCTYPE html><html><body style='font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;"
        "color:#0f172a;max-width:640px;margin:0 auto;padding:16px;'>"
        "<h2 style='margin:0 0 8px;'>[TEST] Monitor EPG działa poprawnie</h2>"
        "<p style='color:#334155;'>Pomyślnie pobrano i przeanalizowano aktualną ramówkę z epg.ovh.</p>"
        "<ul style='line-height:1.6;color:#1e293b;'>"
        f"<li><strong>Źródło EPG:</strong> {html.escape(stats.source)}</li>"
        f"<li><strong>Last-Modified:</strong> {html.escape(stats.last_modified or 'n/d')}</li>"
        f"<li><strong>Kanały / audycje:</strong> {stats.channels_count} / {stats.programmes_count}</li>"
        f"<li><strong>Zakres ramówki:</strong> {html.escape(range_start)} &rarr; {html.escape(range_end)}</li>"
        f"<li><strong>Monitorowane tytuły:</strong> {html.escape(watchlist_names)}</li>"
        "</ul>"
        "<p style='font-size:13px;color:#475569;'>"
        "Plik <code>state/notified.json</code> nie został zmodyfikowany. "
        "W załączniku znajdziesz przykładowy plik <code>emisje-tv.ics</code>."
        "</p></body></html>"
    )

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp.email_from
    msg["To"] = ", ".join(smtp.email_to)
    msg.set_content(plain_body, charset="utf-8")
    msg.add_alternative(html_body, subtype="html", charset="utf-8")
    msg.add_attachment(
        build_ics([sample_match], now_utc=current_utc),
        maintype="text",
        subtype="calendar",
        filename="emisje-tv.ics",
    )
    return msg


def build_heartbeat_email(
    stats: EpgStats,
    config: WatchlistConfig,
    *,
    smtp: SmtpConfig,
    all_matches: Iterable[BroadcastMatch] = (),
    tz_name: str | None = None,
    now_utc: datetime | None = None,
) -> EmailMessage:
    """Build status email confirming script health when no new broadcasts were found."""
    del now_utc  # kept for symmetric builder signature
    effective_tz = tz_name or config.timezone_name
    tz = ZoneInfo(effective_tz)
    range_start = (
        format_polish_dt(stats.min_start_utc, tz) if stats.min_start_utc else "brak danych"
    )
    range_end = (
        format_polish_dt(stats.max_start_utc, tz) if stats.max_start_utc else "brak danych"
    )
    watchlist_names = ", ".join(item.name for item in config.items)
    existing_matches = list(all_matches)

    if config.heartbeat_days == 7:
        subject = "[TV Monitor] Raport tygodniowy — skrypt działa (brak nowych emisji)"
    else:
        subject = (
            f"[TV Monitor] Raport co {config.heartbeat_days} dni — skrypt działa "
            "(brak nowych emisji)"
        )

    plain_lines = [
        "Monitor ramówki TV działa poprawnie — skanowanie EPG zakończyło się bez błędów.",
        "",
        f"Źródło EPG:       {stats.source}",
        f"Last-Modified:    {stats.last_modified or 'n/d'}",
        f"Kanały w pliku:   {stats.channels_count}",
        f"Audycje w pliku:  {stats.programmes_count}",
        f"Zakres ramówki:   {range_start}  ->  {range_end}",
        f"Monitorowane:     {watchlist_names}",
        "Nowe trafienia:   0",
    ]

    existing_html = ""
    if existing_matches:
        plain_lines.append("")
        plain_lines.append("Nadchodzące emisje już wcześniej zgłoszone:")
        existing_items_html: list[str] = []
        for m in existing_matches:
            dt_str = format_polish_dt(m.start_utc, tz)
            plain_lines.append(f"- {m.title} | {m.channel_name} | {dt_str}")
            existing_items_html.append(
                f"<li>{html.escape(m.title)} — <strong>{html.escape(m.channel_name)}</strong> "
                f"({html.escape(dt_str)})</li>"
            )
        existing_html = (
            "<p style='margin:14px 0 4px;font-weight:600;color:#1e293b;'>"
            "Nadchodzące emisje już wcześniej zgłoszone:</p>"
            f"<ul style='margin:4px 0 12px;color:#334155;'>{''.join(existing_items_html)}</ul>"
        )

    plain_lines.append("")
    if config.heartbeat_days > 0:
        next_note = (
            f"Kolejny taki raport statusowy przyjdzie za {config.heartbeat_days} dni, "
            "chyba że wcześniej pojawi się nowa emisja w ramówce."
        )
    else:
        next_note = "Raport wygenerowany ręcznie (okresowe raporty są wyłączone)."
    plain_lines.append(next_note)

    html_body = (
        "<!DOCTYPE html><html><body style='font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;"
        "color:#0f172a;max-width:640px;margin:0 auto;padding:16px;'>"
        "<h2 style='margin:0 0 8px;'>Monitor EPG działa poprawnie</h2>"
        "<p style='color:#334155;'>Okresowe sprawdzenie ramówki TV nie wykazało nowych emisji "
        "do zgłoszenia, a pobieranie danych z <code>epg.ovh</code> działa bez błędów.</p>"
        "<ul style='line-height:1.6;color:#1e293b;'>"
        f"<li><strong>Źródło EPG:</strong> {html.escape(stats.source)}</li>"
        f"<li><strong>Last-Modified:</strong> {html.escape(stats.last_modified or 'n/d')}</li>"
        f"<li><strong>Kanały / audycje:</strong> {stats.channels_count} / {stats.programmes_count}</li>"
        f"<li><strong>Zakres ramówki:</strong> {html.escape(range_start)} &rarr; {html.escape(range_end)}</li>"
        f"<li><strong>Monitorowane tytuły:</strong> {html.escape(watchlist_names)}</li>"
        "<li><strong>Nowe trafienia:</strong> 0</li>"
        "</ul>"
        f"{existing_html}"
        f"<p style='font-size:13px;color:#475569;'>{html.escape(next_note)}</p>"
        "</body></html>"
    )

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp.email_from
    msg["To"] = ", ".join(smtp.email_to)
    msg.set_content("\n".join(plain_lines), charset="utf-8")
    msg.add_alternative(html_body, subtype="html", charset="utf-8")
    return msg


def send_email(msg: EmailMessage, smtp: SmtpConfig, timeout: int = 30) -> None:
    """Send EmailMessage via SMTP_SSL (port 465) or SMTP + STARTTLS."""
    context = ssl.create_default_context()
    if smtp.port == 465:
        with smtplib.SMTP_SSL(smtp.host, smtp.port, timeout=timeout, context=context) as server:
            server.login(smtp.user, smtp.password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(smtp.host, smtp.port, timeout=timeout) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(smtp.user, smtp.password)
            server.send_message(msg)


def write_step_summary(
    *,
    stats: EpgStats,
    all_matches: list[BroadcastMatch],
    new_matches: list[BroadcastMatch],
    tz_name: str,
    mode_label: str,
    heartbeat_note: str | None = None,
) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return

    tz = ZoneInfo(tz_name)
    range_start = format_polish_dt(stats.min_start_utc, tz) if stats.min_start_utc else "n/d"
    range_end = format_polish_dt(stats.max_start_utc, tz) if stats.max_start_utc else "n/d"

    lines = [
        f"## Podsumowanie sprawdzania EPG ({mode_label})",
        "",
        f"- **Źródło:** `{stats.source}`",
        f"- **Last-Modified:** `{stats.last_modified or 'n/d'}`",
        f"- **Kanały / audycje:** {stats.channels_count} / {stats.programmes_count}",
        f"- **Zakres ramówki:** {range_start} → {range_end}",
        f"- **Wszystkie dopasowania:** {len(all_matches)}",
        f"- **Nowe do powiadomienia:** {len(new_matches)}",
    ]
    if heartbeat_note:
        lines.append(f"- **Heartbeat:** {heartbeat_note}")
    lines.append("")

    if new_matches:
        lines.append("### Nowe emisje")
        lines.append("")
        lines.append("| Tytuł | Kanał | Start |")
        lines.append("| --- | --- | --- |")
        for m in new_matches:
            lines.append(
                f"| {m.title} | {m.channel_name} | {format_polish_dt(m.start_utc, tz)} |"
            )
        lines.append("")

    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check XMLTV EPG feed and send email notifications for watchlist matches."
    )
    parser.add_argument(
        "--watchlist",
        type=Path,
        default=DEFAULT_WATCHLIST_PATH,
        help="Path to watchlist.json (default: watchlist.json)",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=DEFAULT_STATE_PATH,
        help="Path to state/notified.json (default: state/notified.json)",
    )
    parser.add_argument(
        "--epg-file",
        type=Path,
        default=None,
        help="Optional local XML or .gz EPG file instead of downloading epg_url",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run scan and print matches without sending email or updating state",
    )
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="Download/parse EPG and send a [TEST] email without modifying state",
    )
    parser.add_argument(
        "--force-heartbeat",
        action="store_true",
        help="Force sending a status heartbeat email when there are no new matches",
    )
    return parser.parse_args(argv)


def _describe_heartbeat_status(
    *,
    config: WatchlistConfig,
    elapsed_days: int | None,
    heartbeat_due: bool,
    forced: bool,
) -> str:
    if forced:
        return "wymuszony (--force-heartbeat)"
    if config.heartbeat_days <= 0:
        return "wyłączony (heartbeat_days=0)"
    if heartbeat_due:
        if elapsed_days is None:
            return "należny (pierwszy kontakt — brak wcześniejszego alertu/raportu)"
        return f"należny (minęło {elapsed_days} dni, próg {config.heartbeat_days})"
    assert elapsed_days is not None
    remaining = max(0, config.heartbeat_days - elapsed_days)
    return f"pominięty (minęło {elapsed_days} dni; kolejny raport za {remaining} dni)"


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = load_watchlist(args.watchlist)
    now_utc = datetime.now(timezone.utc)

    smtp_cfg: SmtpConfig | None = None
    if not args.dry_run:
        smtp_cfg = load_smtp_config()

    if args.epg_file is not None:
        raw_bytes = args.epg_file.read_bytes()
        source = str(args.epg_file)
        last_modified = None
    else:
        raw_bytes, last_modified = download_epg(config.epg_url)
        source = config.epg_url

    all_matches, stats = scan_epg(
        raw_bytes,
        config,
        now_utc=now_utc,
        source=source,
        last_modified=last_modified,
    )

    state = load_state(args.state)
    new_matches = [m for m in all_matches if not is_already_notified(m, state)]
    tz = ZoneInfo(config.timezone_name)
    elapsed_days = days_since_last_contact(
        state, now_utc=now_utc, tz_name=config.timezone_name
    )
    heartbeat_due = args.force_heartbeat or is_heartbeat_due(
        state,
        now_utc=now_utc,
        tz_name=config.timezone_name,
        heartbeat_days=config.heartbeat_days,
    )
    heartbeat_note = _describe_heartbeat_status(
        config=config,
        elapsed_days=elapsed_days,
        heartbeat_due=heartbeat_due,
        forced=args.force_heartbeat,
    )

    print(
        f"EPG scanned ({stats.source}): {stats.channels_count} channels, "
        f"{stats.programmes_count} programmes, {len(all_matches)} total match(es), "
        f"{len(new_matches)} new match(es)."
    )

    if args.test_email:
        if args.dry_run:
            print("[DRY-RUN + TEST] Would send [TEST] email; skipping SMTP and state update.")
            write_step_summary(
                stats=stats,
                all_matches=all_matches,
                new_matches=new_matches,
                tz_name=config.timezone_name,
                mode_label="dry-run + test",
            )
            return 0
        assert smtp_cfg is not None
        msg = build_test_email(stats, config, smtp=smtp_cfg, now_utc=now_utc)
        send_email(msg, smtp_cfg)
        print(f"[TEST] Verification email sent to {', '.join(smtp_cfg.email_to)}.")
        write_step_summary(
            stats=stats,
            all_matches=all_matches,
            new_matches=new_matches,
            tz_name=config.timezone_name,
            mode_label="test-email",
        )
        return 0

    for m in new_matches:
        print(
            f"  -> NEW [{m.match_reason}]: {m.title} | {m.channel_name} | "
            f"{format_polish_dt(m.start_utc, tz)}"
        )

    if args.dry_run:
        if not new_matches:
            print(f"[DRY-RUN] Heartbeat status: {heartbeat_note}.")
        print("[DRY-RUN] Skipping email and state update.")
        write_step_summary(
            stats=stats,
            all_matches=all_matches,
            new_matches=new_matches,
            tz_name=config.timezone_name,
            mode_label="dry-run",
            heartbeat_note=heartbeat_note if not new_matches else None,
        )
        return 0

    if not new_matches:
        if heartbeat_due:
            assert smtp_cfg is not None
            msg = build_heartbeat_email(
                stats,
                config,
                smtp=smtp_cfg,
                all_matches=all_matches,
                tz_name=config.timezone_name,
                now_utc=now_utc,
            )
            send_email(msg, smtp_cfg)
            print(f"Heartbeat status email sent to {', '.join(smtp_cfg.email_to)}.")

            updated_state = record_heartbeat(
                state,
                now_utc=now_utc,
                retention_days=config.retention_days,
            )
            save_state(args.state, updated_state)
            print(
                f"Updated state saved to {args.state} "
                f"(last_heartbeat_at={updated_state['last_heartbeat_at']})."
            )
            write_step_summary(
                stats=stats,
                all_matches=all_matches,
                new_matches=new_matches,
                tz_name=config.timezone_name,
                mode_label="heartbeat-sent",
                heartbeat_note=heartbeat_note,
            )
            return 0

        print(f"No new broadcasts to notify. Heartbeat: {heartbeat_note}. State left unchanged.")
        write_step_summary(
            stats=stats,
            all_matches=all_matches,
            new_matches=new_matches,
            tz_name=config.timezone_name,
            mode_label="scheduled/normal",
            heartbeat_note=heartbeat_note,
        )
        return 0

    assert smtp_cfg is not None
    msg = build_alert_email(new_matches, smtp=smtp_cfg, tz_name=config.timezone_name, now_utc=now_utc)
    send_email(msg, smtp_cfg)
    print(f"Notification email sent to {', '.join(smtp_cfg.email_to)}.")

    updated_state = record_notified(
        state,
        new_matches,
        now_utc=now_utc,
        retention_days=config.retention_days,
    )
    save_state(args.state, updated_state)
    print(f"Updated state saved to {args.state} ({len(updated_state['notified'])} active entries).")

    write_step_summary(
        stats=stats,
        all_matches=all_matches,
        new_matches=new_matches,
        tz_name=config.timezone_name,
        mode_label="alert-sent",
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
