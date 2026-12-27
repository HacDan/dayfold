"""Best-effort network calls in generation: concurrent, deadline-bounded, same fallbacks."""

from __future__ import annotations

import threading
import time
from datetime import date

from edition_helpers import generate


def _readers(n: int = 2) -> list[tuple[int, str, str]]:
    return [(i, f"Reader {i}", f"https://calendar.example/{i}.ics") for i in range(1, n + 1)]


def test_external_calls_run_together_not_one_after_another(monkeypatch):
    """Weather, almanac and every reader's agenda must overlap (a barrier all must reach)."""
    from dayfold.pipeline import generate as gen
    from dayfold.settings import AlmanacSettings, WeatherSettings

    readers = _readers(2)
    barrier = threading.Barrier(4)  # weather + almanac + 2 agendas

    def wait_at_barrier(value):
        barrier.wait(timeout=2)
        return value

    monkeypatch.setattr(gen.weather, "today", lambda cfg: wait_at_barrier({"place": "Nowhere"}))
    monkeypatch.setattr(gen.almanac, "today",
                        lambda day, cfg: wait_at_barrier({"moon": {"phase": 4, "illuminated": 100}}))
    monkeypatch.setattr(gen.agenda, "today",
                        lambda url, tz, day: wait_at_barrier([{"title": url[-5:]}]))

    day = date(2026, 11, 18)
    forecast, daybook, agendas = gen.gather_external(
        WeatherSettings(enabled=True, place="Nowhere", latitude=1.0, longitude=2.0),
        AlmanacSettings(enabled=True, on_this_day=True), day, readers, "America/Sao_Paulo")

    assert forecast == {"place": "Nowhere"}
    assert daybook == {"moon": {"phase": 4, "illuminated": 100}}
    assert agendas == {1: [{"title": "1.ics"}], 2: [{"title": "2.ics"}]}


def test_a_stalled_service_returns_the_fallbacks_at_the_deadline(monkeypatch):
    from dayfold.pipeline import generate as gen
    from dayfold.settings import AlmanacSettings, WeatherSettings

    monkeypatch.setattr(gen, "EXTERNAL_DEADLINE_S", 0.05)
    release = threading.Event()

    def stalled(value):
        release.wait(timeout=3)
        return value

    monkeypatch.setattr(gen.weather, "today", lambda cfg: stalled({"place": "Nowhere"}))
    monkeypatch.setattr(gen.almanac, "today", lambda day, cfg: stalled({"moon": None}))
    monkeypatch.setattr(gen.agenda, "today", lambda url, tz, day: stalled([{"title": "x"}]))
    day = date(2026, 11, 18)
    try:
        started = time.perf_counter()
        forecast, daybook, agendas = gen.gather_external(
            WeatherSettings(enabled=True, place="Nowhere", latitude=1.0, longitude=2.0),
            AlmanacSettings(enabled=True, on_this_day=True), day, _readers(1),
            "America/Sao_Paulo")
        elapsed = time.perf_counter() - started
    finally:
        release.set()

    # The calls are still waiting on a 20 s socket timeout in real life; the paper moves on.
    assert elapsed < 0.8
    assert forecast is None
    assert daybook == {"moon": gen.almanac.moon(day)}  # arithmetic, so the moon still prints
    assert agendas == {1: None}  # unreadable feed, same as before


def test_disabled_blocks_and_calendarless_readers_do_not_call_out(monkeypatch):
    from dayfold.pipeline import generate as gen
    from dayfold.settings import AlmanacSettings, WeatherSettings

    def never(*a, **kw):
        raise AssertionError("must not be called")

    monkeypatch.setattr(gen.weather, "today", never)
    monkeypatch.setattr(gen.almanac, "today", never)
    monkeypatch.setattr(gen.agenda, "today", never)

    forecast, daybook, agendas = gen.gather_external(
        WeatherSettings(enabled=False), AlmanacSettings(enabled=False), date(2026, 11, 18),
        [(1, "Ana", "")], "America/Sao_Paulo")

    assert forecast is None and daybook is None and agendas == {1: []}


def test_a_timed_out_generation_keeps_going_and_logs_the_usual_lines(data_dir, monkeypatch):
    """The full job still prints a paper when the weather, almanac and agenda services stall."""
    from sqlalchemy import select

    from dayfold.db import session_scope
    from dayfold.models import Edition, GenerationJob, Reader, ReaderEdition
    from dayfold.pipeline import generate as gen
    from dayfold.settings import set_section

    release = threading.Event()

    def stalled(*a, **kw):
        release.wait(timeout=3)
        return None

    monkeypatch.setattr(gen, "EXTERNAL_DEADLINE_S", 0.05)
    monkeypatch.setattr(gen.weather, "today", stalled)
    monkeypatch.setattr(gen.almanac, "today", stalled)
    monkeypatch.setattr(gen.agenda, "today", stalled)
    monkeypatch.setattr(gen, "collect_all", lambda log: None)
    with session_scope() as s:
        set_section(s, "newspaper", {"include_charge": False, "include_images": False,
                                     "include_games": False, "language": "en"})
        set_section(s, "weather", {"enabled": True, "place": "Nowhere",
                                   "latitude": 1.0, "longitude": 2.0})
        set_section(s, "almanac", {"enabled": True, "on_this_day": True})
        reader = s.scalar(select(Reader))
        reader.ics_url = "https://calendar.example/secret.ics"
        reader.include_agenda = True
    try:
        # The edition helper adds one story and runs the real generation job.
        generate(monkeypatch, [("nasa", "Telescope maps the edge of the solar system")])
        day = gen.today_in_tz()
        with session_scope() as s:
            edition = s.scalar(select(Edition).order_by(Edition.id.desc()).limit(1))
            job = s.scalar(select(GenerationJob).order_by(GenerationJob.id.desc()).limit(1))
            copy = s.scalar(select(ReaderEdition).where(ReaderEdition.edition_id == edition.id))
            assert edition.weather is None
            assert edition.almanac == {"moon": gen.almanac.moon(day)}
            assert copy.agenda is None
            text = "\n".join(job.log)
            assert any(s in text for s in ("Weather forecast unavailable",
                                           "Previsão do tempo indisponível"))
            assert any(s in text for s in ("Agenda unavailable", "Agenda indisponível"))
            assert "secret.ics" not in text
    finally:
        release.set()
