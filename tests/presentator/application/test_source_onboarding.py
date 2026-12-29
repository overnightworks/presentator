"""Adding a source, renewing its secrets, and taking a webhook for it."""

import hashlib
from dataclasses import replace
from datetime import timedelta

import pytest

from presentator.application.source_onboarding import (
    AddedSource,
    NewSourceDraft,
    SourceRefusal,
)
from presentator.contracts.decks import (
    DRAFT_MAX_AGE,
    AccessKind,
    ConnectionCheckResult,
    Source,
    SourceRunFailure,
    SourceRunOutcome,
    SourceWrite,
    access_kind_of,
)
from tests.presentator.application.support.decks_support import (
    HTTPS_SOURCE,
    HTTPS_URL,
    NOW,
    OWNER,
    READ_ONLY,
    SOURCE,
    DecksFakes,
    confirmed,
    decks_over,
    having,
    probed,
)
from tests.presentator.application.support.fakes import (
    ConnectionCheckerThatMustNotRun,
    DeckFoldersThatMustNotRun,
    FakeConnectionChecker,
    FakeSourceRunStore,
    FakeSourceStore,
    FrozenClock,
)
from tests.support.deck_owners import DeckOwners


def _add(
    decks: DeckOwners,
    *,
    name: str = "talks",
    url: str = HTTPS_URL,
    secret: str = READ_ONLY,
) -> AddedSource | SourceRefusal:
    checked = decks.onboarding.check_connection(
        url=url,
        secret=secret,
        prover_id=OWNER,
        key_draft_id="",
    )
    fingerprint = (
        "" if isinstance(checked, SourceRefusal) else checked.fingerprint or ""
    )
    return _add_on_proof(
        decks, name=name, url=url, secret=secret, fingerprint=fingerprint
    )


_UNPROVEN_DRAFT = NewSourceDraft(
    name="talks", url=HTTPS_URL, secret=READ_ONLY, fingerprint=""
)


def _add_on_proof(decks: DeckOwners, **fields: str) -> AddedSource | SourceRefusal:
    """Add the draft with these fields changed as the owner, whatever a check issues."""
    return decks.onboarding.add_source(
        replace(_UNPROVEN_DRAFT, **fields), owner_id=OWNER, prover_id=OWNER
    )


def test_a_reachable_check_carries_a_fingerprint_a_refused_one_does_not() -> None:
    reachable = probed(decks_over())
    refused_answer = ConnectionCheckResult(
        failure=SourceRunFailure.REFUSED, commit=None, detail=None
    )
    refused = probed(
        decks_over(
            fakes=DecksFakes(checker=FakeConnectionChecker(answer=refused_answer))
        )
    )

    assert reachable.failure is None
    assert reachable.fingerprint is not None
    assert refused.failure is SourceRunFailure.REFUSED
    assert refused.fingerprint is None


def test_adding_a_source_stores_it_fetches_it_and_returns_a_webhook_secret() -> None:
    store = having()
    run_store = FakeSourceRunStore()
    decks = decks_over(sources=store, fakes=DecksFakes(source_runs=run_store))

    added = _add(decks)

    assert isinstance(added, AddedSource)
    assert added.source.name == "talks"
    assert added.source.url == HTTPS_URL
    assert added.source.ref == "main"
    assert added.source.owner_id == OWNER
    assert added.webhook_secret != READ_ONLY
    stored_hash = store.hook_secret_hash("talks")
    assert stored_hash is not None
    assert (
        stored_hash.hex() == hashlib.sha256(added.webhook_secret.encode()).hexdigest()
    )
    assert run_store.newest(added.source.id) is not None


_SSH_URL = "git@example.invalid:talks.git"


def test_opening_add_reuses_a_young_draft_and_mints_a_fresh_one_once_stale() -> None:
    clock = FrozenClock(instant=NOW)
    decks = decks_over(fakes=DecksFakes(clock=clock))

    first = decks.onboarding.source_key_draft(owner_id=OWNER)
    second = decks.onboarding.source_key_draft(owner_id=OWNER)

    assert second.id == first.id

    clock.advance(by=DRAFT_MAX_AGE + timedelta(seconds=1))

    aged_out = decks.onboarding.source_key_draft(owner_id=OWNER)
    assert aged_out.id != first.id


