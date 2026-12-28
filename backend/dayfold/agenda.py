"""The day's agenda, read from a read-only iCal feed.

Google Calendar publishes a per-calendar secret iCal address (Settings > your calendar > Secret
address in iCal format), and so do Apple, Outlook and Nextcloud. Reading that address needs no
OAuth app, no API key and no write access, which is the right shape for a home server.

Best effort like the weather: an unreachable feed leaves the page empty, never a broken edition.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, time, timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events
from icalendar.prop import vDDDTypes

from . import net

log = logging.getLogger("dayfold.agenda")

# Google exports a calendar's whole feed, histories and recurrence rules included, so a busy
# calendar runs to several megabytes. The cap only keeps a wrong address from downloading
# something enormous; raising it is cheaper than losing an agenda the user expects to see.
MAX_BYTES = 20 * 1024 * 1024
CANCELLED = {"CANCELLED", "CANCELED"}

# The raw pre-filter does not resolve VTIMEZONE offsets, and a feed can be written in a zone far
# from the paper's. Two days is beyond any UTC offset difference (and DST), so an event within
# this margin is always kept for the real parser.
_PREFILTER_MARGIN = timedelta(days=2)
_RECURRENCE_PROPS = {b"RRULE", b"RDATE", b"EXDATE", b"RECURRENCE-ID"}

# Old recurring rules cost time proportional to the distance from DTSTART to the queried day:
# dateutil walks every occurrence from the start. Shifting DTSTART forward by a whole number of
# periods preserves the series exactly, so only those simple cases are clamped and the rest are
# left to the library untouched.
_ALLOWED_RULE_PARTS = {
    "DAILY": {"FREQ", "INTERVAL", "UNTIL"},
    "WEEKLY": {"FREQ", "INTERVAL", "UNTIL", "BYDAY", "WKST"},
    "MONTHLY": {"FREQ", "INTERVAL", "UNTIL", "BYMONTHDAY"},
    "YEARLY": {"FREQ", "INTERVAL", "UNTIL"},
}
_DT_RE = re.compile(rb"(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2}))?Z?")
_DURATION_RE = re.compile(
    rb"P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?"
)


class Feed(NamedTuple):
    """One read of a feed: the day's events and the calendar's own name, when it has one."""

    events: list[dict]
    name: str | None


def today(url: str, timezone: str, day: date) -> list[dict] | None:
    """Today's events on the paper's clock, sorted, or ``None`` when the feed cannot be read.

    ``None`` and ``[]`` mean different things to the caller: a feed that failed is worth a log
    line, while an empty day (or a reader with no calendar) simply prints no agenda."""
    if not url:
        return []
    feed = read(url, timezone, day)
    return None if feed is None else feed.events


def read(url: str, timezone: str, day: date) -> Feed | None:
    """Read a feed once for ``day`` on the paper's clock, or ``None`` when it cannot be read.

    The daily generation and the dashboard's "test this address" both come through here, so the
    test exercises exactly the code the paper will run. The name is the feed's own
    ``X-WR-CALNAME`` (Google writes the calendar's name there), never its address."""
    zone = ZoneInfo(timezone)
    start = datetime.combine(day, time.min, tzinfo=zone)
    end = start + timedelta(days=1)
    try:
        content = net.fetch(url, max_bytes=MAX_BYTES).content
        raw = content.encode("utf-8") if isinstance(content, str) else content
        filtered = _prefilter(raw, start, end)
        calendar = icalendar.Calendar.from_ical(raw if filtered is None else filtered)
        _clamp_recurrences(calendar, start)
        name = " ".join(str(calendar.get("X-WR-CALNAME") or "").split()) or None
        return Feed(events_between(calendar, start, end, zone), name)
    except Exception as exc:  # noqa: BLE001  any failure just means no agenda
        # Never log the exception text: net.fetch puts the URL in it, and the secret address is
        # a bearer credential that must not end up in a log or in the dashboard.
        log.warning("calendar feed unavailable (%s)", type(exc).__name__)
        return None


def _parse_ics_dt(value: bytes) -> date | datetime | None:
    """A DTSTART/DTEND value as a naive date or datetime; ``None`` if it is not a shape we know."""
    m = _DT_RE.fullmatch(value.strip())
    if not m:
        return None
    try:
        year, month, dom = int(m[1]), int(m[2]), int(m[3])
        if m[4] is None:
            return date(year, month, dom)
        return datetime(year, month, dom, int(m[4]), int(m[5]), int(m[6]))
    except ValueError:
        return None


def _parse_duration(value: bytes) -> timedelta | None:
    m = _DURATION_RE.fullmatch(value.strip().upper())
    if not m or value.strip().upper() in (b"P", b"PT"):
        return None
    weeks, days, hours, minutes, seconds = (int(g or 0) for g in m.groups())
    return timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)


