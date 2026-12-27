"""Edition generation: collect, curate, games, cartoon, cover, EPUB."""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
from collections import Counter
from dataclasses import replace
from datetime import date
from pathlib import Path

from sqlalchemy import func, select

from .. import agenda, almanac, clock, weather
from ..config import config
from ..db import session_scope
from ..edition.cover import CoverData, agenda_line_fits, cover_masthead_scale, render_cover
from ..edition.epub import EditionDoc, build_epub
from ..edition.i18n import (
    LABELS,
    generated_stamp,
    localized_tagline,
    long_date,
    roman,
    section_name,
    short_date,
)
from ..edition.images import prepare_photo
from ..edition.length import cap as cap_length
from ..edition.length import resolve as resolve_limits
from ..games.generators import GENERATORS, seeded
from ..i18n import tr
from ..models import (
    Article,
    ChargeAsset,
    Edition,
    EditionArticle,
    EditionStatus,
    Game,
    GameInstance,
    GenerationJob,
    JobStatus,
    Provider,
    Reader,
    ReaderEdition,
    Topic,
    UsageMode,
    utcnow,
)
from ..settings import get_section
from ..sources.base import strip_author
from .collect import collect_all
from .curate import curate

log = logging.getLogger("dayfold.generate")

GAME_TITLES = {
    "pt": {"sudoku": "Sudoku", "wordle": "Palavra do Dia", "wordsearch": "Caça-palavras",
           "crossword": "Palavras Cruzadas"},
    "en": {"sudoku": "Sudoku", "wordle": "Word of the Day", "wordsearch": "Word Search", "crossword": "Crossword"},
}


class JobLog:
    def __init__(self, job_id: int):
        self.job_id = job_id
        self.tz = clock.zone()  # read once: one job, one zone

    def __call__(self, msg: str) -> None:
        stamp = clock.now(self.tz).strftime("%H:%M:%S")
        with session_scope() as s:
            job = s.get(GenerationJob, self.job_id)
            job.log = [*job.log, f"[{stamp}] {msg}"]

    def step(self, name: str, progress: float) -> None:
        with session_scope() as s:
            job = s.get(GenerationJob, self.job_id)
            job.step = name
            job.progress = progress


def _paragraphs(body: str | None) -> list[str]:
    return [p.strip() for p in (body or "").split("\n\n") if p.strip()]


def _short_url(url: str) -> str:
    u = url.split("://", 1)[-1]
    return u if len(u) <= 70 else u[:67] + "…"


def _comic_headline(title: str, strip: str | None) -> str:
    """What is left of a strip's title once its name and author are gone.

    Comic feeds title each day "Family Circus by Bil Keane for Sun, 15 Nov 2026"; the page already
    names the strip in its kicker, so the headline prints the day instead of repeating it."""
    rest = title.strip()
    if strip and rest.casefold().startswith(strip.casefold()):
        rest = rest[len(strip):].lstrip(" ,:;-–—")
    rest = re.sub(r"^(?:by|por)\s+\S.*?\s+(?=(?:for|on|em|de|para)\b)", "", rest, flags=re.IGNORECASE)
    rest = re.sub(r"^(?:for|on|em|de|para)\s+", "", rest, flags=re.IGNORECASE)
    return rest.strip() or title


def _article_view(a: Article, section_name: str, lang: str, tz: str | None = None) -> dict:
    # Publication times are stored in UTC; the paper prints them in the operator's zone, the
    # same one the schedule runs on.
    when = clock.in_zone(a.published_at or a.collected_at, tz)
    author = strip_author(a.author)
    if author and author.strip().lower() in a.provider.name.lower():
        author = None  # "Por Agência Senado | Fonte: Agência Senado" says the same thing twice
    title = a.title
    if a.usage_mode == UsageMode.IMAGE_ONLY:
        title = _comic_headline(a.title, a.provider.feed_title or a.provider.name)
    return {
        "id": a.id, "title": title, "title_full": a.title,
        "subtitle": a.subtitle, "author": author,
        "date_label": short_date(when.date(), lang) + when.strftime(" · %H:%M"),
        "provider": a.provider.name, "feed_title": a.provider.feed_title,
        "url": a.url, "url_short": _short_url(a.url),
        "paragraphs": _paragraphs(a.body), "excerpt": a.excerpt, "section_name": section_name,
        "image_url": a.image_url, "language": a.language,
        "image_only": a.usage_mode == UsageMode.IMAGE_ONLY,
    }


def today_in_tz() -> date:
    return clock.now().date()


