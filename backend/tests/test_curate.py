"""Curation scoring and dedupe: the fast paths must match the plain reference semantics."""

from __future__ import annotations

import random
import re
import unicodedata

from dayfold.models import Article, UsageMode
from dayfold.pipeline.curate import (
    Candidate,
    _dedupe,
    _keyword_hits,
    fold,
    jaccard,
    tokens,
)


def _fold_reference(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def _keyword_hits_reference(text: str, keywords: list[str]) -> int:
    t = f" {_fold_reference(text)} "
    hits = 0
    for kw in keywords:
        k = _fold_reference(kw).strip()
        if k and re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", t):
            hits += 1
    return hits


def test_fold_matches_unicode_reference():
    rng = random.Random(0)
    samples = [
        "", "ASCII only", "Ação, coração, ÑANDÚ, São Paulo — “aspas”…", "Český Krumlov",
        "İstanbul ß Ø", "日本語のテキスト", "e\u0301\u0327 combining", "ﬁ ligature", "Ⅻ",
    ]
    for _ in range(2000):
        samples.append("".join(chr(rng.randint(0x20, 0x2FFF)) for _ in range(rng.randint(0, 16))))
    for s in samples:
        assert fold(s) == _fold_reference(s), repr(s)


def test_keyword_hits_matches_regex_reference():
    keywords = [
        "governo", "governos", "sao paulo", "são", "fé", "ia", "a", "x-y", "c++",
        "governo federal", "  governo  ", "governo!", "pesquisa", "pesquisa",
    ]
    words = (
        "governo governos sao paulo são fe ia a x-y c++ governo federal governo! abcgoverno "
        "governo123 GOVERNO pesquisa pesquisas pré-governo"
    ).split()
    rng = random.Random(1)
    for _ in range(500):
        text = " ".join(rng.choice(words) for _ in range(rng.randint(0, 14)))
        chosen = rng.sample(keywords, rng.randint(0, len(keywords)))
        assert _keyword_hits(text, chosen) == _keyword_hits_reference(text, chosen), (text, chosen)


def _dedupe_reference(out: list[Candidate]) -> list[Candidate]:
    out = sorted(out, key=lambda c: -c.score)
    kept: list[Candidate] = []
    toks: list[set[str]] = []
    for c in out:
        tk = tokens(c.article.title)
        if any(jaccard(tk, other) >= 0.6 for other in toks):
            continue
        kept.append(c)
        toks.append(tk)
    return kept


def test_dedupe_matches_pairwise_reference_on_near_duplicates():
    rng = random.Random(2)
    vocab = [f"w{i}" for i in range(24)] + ["ação", "Ação", "governo", "governos"]
    for _ in range(40):
        out = []
        for i in range(rng.randint(1, 70)):
            title = " ".join(rng.choice(vocab) for _ in range(rng.randint(0, 9)))
            out.append(Candidate(Article(id=i + 1, title=title), "x",
                                 round(rng.choice([1.0, 2.0, 2.0, 3.0]), 3), 0))
        assert [c.article.id for c in _dedupe(out)] == [c.article.id for c in _dedupe_reference(out)]


def test_dedupe_keeps_ties_in_input_order_and_empty_titles():
    def cand(i: int, title: str, score: float) -> Candidate:
        return Candidate(Article(id=i, title=title), "x", score, 0)

    out = [
        cand(1, "Same headline about the Moon", 2.0),
        cand(2, "Another story entirely", 2.0),
        cand(3, "Same headline about the Moon", 2.0),
        cand(4, "", 2.0),
        cand(5, "", 1.0),
    ]
    assert [c.article.id for c in _dedupe(out)] == [1, 2, 4, 5]
    assert [c.article.id for c in _dedupe(out)] == [c.article.id for c in _dedupe_reference(out)]


def _score_reference(article, topics, provider, cur, prefs, langs, fallback=False):
    """The original scoring body, kept as an oracle for candidates()."""
    if article.language and langs and article.language[:2] not in langs:
        return None, "language"
    text = " ".join(filter(None, [article.title, article.subtitle, article.excerpt,
                                  (article.body or "")[:1500]]))
    ftext = _fold_reference(text)
    if any(_fold_reference(b) in ftext for b in cur.blocked_keywords if b.strip()):
        return None, "blocked"
    by_slug = {t.slug: t for t in topics}
    if provider is not None and provider.usage_mode == UsageMode.IMAGE_ONLY:
        best = next((by_slug[c] for c in provider.sections if c in by_slug), None)
        if best is None:
            best = by_slug.get(article.category)
        best_hits = 0
    else:
        best, best_hits = None, 0
        for t in topics:
            hits = (_keyword_hits_reference(article.title, t.keywords) * 3
                    + _keyword_hits_reference(text, t.keywords))
            if t.slug in (provider.sections if provider else (article.category,)):
                hits += 4
            if hits > best_hits:
                best, best_hits = t, hits
    if best is None:
        return None, "no_section"
    from dayfold.pipeline.curate import utcnow
    age_h = (utcnow() - (article.published_at or article.collected_at)).total_seconds() / 3600
    recency = max(0.0, 1 - age_h / cur.max_age_hours)
    score = best.weight * (1 + min(best_hits, 8) * 0.15) + recency * 1.2
    score += 0.6 if article.body and len(article.body) > 800 else 0
    score += 0.3 if article.image_url else 0
    score += 0.1 if article.author else 0
    if prefs:
        score += prefs.bonus(article.provider_id, best.slug, article.title, cur.feedback_weight)
    return Candidate(article, best.slug, round(score, 3), best_hits, fallback), ""


def test_candidates_scores_match_reference(data_dir, monkeypatch):
    from sqlalchemy import select

    from dayfold.db import session_scope
    from dayfold.models import Article, Provider, Topic, utcnow
    from dayfold.pipeline import curate
    from dayfold.settings import get_section, set_section

    fixed = utcnow()
    monkeypatch.setattr(curate, "utcnow", lambda: fixed)

    with session_scope() as s:
        set_section(s, "curation", {"use_feedback": False, "blocked_keywords": ["celebridade"]})
        topic_rows = list(s.scalars(select(Topic).where(Topic.enabled.is_(True))))
        provider_rows = list(s.scalars(select(Provider).where(Provider.enabled.is_(True))))
        for i, topic in enumerate(topic_rows[:3]):
            for j in range(10):
                kws = topic.keywords[:3] + ["celebridade" if j == 0 else topic.keywords[0]]
                provider = provider_rows[i]
                s.add(Article(
                    provider_id=provider.id, url=f"https://x.org/t{i}-{j}",
                    url_hash=f"t{i}-{j}", title=f"{kws[0].title()} {kws[1]} assunto{i}{j}",
                    subtitle=None, excerpt=None, body=" ".join(kws + [f"texto {i} {j}"] * 20),
                    language="pt", usage_mode=UsageMode.FULL_CONTENT_ALLOWED,
                    category=topic.slug, published_at=fixed, collected_at=fixed,
                ))
        comic_provider = provider_rows[0]
        s.add(Article(
            provider_id=comic_provider.id, url="https://x.org/comic", url_hash="comic",
            title="Tira de hoje", body=None, language="pt",
            usage_mode=UsageMode.IMAGE_ONLY, category="cultura",
            published_at=fixed, collected_at=fixed,
        ))

    logs: list[str] = []
    with session_scope() as s:
        cur = get_section(s, "curation")
        topics = list(s.scalars(select(Topic).where(Topic.enabled.is_(True)).order_by(Topic.position)))
        providers = {p.id: p for p in s.scalars(select(Provider))}
        articles = list(s.scalars(select(Article)))
        got = curate.candidates(s, cur, logs.append)
        picks = curate.rule_select(s, got, get_section(s, "newspaper"), cur)
        expected = []
        for a in articles:
            cand, _ = _score_reference(a, topics, providers.get(a.provider_id), cur, None,
                                       {lang[:2] for lang in cur.languages})
            if cand is not None:
                expected.append(cand)
        expected = _dedupe_reference(expected)
        assert [(c.article.id, c.section, c.score, c.keyword_hits, c.fallback) for c in got] == [
            (c.article.id, c.section, c.score, c.keyword_hits, c.fallback) for c in expected
        ]
        assert picks
