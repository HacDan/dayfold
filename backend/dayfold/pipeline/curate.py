"""Editorial selection: deterministic scoring, optional AI selection on top of it."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..ai.client import AIError, active_client
from ..i18n import tr
from ..models import (
    Article,
    Edition,
    EditionArticle,
    EditionStatus,
    Provider,
    Topic,
    UsageMode,
    utcnow,
)
from ..settings import CurationSettings, NewspaperSettings
from .feedback import Preferences, load_preferences, ranked

_COMBINING: dict[int, None] | None = None


def _combining_table() -> dict[int, None]:
    global _COMBINING
    if _COMBINING is None:
        _COMBINING = {i: None for i in range(0x110000) if unicodedata.combining(chr(i))}
    return _COMBINING


def fold(s: str) -> str:
    if s.isascii():
        return s.lower()
    return unicodedata.normalize("NFKD", s.lower()).translate(_combining_table())


TOKEN = re.compile(r"[a-z0-9]{3,}")


def tokens(s: str) -> set[str]:
    return set(TOKEN.findall(fold(s)))


def jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


@dataclass
class Candidate:
    article: Article
    section: str
    score: float
    keyword_hits: int
    fallback: bool = False  # older than the window: a thin day's top-up


@dataclass
class Pick:
    article_id: int
    section: str
    priority: int
    score: float
    is_headline: bool = False


def _boundary_ok(ch: str) -> bool:
    return not ("a" <= ch <= "z" or "0" <= ch <= "9")


def _has_keyword(haystack: str, keyword: str) -> bool:
    """Whether ``keyword`` occurs between non-alphanumeric boundaries in ``haystack``.

    Same test as ``re.search(rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])", haystack)``,
    without compiling a regexp per keyword, topic and article.
    """
    start = 0
    size = len(keyword)
    end = len(haystack)
    while True:
        i = haystack.find(keyword, start)
        if i < 0:
            return False
        after = i + size
        if ((i == 0 or _boundary_ok(haystack[i - 1]))
                and (after >= end or _boundary_ok(haystack[after]))):
            return True
        start = i + 1


def _keyword_hits(text: str, keywords: list[str]) -> int:
    t = f" {fold(text)} "
    hits = 0
    for kw in keywords:
        k = fold(kw).strip()
        if k and _has_keyword(t, k):
            hits += 1
    return hits


# How far back a thin day may reach for unused stories, and how much text one must carry to count.
FALLBACK_MAX_AGE_HOURS = 24 * 7
FALLBACK_MIN_CHARS = 200


SKIP_LABELS = {
    "language": ("idioma", "language"),
    "blocked": ("palavra bloqueada", "blocked keyword"),
    "no_section": ("sem seção", "no section"),
}


def skip_label(key: str) -> str:
    """Why a story was filtered out, in the server's language: this lands in the job log."""
    return tr(*SKIP_LABELS.get(key, (key, key)))


def preferences(session: Session, cur: CurationSettings, log: Callable[[str], None]) -> Preferences:
    if not cur.use_feedback or cur.feedback_weight <= 0:
        return Preferences()
    prefs = load_preferences(session)
    if prefs:
        log(tr(f"Preferências do leitor: {prefs.count} avaliações, {len(prefs.terms)} palavras aprendidas.",
               f"Reader preferences: {prefs.count} ratings, {len(prefs.terms)} words learned."))
    return prefs