def discard_failed_attempt(job_id: int) -> None:
    """Remove what a failed attempt left: the edition row and its directory.

    The edition is created before typesetting, so a failure past that point leaves a FAILED paper
    for the day. A retry starts from nothing instead of printing a second one next to it. Anything
    past BUILDING (READY, or ARCHIVED once it was pruned) is a real paper and stays.
    """
    with session_scope() as s:
        job = s.get(GenerationJob, job_id)
        edition = s.get(Edition, job.edition_id) if job and job.edition_id else None
        if edition is None or edition.status not in (EditionStatus.BUILDING, EditionStatus.FAILED):
            return
        out_dir = edition_dir(edition.edition_date, edition.number)
        shared = s.scalar(select(Edition.id).where(
            Edition.edition_date == edition.edition_date, Edition.number == edition.number,
            Edition.id != edition.id).limit(1))
        job.edition_id = None
        s.delete(edition)
    if not shared:  # a phantom from before this fix can share its directory with the paper after it
        shutil.rmtree(out_dir, ignore_errors=True)


def _failed(job_id: int, edition_id: int | None, exc: Exception) -> None:
    """Record the failure. Only an edition still being built is marked failed: once typeset it is
    a printed paper, and a second attempt must not discard it."""
    with session_scope() as s:
        job = s.get(GenerationJob, job_id)
        job.status = JobStatus.FAILED
        job.error = f"{type(exc).__name__}: {exc}"
        job.finished_at = utcnow()
        edition = s.get(Edition, edition_id) if edition_id else None
        if edition and edition.status == EditionStatus.BUILDING:
            edition.status = EditionStatus.FAILED


def _run_external(tasks: dict, deadline_s: float) -> tuple[dict, dict]:
    """Run best-effort network calls at once, waiting no longer than ``deadline_s`` in total.

    Daemon threads keep a stuck request (20 s httpx timeout) from holding the job or a CLI exit:
    whatever has not finished at the deadline is treated as unavailable, like a failed service.
    """
    results: dict = {}
    errors: dict = {}
    lock = threading.Lock()

    def run(key, call):
        try:
            value = call()
        except Exception as exc:  # noqa: BLE001  best-effort calls must not fail the edition
            with lock:
                errors[key] = exc
        else:
            with lock:
                results[key] = value

    threads = [threading.Thread(target=run, args=(key, call), name=f"dayfold-ext-{key}",
                                daemon=True) for key, call in tasks.items()]
    for thread in threads:
        thread.start()
    end = time.monotonic() + deadline_s
    for thread in threads:
        thread.join(max(0.0, end - time.monotonic()))
    with lock:
        return dict(results), dict(errors)


EXTERNAL_DEADLINE_S = 8.0  # weather, almanac and the agendas are niceties, not reasons to wait


def gather_external(weather_cfg, almanac_cfg, ed_date: date, readers: list, tz: str):
    """Weather, almanac and each reader's agenda, fetched together under one short deadline.

    Each call used to wait for the previous one and for its own 20 s timeout: a stalled service
    could hold the paper for ~140 s before typesetting. They all already degrade to None/[] when
    unavailable; after the deadline the same fallbacks apply (the almanac keeps its moon, which
    is arithmetic). Log lines and snapshot contents are unchanged when the services answer.
    """
    tasks: dict = {}
    if weather_cfg.enabled:
        tasks["weather"] = lambda: weather.today(weather_cfg)
    if almanac_cfg.enabled:
        tasks["almanac"] = lambda: almanac.today(ed_date, almanac_cfg)
    for rid, _, url in readers:
        if url:
            tasks[f"agenda:{rid}"] = lambda u=url: agenda.today(u, tz, ed_date)
    results, errors = _run_external(tasks, EXTERNAL_DEADLINE_S)
    for key, exc in errors.items():
        # The calendars' addresses are secrets: only the call name and error type are logged.
        log.warning("external call %s unavailable (%s)", key, type(exc).__name__)
    forecast = results["weather"] if "weather" in results else None
    if "almanac" in results:
        daybook = results["almanac"]
    elif almanac_cfg.enabled:
        daybook = {"moon": almanac.moon(ed_date)}
    else:
        daybook = None
    agendas: dict = {}
    for rid, _, url in readers:
        if not url:
            agendas[rid] = []
        else:
            agendas[rid] = results.get(f"agenda:{rid}") if f"agenda:{rid}" in results else None
    return forecast, daybook, agendas