def _event_info(block: list[bytes], window_start: datetime,
                window_end: datetime) -> tuple[bool, bytes | None]:
    """Whether a raw VEVENT block can touch the window, and its UID. When in doubt, keep it."""
    logical: list[bytes] = []
    for line in block:
        body = line.rstrip(b"\r\n")
        if body[:1] in (b" ", b"\t") and logical:  # RFC 5545 folded line
            logical[-1] += body[1:]
        else:
            logical.append(body)
    props: dict[bytes, bytes] = {}
    uid: bytes | None = None
    recurring = False
    for line in logical:
        colon = line.find(b":")
        if colon == -1:
            continue
        name = line[:colon].split(b";", 1)[0].strip().upper()
        if name == b"UID":
            uid = line[colon + 1:].strip()
            continue
        if name in _RECURRENCE_PROPS:
            recurring = True
            continue
        if name in (b"DTSTART", b"DTEND", b"DURATION"):
            if name in props:  # repeated/ambiguous property: leave the decision to icalendar
                return True, uid
            props[name] = line[colon + 1:].strip()
    if recurring:
        return True, uid  # the whole series matters, and so does its UID wherever it appears
    if b"DTSTART" not in props:
        return True, uid  # nothing to judge by: let the parser handle (or reject) it
    start = _parse_ics_dt(props[b"DTSTART"])
    if start is None:
        return True, uid
    is_datetime = isinstance(start, datetime)
    begins = start if is_datetime else datetime.combine(start, time.min)
    end = _parse_ics_dt(props[b"DTEND"]) if b"DTEND" in props else None
    if b"DTEND" in props and end is None:
        return True, uid
    if end is not None:
        finishes = end if isinstance(end, datetime) else datetime.combine(end, time.min)
    elif b"DURATION" in props:
        duration = _parse_duration(props[b"DURATION"])
        if duration is None:
            return True, uid
        finishes = begins + duration
    else:
        finishes = begins + (timedelta(0) if is_datetime else timedelta(days=1))
    if finishes < begins:
        return True, uid
    return finishes > window_start and begins < window_end, uid