def candidates(session: Session, cur: CurationSettings, log: Callable[[str], None],
               prefs: Preferences | None = None, limit: int = 0) -> list[Candidate]:
    since = utcnow() - timedelta(hours=cur.max_age_hours)
    used = select(EditionArticle.article_id).join(Edition).where(
        Edition.status.in_([EditionStatus.READY, "ARCHIVED"])
    )
    rows = list(session.scalars(
        select(Article).where(
            or_(Article.published_at >= since, Article.published_at.is_(None) & (Article.collected_at >= since)),
            # A strip belongs to the day, not to one edition: it prints again in every edition made
            # while it is current, so a paper regenerated at noon is not missing today's comic.
            or_(Article.id.not_in(used), Article.usage_mode == UsageMode.IMAGE_ONLY),
            # Turning a source off stops its stories, including the ones already collected.
            Article.provider_id.in_(select(Provider.id).where(Provider.enabled.is_(True))),
        )
    ))
    topics = list(session.scalars(select(Topic).where(Topic.enabled.is_(True)).order_by(Topic.position)))
    if not topics:
        return []
    by_slug = {t.slug: t for t in topics}
    blocked = [fold(b) for b in cur.blocked_keywords if b.strip()]
    langs = {lang[:2] for lang in cur.languages}
    providers = {p.id: p for p in session.scalars(select(Provider))}
    # Fold and classify every topic keyword once per call: the old scoring refolded the same
    # words for every candidate and every topic. Plain word tokens are checked against the
    # folded text's token set; anything else (phrases, punctuation, short words) uses a
    # boundary scan over the folded text. Both answer exactly what _keyword_hits answers.
    keyword_list: list[tuple[str, bool]] = []  # (folded keyword, is a plain TOKEN)
    keyword_index: dict[str, int] = {}
    topic_keywords: list[list[int]] = []
    for t in topics:
        indices: list[int] = []
        for kw in t.keywords:
            k = fold(kw).strip()
            if not k:
                continue
            j = keyword_index.get(k)
            if j is None:
                j = len(keyword_list)
                keyword_index[k] = j
                keyword_list.append((k, TOKEN.fullmatch(k) is not None))
            indices.append(j)
        topic_keywords.append(indices)
    def score(a: Article, fallback: bool = False) -> tuple[Candidate | None, str]:
        """The candidate for one article, or the reason it was dropped."""
        provider = providers.get(a.provider_id)
        if a.language and langs and a.language[:2] not in langs:
            return None, "language"
        text = " ".join(filter(None, [a.title, a.subtitle, a.excerpt, (a.body or "")[:1500]]))
        ftext = fold(text)
        if any(b in ftext for b in blocked):
            return None, "blocked"
        if provider is not None and provider.usage_mode == UsageMode.IMAGE_ONLY:
            # A strip has no story text for the keywords to match, so it prints in the section its
            # provider declares: comics collect in one place instead of scattering by subject.
            best = next((by_slug[c] for c in provider.sections if c in by_slug), None)
            if best is None:
                # No section chips chosen yet: the primary category is the section of last resort,
                # so the strips still print instead of being dropped as unsectioned.
                best = by_slug.get(a.category)
            best_hits = 0
        else:
            best, best_hits = None, 0
            ftitle = fold(a.title)
            ftitle_padded = f" {ftitle} "
            ftext_padded = f" {ftext} "
            title_tokens = set(TOKEN.findall(ftitle))
            text_tokens = set(TOKEN.findall(ftext))
            title_hits = [
                (k in title_tokens) if plain else _has_keyword(ftitle_padded, k)
                for k, plain in keyword_list
            ]
            text_hits = [
                (k in text_tokens) if plain else _has_keyword(ftext_padded, k)
                for k, plain in keyword_list
            ]
            for t, indices in zip(topics, topic_keywords, strict=True):
                hits = (sum(title_hits[j] for j in indices) * 3
                        + sum(text_hits[j] for j in indices))
                if t.slug in (provider.sections if provider else (a.category,)):
                    hits += 4
                if hits > best_hits:
                    best, best_hits = t, hits
        if best is None:
            return None, "no_section"
        age_h = (utcnow() - (a.published_at or a.collected_at)).total_seconds() / 3600
        recency = max(0.0, 1 - age_h / cur.max_age_hours)
        score = best.weight * (1 + min(best_hits, 8) * 0.15) + recency * 1.2
        score += 0.6 if a.body and len(a.body) > 800 else 0
        score += 0.3 if a.image_url else 0
        score += 0.1 if a.author else 0
        if prefs:
            score += prefs.bonus(a.provider_id, best.slug, a.title, cur.feedback_weight)
        return Candidate(a, best.slug, round(score, 3), best_hits, fallback), ""

    out: list[Candidate] = []
    skipped = defaultdict(int)
    languages_dropped: set[str] = set()
    for a in rows:
        cand, why = score(a)
        if cand is None:
            skipped[why] += 1
            provider = providers.get(a.provider_id)
            if why == "language" and provider is not None:
                languages_dropped.add(provider.name)
            continue
        out.append(cand)
    if skipped:
        parts = []
        for key, n in skipped.items():
            names = sorted(languages_dropped) if key == "language" else []
            source = f": {', '.join(names[:3])}{'…' if len(names) > 3 else ''}" if names else ""
            parts.append(f"{n} ({skip_label(key)}{source})")
        log(tr("Filtradas: ", "Filtered out: ") + ", ".join(parts) + ".")
    kept = _dedupe(out)
    if len(kept) < len(out):
        log(tr(f"Duplicadas removidas por título: {len(out) - len(kept)}.",
               f"Duplicates removed by title: {len(out) - len(kept)}."))

    # A late regeneration finds the day already spent. They score with no recency, so older
    # stories can only fill the tail; how many actually print is reported after selection.
    if limit and len(kept) < limit:
        extra = [c for c in (score(a, fallback=True)[0]
                             for a in _older_unused(session, since, used, limit * 3))
                 if c is not None]
        if extra:
            log(tr(f"Só {len(kept)} matérias do dia: buscando mais antigas.",
                   f"Only {len(kept)} stories from the day: reaching back for older ones."))
            kept = _dedupe(kept + extra)
    return kept


