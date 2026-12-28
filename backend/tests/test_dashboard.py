"""Dashboard delivery: compressed responses, web font MIME types and cached, versioned covers."""

from __future__ import annotations

import io
import os
from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select


def _cover(path: Path, shade: int, size: tuple[int, int] = (600, 800)) -> Path:
    """A noisy grayscale cover, so a thumbnail is clearly smaller than its source."""
    w, h = size
    img = Image.new("L", (w, h))
    img.putdata([(x * 7 + y * 13 + shade) % 256 for y in range(h) for x in range(w)])
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="PNG")
    return path


def _edition(cover: Path, number: int = 1, copies: list[tuple[int, Path]] | None = None) -> int:
    from dayfold.db import session_scope
    from dayfold.models import Edition, EditionStatus, ReaderEdition

    with session_scope() as s:
        ed = Edition(number=number, edition_date=date(2026, 11, 17) + timedelta(days=number),
                     title="Dayfold", status=EditionStatus.READY, headline="Today",
                     cover_path=str(cover), epub_path=str(cover))
        s.add(ed)
        s.flush()
        for reader_id, reader_cover in copies or []:
            s.add(ReaderEdition(edition_id=ed.id, reader_id=reader_id,
                                cover_path=str(reader_cover), epub_path=str(reader_cover)))
        return ed.id


def test_api_json_is_gzipped_but_png_is_not(data_dir):
    from dayfold.app import app

    cover = _cover(data_dir / "covers" / "cover.png", 1)
    ids = [_edition(cover, number=i + 1) for i in range(12)]

    with TestClient(app) as c:
        r = c.get("/api/editions", headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200
        assert r.headers.get("content-encoding") == "gzip"
        assert "accept-encoding" in r.headers.get("vary", "").lower()
        assert len(r.json()) == 12

        # Tiny replies avoid the compression cost; already-compressed images always do.
        assert c.get("/api/health", headers={"Accept-Encoding": "gzip"}).headers.get("content-encoding") is None
        img = c.get(f"/api/editions/{ids[0]}/cover.png", headers={"Accept-Encoding": "gzip"})
        assert img.status_code == 200
        assert img.headers.get("content-encoding") is None


def test_woff2_fonts_are_served_as_web_fonts(data_dir, monkeypatch):
    """The Docker image has no MIME database; the app registers WOFF2 itself."""
    import mimetypes

    from dayfold import app as app_module

    # Match the slim container image, where the system has no .woff2 mapping.
    if hasattr(mimetypes, "_db"):  # Python 3.13+
        monkeypatch.setattr(mimetypes, "_db", mimetypes.MimeTypes())
    else:
        monkeypatch.setattr(mimetypes, "types_map", {})
        monkeypatch.setattr(mimetypes, "common_types", {})
    assert mimetypes.guess_type("Chomsky.woff2")[0] != "font/woff2"
    app_module._register_font_mime_types()

    with TestClient(app_module.app) as c:
        r = c.get("/fonts/web/Chomsky.woff2")
        assert r.status_code == 200
        assert r.headers["content-type"] == "font/woff2"


def test_cover_thumbnail_is_cached_revalidated_versioned_and_rebuilt(data_dir):
    from dayfold.app import app

    cover = _cover(data_dir / "covers" / "cover.png", 1)
    eid = _edition(cover)

    with TestClient(app) as c:
        full = c.get(f"/api/editions/{eid}/cover.png")
        thumb = c.get(f"/api/editions/{eid}/cover.png?w=240&v=123")
        assert full.status_code == 200 and thumb.status_code == 200
        assert thumb.headers["content-type"].startswith("image/png")
        assert len(thumb.content) < len(full.content)
        assert Image.open(io.BytesIO(thumb.content)).size == (240, 320)
        cached = cover.with_name("cover.w240.png")
        assert cached.exists()

        # A versioned URL is immutable; a plain one is revalidated after a short while.
        assert "immutable" in thumb.headers["cache-control"]
        assert c.get(f"/api/editions/{eid}/cover.png?w=240").headers["cache-control"] == (
            "public, max-age=300")

        # ETag and Last-Modified both answer conditional requests with an empty 304.
        etag = thumb.headers["etag"]
        again = c.get(f"/api/editions/{eid}/cover.png?w=240&v=123",
                      headers={"If-None-Match": etag})
        assert again.status_code == 304 and again.content == b""
        lastmod = thumb.headers["last-modified"]
        assert c.get(f"/api/editions/{eid}/cover.png?w=240",
                     headers={"If-Modified-Since": lastmod}).status_code == 304

        # Widths outside the safe range (or not numbers) are rejected.
        for bad in ("0", "50", "900", "abc"):
            assert c.get(f"/api/editions/{eid}/cover.png?w={bad}").status_code == 422

        listed = next(e for e in c.get("/api/editions").json() if e["id"] == eid)
        assert isinstance(listed["cover_rev"], int)
        before_rev = listed["cover_rev"]

        # Rewriting the cover makes the old thumbnail stale and changes the revision.
        _cover(cover, 120)
        future = max(cover.stat().st_mtime_ns, cached.stat().st_mtime_ns) + 1_000_000_000
        os.utime(cover, ns=(future, future))
        changed = c.get(f"/api/editions/{eid}/cover.png?w=240",
                        headers={"If-None-Match": etag})
        assert changed.status_code == 200 and changed.content != thumb.content
        assert changed.headers["etag"] != etag
        after_rev = next(e["cover_rev"] for e in c.get("/api/editions").json() if e["id"] == eid)
        assert after_rev != before_rev
        assert c.get(f"/api/editions/{eid}").json()["cover_rev"] == after_rev


def test_thumbnails_follow_reader_copies_and_missing_covers_are_404(data_dir):
    from dayfold.app import app
    from dayfold.db import session_scope
    from dayfold.models import Reader

    cover = _cover(data_dir / "covers" / "cover.png", 1)
    ana_cover = _cover(data_dir / "covers" / "r-1" / "cover.png", 60)
    bruno_cover = _cover(data_dir / "covers" / "r-2" / "cover.png", 180)
    with session_scope() as s:
        readers = list(s.scalars(select(Reader).order_by(Reader.id)))
        if len(readers) < 2:
            s.add(Reader(name="Bruno", position=1))
            s.flush()
            readers = list(s.scalars(select(Reader).order_by(Reader.id)))
        ids = [r.id for r in readers[:2]]
    eid = _edition(cover, copies=[(ids[0], ana_cover), (ids[1], bruno_cover)])
    missing_id = _edition(data_dir / "covers" / "missing.png")

    with TestClient(app) as c:
        ana = c.get(f"/api/editions/{eid}/cover.png?reader_id={ids[0]}&w=240")
        bruno = c.get(f"/api/editions/{eid}/cover.png?reader_id={ids[1]}&w=240")
        assert ana.status_code == bruno.status_code == 200
        assert ana.content != bruno.content and ana.headers["etag"] != bruno.headers["etag"]
        assert Image.open(io.BytesIO(ana.content)).size == (240, 320)
        assert ana_cover.with_name("cover.w240.png").exists()
        assert bruno_cover.with_name("cover.w240.png").exists()
        assert c.get(f"/api/editions/{eid}/cover.png?reader_id=99999").status_code == 404
        assert c.get(f"/api/editions/{missing_id}/cover.png?w=240").status_code == 404
        assert c.get(f"/api/editions/{missing_id}/cover.png").status_code == 404
