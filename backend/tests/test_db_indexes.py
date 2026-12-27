"""Indexes, forward migration and the queries that depend on them."""

from __future__ import annotations

from sqlalchemy import func, inspect, select, text

EXPECTED_INDEXES = {
    "edition_articles": {"ix_edition_articles_edition_position", "ix_edition_articles_article"},
    "editions": {"ix_editions_status_date"},
    "scraper_versions": {"ix_scraper_versions_provider_version"},
    "article_ratings": {"ix_article_ratings_rated_at"},
}


def _indexes(engine) -> dict[str, set[str]]:
    insp = inspect(engine)
    return {table: {ix["name"] for ix in insp.get_indexes(table)} for table in EXPECTED_INDEXES}


def test_indexes_exist_and_are_added_to_an_existing_database(data_dir):
    from dayfold.db import get_engine, init_db

    engine = get_engine()
    for table, names in EXPECTED_INDEXES.items():
        assert names <= _indexes(engine)[table]
    # A database created before these indexes existed has the tables but not the indexes:
    # booting the app must add them without losing data.
    with engine.begin() as conn:
        for names in EXPECTED_INDEXES.values():
            for name in names:
                conn.execute(text(f"DROP INDEX {name}"))
    for table, names in EXPECTED_INDEXES.items():
        assert not names & _indexes(engine)[table]

    init_db()

    found = _indexes(engine)
    for table, names in EXPECTED_INDEXES.items():
        assert names <= found[table], (table, found[table])


def test_provider_list_matches_detail_and_keeps_latest_version(data_dir):
    from fastapi.testclient import TestClient

    from dayfold.app import app
    from dayfold.db import session_scope
    from dayfold.models import Provider, ScraperStatus, ScraperVersion

    with session_scope() as s:
        p = s.scalar(select(Provider).order_by(Provider.id).limit(1))
        max_v = s.scalar(select(func.max(ScraperVersion.version))
                         .where(ScraperVersion.provider_id == p.id)) or 0
        empty = Provider(slug="empty-feed", name="Empty Feed", base_url="https://example.org",
                         category="mundo")
        s.add(empty)
        active = ScraperVersion(provider_id=p.id, version=max_v + 1, strategy="rss", spec={},
                                status=ScraperStatus.READY, origin="manual", log=[])
        latest = ScraperVersion(provider_id=p.id, version=max_v + 2, strategy="rss", spec={},
                                status=ScraperStatus.DISABLED, origin="manual", log=[])
        s.add_all([active, latest])
        s.flush()
        p.active_version_id = active.id
        pid, empty_id = p.id, empty.id

    with TestClient(app) as c:
        listed = {row["id"]: row for row in c.get("/api/providers").json()}
        detail = c.get(f"/api/providers/{pid}").json()
        for key in ("active_version_id", "active_version", "latest_status", "latest_version"):
            assert listed[pid][key] == detail[key]
        assert listed[pid]["active_version"]["version"] == max_v + 1
        assert listed[pid]["latest_status"] == "DISABLED"
        assert listed[pid]["latest_version"] == max_v + 2
        # A provider with no versions yet is listed with no active or latest version.
        assert listed[empty_id]["active_version"] is None
        assert listed[empty_id]["latest_status"] is None
        assert listed[empty_id]["latest_version"] is None

        rows = [r for r in c.get("/api/scrapers").json() if r["provider_id"] == pid]
        assert [r["version"] for r in rows][:2] == [max_v + 2, max_v + 1]
        assert rows[0]["provider_name"] == detail["name"] and not rows[0]["is_active"]
        assert rows[1]["is_active"]
