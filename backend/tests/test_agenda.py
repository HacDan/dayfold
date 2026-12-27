"""A reader's own day: read from their read-only iCal feed and printed on their own front page.

Recurring events are expanded, all-day entries print before the appointments, cancelled ones are
dropped, and the feed's secret address never leaves the server or reaches a log. Each person in
the household gets the same stories with their own agenda, cover and EPUB.
"""

from __future__ import annotations

import logging
import re
import zipfile
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

SECRET = "https://calendar.example/secret-address.ics"
TZ = "America/Sao_Paulo"

# Wednesday, 18 November 2026, on the paper's clock (UTC-3). Wednesday is 2 in Python.
ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//dayfold//test//EN
X-WR-CALNAME:Personal
BEGIN:VEVENT
UID:allday@dayfold
DTSTART;VALUE=DATE:20261118
DTEND;VALUE=DATE:20261119
SUMMARY:Feriado
END:VEVENT
BEGIN:VEVENT
UID:timed@dayfold
DTSTART:20261118T120000Z
DTEND:20261118T130000Z
SUMMARY:Consulta médica
LOCATION:Clínica
END:VEVENT
BEGIN:VEVENT
UID:weekly@dayfold
DTSTART:20261104T140000Z
DTEND:20261104T150000Z
RRULE:FREQ=WEEKLY;BYDAY=WE
SUMMARY:Reunião semanal
END:VEVENT
BEGIN:VEVENT
UID:tomorrow@dayfold
DTSTART:20261119T120000Z
DTEND:20261119T130000Z
SUMMARY:Amanhã
END:VEVENT
BEGIN:VEVENT
UID:cancelled@dayfold
DTSTART:20261118T150000Z
DTEND:20261118T160000Z
STATUS:CANCELLED
SUMMARY:Cancelado
END:VEVENT
END:VCALENDAR
"""


def test_today_lists_the_day_in_order_and_on_the_papers_clock(monkeypatch):
    from dayfold import agenda

    monkeypatch.setattr(
        agenda.net, "fetch", lambda url, **kw: SimpleNamespace(content=ICS.encode()))

    events = agenda.today(SECRET, TZ, date(2026, 11, 18))

    assert [e["title"] for e in events] == ["Feriado", "Consulta médica", "Reunião semanal"]
    assert events[0]["all_day"] is True
    # 12:00 UTC is 09:00 where the paper is printed, and the recurring instance is expanded.
    assert events[1]["start"] == "2026-11-18T09:00:00-03:00"
    assert events[1]["location"] == "Clínica"
    assert "end" not in events[1]  # only the start is kept: nothing prints an end
    assert events[2]["start"] == "2026-11-18T11:00:00-03:00"


def test_a_broken_feed_reports_failure_without_leaking_the_secret(monkeypatch, caplog):
    from dayfold import agenda, net

    def boom(url, **kw):
        raise net.FetchError(f"HTTP 404 at {url}")

    monkeypatch.setattr(agenda.net, "fetch", boom)
    with caplog.at_level(logging.WARNING):
        assert agenda.today(SECRET, TZ, date(2026, 11, 18)) is None

    assert SECRET not in caplog.text
    assert "secret-address" not in caplog.text


def test_a_reader_without_a_calendar_does_not_fetch(monkeypatch):
    from dayfold import agenda

    def never(url, **kw):
        raise AssertionError("a reader without a calendar must not read one")

    monkeypatch.setattr(agenda.net, "fetch", never)

    assert agenda.today("", TZ, date(2026, 11, 18)) == []


def test_webcal_addresses_are_stored_as_https():
    from pydantic import ValidationError

    from dayfold.api.readers import ReaderIn

    assert ReaderIn(ics_url=" webcal://calendar.example/x.ics ").ics_url == (
        "https://calendar.example/x.ics")
    with pytest.raises(ValidationError):
        ReaderIn(ics_url="ftp://calendar.example/x.ics")


def test_an_empty_or_missing_agenda_prints_nothing():
    from dayfold.edition.i18n import LABELS
    from dayfold.pipeline.generate import _agenda_view

    assert _agenda_view(None, LABELS["en"]) == []
    assert _agenda_view([], LABELS["en"]) == []
    # an event the feed left untitled is labelled in the paper's language, not the server's
    untitled = [{"title": "", "all_day": False, "start": "2026-11-18T09:00:00-03:00",
                 "location": None}]
    assert _agenda_view(untitled, LABELS["en"]) == ["09:00 (no title)"]
    assert _agenda_view(untitled, LABELS["pt"]) == ["09:00 (sem título)"]


def test_an_appointment_prints_where_it_happens():
    from dayfold.edition.i18n import LABELS
    from dayfold.pipeline.generate import _agenda_view

    events = [
        {"title": "Consulta médica", "all_day": False,
         "start": "2026-11-18T09:00:00-03:00", "location": "Clínica São Lucas"},
        {"title": "Consulta médica", "all_day": False,
         "start": "2026-11-18T09:00:00-03:00", "location": None},
        {"title": "Feriado", "all_day": True, "start": "2026-11-18", "location": "Prefeitura"},
    ]

    lines = _agenda_view(events[:1], LABELS["en"])
    assert lines == ["09:00 Consulta médica · Clínica São Lucas"]
    # no location prints nothing; an all-day entry is a line of names, not a venue
    assert _agenda_view(events[1:], LABELS["en"]) == [
        "All day: Feriado",
        "09:00 Consulta médica",
    ]


def test_extra_all_day_entries_are_counted_not_truncated():
    from dayfold.edition.i18n import LABELS
    from dayfold.pipeline.generate import _agenda_view

    events = [{"title": f"Aniversário {i}", "all_day": True, "start": "2026-11-18",
               "location": None} for i in range(6)]

    assert _agenda_view(events, LABELS["en"]) == [
        "All day: Aniversário 0 · Aniversário 1 · Aniversário 2 · and 3 more"]
    assert _agenda_view(events, LABELS["pt"]) == [
        "Dia inteiro: Aniversário 0 · Aniversário 1 · Aniversário 2 · e mais 3"]
    # The two caps count separately: a busy day says on each line what it is not showing.
    busy = events + [{"title": f"Consulta {i}", "all_day": False,
                      "start": f"2026-11-18T09:0{i}:00-03:00", "location": None}
                     for i in range(4)]
    # Two appointments fit; the count for the other two rides on the last one that prints.
    assert _agenda_view(busy, LABELS["en"]) == [
        "All day: Aniversário 0 · Aniversário 1 · Aniversário 2 · and 3 more",
        "09:00 Consulta 0",
        "09:01 Consulta 1 · and 2 more",
    ]


def test_long_all_day_names_keep_the_count_the_cover_would_have_ellipsized():
    from dayfold.edition.cover import agenda_line_fits
    from dayfold.edition.i18n import LABELS
    from dayfold.pipeline.generate import _agenda_view

    names = [
        "Reunião extraordinária do conselho municipal de habitação",
        "Aniversário de casamento com jantar na casa da praia",
        "Formatura da turma de engenharia civil da universidade federal",
    ]
    events = [{"title": n, "all_day": True, "start": "2026-11-18", "location": None}
              for n in names]

    line = _agenda_view(events, LABELS["pt"])[0]

    printed = sum(1 for n in names if n in line)
    assert printed < len(names)  # the names did not all fit on the cover's one line
    # The names the cover cannot print are counted, so nothing is silently lost.
    assert line.endswith(f"e mais {len(names) - printed}")
    assert agenda_line_fits(line)  # and the cover prints it whole, count included

    # A single name longer than the whole line keeps its start and does not break the layout.
    huge = [{"title": "Festa " + "muito concorrida " * 20, "all_day": True,
             "start": "2026-11-18", "location": None}]
    line = _agenda_view(huge, LABELS["pt"])[0]
    assert agenda_line_fits(line) and line.endswith("…")


def test_long_appointments_keep_the_count_the_cover_would_have_ellipsized():
    from dayfold.edition.cover import agenda_line_fits
    from dayfold.edition.i18n import LABELS
    from dayfold.pipeline.generate import _agenda_view

    events = [
        {"title": "Consulta de acompanhamento no hospital das clínicas da capital",
         "all_day": False, "start": "2026-11-18T09:00:00-03:00", "location": "Clínica"},
        {"title": "Reunião extraordinária do conselho municipal de habitação e saneamento básico",
         "all_day": False, "start": "2026-11-18T10:00:00-03:00",
         "location": "Sede da prefeitura, sala 12, segundo andar"},
        {"title": "Formatura da turma", "all_day": False,
         "start": "2026-11-18T19:00:00-03:00", "location": None},
    ]

    lines = _agenda_view(events, LABELS["pt"])

    # The first appointment carries no count, so it prints exactly as before.
    assert lines[0] == (
        "09:00 Consulta de acompanhamento no hospital das clínicas da capital · Clínica")
    # The one that carries the count gives up its venue first, never the count.
    assert lines[1].startswith("10:00 Reunião extraordinária do conselho municipal")
    assert lines[1].endswith("e mais 1") and "Sede da prefeitura" not in lines[1]
    assert agenda_line_fits(lines[1])

    # A title that leaves no room for the count even on its own is cut; the count still prints.
    huge = [
        {"title": "Formatura da turma", "all_day": False,
         "start": "2026-11-18T08:00:00-03:00", "location": None},
        {"title": "Reunião extraordinária do conselho municipal de habitação e saneamento "
                  "básico da região metropolitana inteira, com uma pauta muito longa",
         "all_day": False, "start": "2026-11-18T10:00:00-03:00", "location": None},
        {"title": "Jantar", "all_day": False, "start": "2026-11-18T20:00:00-03:00",
         "location": None},
    ]
    line = _agenda_view(huge, LABELS["pt"])[-1]
    assert line.startswith("10:00 Reunião extraordinária")  # the appointment still reads
    assert line.endswith("e mais 1") and "…" in line
    assert agenda_line_fits(line)


def test_a_long_venue_with_a_long_title_drops_the_venue_and_keeps_the_count():
    from dayfold.edition.cover import agenda_line_fits
    from dayfold.edition.i18n import LABELS
    from dayfold.pipeline.generate import _agenda_view

    events = [
        {"title": "Formatura da turma", "all_day": False,
         "start": "2026-11-18T08:00:00-03:00", "location": "Salão nobre"},
        # Long enough that even time + title + count does not fit: the venue goes, then the title.
        {"title": "Reunião extraordinária do conselho municipal de habitação e saneamento "
                  "básico da região metropolitana inteira, com uma pauta muito longa",
         "all_day": False, "start": "2026-11-18T10:00:00-03:00",
         "location": "Sede da prefeitura, sala 12"},
        {"title": "Jantar", "all_day": False, "start": "2026-11-18T20:00:00-03:00",
         "location": None},
    ]

    lines = _agenda_view(events, LABELS["pt"])
    line = lines[-1]

    assert lines[0].endswith("· Salão nobre")  # a venue that fits still prints
    assert "Sede da prefeitura" not in line  # a venue that cannot print whole goes
    assert line.startswith("10:00 Reunião extraordinária")
    assert "…" in line  # the title is the part that gets cut
    assert line.endswith("e mais 1")
    assert agenda_line_fits(line)


def _event(uid: str, start: str, end: str | None = None, *, rrule: str | None = None,
           extra: str = "", summary: str = "Event") -> str:
    lines = ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTART{start}"]
    if end is not None:
        lines.append(f"DTEND{end}")
    if rrule:
        lines.append(f"RRULE:{rrule}")
    lines.append(f"SUMMARY:{summary}")
    if extra:
        lines.append(extra.rstrip("\n"))
    lines.append("END:VEVENT")
    return "\r\n".join(lines) + "\r\n"


def _calendar(*events: str) -> str:
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//dayfold//test//EN\r\n"
            "X-WR-CALNAME:Big\r\n" + "".join(events) + "END:VCALENDAR\r\n")


def _reference(content: bytes, tz: str, day: date) -> tuple[list[dict], str | None]:
    """The unfiltered, unclamped expansion: the behaviour the fast path must preserve."""
    import icalendar

    from dayfold import agenda

    zone = ZoneInfo(tz)
    start = datetime.combine(day, dtime.min, tzinfo=zone)
    calendar = icalendar.Calendar.from_ical(content)
    name = " ".join(str(calendar.get("X-WR-CALNAME") or "").split()) or None
    return agenda.events_between(calendar, start, start + timedelta(days=1), zone), name


def test_old_recurring_rules_match_the_unoptimized_expansion(monkeypatch):
    """Shifting an old DTSTART and pre-filtering must not change what the day prints."""
    from dayfold import agenda

    content = _calendar(
        _event("daily@x", ":20050101T100000Z", ":20050101T110000Z",
               rrule="FREQ=DAILY", summary="Daily"),
        _event("daily-int@x", ":20080101T080000Z", ":20080101T090000Z",
               rrule="FREQ=DAILY;INTERVAL=3", summary="Every third day"),
        _event("weekly@x", ":20150107T140000Z", ":20150107T150000Z",
               rrule="FREQ=WEEKLY;BYDAY=WE", summary="Weekly"),
        _event("weekly2@x", ":20150105T090000Z", ":20150105T100000Z",
               rrule="FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,FR;WKST=SU", summary="Biweekly"),
        _event("monthly@x", ":20150115T090000Z", ":20150115T100000Z",
               rrule="FREQ=MONTHLY;BYMONTHDAY=15", summary="Monthly"),
        _event("yearly@x", ":20101118T120000Z", ":20101118T130000Z",
               rrule="FREQ=YEARLY", summary="Yearly"),
        _event("allday@x", ";VALUE=DATE:20050301", ";VALUE=DATE:20050302",
               rrule="FREQ=DAILY", summary="All day daily"),
        _event("tz@x", ";TZID=America/New_York:20100101T090000",
               ";TZID=America/New_York:20100101T100000",
               rrule="FREQ=WEEKLY;BYDAY=WE", summary="New York weekly"),
        _event("exdate@x", ":20150107T140000Z", ":20150107T150000Z",
               rrule="FREQ=WEEKLY;BYDAY=WE", extra="EXDATE:20261118T140000Z",
               summary="Skipped today"),
        _event("rdate@x", ":20150107T140000Z", ":20150107T150000Z",
               rrule="FREQ=WEEKLY;BYDAY=WE", extra="RDATE:20261118T160000Z",
               summary="Extra today"),
        _event("until@x", ":20050101T100000Z", ":20050101T110000Z",
               rrule="FREQ=DAILY;UNTIL=20261118T235959Z", summary="Until today"),
        _event("count@x", ":20200101T080000Z", ":20200101T090000Z",
               rrule="FREQ=WEEKLY;BYDAY=WE;COUNT=2000", summary="Counted"),
        _event("override@x", ":20150107T140000Z", ":20150107T150000Z",
               rrule="FREQ=WEEKLY;BYDAY=WE", summary="Core"),
        _event("override@x", ":20261118T180000Z", ":20261118T190000Z",
               extra="RECURRENCE-ID:20261118T140000Z", summary="Moved"),
        _event("other-zone@x", ";TZID=Pacific/Kiritimati:20261118T000000",
               ";TZID=Pacific/Kiritimati:20261118T010000", summary="Far east"),
        _event("span@x", ":20261115T120000Z", ":20261120T120000Z", summary="Spanning"),
        _event("far@x", ":20240101T120000Z", ":20240101T130000Z", summary="Old one off"),
    )
    monkeypatch.setattr(agenda.net, "fetch", lambda url, **kw: SimpleNamespace(
        content=content.encode()))

    for tz in (TZ, "America/New_York", "Pacific/Kiritimati"):
        for day in (date(2026, 11, 18), date(2026, 11, 15), date(2026, 10, 25)):
            feed = agenda.read(SECRET, tz, day)
            assert (feed.events, feed.name) == _reference(content.encode(), tz, day), (tz, day)


def test_a_huge_history_is_prefiltered_and_clamped():
    """Old one-offs leave the parse and old rules start near the day, without losing occurrences."""
    from dayfold import agenda

    events = [_event(f"old{i}@x", f":{2000 + i % 20}0101T{8 + i % 10:02d}0000Z",
                     f":{2000 + i % 20}0101T{9 + i % 10:02d}0000Z", summary=f"Old {i}")
              for i in range(600)]
    events += [_event(f"daily{i}@x", ":20050101T100000Z", ":20050101T110000Z",
                      rrule="FREQ=DAILY", summary=f"Daily {i}") for i in range(20)]
    events += [_event(f"weekly{i}@x", ":20150107T140000Z", ":20150107T150000Z",
                      rrule="FREQ=WEEKLY;BYDAY=WE", summary=f"Weekly {i}") for i in range(20)]
    events.append(_event("today@x", ":20261118T120000Z", ":20261118T130000Z", summary="Today"))
    raw = _calendar(*events).encode()
    zone = ZoneInfo(TZ)
    start = datetime.combine(date(2026, 11, 18), dtime.min, tzinfo=zone)

    filtered = agenda._prefilter(raw, start, start + timedelta(days=1))
    assert filtered is not None
    assert filtered.count(b"BEGIN:VEVENT") == 41  # 20 daily + 20 weekly + today's event
    assert len(filtered) < len(raw) // 4

    import icalendar

    calendar = icalendar.Calendar.from_ical(filtered)
    agenda._clamp_recurrences(calendar, start)
    daily = next(e for e in calendar.walk("VEVENT") if e.get("UID") == "daily0@x")
    assert daily.decoded("DTSTART") < start
    assert start - daily.decoded("DTSTART") < timedelta(days=3)
    assert daily.decoded("DTEND") - daily.decoded("DTSTART") == timedelta(hours=1)

    filtered_cal = icalendar.Calendar.from_ical(filtered)
    agenda._clamp_recurrences(filtered_cal, start)
    assert agenda.events_between(filtered_cal, start, start + timedelta(days=1), zone) == (
        _reference(raw, TZ, date(2026, 11, 18))[0])


def test_prefilter_keeps_same_uid_companions_and_odd_events(monkeypatch):
    """Blocks the pre-filter might not understand stay, and same-UID history keeps its meaning."""
    from dayfold import agenda

    content = _calendar(
        # A newer single event with the same UID replaces an old recurring one; its block is
        # outside the day, so dropping it would let the old rule print an instance that is gone.
        _event("same@x", ":20261118T120000Z", ":20261118T130000Z",
               rrule="FREQ=WEEKLY;BYDAY=WE", summary="Old recurring"),
        _event("same@x", ":20100101T090000Z", ":20100101T100000Z", extra="SEQUENCE:5",
               summary="New single"),
        # Google writes UID after RRULE; the companion must still be recognised as the same UID.
        "BEGIN:VEVENT\r\nDTSTART:20261118T120000Z\r\nDTEND:20261118T130000Z\r\n"
        "RRULE:FREQ=WEEKLY;BYDAY=WE\r\nSUMMARY:Old google recurring\r\nUID:same2@x\r\nEND:VEVENT\r\n"
        "BEGIN:VEVENT\r\nDTSTART:20100101T090000Z\r\nDTEND:20100101T100000Z\r\nSEQUENCE:5\r\n"
        "SUMMARY:New google single\r\nUID:same2@x\r\nEND:VEVENT\r\n",
        # folded DTSTART, DURATION instead of DTEND, a far-away zone and a block without DTSTART
        "BEGIN:VEVENT\r\nUID:folded@x\r\nDTSTART;TZID=Asia/Tokyo:20261118T12\r\n 30000\r\n"
        "DTEND;TZID=Asia/Tokyo:20261118T140000\r\nSUMMARY:Folded\r\nEND:VEVENT\r\n",
        _event("duration@x", ":20261118T100000Z", None, extra="DURATION:PT90M", summary="Duration"),
        _event("dump@x", ":20261117T230000Z", ":20261119T010000Z", summary="Multi-day"),
        _event("tomorrow@x", ":20261119T120000Z", ":20261119T130000Z", summary="Tomorrow"),
    )
    monkeypatch.setattr(agenda.net, "fetch", lambda url, **kw: SimpleNamespace(
        content=content.encode()))

    for day in (date(2026, 11, 18), date(2026, 11, 19)):
        feed = agenda.read(SECRET, TZ, day)
        assert (feed.events, feed.name) == _reference(content.encode(), TZ, day), day

    filtered = agenda._prefilter(content.encode(), datetime.combine(date(2026, 11, 18), dtime.min,
                                                               tzinfo=ZoneInfo(TZ)),
                                 datetime.combine(date(2026, 11, 19), dtime.min,
                                                  tzinfo=ZoneInfo(TZ)))
    assert b"New google single" in filtered

    # A block with no DTSTART is kept for the library, so it fails (or parses) as it did before.
    broken = _calendar("BEGIN:VEVENT\r\nUID:nodt@x\r\nSUMMARY:No start\r\nEND:VEVENT\r\n")
    monkeypatch.setattr(agenda.net, "fetch", lambda url, **kw: SimpleNamespace(
        content=broken.encode()))
    with pytest.raises(KeyError):
        _reference(broken.encode(), TZ, date(2026, 11, 18))
    assert agenda.read(SECRET, TZ, date(2026, 11, 18)) is None


def test_a_large_calendar_is_not_cut_off(monkeypatch):
    """Google exports a calendar's whole feed: the cap must not be the old 2 MB."""
    from dayfold import agenda

    seen: dict = {}

    def fake_fetch(url, **kw):
        seen.update(kw)
        return SimpleNamespace(content=ICS.encode())

    monkeypatch.setattr(agenda.net, "fetch", fake_fetch)
    agenda.today(SECRET, TZ, date(2026, 11, 18))

    assert seen["max_bytes"] >= 10 * 1024 * 1024


