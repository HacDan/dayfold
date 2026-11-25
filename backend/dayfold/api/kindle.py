"""Native Kindle (no jailbreak): Send to Kindle by e-mail, downloads and the test edition."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_session
from ..delivery.kindle_mail import KindleMailError, check_configured, send_and_record
from ..edition.i18n import book_title
from ..i18n import tr
from ..models import Edition, EditionStatus, Reader
from ..pipeline.generate import kindle_epub_path, kindle_test_epub, retypeset
from ..settings import get_section
from .auth import require_admin, require_reader
from .editions import paper_filename, reader_paper

router = APIRouter(prefix="/api/kindle", tags=["kindle"], dependencies=[Depends(require_admin)])
feed = APIRouter(tags=["feed"])

EPUB = "application/epub+zip"


def _latest(session: Session) -> Edition:
    e = session.scalar(select(Edition).where(Edition.status == EditionStatus.READY)
                       .order_by(Edition.edition_date.desc(), Edition.id.desc()).limit(1))
    if not e or not e.epub_path:
        raise HTTPException(404, tr("nenhuma edição pronta", "no edition is ready"))
    return e


def native_epub(session: Session, e: Edition, reader: Reader | None = None, *,
                rebuild: bool = True) -> Path:
    """The native Kindle EPUB for an edition (with or without puzzles, per the settings).
    Editions typeset before this feature get their variants on first use, unless ``rebuild`` is
    off: a download may recompose the edition, sending it must not (see ``send``)."""
    if reader is not None:
        epub_path = reader_paper(session, e, reader)[0]
        if epub_path is None:
            raise HTTPException(404, tr("este leitor não tem esta edição", "this reader has no copy of this edition"))
    else:
        epub_path = e.epub_path
    games = get_section(session, "kindle").native_games
    path = kindle_epub_path(epub_path, games)
    if rebuild and not path.exists():
        retypeset(e.id)
    return path


def _subject(session: Session, e: Edition) -> str:
    return book_title(e.title or "Dayfold", e.edition_date, get_section(session, "newspaper").language)


class SendIn(BaseModel):
    edition_id: int | None = None
    reader_id: int | None = None


@router.post("/send")
def send(body: SendIn, session: Session = Depends(get_session)) -> dict:
    e = session.get(Edition, body.edition_id) if body.edition_id else _latest(session)
    if not e:
        raise HTTPException(404, tr("edição não encontrada", "edition not found"))
    reader = session.get(Reader, body.reader_id) if body.reader_id is not None else None
    if body.reader_id is not None and reader is None:
        raise HTTPException(404, tr("leitor não encontrado", "reader not found"))
    # The paper sent is the chosen reader's own, never the first reader's by default: another
    # person's front page is not a fallback, and a reader without a copy has nothing to send.
    if reader is not None:
        if reader_paper(session, e, reader)[0] is None:
            raise HTTPException(404, tr("este leitor não tem esta edição",
                                        "this reader has no copy of this edition"))
    elif not e.epub_path:
        raise HTTPException(400, tr("edição sem EPUB para enviar", "edition has no EPUB to send"))
    # Before native_epub(): it can re-typeset an edition whose Kindle variant predates the
    # feature, and a missing mail setup must not rebuild the paper on its way to an error.
    try:
        check_configured(get_section(session, "kindle"))
    except KindleMailError as exc:
        raise HTTPException(400, str(exc)) from exc
    path = native_epub(session, e, reader, rebuild=False)
    if not path.exists():  # printed before the Kindle variants existed: recomposing is the user's call
        raise HTTPException(400, tr("esta edição foi impressa antes da versão Kindle: use “Recompor” e envie de novo",
                                    "this edition was printed before the Kindle version: "
                                    "use “Re-typeset” and send again"))
    try:
        # The attachment says whose copy it is, so two readers' papers stay apart in the library.
        name = paper_filename(session, path, reader)
        return {"message": send_and_record(session, path, _subject(session, e), name)}
    except KindleMailError as exc:
        raise HTTPException(400, str(exc)) from exc


class TestIn(BaseModel):
    send: bool = False


@router.post("/test")
def test_edition(body: TestIn, session: Session = Depends(get_session)) -> dict:
    e = _latest(session)
    path = kindle_test_epub(e.id)
    out = {"download": "/api/kindle/test.epub", "file": path.name, "message": None}
    if body.send:
        subject = _subject(session, e) + tr(" (teste)", " (test)")
        try:
            out["message"] = send_and_record(session, path, subject)
        except KindleMailError as exc:
            raise HTTPException(400, str(exc)) from exc
    return out


@router.get("/test.epub")
def download_test(session: Session = Depends(get_session)) -> FileResponse:
    e = _latest(session)
    path = Path(e.epub_path).with_name(Path(e.epub_path).stem + ".kindle-test.epub")
    if not path.exists():
        raise HTTPException(404, tr("gere a edição de teste antes", "generate the test edition first"))
    return FileResponse(path, media_type=EPUB, filename=path.name)


@router.get("/latest.epub")
def download_latest(reader_id: int | None = None,
                    session: Session = Depends(get_session)) -> FileResponse:
    """The latest paper for the manual Send to Kindle: the chosen reader's own copy.

    Without a reader it is the edition's own EPUB, as before. An unknown reader, or one without
    a copy of the edition, is a 404: another person's front page is not a fallback."""
    reader = session.get(Reader, reader_id) if reader_id is not None else None
    if reader_id is not None and reader is None:
        raise HTTPException(404, tr("leitor não encontrado", "reader not found"))
    path = native_epub(session, _latest(session), reader)
    return FileResponse(path, media_type=EPUB, filename=paper_filename(session, path, reader))


@feed.get("/feed/latest.kindle.epub")
def feed_latest_native(reader: Reader = Depends(require_reader),
                       session: Session = Depends(get_session)) -> FileResponse:
    path = native_epub(session, _latest(session), reader)
    return FileResponse(path, media_type=EPUB, filename=paper_filename(session, path, reader))