def _older_unused(session: Session, since: datetime, used, want: int) -> list[Article]:
    """Unused stories that missed the day's window: what a thin paper tops up with.

    A week is as far back as "older" may go, and a story has to carry some text, so a teaser cannot
    stand in for one. Strips stay out: a comic belongs to its day.
    """
    floor = since - timedelta(hours=FALLBACK_MAX_AGE_HOURS)
    return list(session.scalars(
        select(Article).where(
            or_(Article.published_at.between(floor, since),
                Article.published_at.is_(None) & Article.collected_at.between(floor, since)),
            Article.id.not_in(used),
            Article.usage_mode != UsageMode.IMAGE_ONLY,
            Article.provider_id.in_(select(Provider.id).where(Provider.enabled.is_(True))),
            func.length(Article.body) >= FALLBACK_MIN_CHARS,
        ).order_by(Article.published_at.desc()).limit(want)
    ))


def _dedupe(out: list[Candidate]) -> list[Candidate]:
    """Best scored first, one candidate per story: same headline from two feeds prints once.

    A story is a duplicate when its title token Jaccard similarity with a kept story is at
    least 0.6. A length filter, prefix filter and token inverted index find every possible
    duplicate without comparing every pair: the old loop was quadratic in the candidates.
    """
    out = sorted(out, key=lambda c: -c.score)
    token_sets = [tokens(c.article.title) for c in out]
    frequency: dict[str, int] = {}
    for tk in token_sets:
        for token in tk:
            frequency[token] = frequency.get(token, 0) + 1
    # Rare tokens first, so prefixes carry the most selective tokens.
    order = {token: i for i, token in enumerate(sorted(frequency, key=lambda t: (frequency[t], t)))}
    kept: list[Candidate] = []
    kept_sizes: list[int] = []
    kept_masks: list[int] = []
    by_size: dict[int, list[int]] = {}
    postings: dict[tuple[str, int], list[tuple[int, int]]] = {}
    for candidate, tk in zip(out, token_sets, strict=True):
        ordered = sorted(tk, key=order.__getitem__)
        n = len(ordered)
        if n == 0:
            # jaccard() is 0 when either set is empty, so an empty title is never a duplicate.
            kept.append(candidate)
            kept_sizes.append(0)
            kept_masks.append(0)
            continue
        # jaccard >= 0.6 requires 0.6 <= m/n <= 1/0.6 and overlap >= 3(n+m)/8.
        min_m = (3 * n + 4) // 5  # ceil(0.6 * n)
        max_m = (5 * n) // 3  # floor(n / 0.6)
        mask = 0
        for token in ordered:
            mask |= 1 << order[token]
        duplicate = False
        for m in by_size:
            if m < min_m or m > max_m:
                continue
            need = (3 * (n + m) + 7) // 8  # ceil(0.375 * (n + m))
            prefix_a = n - need + 1
            prefix_b = m - need + 1
            if prefix_a <= 0 or prefix_b <= 0:
                continue
            candidates: set[int] = set()
            for token in ordered[:prefix_a]:
                for kid, pos in postings.get((token, m), ()):
                    if pos < prefix_b:
                        candidates.add(kid)
            for kid in candidates:
                size_b = kept_sizes[kid]
                inter = (mask & kept_masks[kid]).bit_count()
                if inter / (n + size_b - inter) >= 0.6:
                    duplicate = True
                    break
            if duplicate:
                break
        if duplicate:
            continue
        kid = len(kept_sizes)
        kept.append(candidate)
        kept_sizes.append(n)
        kept_masks.append(mask)
        by_size.setdefault(n, []).append(kid)
        for pos, token in enumerate(ordered):
            postings.setdefault((token, n), []).append((kid, pos))
    return kept