def _freeze_today(monkeypatch):
    """The dashboard tests the address against the server's today; pin it to the fixture's day."""
    from dayfold.api import admin

    fixed = datetime(2026, 11, 18, 12, tzinfo=ZoneInfo(TZ))
    monkeypatch.setattr(admin.clock, "now", lambda tz=None: fixed)


def test_read_reports_the_feeds_own_calendar_name(monkeypatch):
    from dayfold import agenda

    monkeypatch.setattr(
        agenda.net, "fetch", lambda url, **kw: SimpleNamespace(content=ICS.encode()))
    feed = agenda.read(SECRET, TZ, date(2026, 11, 18))
    assert feed.name == "Personal" and len(feed.events) == 3

    plain = ICS.replace("X-WR-CALNAME:Personal\n", "")
    monkeypatch.setattr(
        agenda.net, "fetch", lambda url, **kw: SimpleNamespace(content=plain.encode()))
    assert agenda.read(SECRET, TZ, date(2026, 11, 18)).name is None


def test_the_reader_address_is_masked_and_a_blank_save_keeps_it(data_dir):
    from dayfold.app import app

    with TestClient(app) as c:
        first = c.get("/api/readers").json()[0]
        assert first["ics_url_set"] is False and "ics_url" not in first
        saved = c.put(f"/api/readers/{first['id']}",
                      json={"name": "Ana", "ics_url": SECRET, "include_agenda": True}).json()
        assert saved["ics_url_set"] is True and SECRET not in str(saved)
        listed = c.get("/api/readers").json()[0]
        assert listed["ics_url_set"] is True and SECRET not in str(listed)
        # a blank save keeps the stored address instead of wiping it
        c.put(f"/api/readers/{first['id']}", json={"name": "Ana", "ics_url": ""})
        assert c.get("/api/readers").json()[0]["ics_url_set"] is True