def _prefilter(content: bytes, start: datetime, end: datetime) -> bytes | None:
    """Drop VEVENT blocks that cannot overlap the day before icalendar parses the whole feed.

    Returns ``None`` when the feed's structure is not exactly the shape expected, so the caller
    parses the original bytes: a malformed calendar behaves as it did before.
    """
    if not isinstance(content, bytes) or b"BEGIN:VCALENDAR" not in content[:4096].upper():
        return None
    window_start = start.replace(tzinfo=None) - _PREFILTER_MARGIN
    window_end = end.replace(tzinfo=None) + _PREFILTER_MARGIN
    # (output bytes, uid of a dropped block, always keep)
    pieces: list[tuple[bytes, bytes | None, bool]] = []
    plain: list[bytes] = []
    block: list[bytes] | None = None
    kept_uids: set[bytes] = set()

    def flush_plain() -> None:
        if plain:
            pieces.append((b"".join(plain), None, True))
            plain.clear()

    for line in content.splitlines(keepends=True):
        upper = line.rstrip(b"\r\n").upper()
        if block is None:
            if upper == b"BEGIN:VEVENT":
                flush_plain()
                block = [line]
            elif upper == b"END:VEVENT":
                return None  # unbalanced block: do not risk rewriting the feed
            else:
                plain.append(line)
            continue
        block.append(line)
        if upper == b"BEGIN:VEVENT":
            return None  # nested VEVENT: not a shape we understand
        if upper == b"END:VEVENT":
            keep, uid = _event_info(block, window_start, window_end)
            if keep:
                if uid is not None:
                    kept_uids.add(uid)
                pieces.append((b"".join(block), None, True))
            else:
                pieces.append((b"".join(block), uid, False))
            block = None
    if block is not None:
        return None
    flush_plain()
    # An event with the same UID as a kept one can change how that series is read (sequence
    # numbers, replaced cores): keep those companions too rather than drop a block from a series.
    return b"".join(data for data, uid, always in pieces
                    if always or (uid is not None and uid in kept_uids))


def _rule_parts(rule) -> dict[str, list[str]] | None:
    if not hasattr(rule, "items"):
        return None
    parts: dict[str, list[str]] = {}
    for key, value in rule.items():
        values = value if isinstance(value, list) else [value]
        parts[str(key).upper()] = [str(v).upper() for v in values]
    return parts


def _add_months(value: date | datetime, months: int) -> date | datetime:
    year = value.year + (value.month - 1 + months) // 12
    month = (value.month - 1 + months) % 12 + 1
    return value.replace(year=year, month=month)


