"""One deck's PDF download and the talk the talk host delivers.

The lobby app is the deck's page and the lobby serves the download; the talk
host serves the talk, and the page links there. The address names a deck; what
that deck's row names is the run the talk is served from and the download
hands over, out of this process's copy of the store. Nothing a request carries
ever becomes part of a path: Starlette's static files resolve every asset below
the build directory and refuse whatever would leave it, a path that is not a
file is the application's `index.html`, and the export is the run's PDF. The
session guard in front of the whole lobby covers the download.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from mimetypes import guess_type
from pathlib import Path
from typing import BinaryIO, Final

from agents.tools import not_an_agent_tool
from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from logline import set_route
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse
from starlette.staticfiles import NotModifiedResponse
from starlette.types import Receive, Scope, Send

from presentator.api.admission import gated_person
from presentator.api.deck_api import deck_routes
from presentator.application.deck_catalog import DeckCatalog
from presentator.contracts.decks import (
    DECK_PATH,
    TALK_PAGE,
    BuildStoreUnavailableError,
)

_DECK_PAGE: Final = f"{DECK_PATH}/{{slug}}"
_DECK_PDF: Final = f"{_DECK_PAGE}/pdf"
_PDF_TYPE: Final = "application/pdf"
_SAVED_AS: Final = "{slug}.pdf"
_UNKNOWN_TYPE: Final = "application/octet-stream"
_READS: Final = frozenset({"GET", "HEAD"})
_THE_OPEN_FILE: Final = "/proc/self/fd/{descriptor}"


@dataclass(frozen=True, slots=True, kw_only=True)
class _DeckPdf:
    """The download of a deck's exported PDF."""

    catalog: DeckCatalog
    not_found: Callable[[Request], Response]

    def pdf(self, request: Request, slug: str) -> Response:
        """Hand over the file this deck's row names, saved under the deck's name.

        The address names the deck, never the file: the path comes from the row
        the slug is looked up in, and a slug that could not be a file's name has
        already stopped that lookup.
        """
        try:
            export = self.catalog.exported_pdf(slug, viewer=gated_person(request).id)
        except BuildStoreUnavailableError:
            return Response(status_code=HTTPStatus.SERVICE_UNAVAILABLE)
        file = None if export is None else self.catalog.open_build_file(export)
        if file is None:
            return self.not_found(request)
        return _OpenedFile(
            file,
            media_type=_PDF_TYPE,
            filename=_SAVED_AS.format(slug=slug),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class _BuiltTalk:
    """Delivers the deck's built talk: its projector view, presenter view, assets."""

    catalog: DeckCatalog

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve the asset below the deck's build directory that the path names.

        A Slidev build is one single-page application: the presenter is a
        client-side route of the same `index.html` as the projector, not a
        second file. A path that is not a file under the talk is that
        application, so a wrong address under a deck is not an inventory of
        what the build wrote. A deck of another account is no deck, and a
        WebSocket has no session decision before it, so it is closed unread.
        """
        if scope["type"] != "http":
            await send({"type": "websocket.close"})
            return
        # The request line names the deck's address, never the path of a file.
        set_route(scope, _DECK_PAGE)
        viewer = gated_person(Request(scope)).id
        # The first ask in this process fetches the talk from the store.
        try:
            directory = await run_in_threadpool(
                self.catalog.built_talk, scope["path_params"]["slug"], viewer=viewer
            )
        except BuildStoreUnavailableError:
            await Response(status_code=HTTPStatus.SERVICE_UNAVAILABLE)(
                scope, receive, send
            )
            return
        if directory is None:
            await Response(status_code=HTTPStatus.NOT_FOUND)(scope, receive, send)
            return
        # Which directory a deck delivers from is a row, not a setting, so the
        # files are rooted per request rather than once at startup.
        await TalkFiles(directory, self.catalog)(scope, receive, send)


class TalkFiles(StaticFiles):
    """A Slidev single-page application: its files, then its `index.html`."""

    def __init__(self, directory: Path, catalog: DeckCatalog) -> None:
        """Root the files at one deck's built `directory`."""
        # The sweep can remove the directory at any moment after a request read
        # it from its row; `StaticFiles` raises `RuntimeError` for a missing
        # root when it is built and when it checks its configuration, so both
        # checks are left out and a missing file answers 404 through `_opened`.
        super().__init__(directory=directory, check_dir=False)
        self._root = directory
        self._catalog = catalog

    async def check_config(self) -> None:
        """Skip the one-off directory check; see `__init__`."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        """Serve a real file, or the application for any path still inside the talk.

        A file is what the build port opened without following a link, so a
        name that is a link, a directory, or nothing is not a file here, and a
        wrong address under the talk is the application like any other.
        """
        if scope["method"] not in _READS:
            raise HTTPException(status_code=HTTPStatus.METHOD_NOT_ALLOWED)
        if _leaves_the_talk(self._root, path):
            raise HTTPException(status_code=HTTPStatus.NOT_FOUND)
        name, file = await run_in_threadpool(self._opened, path)
        response = _OpenedFile(
            file,
            media_type=guess_type(name)[0] or _UNKNOWN_TYPE,
        )
        if self.is_not_modified(response.headers, Headers(scope=scope)):
            response.close()
            return NotModifiedResponse(response.headers)
        return response

    def _opened(self, path: str) -> tuple[str, BinaryIO]:
        """That file of the talk, or else the talk's own `index.html`."""
        for name in (path, TALK_PAGE):
            file = self._catalog.open_build_file(self._root / name)
            if file is not None:
                return name, file
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND)


class _OpenedFile(FileResponse):
    """A file answered from the descriptor it was opened as, with FileResponse's HTTP.

    Ranges, conditional headers, `HEAD` and the saved-as name are Starlette's
    own; only where the bytes come from differs. The descriptor is the file
    that was checked, so it is read through the kernel's name for it, never
    through the path it was found by.
    """

    def __init__(
        self,
        file: BinaryIO,
        *,
        media_type: str,
        filename: str | None = None,
    ) -> None:
        self._file = file
        super().__init__(
            _THE_OPEN_FILE.format(descriptor=file.fileno()),
            media_type=media_type,
            filename=filename,
            stat_result=os.fstat(file.fileno()),
        )

    def close(self) -> None:
        self._file.close()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with self._file:
            await super().__call__(scope, receive, send)


def _leaves_the_talk(directory: Path, path: str) -> bool:
    """Whether resolving this path would step outside the talk's directory."""
    return not (directory / path).resolve().is_relative_to(directory.resolve())


def add_deck_pages(
    lobby: FastAPI,
    *,
    catalog: DeckCatalog,
    talk_origin: str,
    not_found: Callable[[Request], Response],
) -> None:
    """Give the lobby the deck's PDF download and its JSON facts.

    The page itself is the lobby app's; a download no deck stands under is
    answered by `not_found`. The views are at `talk_origin`.
    """
    download = _DeckPdf(catalog=catalog, not_found=not_found)
    lobby.add_api_route(
        _DECK_PDF,
        download.pdf,
        methods=["GET"],
        openapi_extra=not_an_agent_tool(
            reason="A file download, which no tool answers."
        ),
    )
    lobby.include_router(deck_routes(catalog=catalog, talk_origin=talk_origin))


def add_talk_mount(app: FastAPI, *, catalog: DeckCatalog) -> None:
    """Serve the owner's built talk under the deck's address, on the talk host."""
    app.mount(_DECK_PAGE, _BuiltTalk(catalog=catalog), name="talk")
