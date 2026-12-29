"""The Sources list and page, Fetch now, the key draft, check, create and removal.

A source's webhook secret comes back only in the answer to create or renew,
and an access token or private key never comes back, so no answer here carries
one. Instants come from the stored runs; a client words how long ago they were.
"""

from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Final, NamedTuple

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, SecretStr, WithJsonSchema

from presentator.api.admission import administration_is_no_tool, gated_admin
from presentator.api.hooks import hook_url
from presentator.api.problems import (
    FixedType,
    ProblemDetails,
    ProblemError,
    problem_beside_validation,
    problem_response,
)
from presentator.application.deck_catalog import DeckCatalog
from presentator.application.source_onboarding import (
    RESERVED_SOURCE_NAME,
    NewSourceDraft,
    SourceOnboarding,
    SourceRefusal,
)
from presentator.application.source_refresh import SourceRefresh
from presentator.application.source_removal import (
    SourceRemovalRefusal,
    SourceRemovalRefused,
    SourceRemovalStale,
)
from presentator.application.source_state import connection_state_of
from presentator.contracts.decks import (
    AccessKind,
    ConnectionCheckResult,
    ShownSourceRun,
    SourceRunFailure,
    SourceRunOutcome,
    SourceState,
    access_kind_of,
)
from presentator.contracts.models import User

_SOURCES: Final = "/api/sources"
_SOURCE: Final = f"{_SOURCES}/{{name}}"
_FETCH: Final = f"{_SOURCE}/fetch"
_ACCESS: Final = f"{_SOURCE}/access"
_WEBHOOK_SECRET: Final = f"{_SOURCE}/webhook-secret"
_REMOVAL: Final = f"{_SOURCE}/removal"
_KEY_DRAFT: Final = f"{_SOURCES}/{RESERVED_SOURCE_NAME}/key-draft"
_CHECK: Final = f"{_SOURCES}/{RESERVED_SOURCE_NAME}/check"
_KIND: Final = f"{_SOURCES}/{RESERVED_SOURCE_NAME}/kind"
_REFUSED: Final = HTTPStatus.UNPROCESSABLE_ENTITY
_REFUSED_TYPE: Final = (
    "tag:hallucinai.de,2026-09-08:presentator/problems/source-refused"
)
_STALE_TYPE: Final = (
    "tag:hallucinai.de,2026-09-08:presentator/problems/source-removal-stale"
)
_REMOVAL_REFUSED_TYPE: Final = (
    "tag:hallucinai.de,2026-09-08:presentator/problems/source-removal-refused"
)


class SourceSummary(BaseModel):
    """One source of the list: where it is, how it stands and when it was fetched."""

    model_config = ConfigDict(frozen=True)

    name: str
    url: str
    access: AccessKind | None
    state: SourceState
    reason: SourceRunFailure | None
    fetched_at: datetime | None
    owned_by_viewer: bool


class SourceListView(BaseModel):
    """Every source of the instance, in the owner's order."""

    sources: list[SourceSummary]


class SourceRunView(BaseModel):
    """One poll of a source: when, how it ended and why it did not succeed."""

    model_config = ConfigDict(frozen=True)

    outcome: SourceRunOutcome
    state: SourceState
    at: datetime
    commit: str | None
    reason: SourceRunFailure | None


class SourceFetchView(BaseModel):
    """What a fetch changed; no run means another refresh held the lock."""

    model_config = ConfigDict(frozen=True)

    run: SourceRunView | None
    decks_built: int
    builds_failed: int
    decks_removed: int


def _run_view(run: ShownSourceRun) -> SourceRunView:
    return SourceRunView(
        outcome=run.outcome,
        state=run.state,
        at=run.at,
        commit=run.commit,
        reason=run.reason,
    )


class SourceDeckView(BaseModel):
    """A deck the source carries."""

    model_config = ConfigDict(frozen=True)

    slug: str
    title: str


class SourceView(SourceSummary):
    """One source with its newest runs and the viewer's own decks from it."""

    hook_url: str
    folder: str
    public_key: str | None
    runs: list[SourceRunView]
    decks: list[SourceDeckView]


class AccessRenewal(BaseModel):
    """The new HTTPS token, or null for an SSH source, which renews its own pair."""

    model_config = ConfigDict(frozen=True)

    secret: SecretStr | None


class KeyDraftView(BaseModel):
    """An admin's draft deploy key: the id to bind and the half to install."""

    model_config = ConfigDict(frozen=True)

    id: str
    public_key: str