def test_a_readers_saved_address_can_be_tested_without_saving_anything(data_dir, monkeypatch):
    from dayfold import agenda
    from dayfold.app import app

    monkeypatch.setattr(
        agenda.net, "fetch", lambda url, **kw: SimpleNamespace(content=ICS.encode()))
    _freeze_today(monkeypatch)

    with TestClient(app) as c:
        rid = c.get("/api/readers").json()[0]["id"]
        assert c.post(f"/api/readers/{rid}/test").json() == {
            "ok": False, "events": None, "calendar": None, "reason": "no_address"}
        c.put(f"/api/readers/{rid}",
              json={"name": "Personal", "include_agenda": False, "ics_url": SECRET})

        res = c.post(f"/api/readers/{rid}/test")

        assert res.status_code == 200
        # all-day + two appointments, with the feed's own calendar name and nothing else
        assert res.json() == {"ok": True, "events": 3, "calendar": "Personal"}
        assert SECRET not in res.text
        # read-only, and the agenda stays off: testing an address is not turning it on
        saved = c.get("/api/readers").json()[0]
        assert saved["include_agenda"] is False and saved["name"] == "Personal"


def test_the_address_test_reports_an_unreadable_feed_without_leaking_it(
        data_dir, monkeypatch, caplog):
    from dayfold import agenda, net
    from dayfold.app import app

    def boom(url, **kw):
        raise net.FetchError(f"HTTP 404 at {url}")

    monkeypatch.setattr(agenda.net, "fetch", boom)
    _freeze_today(monkeypatch)

    with TestClient(app) as c:
        rid = c.get("/api/readers").json()[0]["id"]
        c.put(f"/api/readers/{rid}", json={"ics_url": SECRET})
        with caplog.at_level(logging.WARNING):
            res = c.post(f"/api/readers/{rid}/test")

        assert res.json() == {"ok": False, "events": None, "calendar": None,
                              "reason": "unreadable"}
        assert SECRET not in res.text and "secret-address" not in caplog.text