def test_an_ssh_create_binds_the_shown_draft_and_deletes_it() -> None:
    store = having()
    decks = decks_over(sources=store)
    draft = decks.onboarding.source_key_draft(owner_id=OWNER)

    checked = probed(decks, url=_SSH_URL, secret="", key_draft_id=draft.id)
    added = _add_on_proof(
        decks,
        fingerprint=checked.fingerprint or "",
        url=_SSH_URL,
        secret="",
        key_draft_id=draft.id,
    )

    assert isinstance(added, AddedSource)
    assert added.source.public_key == draft.public_key
    assert (
        decks.refresh.key_drafts.unconsumed_for(OWNER, newer_than=NOW - DRAFT_MAX_AGE)
        is None
    )


def test_an_ssh_create_without_its_own_check_proof_is_refused() -> None:
    decks = decks_over(sources=having())
    draft = decks.onboarding.source_key_draft(owner_id=OWNER)

    refused = _add_on_proof(decks, url=_SSH_URL, secret="", key_draft_id=draft.id)

    assert refused is SourceRefusal.NOT_CHECKED
    assert decks.onboarding.source_key_draft(owner_id=OWNER).id == draft.id


def test_an_ssh_check_proof_cannot_be_used_by_another_admin() -> None:
    decks = decks_over(sources=having())
    owned = decks.onboarding.source_key_draft(owner_id=OWNER)
    checked = probed(decks, url=_SSH_URL, secret="", key_draft_id=owned.id)
    another_owner = "another admin entirely"
    other_draft = decks.onboarding.source_key_draft(owner_id=another_owner)

    refused = decks.onboarding.add_source(
        NewSourceDraft(
            name="talks",
            url=_SSH_URL,
            secret="",
            fingerprint=checked.fingerprint or "",
            key_draft_id=other_draft.id,
        ),
        owner_id=another_owner,
        prover_id=another_owner,
    )

    assert refused is SourceRefusal.NOT_CHECKED


def test_a_foreign_or_missing_draft_id_is_refused_and_mints_a_fresh_one() -> None:
    decks = decks_over()
    someone_elses_draft = decks.refresh.key_drafts.mint(
        "another admin entirely", at=NOW
    )

    refused = _add_on_proof(
        decks, url=_SSH_URL, secret="", key_draft_id=someone_elses_draft.id
    )

    assert refused is SourceRefusal.DEPLOY_KEY_UNAVAILABLE
    fresh = decks.onboarding.source_key_draft(owner_id=OWNER)
    assert fresh.id != someone_elses_draft.id


def test_an_https_create_leaves_the_admins_draft_untouched() -> None:
    decks = decks_over(sources=having())
    draft = decks.onboarding.source_key_draft(owner_id=OWNER)

    added = _add(decks)

    assert isinstance(added, AddedSource)
    assert decks.onboarding.source_key_draft(owner_id=OWNER).id == draft.id


@pytest.mark.parametrize(
    ("name", "url", "secret", "reason"),
    [
        pytest.param(
            "Talks",
            HTTPS_URL,
            READ_ONLY,
            SourceRefusal.MALFORMED_NAME,
            id="uppercase",
        ),
        pytest.param(
            "new",
            HTTPS_URL,
            READ_ONLY,
            SourceRefusal.MALFORMED_NAME,
            id="the form's own path",
        ),
        pytest.param(
            "-talks",
            HTTPS_URL,
            READ_ONLY,
            SourceRefusal.MALFORMED_NAME,
            id="leading hyphen",
        ),
        pytest.param(
            "t" * 65,
            HTTPS_URL,
            READ_ONLY,
            SourceRefusal.MALFORMED_NAME,
            id="too long",
        ),
        pytest.param(
            "talks",
            "https://user:token@git.example.invalid/talks.git",
            READ_ONLY,
            SourceRefusal.UNKNOWN_ACCESS,
            id="password in the URL",
        ),
        pytest.param(
            "talks",
            "http://git.example.invalid/talks.git",
            READ_ONLY,
            SourceRefusal.UNKNOWN_ACCESS,
            id="http URL",
        ),
        pytest.param(
            "talks",
            "https://git.example.invalid/talks.git\x00evil",
            READ_ONLY,
            SourceRefusal.UNKNOWN_ACCESS,
            id="nul in the URL",
        ),
        pytest.param(
            "talks",
            "https://git.example.invalid/talks.git\nevil",
            READ_ONLY,
            SourceRefusal.UNKNOWN_ACCESS,
            id="newline in the URL",
        ),
        pytest.param(
            "talks",
            "https://git.example.invalid/talks.git\tevil",
            READ_ONLY,
            SourceRefusal.UNKNOWN_ACCESS,
            id="tab in the URL",
        ),
        pytest.param(
            "talks",
            "https://[::1/r.git",
            READ_ONLY,
            SourceRefusal.UNKNOWN_ACCESS,
            id="unclosed bracket in an https URL",
        ),
        pytest.param(
            "talks",
            "ssh://git@[dead.beef]/r.git",
            "",
            SourceRefusal.UNKNOWN_ACCESS,
            id="bracket holding a name in an ssh URL",
        ),
    ],
)
def test_a_draft_that_cannot_be_a_source_is_refused(
    name: str,
    url: str,
    secret: str,
    reason: SourceRefusal,
) -> None:
    store = having()

    refused = _add(
        decks_over(sources=store),
        name=name,
        url=url,
        secret=secret,
    )
    assert refused is reason
    assert store.all() == ()


