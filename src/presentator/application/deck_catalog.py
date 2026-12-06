"""What the lobby shows of the decks and sources this instance holds.

Which decks a viewer sees, what a deck page and a source page say, and which
file is delivered as the talk are decided here; nothing here pulls or builds.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from presentator.application.source_state import (
    SHORT_COMMIT,
    deck_state_of,
    listed_source,
    shown_run,
    source_named,
)
from presentator.contracts.decks import (
    Artefacts,
    BuildAttempt,
    Deck,
    DeckPage,
    ListedDeck,
    ListedSource,
    ShownAttempt,
    Source,
    SourceDeck,
    SourcePage,
    is_a_plain_folder_name,
)
from presentator.ports.decks import (
    BuildRunner,
    DeckStore,
    SourceRuns,
    SourceStore,
    ToolchainThemes,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class DeckCatalog:
    """Every read the lobby and the talk host have over the decks they know."""

    sources: SourceStore
    store: DeckStore
    builder: BuildRunner
    source_runs: SourceRuns
    toolchain_themes: ToolchainThemes

    def shown_source(self, name: str, *, viewer: str) -> SourcePage | None:
        """What that source's page says, its deck chips the viewer's own decks."""
        source = source_named(self.sources, name)
        if source is None:
            return None
        listed = self._listed_source(source)
        return SourcePage(
            name=listed.name,
            url=listed.url,
            folder=source.folder,
            access=listed.access,
            state=listed.state,
            reason=listed.reason,
            fetched_at=listed.fetched_at,
            public_key=source.public_key,
            runs=tuple(shown_run(run) for run in self.source_runs.recent(source.id)),
            decks=tuple(
                SourceDeck(slug=deck.slug, title=deck.title)
                for deck in sorted(
                    (
                        deck
                        for deck in self.store.all()
                        if deck.source_id == source.id and deck.is_owned_by(viewer)
                    ),
                    key=lambda deck: deck.title,
                )
            ),
        )

    def listed_sources(self) -> tuple[ListedSource, ...]:
        """Each source as the list shows it, reading the newest run only.

        No run is never-fetched and a successful newest run is reachable; a
        failed one carries its state, reason and instant, worded by
        `source_state_of`.
        """
        return tuple(self._listed_source(source) for source in self.sources.all())

    def listed(self, *, viewer: str) -> tuple[ListedDeck, ...]:
        """The viewer's own decks, newest changed first, reading no source.

        A page view costs a read, never a pull: what the source carries is the
        refresh's business.
        """
        newest_first = sorted(
            (deck for deck in self.store.all() if deck.is_owned_by(viewer)),
            key=lambda deck: (-deck.changed_at.timestamp(), deck.slug),
        )
        return tuple(
            ListedDeck(
                slug=deck.slug,
                title=deck.title,
                state=deck_state_of(deck),
                changed_at=deck.changed_at,
            )
            for deck in newest_first
        )

    def _owned(self, slug: str, viewer: str) -> Deck | None:
        """The deck, or nothing for an unknown slug and for another account's."""
        deck = self.store.get(slug)
        return deck if deck is not None and deck.is_owned_by(viewer) else None

    def page(self, slug: str, *, viewer: str) -> DeckPage | None:
        """What that deck's page says, or nothing while the viewer has no such deck.

        The commit named is the one the delivered talk was built from, not the
        one the source carries now: a person reads it to see whether their push
        is in what is on the screen (line 7), and while nothing is built there
        is nothing on the screen but what the source last carried.
        """
        deck = self._owned(slug, viewer)
        if deck is None:
            return None
        built = deck.build
        return DeckPage(
            slug=deck.slug,
            title=deck.title,
            source=self._address_of(deck),
            commit=(deck.commit if built is None else built.commit)[:SHORT_COMMIT],
            built_at=None if built is None else built.built_at,
            state=deck_state_of(deck),
            attempt=self._shown(deck.attempt),
            themes=self.toolchain_themes.names(),
        )

    def _shown(self, attempt: BuildAttempt | None) -> ShownAttempt | None:
        """What the page says about the build that ran last, while one has run.

        The commit is shortened the way the delivered one is: a person reads
        both off the same screen to see which push is which.
        """
        if attempt is None:
            return None
        return ShownAttempt(
            commit=attempt.commit[:SHORT_COMMIT],
            started_at=attempt.started_at,
            outcome=attempt.outcome,
            failure=attempt.failure,
        )

    def _address_of(self, deck: Deck) -> str | None:
        """The address of the source that carried this deck, never another's."""
        return next(
            (item.url for item in self.sources.all() if item.id == deck.source_id),
            None,
        )

    def built_talk(self, slug: str, *, viewer: str) -> Path | None:
        """The directory the viewer's deck's talk is delivered from, while built.

        A store that does not answer for a run this process holds no copy of
        raises `BuildStoreUnavailableError`, here and for the PDF.
        """
        kept = self._kept(slug, viewer)
        return None if kept is None else kept.directory

    def exported_pdf(self, slug: str, *, viewer: str) -> Path | None:
        """The file the deck's PDF is handed over as, while one is exported.

        A slug that is not a folder's plain name names no deck here: the export
        is offered under that name, so a separator, a quote, or a line break in
        it would otherwise reach the answer's own header.
        """
        kept = self._kept(slug, viewer) if is_a_plain_folder_name(slug) else None
        return None if kept is None else kept.pdf

    def _kept(self, slug: str, viewer: str) -> Artefacts | None:
        """What the viewer's deck's build left, fetched from the store on first ask."""
        deck = self._owned(slug, viewer)
        if deck is None or deck.build is None:
            return None
        return self.builder.kept(deck.build)

    def open_build_file(self, written: Path) -> BinaryIO | None:
        """A file a build wrote, opened to be delivered, or nothing if it is not one."""
        return self.builder.read(written)

    def source_address(self, *, viewer: str) -> str | None:
        """The git address an empty list names, while the viewer has one source.

        With a second source of their own there is no single address the list
        could name, so it says only that it is empty.
        """
        sources = [source for source in self.sources.all() if source.owner_id == viewer]
        return sources[0].url if len(sources) == 1 else None

    def _listed_source(self, source: Source) -> ListedSource:
        """The row for that source, derived from its newest run and nothing else."""
        return listed_source(source, self.source_runs.newest(source.id))