def run_generation_job(job_id: int) -> None:
    log = JobLog(job_id)
    discard_failed_attempt(job_id)
    with session_scope() as s:
        job = s.get(GenerationJob, job_id)
        job.status = JobStatus.RUNNING
        job.started_at = utcnow()
    edition_id: int | None = None
    try:
        log.step("collect", 0.05)
        collect_all(log)

        log.step("curate", 0.4)
        with session_scope() as s:
            news = get_section(s, "newspaper")
            cur = get_section(s, "curation")
            charge_cfg = get_section(s, "charge")
            weather_cfg = get_section(s, "weather")
            almanac_cfg = get_section(s, "almanac")
            schedule_tz = get_section(s, "schedule").timezone
            # One paper per person: the same stories, each with the reader's own front page.
            readers = [(r.id, r.name, r.ics_url if r.include_agenda else "") for r in
                       s.scalars(select(Reader).order_by(Reader.position, Reader.id))]
            picks, curated_by = curate(s, news, cur, log)
            if not picks:
                raise RuntimeError(tr("nenhuma matéria disponível para a edição (verifique provedores e filtros)",
                                      "no story is available for the edition (check providers and filters)"))
            ed_date = today_in_tz()
            published = Edition.status.in_([EditionStatus.READY, "ARCHIVED"])
            number = (s.scalar(select(func.count(Edition.id)).where(published)) or 0) + 1
        # The forecast, almanac and agendas are best-effort network calls: made with no write
        # transaction open, all at once, and printed without what does not answer in time.
        forecast, daybook, agendas = gather_external(weather_cfg, almanac_cfg, ed_date, readers,
                                                     schedule_tz)
        with session_scope() as s:
            edition = Edition(number=number, edition_date=ed_date, title=news.title,
                              status=EditionStatus.BUILDING, curated_by=curated_by, job_id=job_id,
                              weather=forecast, almanac=daybook)
            s.add(edition)
            s.flush()
            edition_id = edition.id
            for rid, _, _ in readers:
                s.add(ReaderEdition(edition_id=edition.id, reader_id=rid, agenda=agendas[rid] or None))
            for i, p in enumerate(picks):
                s.add(EditionArticle(edition_id=edition.id, article_id=p.article_id, section=p.section,
                                     position=i, priority=p.priority, is_headline=p.is_headline,
                                     score=p.score))
            job = s.get(GenerationJob, job_id)
            job.edition_id = edition.id
        out_dir = edition_dir(ed_date, number)
        if out_dir.exists():
            shutil.rmtree(out_dir)
        (out_dir / "img").mkdir(parents=True)
        log(tr(f"Edição nº {number} com {len(picks)} matérias ({'IA' if curated_by == 'ai' else 'regras'}).",
               f"Edition No. {number} with {len(picks)} stories ({'AI' if curated_by == 'ai' else 'rules'})."))
        if forecast:
            log(tr(f"Tempo em {forecast['place']}: {forecast['t_min']}–{forecast['t_max']}{forecast['unit']}.",
                   f"Weather in {forecast['place']}: {forecast['t_min']}–{forecast['t_max']}"
                   f"{forecast['unit']}."))
        elif weather_cfg.enabled:
            log(tr("Previsão do tempo indisponível para a edição.",
                   "Weather forecast unavailable for this edition."))
        for rid, reader_name, _ in readers:
            events = agendas[rid]
            who = f" ({reader_name})" if reader_name.strip() else ""
            if events:
                log(tr(f"Agenda de hoje{who}: {len(events)} evento(s).",
                       f"Today's agenda{who}: {len(events)} event(s)."))
            elif events is None:  # only a configured but unreadable feed gets here
                log(tr(f"Agenda indisponível para a edição{who}.",
                       f"Agenda unavailable for this edition{who}."))
        lang = news.language
        with session_scope() as s:
            rows = [(a.title, a.language) for a in s.scalars(
                select(Article).join(EditionArticle, EditionArticle.article_id == Article.id)
                .where(EditionArticle.edition_id == edition_id).order_by(EditionArticle.position))]
        headlines_text = [t for t, _ in rows]
        same_lang_titles = [t for t, lg in rows if (lg or lang) == lang]

        # ------------------------------------------------------------- games
        if news.include_games:
            log.step("games", 0.55)
            n_games = 0
            with session_scope() as s:
                enabled = list(s.scalars(select(Game).where(Game.enabled.is_(True)).order_by(Game.position)))
                configs = todays_games(enabled, news.games_per_edition, ed_date)
                if configs:
                    log(tr("Jogos do dia (rodízio): ", "Puzzles of the day (rotation): ")
                        + ", ".join(GAME_TITLES[lang].get(g.kind, g.name) for g in configs) + ".")
                for g in configs:
                    cfg = dict(g.config)
                    count = int(cfg.get("count", 1)) if g.kind == "sudoku" else 1
                    for n in range(max(1, min(count, 4))):
                        rng = seeded(ed_date.isoformat(), g.kind, n)
                        puzzle, solution = make_game(g.kind, cfg, rng, lang, same_lang_titles)
                        title = GAME_TITLES[lang].get(g.kind, g.name) + (f" {n + 1}" if count > 1 else "")
                        s.add(GameInstance(edition_id=edition_id, kind=g.kind, position=n_games,
                                           title=title, puzzle=puzzle, solution=solution))
                        n_games += 1
            log(tr(f"{n_games} jogos gerados.", f"{n_games} puzzles generated."))

        # ------------------------------------------------------------ charge
        if news.include_charge:
            log.step("charge", 0.65)
            from ..charge.service import generate_charge

            with session_scope() as s:
                result = generate_charge(s, headlines_text, news.title, lang, charge_cfg, out_dir, log)
                if result:
                    s.add(ChargeAsset(edition_id=edition_id, mode=result["mode"],
                                      status=JobStatus.SUCCEEDED, script=result["script"],
                                      image_path=result["image_path"], caption=result["caption"]))

        epub_path = typeset(edition_id, log)
        with session_scope() as s:
            job = s.get(GenerationJob, job_id)
            job.status = JobStatus.SUCCEEDED
            job.step = "done"
            job.progress = 1.0
            job.finished_at = utcnow()
        log(tr(f"Edição pronta: {epub_path.name} ({epub_path.stat().st_size // 1024} KB).",
               f"Edition ready: {epub_path.name} ({epub_path.stat().st_size // 1024} KB)."))
        _auto_send_kindle(edition_id, epub_path, log)
        _prune()
    except Exception as exc:
        _failed(job_id, edition_id, exc)
        log(tr(f"Falhou: {exc}", f"Failed: {exc}"))
        raise


