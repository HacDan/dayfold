import io
import re
import zipfile
from pathlib import Path

from dayfold.edition.cover import CoverData, render_cover
from dayfold.edition.epub import EditionDoc, build_epub
from dayfold.games.generators import crossword, seeded, sudoku, wordle, wordsearch


def test_cover_and_epub(tmp_path: Path):
    cover = render_cover(CoverData(title="Dayfold", masthead_font="chomsky", tagline="t", long_date="Hoje",
                                   weather=["Springfield · Overcast · High 43°F · Low 37°F",
                                            "Sunrise 06:49 · Sunset 16:25"],
                                   number_label="Nº 1", year_label="Ano I", daily_label="Diária",
                                   headline="Manchete de teste", secondary=[("Mundo", "Outra")]),
                         tmp_path / "cover.png")
    games = []
    for kind, fn in (("sudoku", lambda r: sudoku(r)), ("wordle", lambda r: wordle(r)), ("wordsearch", lambda r: wordsearch(r)),
                     ("crossword", lambda r: crossword(r))):
        p, s = fn(seeded("t", kind))
        games.append({"kind": kind, "title": kind, "puzzle": p, "solution": s})
    art = {"id": 1, "title": "Manchete", "subtitle": None, "author": "A", "date_label": "hoje", "provider": "P",
           "url": "https://x.org", "url_short": "x.org", "paragraphs": ["Um", "Dois"], "excerpt": None,
           "section_name": "Brasil"}
    doc = EditionDoc(identifier="dayfold-test", lang="pt", title="Dayfold", tagline="t", long_date="Hoje",
                     short_date="hoje", iso_date="2026-01-01", number_label="Nº 1", year_label="Ano I",
                     masthead_font="chomsky", typography={"masthead": 3, "headline": 2, "title": 1.4, "subtitle": 1,
                                                          "body": 1, "line_height": 1.5},
                     cover_path=cover,
                     sections=[{"slug": "mundo", "name": "Mundo", "file": "sec_mundo.xhtml",
                                "articles": [dict(art, id=2, excerpt="Excerto", paragraphs=[])]}],
                     games=games)
    import copy

    native_doc = copy.deepcopy(doc)
    path = build_epub(doc, tmp_path / "e.epub")
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        assert "EPUB/solutions.xhtml" in names and "EPUB/front.xhtml" not in names
        assert any(n.endswith("Chomsky.otf") for n in names)
        assert "dayfold://game/0" in z.read("EPUB/game_0.xhtml").decode()
        assert "crossword_3.png" in z.read("EPUB/game_3.xhtml").decode()

        # the cover is the front page: reading starts there and turns straight to the news
        opf = z.read("EPUB/content.opf").decode()
        itemrefs = re.findall(r"<itemref[^>]*/>", opf)
        assert 'idref="cover"' in itemrefs[0] and "linear" not in itemrefs[0]
        assert 'idref="sec-mundo"' in itemrefs[1]
        assert "EPUB/cover.xhtml" in names and 'properties="cover-image"' in opf

    # native Kindle variant: no KOReader links, answers only after the warning page
    from dataclasses import replace

    native = build_epub(replace(native_doc, native=True, test_checklist=True), tmp_path / "n.epub")
    with zipfile.ZipFile(native) as z:
        pages = {n: z.read(n).decode() for n in z.namelist() if n.endswith(".xhtml")}
        opf = z.read("EPUB/content.opf").decode()
    assert not any("dayfold://" in body for body in pages.values())
    assert "EPUB/kindle_test.xhtml" in pages and "EPUB/answers_ahead.xhtml" in pages
    spine = re.findall(r'<itemref idref="([^"]+)"', opf)
    assert spine.index("answers-ahead") < spine.index("solutions")
    assert spine.index("colophon") < spine.index("answers-ahead")
    assert all(spine.index(i) > spine.index("answers-ahead") for i in spine if i.startswith("wordle-"))


def test_the_masthead_size_setting_sizes_the_cover(data_dir, monkeypatch):
    """The Newspaper masthead slider reaches the cover, as a multiple of the default size."""
    import pytest
    from edition_helpers import capture_cover, generate

    from dayfold.edition.cover import cover_masthead_scale
    from dayfold.settings import TYPE_RANGES

    default = TYPE_RANGES["masthead"][1]
    assert cover_masthead_scale(default) == 1.0  # without a setting the masthead is its default

    covers = capture_cover(monkeypatch)
    generate(monkeypatch, [("nasa", "Telescope maps the edge of the solar system")],
             typography={"masthead": 4.4})
    assert covers
    assert all(c.masthead_scale == pytest.approx(4.4 / default) for c in covers)


