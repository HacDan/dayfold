from fastapi.testclient import TestClient
from sqlalchemy import select

from tests.edition_helpers import add_article, generate


def _rate_latest(c, rule) -> dict:
    ed_id = c.get("/api/overview").json()["latest_edition"]["id"]
    arts = c.get(f"/api/editions/{ed_id}").json()["articles"]
    r = c.put(f"/api/editions/{ed_id}/ratings", json={"ratings": {a["id"]: rule(a) for a in arts}})
    assert r.status_code == 200, r.text
    return r.json()


def test_rating_api_and_learned_summary(data_dir, monkeypatch):
    from dayfold.app import app

    generate(monkeypatch, [("nasa", "Rocket launch to the Moon with astronauts"),
                           ("nasa", "Rocket engine test on the Moon mission"),
                           ("python-insider", "Python release brings faster interpreter"),
                           ("python-insider", "Python packaging survey results")])
    with TestClient(app) as c:
        ov = c.get("/api/overview").json()
        assert ov["latest_ratings"] == {"rated": 0, "total": 4}
        body = _rate_latest(c, lambda a: 1 if "Rocket" in a["title"] else -1)
        assert body["rated"] == 4
        ed_id = ov["latest_edition"]["id"]
        arts = c.get(f"/api/editions/{ed_id}").json()["articles"]
        assert {a["rating"] for a in arts} == {1, -1}
        # clearing one rating, rejecting bad values and foreign stories
        one = arts[0]["id"]
        assert c.put(f"/api/editions/{ed_id}/ratings", json={"ratings": {one: None}}).json()["rated"] == 3
        assert c.put(f"/api/editions/{ed_id}/ratings", json={"ratings": {one: 5}}).status_code == 422
        assert c.put(f"/api/editions/{ed_id}/ratings", json={"ratings": {999999: 1}}).status_code == 400

        fb = c.get("/api/feedback").json()
        assert fb["count"] == 3
        assert "rocket" in [t["name"] for t in fb["more"]["terms"]] or fb["more"]["providers"]
        assert any(p["name"] == "Python Insider" for p in fb["less"]["providers"])

        # ratings survive the deletion of the edition
        assert c.delete(f"/api/editions/{ed_id}").status_code == 200
        assert c.get("/api/feedback").json()["count"] == 3


def test_ratings_steer_the_rule_curation(data_dir, monkeypatch):
    from dayfold.db import session_scope
    from dayfold.models import ArticleRating, Provider, utcnow
    from dayfold.pipeline.curate import candidates, preferences
    from dayfold.settings import get_section, set_section

    with session_scope() as s:
        add_article(s, "nasa", "Rocket launch scheduled for the lunar mission")
        add_article(s, "noaa", "Hurricane season forecast for the Atlantic coast")
    with session_scope() as s:
        pid = {p.slug: p.id for p in s.scalars(select(Provider))}
        for i in range(4):
            s.add(ArticleRating(provider_id=pid["noaa"], section="ciencia", title=f"Hurricane warning {i}",
                                value=1, rated_at=utcnow()))
            s.add(ArticleRating(provider_id=pid["nasa"], section="espaco", title=f"Rocket delay {i}",
                                value=-1, rated_at=utcnow()))

    def scores(use_feedback: bool) -> dict[str, float]:
        with session_scope() as s:
            set_section(s, "curation", {"use_feedback": use_feedback})
            cur = get_section(s, "curation")
            logs: list[str] = []
            cands = candidates(s, cur, logs.append, preferences(s, cur, logs.append))
            return {c.article.title.split()[0]: c.score for c in cands}

    plain, learned = scores(False), scores(True)
    assert learned["Hurricane"] > plain["Hurricane"]
    assert learned["Rocket"] < plain["Rocket"]


def test_title_terms_keep_exact_folding():
    from dayfold.pipeline.curate import tokens
    from dayfold.pipeline.feedback import STOPWORDS, title_terms

    titles = [
        "Rocket launch to the Moon with astronauts",
        "Governo anuncia saúde pública",
        "Trump’s — big test",
        "Ação, coração & nação!",
        "word—word",
    ]
    for title in titles:
        expected = {t for t in tokens(title) if t not in STOPWORDS and not t.isdigit()}
        assert title_terms(title) == expected


def test_feedback_summary_is_cached_and_refreshes_on_every_change(data_dir, monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy import select

    from dayfold.app import app
    from dayfold.db import session_scope
    from dayfold.models import ArticleRating, Provider
    from dayfold.pipeline import feedback as fb

    generate(monkeypatch, [("nasa", "Rocket launch to the Moon with astronauts"),
                           ("noaa", "Hurricane season forecast for the Atlantic coast"),
                           ("python-insider", "Python release brings faster interpreter")])

    calls = 0
    compute = fb._compute_preferences

    def counting(session):
        nonlocal calls
        calls += 1
        return compute(session)

    monkeypatch.setattr(fb, "_compute_preferences", counting)

    with TestClient(app) as c:
        ed_id = c.get("/api/overview").json()["latest_edition"]["id"]
        arts = c.get(f"/api/editions/{ed_id}").json()["articles"]
        assert c.put(f"/api/editions/{ed_id}/ratings", json={"ratings": {
            arts[0]["id"]: 1, arts[1]["id"]: -1, arts[2]["id"]: 0}}).status_code == 200

        first = c.get("/api/feedback").json()
        assert (first["count"], first["positive"], first["neutral"], first["negative"]) == (3, 1, 1, 1)
        assert calls == 1
        assert c.get("/api/feedback").json() == first
        assert calls == 1  # unchanged ratings: served from the in-process cache

        # Updating a rating changes the fingerprint and the summary.
        c.put(f"/api/editions/{ed_id}/ratings", json={"ratings": {arts[1]["id"]: 0}})
        updated = c.get("/api/feedback").json()
        assert (updated["positive"], updated["neutral"], updated["negative"]) == (1, 2, 0)
        assert calls == 2

        # A row inserted outside the API (tests, tools) is picked up too.
        with session_scope() as s:
            pid = s.scalar(select(Provider.id).where(Provider.slug == "nasa"))
            s.add(ArticleRating(provider_id=pid, section="ciencia", title="Fresh story about rockets",
                                value=1))
        inserted = c.get("/api/feedback").json()
        assert inserted["count"] == 4 and inserted["positive"] == 2
        assert calls == 3

        # Clearing a rating removes it from the totals.
        c.put(f"/api/editions/{ed_id}/ratings", json={"ratings": {arts[0]["id"]: None}})
        cleared = c.get("/api/feedback").json()
        assert cleared["count"] == 3 and cleared["positive"] == 1
        assert calls == 4

        # Deleting the edition keeps the ratings (and does not change the summary).
        assert c.delete(f"/api/editions/{ed_id}").status_code == 200
        assert c.get("/api/feedback").json() == cleared


def test_switched_off_source_leaves_the_candidates(data_dir):
    from dayfold.db import session_scope
    from dayfold.models import Provider
    from dayfold.pipeline.curate import candidates
    from dayfold.settings import get_section

    with session_scope() as s:
        add_article(s, "nasa", "Rocket launch scheduled for the lunar mission")
        add_article(s, "noaa", "Hurricane season forecast for the Atlantic coast")
    with session_scope() as s:
        s.scalar(select(Provider).where(Provider.slug == "noaa")).enabled = False
    with session_scope() as s:
        cands = candidates(s, get_section(s, "curation"), lambda _: None)
        titles = [c.article.title for c in cands]
    assert any(t.startswith("Rocket") for t in titles)
    assert not any(t.startswith("Hurricane") for t in titles)