def _auto_send_kindle(edition_id: int, epub_path: Path, log) -> None:
    """Native Kindle mode with automatic delivery: e-mail the edition to Send to Kindle.
    A failure is logged and shown on the dashboard, but does not fail the edition."""
    from ..api.editions import paper_filename
    from ..delivery.kindle_mail import KindleMailError, send_and_record
    from ..edition.i18n import book_title

    with session_scope() as s:
        cfg = get_section(s, "kindle")
        if cfg.mode != "native" or not cfg.auto_send:
            return
        ed = s.get(Edition, edition_id)
        lang = get_section(s, "newspaper").language
        path = kindle_epub_path(epub_path, cfg.native_games)
        # The same paper must not arrive as two documents under two names: the automatic send
        # names its attachment after the reader whose copy it is, as the manual send does.
        reader = s.scalar(select(Reader).join(ReaderEdition, ReaderEdition.reader_id == Reader.id)
                          .where(ReaderEdition.edition_id == edition_id,
                                 ReaderEdition.epub_path == str(epub_path)))
        try:
            log("Send to Kindle: " + send_and_record(
                s, path, book_title(ed.title or "Dayfold", ed.edition_date, lang),
                paper_filename(s, path, reader)))
        except KindleMailError as exc:
            log(tr(f"Send to Kindle falhou: {exc}", f"Send to Kindle failed: {exc}"))


def game_language(cfg: dict, edition_lang: str) -> str:
    """A puzzle's language: its own setting, or the edition's when it is "auto" (the default)."""
    lang = cfg.get("language") or "auto"
    return edition_lang if lang == "auto" else lang


def make_game(kind: str, cfg: dict, rng, lang: str, headlines: list[str]) -> tuple[dict, dict]:
    """Build a puzzle in the language the game asks for, ``auto`` being the paper's: one edition
    must not mix a Portuguese crossword into an English paper."""
    lang = game_language(cfg, lang)
    if kind == "sudoku":
        return GENERATORS["sudoku"](rng, cfg.get("difficulty", "medium"))
    if kind == "wordle":
        return GENERATORS["wordle"](rng, lang, int(cfg.get("length", 5)),
                                    int(cfg.get("attempts", 6)))
    if kind == "crossword":
        return GENERATORS["crossword"](rng, lang, int(cfg.get("words", 10)),
                                       int(cfg.get("size", 13)))
    return GENERATORS["wordsearch"](rng, lang, int(cfg.get("size", 12)),
                                    cfg.get("theme", "news"), int(cfg.get("words", 10)),
                                    headlines, cfg.get("difficulty", "medium"))


def kindle_test_epub(edition_id: int) -> Path:
    """Native Kindle test EPUB for an edition: every game kind (enabled or not, with its saved
    settings) so all of them can be checked on the device."""
    with session_scope() as s:
        lang = get_section(s, "newspaper").language
        ed = s.get(Edition, edition_id)
        key = f"kindle-test-{ed.edition_date.isoformat()}"
        titles = [a.title for a in s.scalars(
            select(Article).join(EditionArticle, EditionArticle.article_id == Article.id)
            .where(EditionArticle.edition_id == edition_id))]
        games = []
        for g in s.scalars(select(Game).order_by(Game.position)):
            puzzle, solution = make_game(g.kind, dict(g.config), seeded(key, g.kind), lang, titles)
            games.append({"kind": g.kind, "title": GAME_TITLES[lang].get(g.kind, g.name),
                          "puzzle": puzzle, "solution": solution})
    return typeset(edition_id, _PrintLog(), test_games=games)