def test_the_cover_masthead_scale_stays_inside_the_slider_range():
    """A size from outside the slider cannot blow the masthead up or collapse it."""
    from dayfold.edition.cover import cover_masthead_scale
    from dayfold.settings import TYPE_RANGES

    lo, default, hi = TYPE_RANGES["masthead"]
    assert cover_masthead_scale(hi * 10) == hi / default
    assert cover_masthead_scale(0) == lo / default


def test_epub_reuses_puzzle_pngs_across_builds(tmp_path: Path):
    """The same puzzle is encoded once, not once per EPUB variant or reader."""
    import copy

    from PIL import Image

    from dayfold.edition import puzzles

    cover = render_cover(CoverData(title="Dayfold", masthead_font="chomsky", tagline="t", long_date="Hoje",
                                   number_label="Nº 1", year_label="Ano I", daily_label="Diária",
                                   headline="Manchete de teste"),
                         tmp_path / "cover.png")
    games = []
    for kind, fn in (("sudoku", lambda r: sudoku(r)), ("crossword", lambda r: crossword(r))):
        p, s = fn(seeded("cache-test", kind))
        games.append({"kind": kind, "title": kind, "puzzle": p, "solution": s})
    doc = EditionDoc(identifier="dayfold-test", lang="pt", title="Dayfold", tagline="t", long_date="Hoje",
                     short_date="hoje", iso_date="2026-01-01", number_label="Nº 1", year_label="Ano I",
                     masthead_font="chomsky", typography={"masthead": 3, "headline": 2, "title": 1.4,
                                                          "subtitle": 1, "body": 1, "line_height": 1.5},
                     cover_path=cover, sections=[], games=games)
    second = copy.deepcopy(doc)

    puzzles._sudoku_png.cache_clear()
    puzzles._crossword_png.cache_clear()
    first_epub = build_epub(doc, tmp_path / "first.epub")
    sudoku_after_first = puzzles._sudoku_png.cache_info()
    crossword_after_first = puzzles._crossword_png.cache_info()
    build_epub(second, tmp_path / "second.epub")
    sudoku_after_second = puzzles._sudoku_png.cache_info()
    crossword_after_second = puzzles._crossword_png.cache_info()

    # Two images for each puzzle kind: puzzle grid and solution.
    assert sudoku_after_first.misses == 2 and crossword_after_first.misses == 2
    # The second EPUB gets the same bytes from the cache: no new PNG encodes.
    assert sudoku_after_second.misses == sudoku_after_first.misses
    assert crossword_after_second.misses == crossword_after_first.misses
    assert sudoku_after_second.hits - sudoku_after_first.hits == 2
    assert crossword_after_second.hits - crossword_after_first.hits == 2

    # The cached bytes are the same valid images both builds embed.
    with zipfile.ZipFile(first_epub) as first, zipfile.ZipFile(tmp_path / "second.epub") as second_zip:
        images = [n for n in first.namelist() if n.endswith(("sudoku_0.png", "crossword_1.png"))]
        assert images
        for name in images:
            assert first.read(name) == second_zip.read(name)
            with Image.open(io.BytesIO(first.read(name))) as im:
                assert im.format == "PNG" and im.mode == "L"


def test_png_saves_do_not_spend_optimize_effort(tmp_path: Path, monkeypatch):
    """optimize=True made Pillow retry many zlib strategies (10x slower) for <5% fewer bytes."""
    from PIL import Image

    from dayfold.edition import images, puzzles
    from dayfold.edition.puzzles import crossword_png, sudoku_png

    calls: list[dict] = []
    original = Image.Image.save

    def spy(self, fp, format=None, **kw):  # noqa: A002 - mirrors Pillow's signature
        calls.append(dict(kw))
        return original(self, fp, format, **kw)

    monkeypatch.setattr(Image.Image, "save", spy)
    puzzles._sudoku_png.cache_clear()
    puzzles._crossword_png.cache_clear()
    images.to_eink_png(Image.new("L", (40, 60), 200), tmp_path / "cover.png")
    p, s = sudoku(seeded("png-save-test", "sudoku"))
    sudoku_png(p["grid"])
    cg, _ = crossword(seeded("png-save-test", "crossword"))
    crossword_png(cg["grid"], cg["numbers"])

    assert len(calls) == 3
    assert all(not kw.get("optimize") for kw in calls)

    # Encoding without optimize keeps the exact pixels: only the zlib effort differs.
    from PIL import Image as PILImage

    img = PILImage.new("L", (120, 90), 0)
    buf_a, buf_b = io.BytesIO(), io.BytesIO()
    img.save(buf_a, "PNG", optimize=True)
    img.save(buf_b, "PNG")
    assert PILImage.open(io.BytesIO(buf_a.getvalue())).tobytes() == \
        PILImage.open(io.BytesIO(buf_b.getvalue())).tobytes()