class SourceAddress(BaseModel):
    """An address as typed, before anything decides what it needs."""

    model_config = ConfigDict(frozen=True)

    url: str


class AddressAccessView(BaseModel):
    """The access the address names, or null when it names none."""

    model_config = ConfigDict(frozen=True)

    access: AccessKind | None


class SourceProbe(BaseModel):
    """The address and credential of a source that is not stored yet."""

    model_config = ConfigDict(frozen=True)

    url: str
    secret: SecretStr | None
    key_draft_id: str | None

    def in_the_owners_form(self) -> OwnersForm:
        """The secret and the draft id, null as "", as the fingerprint binds them."""
        return OwnersForm(_owners_secret(self.secret), self.key_draft_id or "")


class OwnersForm(NamedTuple):
    """A probe's credential and key draft as the owner takes them: text only."""

    secret: str
    key_draft_id: str


def _owners_secret(secret: SecretStr | None) -> str:
    return "" if secret is None else secret.get_secret_value()


class NewSource(SourceProbe):
    """A checked source to store: the probe, its name and the check's fingerprint."""

    name: str
    fingerprint: str
    folder: str = ""
    owner: str = ""


class CreatedSourceView(BaseModel):
    """The new source and the webhook secret, which no other answer carries."""

    model_config = ConfigDict(frozen=True)

    name: str
    hook_url: str
    webhook_secret: str


class WebhookSecretView(BaseModel):
    """The renewed webhook secret, which no other answer carries."""

    model_config = ConfigDict(frozen=True)

    webhook_secret: str


class ConnectionCheckView(BaseModel):
    """What a probe found; `detail` is git's own first line, not presentator's."""

    model_config = ConfigDict(frozen=True)

    state: SourceState
    failure: SourceRunFailure | None
    commit: str | None
    detail: str | None
    fingerprint: str | None

    @classmethod
    def of(cls, checked: ConnectionCheckResult) -> ConnectionCheckView:
        """The wire form of the owner's result."""
        return cls(
            state=connection_state_of(checked),
            failure=checked.failure,
            commit=checked.commit,
            detail=checked.detail,
            fingerprint=checked.fingerprint,
        )


class SourceRefusedProblem(ProblemDetails):
    """A source the application would not take, and the reason code why."""

    type: Annotated[str, FixedType(_REFUSED_TYPE)] = _REFUSED_TYPE
    reason: Annotated[
        SourceRefusal,
        WithJsonSchema(
            {"type": "string", "enum": [each.value for each in SourceRefusal]}
        ),
    ]


class SourceRemovalStaleProblem(ProblemDetails):
    """The counts a removal was confirmed with no longer stand: the current ones."""

    type: Annotated[str, FixedType(_STALE_TYPE)] = _STALE_TYPE
    deck_count: int
    run_count: int


class SourceRemovalRefusedProblem(ProblemDetails):
    """A removal that deleted no row, and the reason code why."""

    type: Annotated[str, FixedType(_REMOVAL_REFUSED_TYPE)] = _REMOVAL_REFUSED_TYPE
    reason: Annotated[
        SourceRemovalRefusal,
        WithJsonSchema(
            {"type": "string", "enum": [each.value for each in SourceRemovalRefusal]}
        ),
    ]


class SourceRemovalPreview(BaseModel):
    """What removing a source takes with it: its decks and the runs it keeps."""

    model_config = ConfigDict(frozen=True)

    deck_count: int
    run_count: int


