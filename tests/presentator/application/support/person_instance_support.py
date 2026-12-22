"""Two people on fakes, each with every kind of row, shared by the person tests."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from pydantic import SecretStr

from presentator.application.people import People
from presentator.contracts.decks import Source
from presentator.contracts.models import Role, User
from presentator.contracts.preferences import PersonPreferences, ThemeChoice
from tests.presentator.application.support.decks_support import (
    DecksFakes,
    a_folder,
    a_source,
    decks_over,
    having,
)
from tests.presentator.application.support.fakes import (
    CountedSessions,
    FakeDeckFolders,
    FakePersonPreferencesStore,
    FakeSourceStore,
    FakeUserStore,
    FrozenClock,
)
from tests.support.deck_owners import DeckOwners
from tests.support.people import a_session_id

THE_PERSON = User(id="the-person", username="pia", role=Role.ADMIN)
ANOTHER = User(id="another-person", username="ben", role=Role.USER)
_A_SHORT_WAIT = timedelta(milliseconds=50)
_NOW = datetime(2026, 1, 15, 9, tzinfo=UTC)


def _owned_by(owner: User, name: str) -> Source:
    return replace(a_source(name, identifier=f"{name}-id"), owner_id=owner.id)


@dataclass
class Instance:
    """An instance holding two people, each with every kind of row."""

    people: People
    decks: DeckOwners
    fakes: DecksFakes
    users: FakeUserStore
    sessions: CountedSessions
    preferences: FakePersonPreferencesStore
    folders: FakeDeckFolders
    session_ids: dict[str, str]

    def state(self) -> tuple[object, ...]:
        return (
            tuple(self.users.get(person.id) for person in (THE_PERSON, ANOTHER)),
            tuple(
                self.sessions.summaries_for_user(person.id)
                for person in (THE_PERSON, ANOTHER)
            ),
            tuple(
                self.sessions.load(session_id)
                for session_id in self.session_ids.values()
            ),
            dict(self.preferences.chosen),
            dict(self.fakes.key_drafts.drafts),
            tuple(self.decks.refresh.sources.all()),
            dict(self.fakes.store.kept),
            tuple(self.fakes.source_runs.recorded),
            list(self.fakes.builder.removed),
            list(self.folders.forgotten),
        )


def _stocked(
    source_store: FakeSourceStore | None,
    sources: tuple[Source, ...],
) -> FakeSourceStore:
    if source_store is None:
        return having(*sources)
    source_store.sources.extend(sources)
    return source_store


def _signed_in(
    users: FakeUserStore,
    sessions: CountedSessions,
    fakes: DecksFakes,
) -> dict[str, str]:
    """Add both people, each with a session and a key draft; session id by person."""
    clock = FrozenClock(instant=_NOW)
    session_ids = {person.id: a_session_id() for person in (THE_PERSON, ANOTHER)}
    for person in (THE_PERSON, ANOTHER):
        users.add(person)
        sessions.create(
            person.id,
            session_id=session_ids[person.id],
            now=clock.now(),
            expires_at=clock.now() + timedelta(hours=1),
            refresh_token=None,
            id_token=SecretStr("an-id-token"),
            account_language=None,
            account_theme=None,
        )
        fakes.key_drafts.mint(person.id, at=clock.now())
    return session_ids


def an_instance(
    *,
    folders: FakeDeckFolders | None = None,
    fakes: DecksFakes | None = None,
    source_store: FakeSourceStore | None = None,
) -> Instance:
    resolved = DecksFakes() if fakes is None else fakes
    persons_sources = (_owned_by(THE_PERSON, "decks"), _owned_by(THE_PERSON, "talks"))
    anothers_source = _owned_by(ANOTHER, "notes")
    mirror = FakeDeckFolders() if folders is None else folders
    for source in (*persons_sources, anothers_source):
        mirror.carried[source.id] = (a_folder(f"{source.name}-deck"),)
    decks = decks_over(
        mirror=mirror,
        sources=_stocked(source_store, (*persons_sources, anothers_source)),
        fakes=resolved,
    )
    decks.refresh.refresh()
    users = FakeUserStore()
    sessions = CountedSessions(users.accounts)
    session_ids = _signed_in(users, sessions, resolved)
    preferences = FakePersonPreferencesStore(
        chosen={
            person.id: PersonPreferences(theme=ThemeChoice.DARK)
            for person in (THE_PERSON, ANOTHER)
        },
    )
    return Instance(
        people=People(
            refresh=decks.refresh,
            sources=decks.ports.sources,
            store=decks.ports.store,
            source_runs=decks.ports.source_runs,
            accounts=users,
            preferences=preferences,
            key_drafts=resolved.key_drafts,
            lock_wait=_A_SHORT_WAIT,
        ),
        decks=decks,
        fakes=resolved,
        users=users,
        sessions=sessions,
        preferences=preferences,
        folders=mirror,
        session_ids=session_ids,
    )