def test_refusing_a_control_character_url_leaves_other_sources_to_poll() -> None:
    store = having()
    run_store = FakeSourceRunStore()
    decks = decks_over(sources=store, fakes=DecksFakes(source_runs=run_store))
    added = _add(decks)
    assert isinstance(added, AddedSource)

    refused = _add(
        decks,
        name="evil",
        url="https://git.example.invalid/talks.git\x00evil",
    )

    assert refused is SourceRefusal.UNKNOWN_ACCESS
    assert store.all() == (added.source,)

    decks.refresh.refresh()

    run = run_store.newest(added.source.id)
    assert run is not None
    assert run.outcome is SourceRunOutcome.SUCCESS
    assert [source.name for source in decks.catalog.listed_sources(viewer=OWNER)] == [
        "talks"
    ]


def test_a_duplicate_name_or_url_is_refused() -> None:
    first = having()
    decks = decks_over(sources=first)
    assert isinstance(_add(decks), AddedSource)

    assert (
        _add(decks, url="https://git.example.invalid/other.git")
        is SourceRefusal.DUPLICATE_NAME
    )
    assert _add(decks, name="other") is SourceRefusal.DUPLICATE_URL


_A_DIFFERENT_SECRET = "a-different-secret-" + "than-was-checked"


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_secret_on_https_is_checked_and_stored_as_no_secret(blank: str) -> None:
    store = having()
    added = _add(decks_over(sources=store), secret=blank)
    assert isinstance(added, AddedSource)
    assert tuple(store.secrets.values()) == ("",)


def test_a_source_never_checked_for_these_values_is_refused() -> None:
    store = having()
    decks = decks_over(sources=store)

    refused = _add_on_proof(decks)

    assert refused is SourceRefusal.NOT_CHECKED
    assert store.all() == ()


def test_a_fingerprint_from_a_different_secret_is_refused() -> None:
    store = having()
    decks = decks_over(sources=store)
    checked = probed(decks)
    assert checked.fingerprint is not None

    refused = _add_on_proof(
        decks, fingerprint=checked.fingerprint, secret=_A_DIFFERENT_SECRET
    )

    assert refused is SourceRefusal.NOT_CHECKED
    assert store.all() == ()


def test_a_hook_call_with_the_stored_secret_refreshes_that_source() -> None:
    store = having()
    run_store = FakeSourceRunStore()
    decks = decks_over(sources=store, fakes=DecksFakes(source_runs=run_store))
    added = _add(decks)
    assert isinstance(added, AddedSource)

    assert decks.onboarding.accept_hook(added.source.name, added.webhook_secret)
    assert run_store.newest(added.source.id) is not None


def test_an_insert_that_lost_the_race_is_a_duplicate_name() -> None:
    class StoreThatRejectsWrites(FakeSourceStore):
        def add(self, write: SourceWrite) -> Source | None:
            del write
            return None

    assert _add(decks_over(sources=StoreThatRejectsWrites())) is (
        SourceRefusal.DUPLICATE_NAME
    )