@dataclass(frozen=True, slots=True, kw_only=True)
class _SourceData:
    """Answers the Sources data to an admin, reading through the owner."""

    catalog: DeckCatalog
    refresh: SourceRefresh
    onboarding: SourceOnboarding

    def source_list(
        self, admin: Annotated[User, Depends(gated_admin)]
    ) -> SourceListView:
        return SourceListView(
            sources=[
                SourceSummary(
                    name=source.name,
                    url=source.url,
                    access=source.access,
                    state=source.state,
                    reason=source.reason,
                    fetched_at=source.fetched_at,
                    owned_by_viewer=source.owned_by_viewer,
                )
                for source in self.catalog.listed_sources(viewer=admin.id)
            ]
        )

    def source(
        self, request: Request, name: str, admin: Annotated[User, Depends(gated_admin)]
    ) -> SourceView:
        page = self.catalog.shown_source(name, viewer=admin.id)
        if page is None:
            raise ProblemError(HTTPStatus.NOT_FOUND)
        return SourceView(
            name=page.name,
            url=page.url,
            access=page.access,
            state=page.state,
            reason=page.reason,
            fetched_at=page.fetched_at,
            owned_by_viewer=page.owned_by_viewer,
            hook_url=hook_url(request, page.name),
            folder=page.folder,
            public_key=page.public_key,
            runs=[_run_view(run) for run in page.runs],
            decks=[
                SourceDeckView(slug=deck.slug, title=deck.title) for deck in page.decks
            ],
        )

    def removal(self, name: str) -> SourceRemovalPreview:
        preview = self.refresh.removal(name)
        if preview is None:
            raise ProblemError(HTTPStatus.NOT_FOUND)
        return SourceRemovalPreview(
            deck_count=preview.deck_count, run_count=preview.run_count
        )

    def remove(
        self,
        name: str,
        deck_count: Annotated[int, Query(ge=0)],
        run_count: Annotated[int, Query(ge=0)],
    ) -> Response:
        removed = self.refresh.remove_source(
            name, expected_deck_count=deck_count, expected_run_count=run_count
        )
        if removed is None:
            raise ProblemError(HTTPStatus.NOT_FOUND)
        if isinstance(removed, SourceRemovalRefused):
            raise ProblemError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                SourceRemovalRefusedProblem(reason=removed.reason),
            )
        if isinstance(removed, SourceRemovalStale):
            raise ProblemError(
                HTTPStatus.CONFLICT,
                SourceRemovalStaleProblem(
                    deck_count=removed.current.deck_count,
                    run_count=removed.current.run_count,
                ),
            )
        return Response(status_code=HTTPStatus.NO_CONTENT)

    def fetch_now(self, name: str) -> SourceFetchView:
        fetched = self.refresh.refresh_named(name)
        if fetched is None:
            raise ProblemError(HTTPStatus.NOT_FOUND)
        return SourceFetchView(
            run=None if fetched.run is None else _run_view(fetched.run),
            decks_built=fetched.decks_built,
            builds_failed=fetched.builds_failed,
            decks_removed=fetched.decks_removed,
        )

    def renew_access(
        self,
        name: str,
        renewal: AccessRenewal,
        admin: Annotated[User, Depends(gated_admin)],
    ) -> Response:
        if not self.onboarding.renew_access(name, _owners_secret(renewal.secret)):
            if self.catalog.shown_source(name, viewer=admin.id) is None:
                raise ProblemError(HTTPStatus.NOT_FOUND)
            raise ProblemError(HTTPStatus.UNPROCESSABLE_ENTITY)
        return Response(status_code=HTTPStatus.NO_CONTENT)

    def renew_webhook_secret(self, name: str) -> WebhookSecretView:
        secret = self.onboarding.renew_webhook(name)
        if secret is None:
            raise ProblemError(HTTPStatus.NOT_FOUND)
        return WebhookSecretView(webhook_secret=secret)

    def key_draft(self, admin: Annotated[User, Depends(gated_admin)]) -> KeyDraftView:
        draft = self.onboarding.source_key_draft(owner_id=admin.id)
        return KeyDraftView(id=draft.id, public_key=draft.public_key)

    def address_access(self, address: SourceAddress) -> AddressAccessView:
        return AddressAccessView(access=access_kind_of(address.url.strip()))

    def check_connection(
        self, probe: SourceProbe, admin: Annotated[User, Depends(gated_admin)]
    ) -> ConnectionCheckView:
        secret, key_draft_id = probe.in_the_owners_form()
        checked = self.onboarding.check_connection(
            url=probe.url,
            secret=secret,
            prover_id=admin.id,
            key_draft_id=key_draft_id,
        )
        if isinstance(checked, SourceRefusal):
            raise ProblemError(_REFUSED, SourceRefusedProblem(reason=checked))
        return ConnectionCheckView.of(checked)

    def _owner_of(self, typed: str, admin: User) -> str | None:
        """The id the typed username names; the creating admin's when it is empty."""
        named = typed.strip(" ")
        if named in {"", admin.username}:
            return admin.id
        return self.onboarding.member_id_named(named)

    def create(
        self,
        request: Request,
        new: NewSource,
        response: Response,
        admin: Annotated[User, Depends(gated_admin)],
    ) -> CreatedSourceView:
        owner_id = self._owner_of(new.owner, admin)
        if owner_id is None:
            raise ProblemError(
                _REFUSED, SourceRefusedProblem(reason=SourceRefusal.UNKNOWN_OWNER)
            )
        secret, key_draft_id = new.in_the_owners_form()
        added = self.onboarding.add_source(
            NewSourceDraft(
                name=new.name,
                url=new.url,
                secret=secret,
                fingerprint=new.fingerprint,
                key_draft_id=key_draft_id,
                folder=new.folder,
            ),
            owner_id=owner_id,
            prover_id=admin.id,
        )
        if isinstance(added, SourceRefusal):
            raise ProblemError(_REFUSED, SourceRefusedProblem(reason=added))
        response.headers["Location"] = _SOURCE.format(name=added.source.name)
        return CreatedSourceView(
            name=added.source.name,
            hook_url=hook_url(request, added.source.name),
            webhook_secret=added.webhook_secret,
        )