def test_readers_get_their_own_token_and_the_last_one_cannot_be_deleted(data_dir):
    from dayfold.app import app

    with TestClient(app) as c:
        first = c.get("/api/readers").json()[0]
        second = c.post("/api/readers", json={"name": "Bruno"}).json()
        assert second["token"] != first["token"]
        assert c.delete(f"/api/readers/{first['id']}").status_code == 200
        assert [r["name"] for r in c.get("/api/readers").json()] == ["Bruno"]
        assert c.delete(f"/api/readers/{second['id']}").status_code == 409
        rotated = c.post(f"/api/readers/{second['id']}/rotate-token").json()
        assert rotated["token"] != second["token"]


def test_the_old_single_calendar_becomes_the_first_reader(data_dir):
    from sqlalchemy import select

    from dayfold.bootstrap import bootstrap
    from dayfold.db import session_scope
    from dayfold.models import Reader, Setting

    with session_scope() as s:
        for r in s.scalars(select(Reader)):
            s.delete(r)
        s.merge(Setting(key="calendar", value={"enabled": True, "label": "Personal",
                                               "ics_url": SECRET}))
        s.merge(Setting(key="distribution", value={"feed_token": "legacy-token",
                                                   "keep_editions": 30}))
    bootstrap()
    with session_scope() as s:
        r = s.scalar(select(Reader))
        assert (r.name, r.ics_url, r.include_agenda, r.token) == (
            "Personal", SECRET, True, "legacy-token")