def _lead_with_text(picks: list[Pick], cands: list[Candidate],
                    key: Callable[[Pick], float | tuple[int, float]]) -> None:
    """A comic strip never leads the paper while there is text to lead with.

    Both selection paths share this: the rules may score a comic highest, the AI may name one as
    its headline, but a strip has no story text for the front page, so the best story takes the
    lead and the comic stays in its own section.
    """
    by_id = {c.article.id: c.article for c in cands}
    stories = [p for p in picks if by_id[p.article_id].usage_mode != UsageMode.IMAGE_ONLY]
    head = next((p for p in picks if p.is_headline), None)
    if not stories or (head is not None and head.article_id in {p.article_id for p in stories}):
        return
    if head is not None:
        head.is_headline = False
    max(stories, key=key).is_headline = True


def rule_select(session: Session, cands: list[Candidate], news: NewspaperSettings,
                cur: CurationSettings) -> list[Pick]:
    limits = {t.slug: t.max_articles for t in session.scalars(select(Topic))}
    per_section: dict[str, int] = defaultdict(int)
    per_provider: dict[int, int] = defaultdict(int)
    picks: list[Pick] = []
    for c in cands:
        if len(picks) >= news.max_articles:
            break
        if per_section[c.section] >= limits.get(c.section, 3):
            continue
        if per_provider[c.article.provider_id] >= cur.per_provider_limit:
            continue
        per_section[c.section] += 1
        per_provider[c.article.provider_id] += 1
        priority = 1 if c.score >= 2.6 else 2 if c.score >= 1.8 else 3
        picks.append(Pick(c.article.id, c.section, priority, c.score))
    if picks:
        def headline_key(p: Pick) -> float:
            a = next(c.article for c in cands if c.article.id == p.article_id)
            return p.score + (0.8 if a.body else 0) + (0.4 if a.image_url else 0)

        max(picks, key=headline_key).is_headline = True
        _lead_with_text(picks, cands, headline_key)
    return picks


class AISelected(BaseModel):
    id: int
    section: str
    priority: int = Field(ge=1, le=3)


class AISelection(BaseModel):
    headline_id: int
    selected: list[AISelected]


AI_PROMPT = """Monte a edição de hoje do jornal "{title}".
Seções disponíveis (slug: tema e palavras-chave): {sections}
Escolha até {max_articles} matérias entre as candidatas abaixo, priorizando relevância
pública, diversidade de temas e de fontes, e evitando assuntos repetidos. Use no máximo
{per_section} por seção. Prioridade: 1 = destaque, 2 = importante, 3 = nota.
{preferences}
Responda com JSON: {{"headline_id": <id>, "selected": [{{"id": <id>, "section": "<slug>",
"priority": 1}}]}}

Candidatas (id | seção sugerida | fonte | título | resumo):
{lines}
"""


def preference_hint(session: Session, prefs: Preferences | None) -> str:
    """One paragraph for the AI prompt with what the reader asked for more or less of."""
    if not prefs:
        return ""
    names = {p.id: p.name for p in session.scalars(select(Provider))}
    topics = {t.slug: t.name for t in session.scalars(select(Topic))}

    def side(positive: bool) -> str:
        parts = [names.get(k, "") for k, _, _ in ranked(prefs.providers, prefs.counts["providers"], positive)]
        parts += [topics.get(k, k) for k, _, _ in ranked(prefs.sections, prefs.counts["sections"], positive)]
        parts += [k for k, _, _ in ranked(prefs.terms, prefs.counts["terms"], positive, limit=8)]
        return ", ".join(p for p in parts if p) or "nada em especial"

    return (f"O leitor avaliou edições anteriores. Quer mais de: {side(True)}. "
            f"Quer menos de: {side(False)}. Leve isso em conta sem abrir mão da diversidade.\n")