def _clamped_rule(event, window_naive: datetime) -> tuple[date | datetime, date | datetime | None] | None:
    """A later DTSTART/DTEND that generates the same occurrences for ``window_naive`` and after.

    Only phase-preserving shifts of simple rules are returned; ``None`` means leave the event
    untouched. COUNT is deliberately not clamped: skipping occurrences would have to rewrite the
    count, and the rule is cheap enough as it is.
    """
    rule = event.get("RRULE")
    if rule is None or isinstance(rule, list):
        return None
    parts = _rule_parts(rule)
    if not parts:
        return None
    freq_values = parts.get("FREQ")
    if not freq_values or len(freq_values) != 1 or freq_values[0] not in _ALLOWED_RULE_PARTS:
        return None
    freq = freq_values[0]
    if set(parts) - _ALLOWED_RULE_PARTS[freq]:
        return None
    interval_values = parts.get("INTERVAL", ["1"])
    if len(interval_values) != 1 or not interval_values[0].isdigit():
        return None
    interval = int(interval_values[0])
    if interval < 1:
        return None
    if "BYDAY" in parts:
        if freq != "WEEKLY" or any(not re.fullmatch(r"[A-Z]{2}", d) for d in parts["BYDAY"]):
            return None
    try:
        start = event.decoded("DTSTART")
        end = event.decoded("DTEND") if "DTEND" in event else None
    except Exception:  # noqa: BLE001 - leave anything the decoder dislikes alone
        return None
    if not isinstance(start, (date, datetime)):
        return None
    start_is_datetime = isinstance(start, datetime)
    if end is not None and isinstance(end, datetime) != start_is_datetime:
        return None
    if freq == "MONTHLY":
        if start.day > 28:
            return None
        if "BYMONTHDAY" in parts:
            values = parts["BYMONTHDAY"]
            if len(values) != 1:
                return None
            try:
                by_month_day = int(values[0].lstrip("+"))
            except ValueError:
                return None
            if by_month_day != start.day:
                return None
    if freq == "YEARLY" and start.month == 2 and start.day == 29:
        return None

    start_naive = start.replace(tzinfo=None) if start_is_datetime else datetime.combine(start, time.min)
    if freq == "DAILY":
        anchor = window_naive - timedelta(days=2)
        step = timedelta(days=interval)
        q = int((anchor - start_naive).total_seconds() // step.total_seconds())
        if q <= 0:
            return None
        new_start = start + step * q
    elif freq == "WEEKLY":
        anchor = window_naive - timedelta(days=8)
        step = timedelta(days=7 * interval)
        q = int((anchor - start_naive).total_seconds() // step.total_seconds())
        if q <= 0:
            return None
        new_start = start + step * q
    elif freq == "MONTHLY":
        anchor = window_naive - timedelta(days=62)
        months = (anchor.year - start_naive.year) * 12 + (anchor.month - start_naive.month)
        if anchor.day < start_naive.day:
            months -= 1
        q = months // interval
        if q <= 0:
            return None
        new_start = _add_months(start, q * interval)
    else:  # YEARLY
        anchor = window_naive - timedelta(days=400)
        q = (anchor.year - start_naive.year) // interval
        if q <= 0:
            return None
        new_start = start.replace(year=start.year + q * interval)
    new_naive = new_start.replace(tzinfo=None) if start_is_datetime else datetime.combine(new_start, time.min)
    if new_start == start or new_naive >= window_naive:
        return None
    new_end = end + (new_start - start) if end is not None else None
    return new_start, new_end


def _clamp_recurrences(calendar: icalendar.Calendar, start: datetime) -> None:
    """Move the DTSTART of old simple recurring events near the queried day, in place."""
    window_naive = start.replace(tzinfo=None)
    events = list(calendar.walk("VEVENT"))
    # RANGE=THISANDFUTURE edits move later occurrences relative to their RECURRENCE-ID; changing
    # the core series start is not needed for those rare feeds, so leave their series untouched.
    skip_uids: set = set()
    for event in events:
        recurrence_id = event.get("RECURRENCE-ID")
        if recurrence_id is None:
            continue
        values = recurrence_id if isinstance(recurrence_id, list) else [recurrence_id]
        if any(str(getattr(v, "params", {}).get("RANGE", "")).upper() == "THISANDFUTURE"
               for v in values):
            skip_uids.add(event.get("UID"))
    for event in events:
        if event.get("RECURRENCE-ID") is not None or event.get("UID") in skip_uids:
            continue
        clamped = _clamped_rule(event, window_naive)
        if clamped is None:
            continue
        new_start, new_end = clamped
        event["DTSTART"] = vDDDTypes(new_start)
        if new_end is not None:
            event["DTEND"] = vDDDTypes(new_end)


def events_between(calendar: icalendar.Calendar, start: datetime, end: datetime,
                   zone: ZoneInfo) -> list[dict]:
    """Events overlapping ``[start, end)``, recurring instances expanded, cancellations dropped."""
    found: list[dict] = []
    for event in recurring_ical_events.of(calendar).between(start, end):
        if str(event.get("STATUS") or "").upper() in CANCELLED:
            continue
        begins = event.decoded("DTSTART") if event.get("DTSTART") else None
        if begins is None:
            continue  # no start, nothing to place on a day
        found.append(_out(event, begins, zone))
    found.sort(key=lambda e: (not e["all_day"], e["start"], e["title"].lower()))
    return found


def _out(event, begins: date | datetime, zone: ZoneInfo) -> dict:
    # The title stays as the feed wrote it: an empty one is labelled at typeset, in the paper's
    # language, not here in the server's. Only the start is kept: the end never prints.
    title = " ".join(str(event.get("SUMMARY") or "").split())
    location = " ".join(str(event.get("LOCATION") or "").split()) or None
    if isinstance(begins, datetime):
        return {"title": title, "all_day": False, "start": begins.astimezone(zone).isoformat(),
                "location": location}
    return {"title": title, "all_day": True, "start": begins.isoformat(), "location": location}
