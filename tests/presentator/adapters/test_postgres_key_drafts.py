"""The unbound deploy keys an admin mints before a source exists."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
from sqlalchemy import Engine

from presentator.contracts.decks import DeployKeyDraft
from presentator.contracts.models import Role, User
from tests.presentator.adapters.support.key_draft_support import a_key_drafts_store
from tests.support.people import seed_user

pytestmark = pytest.mark.integration

_PUSHED_AT = datetime(2026, 1, 15, 9, tzinfo=UTC)
_NOTICED_GONE_AT = datetime(2026, 1, 20, 9, tzinfo=UTC)
_OWNER = User(id="the-admin", username="felix", role=Role.ADMIN)
_ANOTHER_ADMIN = User(id="another-admin-entirely", username="anna", role=Role.ADMIN)


def an_instance_that_was_set_up(engine: Engine) -> Engine:
    """A migrated database holding the admin first start created and another."""
    seed_user(engine, _OWNER)
    seed_user(engine, _ANOTHER_ADMIN)
    return engine


def test_a_minted_draft_is_this_owners_own_and_reused_while_unconsumed(
    engine: Engine,
) -> None:
    database = an_instance_that_was_set_up(engine)
    drafts = a_key_drafts_store(database)

    minted = drafts.mint(_OWNER.id, at=_PUSHED_AT)

    assert minted.owner_id == _OWNER.id
    assert minted.private_key
    assert minted.public_key
    reused = drafts.unconsumed_for(_OWNER.id, newer_than=_PUSHED_AT)
    assert reused == minted


def test_a_draft_older_than_the_asked_moment_is_not_unconsumed(engine: Engine) -> None:
    database = an_instance_that_was_set_up(engine)
    drafts = a_key_drafts_store(database)
    drafts.mint(_OWNER.id, at=_PUSHED_AT)

    assert drafts.unconsumed_for(_OWNER.id, newer_than=_NOTICED_GONE_AT) is None


def test_opening_add_concurrently_reuses_one_draft_for_its_owner(
    engine: Engine,
) -> None:
    database = an_instance_that_was_set_up(engine)
    concurrent_opens = 2
    start_together = Barrier(concurrent_opens + 1)

    def open_add() -> DeployKeyDraft:
        drafts = a_key_drafts_store(database)
        start_together.wait()
        return drafts.get_or_mint(
            _OWNER.id,
            newer_than=_PUSHED_AT - timedelta(days=1),
            at=_PUSHED_AT,
        )

    with ThreadPoolExecutor(max_workers=concurrent_opens) as pool:
        openings = [pool.submit(open_add) for _ in range(concurrent_opens)]
        start_together.wait()
    opened = [opening.result() for opening in openings]

    assert len(opened) == concurrent_opens
    assert {draft.id for draft in opened} == {opened[0].id}
    with database.connect() as connection:
        count = connection.exec_driver_sql(
            "SELECT COUNT(*) FROM source_key_drafts"
        ).scalar_one()
    assert count == 1


def test_binding_a_draft_by_its_owner_consumes_it(engine: Engine) -> None:
    database = an_instance_that_was_set_up(engine)
    drafts = a_key_drafts_store(database)
    minted = drafts.mint(_OWNER.id, at=_PUSHED_AT)

    bound = drafts.bind(minted.id, owner_id=_OWNER.id)

    assert bound == minted
    assert drafts.bind(minted.id, owner_id=_OWNER.id) is None
    assert drafts.unconsumed_for(_OWNER.id, newer_than=_PUSHED_AT) is None


def test_binding_a_draft_another_owner_minted_is_refused(engine: Engine) -> None:
    database = an_instance_that_was_set_up(engine)
    drafts = a_key_drafts_store(database)
    minted = drafts.mint(_ANOTHER_ADMIN.id, at=_PUSHED_AT)

    assert drafts.bind(minted.id, owner_id=_OWNER.id) is None
    # Refused, not consumed: its own owner can still bind it.
    assert drafts.bind(minted.id, owner_id=_ANOTHER_ADMIN.id) == minted


def test_sweeping_deletes_only_drafts_older_than_the_given_moment(
    engine: Engine,
) -> None:
    database = an_instance_that_was_set_up(engine)
    drafts = a_key_drafts_store(database)
    stale = drafts.mint(_OWNER.id, at=_PUSHED_AT)
    fresh = drafts.mint(_ANOTHER_ADMIN.id, at=_NOTICED_GONE_AT)

    drafts.sweep(older_than=_NOTICED_GONE_AT)

    assert drafts.bind(stale.id, owner_id=_OWNER.id) is None
    assert drafts.bind(fresh.id, owner_id=_ANOTHER_ADMIN.id) == fresh


def test_a_draft_is_counted_and_removed_whether_or_not_its_key_still_opens(
    engine: Engine,
) -> None:
    """PE-1: the key drafts go with the person and no other owner's do."""
    database = an_instance_that_was_set_up(engine)
    minted = a_key_drafts_store(database, instance_key="the key another instance had")
    minted.mint(_OWNER.id, at=_PUSHED_AT)
    minted.mint(_ANOTHER_ADMIN.id, at=_PUSHED_AT)
    drafts = a_key_drafts_store(database)
    assert drafts.unconsumed_for(_OWNER.id, newer_than=_PUSHED_AT) is None

    assert drafts.count_for_owner(_OWNER.id) == 1
    assert drafts.remove_for_owner(_OWNER.id) == 1

    assert drafts.count_for_owner(_OWNER.id) == 0
    assert drafts.count_for_owner(_ANOTHER_ADMIN.id) == 1