def _printed_edition(s, number: int, day: date, readers: list) -> Path:
    """An edition row plus what typeset leaves on disk: img/, each reader's copy, games.json."""
    from dayfold.models import Edition, ReaderEdition
    from dayfold.pipeline.generate import edition_dir

    folder = edition_dir(day, number)
    (folder / "img").mkdir(parents=True)
    (folder / "dayfold.games.json").write_text("{}")
    for r in readers:
        copy = folder / f"r-{r.id}"
        copy.mkdir()
        # One file per reader, so a test can tell whose paper it got.
        (copy / "dayfold.epub").write_bytes(f"paper {r.name}".encode())
        (copy / "cover.png").write_bytes(f"cover {r.name}".encode())
    first = folder / f"r-{readers[0].id}"
    edition = Edition(number=number, edition_date=day, title="Dayfold", status="READY",
                      epub_path=str(first / "dayfold.epub"),
                      cover_path=str(first / "cover.png"),
                      games_path=str(folder / "dayfold.games.json"))
    s.add(edition)
    s.flush()
    for r in readers:
        copy = folder / f"r-{r.id}"
        s.add(ReaderEdition(edition_id=edition.id, reader_id=r.id,
                            epub_path=str(copy / "dayfold.epub"),
                            cover_path=str(copy / "cover.png")))
    s.flush()
    return folder


