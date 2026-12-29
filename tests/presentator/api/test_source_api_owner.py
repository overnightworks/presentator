"""An admin names the member who owns a new source; nobody else is named."""

from dataclasses import replace
from http import HTTPStatus
from typing import Final

import pytest
from webauth.ports import AccountKind
from webauth.testing.single_process_stores import StoredAccount

from presentator.application.source_onboarding import SourceRefusal
from tests.presentator.api.support.source_api_support import (
    A_SOURCE_NAME,
    LIST,
    PAGE,
    SENT,
    World,
    a_created_source,
    a_passed_check,
    a_world,
    an_admin_over,
    assert_problem,
    draft,
)
from tests.presentator.application.support.decks_support import a_folder
from tests.presentator.application.support.fakes import (
    FakeDeckFolders,
    FakePersonDirectory,
)
from tests.support.lobby import (
    ADMIN,
    NEIGHBOUR,
    USERNAME,
    Lobby,
    account_id_of,
)
from tests.support.lobby_reads import listed_titles

_MEMBER_ID: Final = account_id_of(NEIGHBOUR)
_SSH: Final = "git@git.example.invalid:talks.git"
_THE_ONLY_DECK: Final = "A talk"
_FIRST_ADDED_SOURCE: Final = "added-1"
_DIRECTORY: Final = FakePersonDirectory(
    accounts=(
        StoredAccount(
            id=_MEMBER_ID, username=NEIGHBOUR, role="user", kind=AccountKind.PERSON
        ),
    )
)


def a_world_of_members() -> World:
    """The admin's world, in which `NEIGHBOUR` is a member."""
    world = a_world()
    folders = FakeDeckFolders(carried={_FIRST_ADDED_SOURCE: (a_folder("hello"),)})
    return replace(
        world, decks=world.decks.with_ports(members=_DIRECTORY, folders=folders)
    )


@pytest.mark.parametrize(
    ("typed", "owner_id"),
    [
        (NEIGHBOUR, _MEMBER_ID),
        (f"  {NEIGHBOUR}  ", _MEMBER_ID),
        ("", ADMIN),
        ("   ", ADMIN),
        (USERNAME, ADMIN),
    ],
    ids=[
        "a member",
        "a member with spaces",
        "empty",
        "only spaces",
        "the admin itself",
    ],
)
def test_the_owner_field_names_the_member_or_leaves_the_admin_the_owner(
    typed: str, owner_id: str
) -> None:
    world = a_world_of_members()
    client = an_admin_over(world.decks).client

    a_created_source(client, {"owner": typed})

    assert [source.owner_id for source in world.store.sources] == [owner_id]


def test_an_owner_who_is_no_member_is_refused_and_nothing_is_written() -> None:
    world = a_world_of_members()
    client = an_admin_over(world.decks).client
    body = a_passed_check(client)

    answer = client.post(LIST, json=body | {"owner": "nobody"})

    assert_problem(answer, HTTPStatus.UNPROCESSABLE_ENTITY, SENT, "webhook_secret")
    assert answer.json()["reason"] == SourceRefusal.UNKNOWN_OWNER
    assert world.store.sources == []
    assert world.store.hashes == {}


def test_a_corrected_owner_creates_an_ssh_source_on_the_same_check_and_key() -> None:
    world = a_world_of_members()
    client = an_admin_over(world.decks).client
    drafted = draft(client).json()
    body = a_passed_check(
        client, {"url": _SSH, "secret": None, "key_draft_id": drafted["id"]}
    )

    refused = client.post(LIST, json=body | {"owner": "nobody"})
    created = client.post(LIST, json=body | {"owner": NEIGHBOUR})

    assert refused.json()["reason"] == SourceRefusal.UNKNOWN_OWNER
    assert created.status_code == HTTPStatus.CREATED
    (stored,) = world.store.sources
    assert (stored.owner_id, stored.public_key) == (_MEMBER_ID, drafted["public_key"])


def _page_and_list_row(
    viewer: Lobby,
) -> tuple[dict[str, object], dict[str, object], str]:
    """What the viewer's source page and sources list answer about the one source.

    The last part is the whole text of both answers.
    """
    headers = {"accept": "application/json"}
    page = viewer.client.get(PAGE.format(name=A_SOURCE_NAME), headers=headers)
    sources = viewer.client.get(LIST, headers=headers)
    (row,) = sources.json()["sources"]
    return page.json(), row, page.text + sources.text


def test_only_the_member_sees_the_decks_of_a_source_the_admin_made_for_them() -> None:
    """SR-4, SR-14."""
    world = a_world_of_members()
    admin = an_admin_over(world.decks)
    member = admin.another_browser()
    member.sign_in(username=NEIGHBOUR)
    a_created_source(admin.client, {"owner": NEIGHBOUR})

    source_page, listed, answered = _page_and_list_row(admin)

    assert listed_titles(member.client) == [_THE_ONLY_DECK]
    assert listed_titles(admin.client) == []
    assert source_page["decks"] == []
    assert source_page["owned_by_viewer"] is False
    assert listed["owned_by_viewer"] is False
    assert NEIGHBOUR not in answered
    assert _MEMBER_ID not in answered


def test_an_own_source_without_decks_is_not_marked_as_another_members() -> None:
    """SR-14."""
    world = a_world()
    admin = an_admin_over(world.decks.with_ports(folders=FakeDeckFolders()))
    a_created_source(admin.client)

    source_page, listed, _ = _page_and_list_row(admin)

    assert source_page["decks"] == []
    assert source_page["owned_by_viewer"] is True
    assert listed["owned_by_viewer"] is True
