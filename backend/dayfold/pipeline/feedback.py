"""Reader preferences learned from the "Rate edition" ratings, without AI.

Each rating (-1, 0, 1) feeds three affinities: the provider, the section and the words of the
title. An affinity is a smoothed, time decayed mean in [-1, 1]:

    sum(value * decay) / (sum(decay) + PRIOR)

PRIOR acts as a couple of neutral ratings, so one vote alone moves little, and decay halves
the weight of a rating every HALF_LIFE_DAYS, so tastes can change. Neutral ratings count too:
they pull the affinity towards zero. The curation adds ``bonus()`` to each candidate's score.
"""

from __future__ import annotations

import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import ArticleRating, utcnow

HALF_LIFE_DAYS = 60
PRIOR = 2.0
MIN_TERM_RATINGS = 2  # a word needs this many rated stories before it counts

# Maximum effect of each affinity on the score (scores are roughly 1.5 to 4).
PROVIDER_WEIGHT = 0.5
SECTION_WEIGHT = 0.4
TERM_WEIGHT = 0.7

STOPWORDS = {
    # pt
    "que", "para", "com", "por", "uma", "dos", "das", "nos", "nas", "mais", "como", "sobre", "apos",
    "pelo", "pela", "entre", "sem", "seu", "sua", "seus", "suas", "ser", "sao", "tem", "foi", "diz",
    "ate", "isso", "este", "esta", "esse", "essa", "quem", "qual", "onde", "quando", "ano", "anos",
    "novo", "nova", "pode", "vai", "nao", "sim", "mas", "aos", "num", "numa", "dia", "hoje",
    # en
    "the", "and", "for", "with", "from", "that", "this", "into", "over", "after", "about", "are",
    "was", "were", "has", "have", "had", "its", "his", "her", "their", "new", "says", "will", "how",
    "why", "what", "who", "not", "but", "you", "your", "out", "more", "than", "can", "could", "year",
    "years", "day", "today", "amid",
}

_TOKEN = re.compile(r"[a-z0-9]{3,}")
# The combining marks NFKD produces for Latin accents live in this block; removing them with
# one compiled regex is ~2x faster than checking unicodedata.combining() per character. When
# other non-ASCII characters remain (curly quotes, dashes, other scripts), the exact
# character-by-character fold runs instead, so the tokens stay identical to curate.tokens().
_COMBINING_LATIN = re.compile("[" + "".join(
    f"\\u{cp:04x}" for cp in range(0x300, 0x370) if unicodedata.combining(chr(cp))
) + "]")

# Preferences only change when the ratings change, and the decay drift over a few minutes is far
# below the printed precision; a short TTL keeps long-lived caches accurate without a DB write
# hook (the worker and the API share this process, but rating rows are also written directly in
# tests and tools, so the cache watches the table, not the endpoints).
CACHE_TTL_S = 300.0
_cache_lock = threading.Lock()
_cache: tuple[tuple, float, Preferences] | None = None


def _fold_title(title: str) -> str:
    low = title.lower()
    if low.isascii():  # NFKD is the identity and there are no combining marks
        return low
    decomposed = unicodedata.normalize("NFKD", low)
    fast = _COMBINING_LATIN.sub("", decomposed)
    if fast.isascii():
        return fast
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def title_terms(title: str) -> set[str]:
    return {t for t in _TOKEN.findall(_fold_title(title)) if t not in STOPWORDS and not t.isdigit()}


class _Mean:
    __slots__ = ("total", "weight", "count")

    def __init__(self) -> None:
        self.total = self.weight = 0.0
        self.count = 0