def test_pruning_an_edition_removes_every_readers_folder(data_dir):
    from sqlalchemy import select

    from dayfold.db import session_scope
    from dayfold.models import Edition, Reader
    from dayfold.pipeline.generate import _prune
    from dayfold.settings import set_section

    with session_scope() as s:
        set_section(s, "distribution", {"keep_editions": 1})
        s.add(Reader(name="Bruno", position=1))
        s.flush()
        readers = list(s.scalars(select(Reader).order_by(Reader.id)))
        pruned = _printed_edition(s, 1, date(2026, 11, 17), readers)
        kept = _printed_edition(s, 2, date(2026, 11, 18), readers)

    assert pruned.exists() and kept.exists()
    _prune()

    # Pruning takes the edition's whole directory: one leftover reader folder per pruned day
    # would grow on disk forever, with the images and games file of a paper already archived.
    assert not pruned.exists()
    assert all((kept / f"r-{r.id}" / "dayfold.epub").exists() for r in readers)
    with session_scope() as s:
        row = s.scalar(select(Edition).where(Edition.number == 1))
        assert (row.status, row.epub_path) == ("ARCHIVED", None)


def test_deleting_an_edition_removes_every_readers_folder(data_dir):
    from sqlalchemy import select

    from dayfold.app import app
    from dayfold.db import session_scope
    from dayfold.models import Edition, Reader

    with session_scope() as s:
        s.add(Reader(name="Bruno", position=1))
        s.flush()
        readers = list(s.scalars(select(Reader).order_by(Reader.id)))
        folder = _printed_edition(s, 1, date(2026, 11, 18), readers)
        eid = s.scalar(select(Edition.id))
    assert folder.exists()

    with TestClient(app) as c:
        assert c.delete(f"/api/editions/{eid}").status_code == 200

    # Deleting an edition deletes the paper, not just the first reader's copy of it.
    assert not folder.exists()


def test_each_reader_gets_their_own_front_page_cover_and_feed(data_dir, monkeypatch):
    """One edition, one set of stories, and a paper per reader: their agenda, cover and EPUB."""
    from edition_helpers import add_article, capture_cover
    from sqlalchemy import select

    from dayfold.app import app
    from dayfold.db import session_scope
    from dayfold.models import Edition, GenerationJob, Reader
    from dayfold.pipeline import generate as gen
    from dayfold.pipeline.generate import kindle_epub_path
    from dayfold.settings import set_section

    monkeypatch.setattr(gen, "collect_all", lambda log: None)
    covers = capture_cover(monkeypatch)
    agendas = {
        "ana": [{"title": "Feriado municipal", "all_day": True, "start": "2026-11-18",
                 "location": None}],
        "bruno": [{"title": "Consulta médica", "all_day": False,
                   "start": "2026-11-18T09:00:00-03:00", "location": "Clínica"}],
    }
    with session_scope() as s:
        set_section(s, "newspaper", {"include_charge": False, "include_images": False,
                                     "include_games": False, "language": "en"})
        set_section(s, "weather", {"enabled": False})
        set_section(s, "almanac", {"enabled": False})
        # The reader bootstrap creates is the first person; Bruno joins the household.
        ana = s.scalar(select(Reader))
        ana.name, ana.ics_url, ana.include_agenda = "Ana", "https://calendar.example/ana.ics", True
        bruno = Reader(name="Bruno", ics_url="https://calendar.example/bruno.ics", position=1)
        s.add(bruno)
        s.flush()
        ids = {"ana": ana.id, "bruno": bruno.id}
        tokens = {"ana": ana.token, "bruno": bruno.token}
        add_article(s, "nasa", "Telescope maps the edge of the solar system")
        job = GenerationJob()
        s.add(job)
        s.flush()
        job_id = job.id

    monkeypatch.setattr(
        gen.agenda, "today", lambda url, tz, day: agendas["ana" if "ana" in url else "bruno"])
    gen.run_generation_job(job_id)

    agendas_on_covers = {c.agenda_label: c.agenda for c in covers if c.agenda}
    assert agendas_on_covers == {
        "Today's agenda · Ana": ["All day: Feriado municipal"],
        "Today's agenda · Bruno": ["09:00 Consulta médica · Clínica"],
    }
    with session_scope() as s:
        edition = s.scalar(select(Edition))
        copies = {c.reader_id: c for c in edition.copies}
        assert set(copies) == set(ids.values())
        books: dict[int, str] = {}
        for rid in ids.values():
            epub = Path(copies[rid].epub_path)
            assert epub.exists() and epub.parent.name == f"r-{rid}"
            assert kindle_epub_path(epub, True).exists()
            with zipfile.ZipFile(kindle_epub_path(epub, True)) as z:
                books[rid] = z.read("EPUB/content.opf").decode()
        # The library says whose paper each one is, and keeps the two documents apart.
        titles = {rid: re.search(r"<dc:title[^>]*>(.*?)</dc:title>", opf, re.S).group(1)
                  for rid, opf in books.items()}
        stored_ids = {rid: re.search(r"<dc:identifier[^>]*>(.*?)</dc:identifier>", opf, re.S).group(1)
                      for rid, opf in books.items()}
        assert "Ana" in titles[ids["ana"]] and "Bruno" in titles[ids["bruno"]]
        assert len(set(titles.values())) == 2
        assert len(set(stored_ids.values())) == 2
        # the edition's own paths stay the first reader's paper
        first = ids["ana"] if ids["ana"] < ids["bruno"] else ids["bruno"]
        assert edition.epub_path == copies[first].epub_path

    # The snapshot prints again after a re-typeset, in the paper's current language.
    with session_scope() as s:
        set_section(s, "newspaper", {"language": "pt"})
        edition_id = s.scalar(select(Edition.id))
    gen.retypeset(edition_id)
    assert {c.agenda_label: c.agenda for c in covers[-2:] if c.agenda} == {
        "Hoje na agenda · Ana": ["Dia inteiro: Feriado municipal"],
        "Hoje na agenda · Bruno": ["09:00 Consulta médica · Clínica"],
    }

    # Someone who joins after the paper was printed gets nothing, not another person's front page.
    with session_scope() as s:
        carla = Reader(name="Carla", position=2)
        s.add(carla)
        s.flush()
        late_token = carla.token

    with TestClient(app) as c:
        assert c.get(f"/feed/latest.epub?token={late_token}").status_code == 404
        papers = {k: c.get(f"/feed/latest.epub?token={t}").content for k, t in tokens.items()}
        covers_by_reader = {k: c.get(f"/feed/latest.cover.png?token={t}").content
                            for k, t in tokens.items()}
        assert all(papers.values()) and papers["ana"] != papers["bruno"]
        assert covers_by_reader["ana"] != covers_by_reader["bruno"]
        assert c.get("/feed/latest.epub?token=nope").status_code == 401