def test_a_hook_call_with_the_wrong_secret_or_name_is_refused() -> None:
    store = having()
    decks = decks_over(sources=store)
    added = _add(decks)
    assert isinstance(added, AddedSource)

    assert not decks.onboarding.accept_hook(added.source.name, "guessed")
    assert not decks.onboarding.accept_hook("no-such-source", added.webhook_secret)
    assert not decks.onboarding.accept_hook(added.source.name, "")


def test_renewing_the_access_secret_stores_the_new_value() -> None:
    store = having(HTTPS_SOURCE)
    decks = decks_over(sources=store)

    assert decks.onboarding.renew_access(HTTPS_SOURCE.name, "the-new-token")
    assert store.secrets[HTTPS_SOURCE.id] == "the-new-token"


def test_renewing_an_ssh_sources_deploy_key_needs_no_input_or_remote_operation() -> (
    None
):
    store = having(SOURCE)
    fakes = DecksFakes(checker=ConnectionCheckerThatMustNotRun())
    decks = decks_over(
        sources=store,
        mirror=DeckFoldersThatMustNotRun(),
        fakes=fakes,
    )

    assert decks.onboarding.renew_access(SOURCE.name, "")
    assert store.all()[0].public_key != SOURCE.public_key
    assert store.secrets == {}


def test_renewing_the_webhook_secret_returns_a_new_value_and_replaces_the_hash() -> (
    None
):
    store = having()
    decks = decks_over(sources=store)
    added = _add(decks)
    assert isinstance(added, AddedSource)
    previous = store.hook_secret_hash(added.source.name)

    minted = decks.onboarding.renew_webhook(added.source.name)

    assert minted is not None
    assert minted != added.webhook_secret
    assert store.hook_secret_hash(added.source.name) != previous
    assert hashlib.sha256(minted.encode()).digest() == store.hook_secret_hash(
        added.source.name,
    )


def test_renewing_a_name_this_instance_does_not_have_does_nothing() -> None:
    store = having(SOURCE)
    decks = decks_over(sources=store)

    assert not decks.onboarding.renew_access("no-such-source", "the-new-token")
    assert decks.onboarding.renew_webhook("no-such-source") is None
    assert store.secrets == {}


def test_after_removal_the_same_name_and_url_can_be_added_again() -> None:
    store = having()
    decks = decks_over(sources=store)
    added = _add(decks)
    assert isinstance(added, AddedSource)

    confirmed(decks, added.source.name)
    re_added = _add(decks)

    assert isinstance(re_added, AddedSource)
    assert re_added.source.id != added.source.id
    assert re_added.webhook_secret != added.webhook_secret
    assert store.all() == (re_added.source,)


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("https://git.example.invalid/talks.git", AccessKind.HTTPS),
        ("https://user@git.example.invalid/talks.git", None),
        ("https://user:token@git.example.invalid/talks.git", None),
        ("ssh://git:secret@git.example.invalid/talks.git", None),
        ("ssh://git.example.invalid/talks.git", AccessKind.SSH),
        ("https://host/r.git?x=a@b", AccessKind.HTTPS),
        ("ssh://git@git.example.invalid/talks.git", AccessKind.SSH),
        ("ssh://git@host:2222/r.git", AccessKind.SSH),
        ("git@git.example.invalid:talks.git", AccessKind.SSH),
        ("https://[2001:db8::1]:8443/r.git", AccessKind.HTTPS),
        ("ssh://git@[2001:db8::1]/r.git", AccessKind.SSH),
        ("git@[2001:db8::1]:r.git", AccessKind.SSH),
        ("file:///srv/r.git", None),
        ("/srv/r.git", None),
        ("http://git.example.invalid/talks.git", None),
        ("https://git.example.invalid/talks.git\x00evil", None),
    ],
)
def test_urls_name_their_access_kind(url: str, kind: AccessKind | None) -> None:
    """SR-7: one parser names the access an address needs."""
    assert access_kind_of(url) is kind


_HTTPS_TWO_HOSTS = (
    "https://good.example\\@evil.example/r.git",
    "https:///good.example\\@evil.example/r.git",
    "https://a@b@c/r.git",
    "https://evil.example#@good.example/r.git",
    "https://evil.example?@good.example/r.git",
    "https://[::1@evil.example]/r.git",
    "https://good.example@[evil.example]/r.git",
    "https://[::1/r.git",
    "https://good.example\uff20evil.example/r.git",
    "https://[abc]/r.git",
    "https://[dead.beef]/r.git",
    "https://host/r.git\x7f",
    "https://host/r.git\x9b",
)