def todays_games(enabled: list, per_edition: int, day: date) -> list:
    """Pick `per_edition` of the enabled games, rotating by day so each edition varies.

    Keeps the configured order: with games [A, B, C] and 1 per edition the days go A, B, C, A...;
    with 2 per edition: AB, BC, CA, AB..."""
    if not enabled:
        return []
    n = len(enabled)
    k = max(1, min(per_edition, n))
    start = (day.toordinal() * k) % n if k < n else 0
    picked = [enabled[(start + i) % n] for i in range(k)]
    return sorted(picked, key=lambda g: g.position)


def edition_basename(ed_date: date, number: int) -> str:
    return f"dayfold-{ed_date.isoformat()}-{number:04d}"


def edition_dir(ed_date: date, number: int) -> Path:
    return config.editions_dir / f"{ed_date.isoformat()}-{number:04d}"


def kindle_epub_path(epub_path: str | Path, games: bool) -> Path:
    """Native Kindle (Send to Kindle) variant written next to the KOReader EPUB."""
    p = Path(epub_path)
    return p.with_name(p.stem + (".kindle-games.epub" if games else ".kindle.epub"))


def _reader_labels(copies: list[tuple[int, str, list[dict] | None]]) -> dict[int, str]:
    """Whose copy each paper is, for its title: the reader's name, or the id when it has none.

    Two readers can share a name, and a Kindle library would then list two identical books, so
    those carry their id after a ``~`` (``Ana~2``), as the downloaded file names do.
    """
    labels = {reader_id: name.strip() or str(reader_id) for reader_id, name, _ in copies}
    seen = Counter(label.casefold() for label in labels.values())
    return {reader_id: f"{label}~{reader_id}" if seen[label.casefold()] > 1 else label
            for reader_id, label in labels.items()}