def test_readers_who_share_a_name_get_different_epub_titles():
    """Two Anas would otherwise arrive in the library as books with the same title."""
    from dayfold.pipeline.generate import _reader_labels

    assert _reader_labels([(1, "Ana", None)]) == {1: "Ana"}
    # As with the file names, both same-named readers carry their id so neither title repeats.
    assert _reader_labels([(1, "Ana", None), (2, "ana", None), (3, "  ", None)]) == {
        1: "Ana~1", 2: "ana~2", 3: "3"}


def test_the_cover_preview_prints_the_chosen_readers_agenda(data_dir, monkeypatch):
    """The preview's front page belongs to the person chosen, not to the first reader.

    It reads the agenda stored in that reader's copy of the last printed edition, so the
    dashboard never fetches a calendar to draw a preview.
    """
    from sqlalchemy import select

    from dayfold.app import app
    from dayfold.db import session_scope
    from dayfold.edition import cover as cover_mod
    from dayfold.models import Reader, ReaderEdition
    from dayfold.settings import set_section

    agendas = {
        "Ana": [{"title": "Feriado municipal", "all_day": True, "start": "2026-11-18",
                 "location": None}],
        "Bruno": [{"title": "Consulta médica", "all_day": False,
                   "start": "2026-11-18T09:00:00-03:00", "location": "Clínica"}],
    }
    with session_scope() as s:
        set_section(s, "newspaper", {"language": "en"})
        ana = s.scalar(select(Reader))
        ana.name = "Ana"
        bruno = Reader(name="Bruno", position=1)
        s.add(bruno)
        s.flush()
        _printed_edition(s, 1, date(2026, 11, 18), [ana, bruno])
        for copy in s.scalars(select(ReaderEdition)):
            copy.agenda = agendas[s.get(Reader, copy.reader_id).name]
        ids = {"Ana": ana.id, "Bruno": bruno.id}

    drawn: list = []

    def draw(data, dest, *_):
        drawn.append(data)
        dest.write_bytes(b"png")
        return dest

    monkeypatch.setattr(cover_mod, "render_cover", draw)

    with TestClient(app) as c:
        def preview(who: str | None = None):
            query = f"?reader_id={ids[who]}" if who else ""
            assert c.post(f"/api/preview/cover{query}", json={}).status_code == 200
            return drawn[-1]

        bruno_page = preview("Bruno")
        assert bruno_page.agenda == ["09:00 Consulta médica · Clínica"]
        assert bruno_page.agenda_label == "Today's agenda · Bruno"

        ana_page = preview("Ana")
        assert ana_page.agenda == ["All day: Feriado municipal"]
        assert ana_page.agenda_label == "Today's agenda · Ana"

        # No choice keeps the first reader's page, the same paper the edition's own paths hold.
        assert preview().agenda_label == "Today's agenda · Ana"


