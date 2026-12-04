"""The id minting deck and source creation call out through; an adapter fills it."""

from abc import abstractmethod
from typing import Protocol

from presentator.contracts.models import User


class IdentifierFactory(Protocol):
    """Unguessable ids come from the adapter, so the application draws no randomness."""

    @abstractmethod
    def new_id(self) -> str:
        """A deck or source id is minted here."""


class PersonAccounts(Protocol):
    """The account store, as far as erasing a person needs it."""

    @abstractmethod
    def get(self, user_id: str) -> User | None:
        """The account of that id; asking never creates one."""

    @abstractmethod
    def delete_account(self, user_id: str) -> None:
        """Delete the account; its remaining sessions end with it by cascade."""


class PersonDirectory(Protocol):
    """The accounts of people, found by the username they sign in under."""

    @abstractmethod
    def person_id_named(self, username: str) -> str | None:
        """The id of the person account with exactly this username, or None.

        An account that is no person's, an agent's for one, answers None like a
        username nobody holds.
        """