def typeset(edition_id: int, log, test_games: list[dict] | None = None) -> Path:
    """Images, cover, EPUB and games.json from what is stored for an edition.

    Used by the generation job and to re-typeset an edition after layout changes
    (no new collection, no AI calls). Besides the KOReader EPUB it writes the two native
    Kindle variants (with and without puzzles).

    With ``test_games`` it only builds the native Kindle test EPUB (those games plus a
    checklist page) and leaves the edition untouched."""
    if hasattr(log, "step"):
        log.step("images", 0.75)
    with session_scope() as s:
        news = get_section(s, "newspaper")
        tz = get_section(s, "schedule").timezone
        device = get_section(s, "device")
        ed = s.get(Edition, edition_id)
        ed_date, number, curated_by = ed.edition_date, ed.number, ed.curated_by
        published = Edition.status.in_([EditionStatus.READY, "ARCHIVED"])
        first = s.scalar(select(func.min(Edition.edition_date)).where(published, Edition.id != edition_id))
        year_n = (ed_date.year - first.year + 1) if first and first < ed_date else 1
        lang = news.language
        L = LABELS[lang]
        topics = {t.slug: t for t in s.scalars(select(Topic))}
        headline = None
        sections: dict[str, dict] = {}
        providers: dict[int, Provider] = {}
        for it in sorted(ed.items, key=lambda i: i.position):
            a = it.article
            providers[a.provider_id] = a.provider
            sec_name = (section_name(it.section, topics[it.section].name, lang) if it.section in topics
                        else it.section.title())
            view = _article_view(a, sec_name, lang, tz)
            view["paragraphs"], view["truncated"] = cap_length(
                view["paragraphs"], resolve_limits(a.provider, topics.get(it.section), news))
            if it.is_headline:
                headline = view  # the cover leads with it; it prints in its section too
            sec = sections.setdefault(it.section, {
                "slug": it.section, "name": sec_name, "file": f"sec_{it.section}.xhtml",
                "articles": [], "position": topics[it.section].position if it.section in topics else 99,
            })
            sec["articles"].append(view)
        sources = [{"name": p.name, "license": p.license_name, "license_url": p.license_url}
                   for p in providers.values()]
        games = [{"kind": g.kind, "title": g.title, "puzzle": g.puzzle, "solution": g.solution}
                 for g in sorted(ed.games, key=lambda g: g.position)]
        if test_games is not None:
            games = test_games
        charge = ({"image_path": ed.charge.image_path, "caption": ed.charge.caption}
                  if ed.charge and ed.charge.image_path and Path(ed.charge.image_path).exists() else None)
        copies = [(c.reader_id, c.reader.name, c.agenda) for c in sorted(
            ed.copies, key=lambda c: (c.reader.position, c.reader.id))]
    out_dir = edition_dir(ed_date, number)
    (out_dir / "img").mkdir(parents=True, exist_ok=True)
    ordered_sections = sorted(sections.values(), key=lambda x: x["position"])
    all_views = ([headline] if headline else []) + [a for s_ in ordered_sections for a in s_["articles"]]
    for v in all_views:
        # A comic's artwork is the story, so it is fetched even when story photos are off.
        if v.get("image_url") and (news.include_images or v.get("image_only")):
            dest = out_dir / "img" / f"a{v['id']}.jpg"
            path = dest if dest.exists() else prepare_photo(v["image_url"], dest, device.image_max_width)
            if path:
                v["image_path"] = str(path)

    # A story without its photo is still a story; a strip without its artwork is a blank page, so it
    # waits for the next edition instead of printing.
    blank = {v["id"] for v in all_views if v["image_only"] and not v.get("image_path")}
    for v in all_views:
        if v["id"] in blank:
            log(tr(f"Tira sem imagem, fora da edição: {v['title']}",
                   f"Strip left out, its artwork did not arrive: {v['title']}"))
    if blank:
        for sec in ordered_sections:
            sec["articles"] = [a for a in sec["articles"] if a["id"] not in blank]
        ordered_sections = [sec for sec in ordered_sections if sec["articles"]]
        if headline and headline["id"] in blank:
            headline = None

    # cover
    lead = headline or (ordered_sections[0]["articles"][0] if ordered_sections else None)
    # "Also in this edition" advertises stories (a strip's headline is only its day, which says
    # nothing about the strip off its page) and leaves the lead out: the cover already carries it.
    lead_id = lead["id"] if lead else None
    secondary = [(a["section_name"], a["title"]) for rank in (0, 1) for s_ in ordered_sections
                 for a in s_["articles"][rank:rank + 1]
                 if not a.get("image_only") and a["id"] != lead_id]
    extras = ([L["charge"]] if charge else []) + [g["title"] for g in games]
    source_line = None
    if lead:
        source_line = " | ".join(filter(None, [f"{L['by']} {lead['author']}" if lead.get("author") else None,
                                               lead["provider"]]))
    # The stored snapshot keeps the numbers; the condition is a label, so it is localised now.
    weather_view = (None if not ed.weather else
                    {**ed.weather, "condition": weather.condition_label(ed.weather.get("code"), lang)})
    weather_lines = weather.caption(weather_view, L, lang) if weather_view else []
    almanac_view = _almanac_view(ed.almanac, lang, L)
    almanac_lines: list[str] = []
    if almanac_view:
        almanac_lines = [almanac_view["moon"]]  # the moon always prints
        if almanac_view["event"]:
            almanac_lines.append(almanac_view["event"])
    # Each reader gets the same paper with their own front page: only the cover differs, so the
    # cover and the EPUB are built once per reader from the one edition.
    labels = _reader_labels(copies)
    blocks = [(reader_id, labels[reader_id], _agenda_view(snapshot, L) or None,
               f"{L['agenda']} · {name.strip()}" if name.strip() else L["agenda"])
              for reader_id, name, snapshot in copies] or [(None, "", None, L["agenda"])]
    cover_data = CoverData(
        title=news.title, masthead_font=news.masthead_font,
        masthead_scale=cover_masthead_scale(news.typography.masthead),
        tagline=localized_tagline(news.tagline, lang),
        long_date=long_date(ed_date, lang), number_label=f"{L['number']} {number}",
        year_label=f"{L['year']} {roman(year_n)}", daily_label=L["daily"],
        headline=lead["title"] if lead else news.title,
        deck=lead.get("subtitle") if lead else None, headline_source=source_line,
        image_path=Path(lead["image_path"]) if lead and lead.get("image_path") else None,
        also_label=L["also"], secondary=secondary[:6],
        lead_text=" ".join(lead["paragraphs"][:4]) if lead and lead["paragraphs"] else (lead or {}).get("excerpt"),
        footer=" · ".join(extras),
        weather=weather_lines or None, almanac=almanac_lines or None,
    )
    if hasattr(log, "step"):
        log.step("cover", 0.85)
    # One file name per edition, so a second edition on the same day is a new book on the device
    # (and lands on top of the library) instead of overwriting the first one.
    identifier = f"dayfold-{ed_date.isoformat()}-{number}"
    base = edition_basename(ed_date, number)
    cover_name = "cover-test.png" if test_games is not None else "cover.png"

    def edition_doc(cover: Path, reader_id: int | None = None,
                    reader_name: str = "") -> EditionDoc:
        return EditionDoc(
            identifier=identifier, lang=lang, title=news.title,
            tagline=localized_tagline(news.tagline, lang),
            long_date=long_date(ed_date, lang), short_date=short_date(ed_date, lang),
            iso_date=ed_date.isoformat(), number_label=f"{L['number']} {number}",
            year_label=f"{L['year']} {roman(year_n)}", masthead_font=news.masthead_font,
            typography=news.typography.model_dump(), cover_path=cover,
            has_weather=bool(weather_lines), almanac=almanac_view,
            sections=ordered_sections, games=[dict(g) for g in games], charge=charge,
            closing_order=news.closing_order, sources=sources, curated_by=curated_by,
            generated_at=generated_stamp(clock.now(tz), lang),
            reader_id=reader_id, reader_name=reader_name,
        )

    if test_games is not None:
        blocks = blocks[:1]  # the device test is one file, from the first reader's paper
    elif any(reader_id is not None for reader_id, *_ in blocks):
        # Files from before readers existed lived at the root of the edition's directory.
        for old in out_dir.glob("dayfold-*.epub"):
            old.unlink()
    built: list[tuple[int | None, Path, Path]] = []
    for reader_id, reader_name, agenda_lines, agenda_label in blocks:
        # One subdirectory per reader: same date and number, a different front page.
        cdir = out_dir if reader_id is None else out_dir / f"r-{reader_id}"
        cdir.mkdir(parents=True, exist_ok=True)
        for old in cdir.glob("dayfold-*.epub"):
            old.unlink()
        data = replace(cover_data, agenda=agenda_lines, agenda_label=agenda_label)
        cover_path = render_cover(data, cdir / cover_name, device.cover_width, device.cover_height)
        doc = edition_doc(cover_path, reader_id, reader_name)
        if test_games is not None:
            # The test edition is nobody's paper: it keeps the plain title and identifier.
            test_doc = replace(doc, native=True, test_checklist=True,
                               identifier=identifier + "-kindle-test",
                               reader_id=None, reader_name="", games=[dict(g) for g in games])
            built.append((reader_id, cover_path,
                          build_epub(test_doc, cdir / f"{base}.kindle-test.epub")))
            continue
        epub_path = build_epub(doc, cdir / f"{base}.epub")
        # Native Kindle variants. Without puzzles the cover must not announce them either.
        build_epub(replace(doc, native=True, games=[dict(g) for g in games]),
                   kindle_epub_path(epub_path, True))
        plain_cover = cover_path
        if games:
            plain_cover = render_cover(replace(data, footer=" · ".join([L["charge"]] if charge else [])),
                                       cdir / "cover-kindle.png", device.cover_width, device.cover_height)
        build_epub(replace(doc, native=True, games=[], cover_path=plain_cover),
                   kindle_epub_path(epub_path, False))
        built.append((reader_id, cover_path, epub_path))
    if test_games is not None:
        return built[0][2]  # leaves the edition untouched

    if hasattr(log, "step"):
        log.step("epub", 0.92)
    epub_path, cover_path = built[0][2], built[0][1]
    games_path = out_dir / f"{base}.games.json"
    games_path.write_text(json.dumps({
        "edition": identifier, "date": ed_date.isoformat(), "title": news.title, "language": lang,
        "games": [{"index": i, "kind": g["kind"], "title": g["title"], "puzzle": g["puzzle"],
                   "solution": g["solution"]} for i, g in enumerate(games)],
    }, ensure_ascii=False))
    with session_scope() as s:
        edition = s.get(Edition, edition_id)
        for reader_id, copy_cover, copy_epub in built:
            if reader_id is None:
                continue
            copy = s.scalar(select(ReaderEdition).where(
                ReaderEdition.edition_id == edition_id, ReaderEdition.reader_id == reader_id))
            copy.cover_path, copy.epub_path = str(copy_cover), str(copy_epub)
        edition.status = EditionStatus.READY
        edition.title = news.title
        edition.headline = lead["title"] if lead else None
        edition.epub_path = str(epub_path)
        edition.cover_path = str(cover_path)
        edition.games_path = str(games_path)
        edition.stats = {
            "articles": len(all_views), "sections": len(ordered_sections), "games": len(games),
            "charge": bool(charge), "epub_kb": epub_path.stat().st_size // 1024,
            "images": sum(1 for v in all_views if v.get("image_path")),
        }
    return epub_path