def test_a_reader_who_joined_after_an_edition_was_printed_gets_no_copy_of_it(data_dir):
    """The dashboard downloads whichever reader is chosen; one who was not there has no paper.

    Handing over the first reader's copy would put someone else's front page on the screen, so
    the answer is a missing file, not a silent fallback.
    """
    from sqlalchemy import select

    from dayfold.app import app
    from dayfold.db import session_scope
    from dayfold.models import Edition, Reader

    with session_scope() as s:
        ana = s.scalar(select(Reader))
        ana.name = "Ana"
        bruno = Reader(name="Bruno", position=1)
        s.add(bruno)
        s.flush()
        readers = [ana, bruno]
        _printed_edition(s, 1, date(2026, 11, 18), readers)
        eid = s.scalar(select(Edition.id))
        tokens = {"Ana": ana.token, "Bruno": bruno.token}

    with session_scope() as s:
        carla = Reader(name="Carla", position=2)
        s.add(carla)
        s.flush()
        late, late_token = carla.id, carla.token

    with TestClient(app) as c:
        def paper(rid: int):
            return c.get(f"/api/editions/{eid}/edition.epub?reader_id={rid}")

        # The chosen reader gets their own paper, and no choice keeps the edition's own copy.
        assert paper(ana.id).content == b"paper Ana"
        assert paper(bruno.id).content == b"paper Bruno"
        assert c.get(f"/api/editions/{eid}/edition.epub").content == b"paper Ana"
        assert c.get(f"/api/editions/{eid}/cover.png?reader_id={bruno.id}").content == (
            b"cover Bruno")
        # Each download is saved under the reader's name, or the second one overwrites the first.
        anas = paper(ana.id).headers["content-disposition"]
        brunos = paper(bruno.id).headers["content-disposition"]
        assert anas != brunos and "Ana" in anas and "Bruno" in brunos

        # The device's feed does the same, in the file names and in the name the plugin saves.
        feed = {who: c.get(f"/feed/latest.epub?token={tok}").headers["content-disposition"]
                for who, tok in tokens.items()}
        assert feed["Ana"] != feed["Bruno"]
        assert "Ana" in feed["Ana"] and "Bruno" in feed["Bruno"]
        meta = {who: c.get(f"/feed/latest.json?token={tok}").json()
                for who, tok in tokens.items()}
        assert meta["Ana"]["epub_name"].endswith("-Ana.epub")
        assert meta["Bruno"]["epub_name"].endswith("-Bruno.epub")
        # The puzzles are saved under the paper's own name, next to it: the device removes them
        # together, and a name without the reader would leave them behind after every prune.
        assert meta["Ana"]["games_name"] == meta["Ana"]["epub_name"].replace(
            ".epub", ".games.json")
        assert meta["Bruno"]["games_name"] == meta["Bruno"]["epub_name"].replace(
            ".epub", ".games.json")
        # OPDS hands out this same per-edition endpoint, so its downloads are told apart too.
        opds = {who: c.get(f"/feed/editions/{eid}.epub?token={tok}").headers["content-disposition"]
                for who, tok in tokens.items()}
        assert opds["Ana"] != opds["Bruno"]

        # She joined after it was printed: this edition has no paper of hers, and nobody else's.
        assert paper(late).status_code == 404
        assert c.get(f"/api/editions/{eid}/cover.png?reader_id={late}").status_code == 404
        assert c.get(f"/feed/editions/{eid}.epub?token={late_token}").status_code == 404
        # An unknown reader is an error, never a silent fallback to the first one.
        assert paper(9999).status_code == 404
        assert c.post("/api/preview/cover?reader_id=9999", json={}).status_code == 404
        # The preview still composes for her: her next paper has no stored agenda yet.
        assert c.post(f"/api/preview/cover?reader_id={late}", json={}).status_code == 200


def test_a_papers_file_name_says_whose_copy_it_is(data_dir):
    """One edition name for every reader, so the download is named after the person."""
    from dayfold.api.editions import paper_filename
    from dayfold.db import session_scope
    from dayfold.models import Reader

    epub = "/editions/2026-11-18-0001/r-2/dayfold-2026-11-18-0001.epub"

    with session_scope() as s:
        ana = Reader(name="Ana")
        s.add(ana)
        s.flush()
        assert paper_filename(s, epub, ana) == "dayfold-2026-11-18-0001-Ana.epub"
        # The Kindle variant keeps its whole extension chain at the end.
        assert paper_filename(s, epub[:-5] + ".kindle.epub", ana) == (
            "dayfold-2026-11-18-0001-Ana.kindle.epub")
        # Nothing chosen keeps the file's own name, and no name can carry a path separator.
        assert paper_filename(s, epub, None) == "dayfold-2026-11-18-0001.epub"
        spaced, unnamed = Reader(name=" Ana Maria/Lima "), Reader(name="  !  ")
        s.add_all([spaced, unnamed])
        s.flush()
        assert paper_filename(s, epub, spaced) == "dayfold-2026-11-18-0001-Ana-Maria-Lima.epub"
        # An unnamed reader is still told apart from the others.
        assert paper_filename(s, epub, unnamed) == f"dayfold-2026-11-18-0001-{unnamed.id}.epub"
        # The puzzles take the paper's name too, so the device keeps and prunes them together.
        assert paper_filename(s, epub[:-5] + ".games.json", ana) == (
            "dayfold-2026-11-18-0001-Ana.games.json")


def test_readers_who_share_a_name_get_their_own_files(data_dir):
    """Two people called Ana would otherwise save over each other's paper on one device."""
    from dayfold.api.editions import paper_filename
    from dayfold.db import session_scope
    from dayfold.models import Reader

    epub = "/editions/2026-11-18-0001/r-1/dayfold-2026-11-18-0001.epub"

    with session_scope() as s:
        ana, other_ana = Reader(name="Ana"), Reader(name="Ana", position=1)
        # A Kindle's filesystem ignores case, so "Ana" and "ana" are the same file too.
        lower = Reader(name="ana", position=2)
        s.add_all([ana, other_ana, lower])
        s.flush()
        names = {paper_filename(s, epub, r) for r in (ana, other_ana, lower)}
        assert len(names) == 3, names
        # Both carry their own id, after a "~" no sanitized name can contain.
        assert paper_filename(s, epub, ana) == f"dayfold-2026-11-18-0001-Ana~{ana.id}.epub"
        assert paper_filename(s, epub, other_ana) == (
            f"dayfold-2026-11-18-0001-Ana~{other_ana.id}.epub")
        assert paper_filename(s, epub, lower) == f"dayfold-2026-11-18-0001-ana~{lower.id}.epub"
        # The puzzles follow the paper, as the Kindle agent's prune assumes.
        assert paper_filename(s, epub[:-5] + ".games.json", other_ana) == (
            f"dayfold-2026-11-18-0001-Ana~{other_ana.id}.games.json")