@dataclass
class Preferences:
    count: int = 0
    providers: dict[int, float] = field(default_factory=dict)
    sections: dict[str, float] = field(default_factory=dict)
    terms: dict[str, float] = field(default_factory=dict)
    counts: dict[str, dict] = field(default_factory=dict)  # how many ratings back each affinity
    # count of ratings per value (-1, 0, 1): lets the summary avoid a second full table scan
    values: dict[int, int] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.count > 0

    def term_affinity(self, title: str) -> float:
        known = [self.terms[t] for t in title_terms(title) if t in self.terms]
        return sum(known) / len(known) if known else 0.0

    def bonus(self, provider_id: int | None, section: str, title: str, weight: float = 1.0) -> float:
        if not self:
            return 0.0
        b = (PROVIDER_WEIGHT * self.providers.get(provider_id or -1, 0.0)
             + SECTION_WEIGHT * self.sections.get(section, 0.0)
             + TERM_WEIGHT * self.term_affinity(title))
        return round(b * weight, 3)


def _fingerprint(session: Session) -> tuple:
    """One aggregate that changes on any rating insert, update or delete."""
    row = session.execute(
        select(
            func.count(ArticleRating.id),
            func.coalesce(func.max(ArticleRating.id), 0),
            func.max(ArticleRating.rated_at),
            func.coalesce(func.sum(ArticleRating.value), 0),
        )
    ).one()
    return (row[0], row[1], row[2], row[3])


def _engine_key(session: Session) -> tuple:
    bind = session.get_bind()
    engine = getattr(bind, "engine", bind)
    return (str(engine.url), id(engine))


def _compute_preferences(session: Session) -> Preferences:
    rows = session.execute(
        select(
            ArticleRating.provider_id,
            ArticleRating.section,
            ArticleRating.title,
            ArticleRating.value,
            ArticleRating.rated_at,
        )
    ).all()
    if not rows:
        return Preferences()
    now = utcnow()
    values: dict[int, int] = {}
    providers: dict[int, _Mean] = {}
    sections: dict[str, _Mean] = {}
    terms: dict[str, _Mean] = {}
    for provider_id, section, title, value, rated_at in rows:
        age_days = max(0.0, (now - rated_at).total_seconds() / 86400)
        w = 0.5 ** (age_days / HALF_LIFE_DAYS)
        vw = value * w
        values[value] = values.get(value, 0) + 1
        if provider_id is not None:
            mean = providers.get(provider_id)
            if mean is None:
                mean = providers[provider_id] = _Mean()
            mean.total += vw
            mean.weight += w
            mean.count += 1
        mean = sections.get(section)
        if mean is None:
            mean = sections[section] = _Mean()
        mean.total += vw
        mean.weight += w
        mean.count += 1
        for t in title_terms(title):
            mean = terms.get(t)
            if mean is None:
                mean = terms[t] = _Mean()
            mean.total += vw
            mean.weight += w
            mean.count += 1
    return Preferences(
        count=len(rows),
        providers={k: m.total / (m.weight + PRIOR) for k, m in providers.items()},
        sections={k: m.total / (m.weight + PRIOR) for k, m in sections.items()},
        terms={k: m.total / (m.weight + PRIOR) for k, m in terms.items()
               if m.count >= MIN_TERM_RATINGS},
        counts={
            "providers": {k: m.count for k, m in providers.items()},
            "sections": {k: m.count for k, m in sections.items()},
            "terms": {k: m.count for k, m in terms.items()},
        },
        values=values,
    )


def load_preferences(session: Session) -> Preferences:
    global _cache
    key = _engine_key(session)
    fingerprint = _fingerprint(session)
    now = time.monotonic()
    with _cache_lock:
        cached = _cache
    if cached and cached[0] == (key, fingerprint) and now - cached[1] < CACHE_TTL_S:
        return cached[2]
    prefs = _compute_preferences(session)
    with _cache_lock:
        _cache = ((key, fingerprint), time.monotonic(), prefs)
    return prefs


def ranked(aff: dict, counts: dict, positive: bool, limit: int = 5, threshold: float = 0.15) -> list[tuple]:
    items = [(k, v, counts.get(k, 0)) for k, v in aff.items() if (v >= threshold if positive else v <= -threshold)]
    items.sort(key=lambda x: -x[1] if positive else x[1])
    return items[:limit]