_SSH_TWO_HOSTS = (
    "ssh://git@a@b/r.git",
    "ssh://git@good.example%40evil.example/r.git",
    "ssh://git@good.example#@evil.example/r.git",
    "ssh://git@good.example?@evil.example/r.git",
    "ssh://evil.example%2F@good.example/r.git",
    "git@a@b:r.git",
    "git\\@a@b:r.git",
    "good.example\\@evil.example:r.git",
    "a\\@b:c",
    "git@[good.example:x@evil.example]:r.git",
    "git@[::1@evil.example]:r.git",
    "ssh://git@good.example/x@[evil.example]/r.git",
    "ssh://good.example/x@[evil.example]/r.git",
    "ssh://[::1]/x@[evil.example]/r.git",
    "ssh://git@good.example:2222/x@[evil.example]/r.git",
    "ssh://git@good.example/x@[evil.example]:2200/r.git",
    "git@good.example:x@[evil.example]:r.git",
    "git@good.example:x]@[evil.example]:r.git",
    "ssh://git@good.example/x@%5Bevil.example%5D/r.git",
    "ssh://git@[abc]/r.git",
    "ssh://git@[dead.beef]/r.git",
    "git@[abc]:r.git",
    "git@[dead.beef]:r.git",
    "ssh://git@good.example/r.git\x7f",
    "ssh://git@good.example/r.git\x9b",
    "git@good.example:r.git\x7f",
    "git@good.example:r.git\x9b",
)


@pytest.mark.parametrize("url", _HTTPS_TWO_HOSTS + _SSH_TWO_HOSTS)
def test_a_url_whose_host_reads_two_ways_names_no_access(url: str) -> None:
    assert access_kind_of(url) is None


@pytest.mark.parametrize(
    "url",
    [
        _HTTPS_TWO_HOSTS[0],
        _SSH_TWO_HOSTS[1],
        "https://user:token@git.example.invalid/talks.git",
        "ssh://git:secret@git.example.invalid/talks.git",
    ],
)
def test_check_refuses_an_address_off_the_grammar(url: str) -> None:
    """SR-1: Check answers the refusal Add answers and probes nothing."""
    decks = decks_over(fakes=DecksFakes(checker=ConnectionCheckerThatMustNotRun()))
    draft = decks.onboarding.source_key_draft(owner_id=OWNER)

    checked = decks.onboarding.check_connection(
        url=url,
        secret="",
        prover_id=OWNER,
        key_draft_id=draft.id,
    )

    assert checked is SourceRefusal.UNKNOWN_ACCESS


_URLS_NAMING_NO_ACCESS = (
    "https://u:pw@a@b/r.git",
    "https://good.example:pw\\@evil.example/r.git",
    "http://h/r.git",
)


@pytest.mark.parametrize("url", _URLS_NAMING_NO_ACCESS)
def test_an_address_naming_no_access_is_refused_whatever_an_earlier_check_proved(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = having()
    decks = decks_over(
        sources=store, fakes=DecksFakes(checker=ConnectionCheckerThatMustNotRun())
    )

    checked = decks.onboarding.check_connection(
        url=url, secret=READ_ONLY, prover_id=OWNER, key_draft_id=""
    )

    def read_as_https(_url: str) -> AccessKind:
        return AccessKind.HTTPS

    with monkeypatch.context() as earlier_instance:
        # A fingerprint an earlier instance, which read this URL as https, issued.
        earlier_instance.setattr(
            "presentator.application.source_onboarding.access_kind_of", read_as_https
        )
        earlier_fingerprint = probed(
            decks_over(fakes=DecksFakes(checker=FakeConnectionChecker())), url=url
        ).fingerprint
    created = _add_on_proof(decks, fingerprint=earlier_fingerprint or "", url=url)

    assert earlier_fingerprint is not None
    assert checked is SourceRefusal.UNKNOWN_ACCESS
    assert created is SourceRefusal.UNKNOWN_ACCESS
    assert store.all() == ()


def test_a_blank_access_renewal_is_refused_and_stores_nothing() -> None:
    store = having(HTTPS_SOURCE)

    assert not decks_over(sources=store).onboarding.renew_access(
        HTTPS_SOURCE.name, "  "
    )
    assert store.secrets == {}