def ai_select(session: Session, cands: list[Candidate], news: NewspaperSettings,
              cur: CurationSettings, log: Callable[[str], None],
              prefs: Preferences | None = None) -> list[Pick] | None:
    ai = active_client(session)
    if ai is None:
        log(tr("Curadoria com IA ligada, mas nenhuma IA está ativa: usando regras.",
               "AI curation is on but no AI provider is active: using rules."))
        return None
    pool = cands[: cur.ai_candidates]
    topics = list(session.scalars(select(Topic).where(Topic.enabled.is_(True)).order_by(Topic.position)))
    sections = "; ".join(f"{t.slug}: {t.name} ({', '.join(t.keywords[:6])})" for t in topics)
    lines = []
    for c in pool:
        a = c.article
        summary = " ".join((a.subtitle or a.excerpt or (a.body or "")[:300]).split()[:30])
        lines.append(f"{a.id} | {c.section} | {a.provider.name} | {a.title} | {summary}")
    prompt = AI_PROMPT.format(
        title=news.title, sections=sections, max_articles=news.max_articles,
        per_section=max(t.max_articles for t in topics), lines="\n".join(lines),
        preferences=preference_hint(session, prefs),
    )
    log(tr(f"Enviando {len(pool)} candidatas para {ai.label} (~{len(prompt) // 4} tokens).",
           f"Sending {len(pool)} candidates to {ai.label} (~{len(prompt) // 4} tokens)."))
    try:
        result = ai.complete_json(prompt, AISelection, max_tokens=1200)
    except AIError as exc:
        log(tr(f"IA falhou ({exc}): usando regras.", f"AI failed ({exc}): using rules."))
        return None
    valid_ids = {c.article.id: c for c in pool}
    slugs = {t.slug for t in topics}
    picks: list[Pick] = []
    seen: set[int] = set()
    for s in result.selected:
        if s.id not in valid_ids or s.id in seen:
            continue
        seen.add(s.id)
        c = valid_ids[s.id]
        section = s.section if s.section in slugs else c.section
        picks.append(Pick(s.id, section, s.priority, c.score, s.id == result.headline_id))
        if len(picks) >= news.max_articles:
            break
    if len(picks) < 3:
        log(tr("IA devolveu poucas matérias válidas: usando regras.",
               "AI returned too few valid stories: using rules."))
        return None
    if not any(p.is_headline for p in picks):
        min(picks, key=lambda p: (p.priority, -p.score)).is_headline = True
    _lead_with_text(picks, cands, lambda p: (-p.priority, p.score))
    log(tr(f"IA selecionou {len(picks)} matérias.", f"AI selected {len(picks)} stories."))
    return picks


def curate(session: Session, news: NewspaperSettings, cur: CurationSettings,
           log: Callable[[str], None]) -> tuple[list[Pick], str]:
    prefs = preferences(session, cur, log)
    cands = candidates(session, cur, log, prefs, limit=news.max_articles)
    log(tr(f"{len(cands)} candidatas após filtros.", f"{len(cands)} candidates after filters."))
    if not cands:
        return [], "rules"
    if cur.use_ai:
        picks = ai_select(session, cands, news, cur, log, prefs)
        if picks:
            ordered = order(session, picks)
            _note_older(ordered, cands, log)
            return ordered, "ai"
    ordered = order(session, rule_select(session, cands, news, cur))
    _note_older(ordered, cands, log)
    return ordered, "rules"


def _note_older(picks: list[Pick], cands: list[Candidate], log: Callable[[str], None]) -> None:
    """How many printed stories came from outside the day's window, now that selection is done."""
    older = {c.article.id for c in cands if c.fallback}
    count = sum(1 for p in picks if p.article_id in older)
    if count:
        log(tr(f"Matérias mais antigas nesta edição: {count}.",
               f"Older stories in this edition: {count}."))


def order(session: Session, picks: list[Pick]) -> list[Pick]:
    pos = {t.slug: t.position for t in session.scalars(select(Topic))}
    return sorted(picks, key=lambda p: (not p.is_headline, pos.get(p.section, 99), p.priority, -p.score))