def _add_removal_routes(router: APIRouter, data: _SourceData) -> None:
    forbidden = problem_response(HTTPStatus.FORBIDDEN)
    not_found = forbidden | problem_response(HTTPStatus.NOT_FOUND)
    router.add_api_route(
        _REMOVAL,
        data.removal,
        methods=["GET"],
        responses=not_found,
        openapi_extra=administration_is_no_tool(),
    )
    router.add_api_route(
        _SOURCE,
        data.remove,
        methods=["DELETE"],
        status_code=HTTPStatus.NO_CONTENT,
        responses=not_found
        | problem_response(HTTPStatus.CONFLICT, SourceRemovalStaleProblem)
        | problem_response(
            HTTPStatus.INTERNAL_SERVER_ERROR, SourceRemovalRefusedProblem
        ),
        openapi_extra=administration_is_no_tool(),
    )


def _add_collection_routes(router: APIRouter, data: _SourceData) -> None:
    forbidden = problem_response(HTTPStatus.FORBIDDEN)
    router.add_api_route(
        _SOURCES,
        data.source_list,
        methods=["GET"],
        responses=forbidden,
        openapi_extra=administration_is_no_tool(),
    )
    router.add_api_route(
        _SOURCES,
        data.create,
        methods=["POST"],
        status_code=HTTPStatus.CREATED,
        responses=forbidden,
        openapi_extra=problem_beside_validation(SourceRefusedProblem)
        | administration_is_no_tool(),
    )


def _add_draft_routes(router: APIRouter, data: _SourceData) -> None:
    forbidden = problem_response(HTTPStatus.FORBIDDEN)
    router.add_api_route(
        _KEY_DRAFT,
        data.key_draft,
        methods=["POST"],
        responses=forbidden,
        openapi_extra=administration_is_no_tool(),
    )
    router.add_api_route(
        _CHECK,
        data.check_connection,
        methods=["POST"],
        responses=forbidden,
        openapi_extra=problem_beside_validation(SourceRefusedProblem)
        | administration_is_no_tool(),
    )
    router.add_api_route(
        _KIND,
        data.address_access,
        methods=["POST"],
        responses=forbidden,
        openapi_extra=administration_is_no_tool(),
    )


def source_api_routes(
    *, catalog: DeckCatalog, refresh: SourceRefresh, onboarding: SourceOnboarding
) -> APIRouter:
    """The router that answers the Sources data to an admin."""
    data = _SourceData(catalog=catalog, refresh=refresh, onboarding=onboarding)
    forbidden = problem_response(HTTPStatus.FORBIDDEN)
    not_found = forbidden | problem_response(HTTPStatus.NOT_FOUND)
    router = APIRouter(dependencies=[Depends(gated_admin)])
    _add_collection_routes(router, data)
    router.add_api_route(
        _SOURCE,
        data.source,
        methods=["GET"],
        responses=not_found,
        openapi_extra=administration_is_no_tool(),
    )
    _add_removal_routes(router, data)
    router.add_api_route(
        _FETCH,
        data.fetch_now,
        methods=["POST"],
        responses=not_found,
        openapi_extra=administration_is_no_tool(),
    )
    router.add_api_route(
        _ACCESS,
        data.renew_access,
        methods=["POST"],
        status_code=HTTPStatus.NO_CONTENT,
        responses=not_found,
        openapi_extra=problem_beside_validation() | administration_is_no_tool(),
    )
    router.add_api_route(
        _WEBHOOK_SECRET,
        data.renew_webhook_secret,
        methods=["POST"],
        responses=not_found,
        openapi_extra=administration_is_no_tool(),
    )
    _add_draft_routes(router, data)
    return router