class _PrintLog:
    def __call__(self, msg: str) -> None:
        print(msg)


def retypeset(edition_id: int) -> Path:
    return typeset(edition_id, _PrintLog())


def _almanac_view(snapshot: dict | None, lang: str, labels: dict) -> dict | None:
    """The almanac as the page prints it: the moon always, the day's event when there is one."""
    if not snapshot:
        return None
    today = snapshot.get("moon") or {}
    phase, illuminated = today.get("phase"), today.get("illuminated", 0)
    event = _almanac_event(snapshot.get("event"), lang)
    return {
        "moon": f"{labels['moon']} {almanac.moon_label(phase, lang)} · {illuminated}% {labels['illuminated']}",
        "event": f"{labels['on_this_day']} {event['year']} · {event['text']}" if event else None,
    }


def _almanac_event(event: dict | None, lang: str) -> dict | None:
    """The event in the paper's language, like the weather's condition label.

    Newer snapshots keep one per paper language; versions printed before that kept a single text,
    which is still the text to print.
    """
    if not event:
        return None
    if "text" in event:
        return event
    return event.get(lang) or next(iter(event.values()), None)


AGENDA_LINES = 2  # timed events that fit on the cover; the rest is summed up in the last one
AGENDA_ALL_DAY = 3  # all-day entries on the cover's single all-day line; the rest is counted


def _all_day_line(all_day: list[str], labels: dict) -> str:
    """The cover's one all-day line: the names that print, then how many others there are.

    The names are cut to the width the cover prints at its smallest size, so a long name can never
    make the cover ellipsize the count away: a name that does not fit is counted instead.
    """
    def line(shown: list[str]) -> str:
        hidden = len(all_day) - len(shown)
        parts = [*shown] + ([labels["more"].format(n=hidden)] if hidden else [])
        return f"{labels['all_day']}: " + " · ".join(parts)

    shown = all_day[:AGENDA_ALL_DAY]
    while len(shown) > 1 and not agenda_line_fits(line(shown)):
        shown.pop()  # a name too wide to print is counted instead
    if not agenda_line_fits(line(shown)):
        name = shown[0]  # one name is all that is left and it is still too wide
        while name and not agenda_line_fits(line([name + "…"])):
            name = name[:-1].rstrip()
        shown = [name + "…"] if name else []
    return line(shown)


def _timed_line(event: dict, labels: dict, more: int) -> str:
    """One appointment: its time, title and, when there is room, where it happens.

    The last appointment also carries how many others the day holds, and that count is what the
    line keeps when the cover shrinks it past its smallest size: the venue goes first, then the
    end of the title. A line that quietly loses its "and N more" reads like a whole day.
    """
    at = event["start"][11:16]
    title = event["title"] or labels["untitled"]
    where = event.get("location") or ""
    tail = f" · {labels['more'].format(n=more)}" if more else ""
    line = f"{at} {title}" + (f" · {where}" if where else "") + tail
    if not tail or agenda_line_fits(line):
        return line  # no count to protect, or it already fits: the cover handles the rest
    if agenda_line_fits(f"{at} {title}{tail}"):
        return f"{at} {title}{tail}"
    while title and not agenda_line_fits(f"{at} {title}…{tail}"):
        title = title[:-1].rstrip()
    return f"{at} {title}…{tail}"


def _agenda_view(snapshot: list[dict] | None, labels: dict) -> list[str]:
    """The front page's agenda: all-day entries, then the first appointments of the day.

    Both lists are capped, and each prints its own "more" count, so a busy day is summarised
    rather than silently truncated by the cover's line fitting.
    """
    if not snapshot:
        return []

    def name(e: dict) -> str:
        return e["title"] or labels["untitled"]

    lines: list[str] = []
    all_day = [name(e) for e in snapshot if e["all_day"]]
    if all_day:
        lines.append(_all_day_line(all_day, labels))
    timed = [e for e in snapshot if not e["all_day"]]
    shown = timed[:AGENDA_LINES]
    more = len(timed) - len(shown)
    for i, e in enumerate(shown):
        lines.append(_timed_line(e, labels, more if i == len(shown) - 1 else 0))
    return lines


def _prune() -> None:
    with session_scope() as s:
        keep = get_section(s, "distribution").keep_editions
        old = list(s.scalars(select(Edition).where(Edition.status == EditionStatus.READY)
                             .order_by(Edition.edition_date.desc(), Edition.id.desc()).offset(keep)))
        for ed in old:
            if ed.epub_path:
                # The EPUB lives in a reader's subfolder: the edition's own directory goes.
                shutil.rmtree(edition_dir(ed.edition_date, ed.number), ignore_errors=True)
            ed.epub_path = ed.cover_path = ed.games_path = None
            ed.status = "ARCHIVED"
