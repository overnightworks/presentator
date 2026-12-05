"""Adding a source, renewing its secrets, and taking a webhook for it.

Which source name, address and proof may create a source, and which secret
opens a webhook, are decided here; the first pull of a new source is the
refresh's business.
"""

import hmac
import re
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from hmac import compare_digest
from typing import Final

from presentator.application.source_refresh import SourceRefresh
from presentator.application.source_state import SHORT_COMMIT, source_named
from presentator.contracts.decks import (
    DRAFT_MAX_AGE,
    AccessKind,
    ConnectionCheckResult,
    DeployKeyDraft,
    Source,
    SourceRunFailure,
    SourceWrite,
    access_kind_of,
    is_a_folder_path,
    normalized_folder,
)
from presentator.ports.clock import Clock
from presentator.ports.decks import (
    ConnectionChecker,
    DeployKeyDrafts,
    SourceStore,
    WebhookSecrets,
)
from presentator.ports.identity import PersonDirectory

# A source name is one path element of the webhook address, never a path
# itself: lowercase, digits, hyphens, starting with a letter or digit.
_SOURCE_NAME: Final = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
# The form lives at this path segment, so a source must not take it.
RESERVED_SOURCE_NAME: Final = "new"
# Added sources follow main; a later slice is what offers another ref.
_ADDED_REF: Final = "main"
_HASH_LENGTH: Final = 32
_NO_HASH: Final = bytes(_HASH_LENGTH)


class SourceRefusal(StrEnum):
    """Why adding a source did not write a row, in the form's own cases."""

    MALFORMED_NAME = "malformed-name"
    MALFORMED_FOLDER = "malformed-folder"
    DUPLICATE_NAME = "duplicate-name"
    DUPLICATE_URL = "duplicate-url"
    UNKNOWN_ACCESS = "unknown-access"
    NOT_CHECKED = "not-checked"
    CREDENTIAL_NOT_ALLOWED = "credential-not-allowed"
    DEPLOY_KEY_UNAVAILABLE = "deploy-key-unavailable"
    UNKNOWN_OWNER = "unknown-owner"


@dataclass(frozen=True, slots=True, kw_only=True)
class AddedSource:
    """A source that was just written, carrying the webhook secret shown once."""

    source: Source
    webhook_secret: str


@dataclass(frozen=True, slots=True, kw_only=True)
class NewSourceDraft:
    """What a person typed toward one new source, before it is checked or stored."""

    name: str
    url: str
    secret: str
    fingerprint: str
    # The draft key the Add form was shown; blank unless SSH was posted.
    key_draft_id: str = ""
    folder: str = ""


def hash_webhook_secret(secret: str) -> bytes:
    """The only form a webhook secret is stored in: SHA-256, never the value."""
    return sha256(secret.encode()).digest()


def _credential_of(posted: str, deploy_key: DeployKeyDraft | None) -> str:
    return posted.strip() if deploy_key is None else deploy_key.private_key


def _refusal_for(
    draft: NewSourceDraft,
    *,
    name: str,
    folder: str,
    url: str,
    existing: tuple[Source, ...],
) -> SourceRefusal | None:
    """The reason this draft cannot be stored, or nothing when it can.

    SSH checks with the account-owned draft key; every access kind needs that
    Check proof before it can create a source.
    """
    kind, secret = access_kind_of(url), draft.secret
    checks = (
        (
            name == RESERVED_SOURCE_NAME or _SOURCE_NAME.fullmatch(name) is None,
            SourceRefusal.MALFORMED_NAME,
        ),
        (not is_a_folder_path(folder), SourceRefusal.MALFORMED_FOLDER),
        (kind is None, SourceRefusal.UNKNOWN_ACCESS),
        (
            kind is AccessKind.SSH and bool(secret.strip()),
            SourceRefusal.CREDENTIAL_NOT_ALLOWED,
        ),
        (any(source.name == name for source in existing), SourceRefusal.DUPLICATE_NAME),
        (any(source.url == url for source in existing), SourceRefusal.DUPLICATE_URL),
    )
    return next((reason for matched, reason in checks if matched), None)


def _connection_fingerprint(
    key: bytes,
    *,
    prover_id: str,
    deploy_key: DeployKeyDraft | None,
    url: str,
    secret: str,
) -> str:
    """The proof Create later checks the posted values against.

    Signed rather than merely hashed: an unsigned digest of these same values is
    trivial for a client to forge without ever calling Check.
    """
    message = b"\0".join(
        (
            prover_id.encode(),
            b"" if deploy_key is None else deploy_key.id.encode(),
            b"" if deploy_key is None else deploy_key.public_key.encode(),
            url.encode(),
            _ADDED_REF.encode(),
            sha256(secret.encode()).digest(),
        ),
    )
    return hmac.new(key, message, sha256).hexdigest()


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceOnboarding:
    """Every use case that brings a source in or changes what opens it."""

    sources: SourceStore
    key_drafts: DeployKeyDrafts
    members: PersonDirectory
    checker: ConnectionChecker
    clock: Clock
    webhook_secrets: WebhookSecrets
    refresh: SourceRefresh
    # Signs a Check-connection fingerprint, so a form cannot forge one for a
    # URL and secret it never actually proved reachable.
    fingerprint_key: bytes

    def renew_access(self, name: str, secret: str) -> bool:
        """Replace a source's HTTPS token (one printable line) or SSH deploy key.

        SSH needs no input; a local or unknown source has nothing to renew.
        """
        source = source_named(self.sources, name)
        if source is None:
            return False
        kind = access_kind_of(source.url)
        if kind is AccessKind.SSH:
            return self.sources.renew_deploy_key(source.id)
        if kind is not AccessKind.HTTPS or not (
            secret.strip() and secret.isprintable()
        ):
            return False
        self.sources.put_credential(source.id, secret)
        return True

    def renew_webhook(self, name: str) -> str | None:
        """Mint a new webhook secret, store only its hash, and return the value once.

        A name nobody stored, or one removed before the write, has nothing to renew.
        """
        if source_named(self.sources, name) is None:
            return None
        secret = self.webhook_secrets.new_secret()
        if not self.sources.put_hook_secret_hash(name, hash_webhook_secret(secret)):
            return None
        return secret

    def check_connection(
        self,
        *,
        url: str,
        secret: str,
        prover_id: str,
        key_draft_id: str,
    ) -> ConnectionCheckResult | SourceRefusal:
        """Probe the Add form's own URL and secret, writing nothing down.

        Every added source takes the one ref this instance follows; a check
        that answered a different ref would prove nothing Create relies on. A
        commit the probe found is shortened the way every other page shows
        one, so a reachable check and a stored source read alike.
        """
        address = url.strip()
        kind = access_kind_of(address)
        if kind is None:
            return SourceRefusal.UNKNOWN_ACCESS
        deploy_key = None
        if kind is AccessKind.SSH:
            deploy_key = self.key_drafts.unconsumed_for(
                prover_id,
                newer_than=self.clock.now() - DRAFT_MAX_AGE,
            )
            if deploy_key is None or deploy_key.id != key_draft_id:
                return ConnectionCheckResult(
                    failure=SourceRunFailure.REFUSED,
                    commit=None,
                    detail=None,
                )
        credential = _credential_of(secret, deploy_key)
        probed = self.checker.check(url=address, ref=_ADDED_REF, secret=credential)
        if probed.failure is not None:
            return probed.as_answered()
        return ConnectionCheckResult(
            failure=None,
            commit=None if probed.commit is None else probed.commit[:SHORT_COMMIT],
            detail=None,
            fingerprint=_connection_fingerprint(
                self.fingerprint_key,
                prover_id=prover_id,
                deploy_key=deploy_key,
                url=address,
                secret=credential,
            ),
        )

    def source_key_draft(self, *, owner_id: str) -> DeployKeyDraft:
        """This admin's own draft deploy key, reused while young or minted fresh.

        Called when the Add form opens, so the blessed board's public key is
        already there to copy before Create.
        """
        now = self.clock.now()
        return self.key_drafts.get_or_mint(
            owner_id,
            newer_than=now - DRAFT_MAX_AGE,
            at=now,
        )

    def member_id_named(self, username: str) -> str | None:
        """The id of the member who signs in under exactly this username, if any."""
        return self.members.person_id_named(username)

    def add_source(
        self, draft: NewSourceDraft, *, owner_id: str, prover_id: str
    ) -> AddedSource | SourceRefusal:
        """Store a source with its secrets, fetch it once, return the webhook secret.

        The prover is the admin who checked the connection; the owner holds the decks.

        The webhook secret is generated here and returned in the clear so the
        Add page's created view can show it once; only its hash is stored. The access
        secret is handed to the store and never returned. A source is stored
        only for the exact URL and secret a Check connection already proved
        reachable, never on the fingerprint of a different pair — SSH proves
        itself instead by binding a draft only the prover owns, minting a
        fresh one the moment a foreign or already-consumed id is offered. A
        file-kind address is resolved against the real mount before it is
        stored, so the row always carries the address git will actually open
        — a symlink or a `..` an operator's own spelling carried never
        reaches the row, and two spellings of the one real repository
        collide as the duplicate they are.
        """
        named = draft.name.strip()
        address = draft.url.strip()
        folder = normalized_folder(draft.folder)
        preflight = _refusal_for(
            draft, name=named, folder=folder, url=address, existing=self.sources.all()
        )
        if preflight is not None:
            return preflight
        ssh = access_kind_of(address) is AccessKind.SSH
        deploy_key = (
            self._deploy_key_for(owner_id=prover_id, draft_id=draft.key_draft_id)
            if ssh
            else None
        )
        if ssh and deploy_key is None:
            self.key_drafts.mint(prover_id, at=self.clock.now())
            return SourceRefusal.DEPLOY_KEY_UNAVAILABLE
        credential = _credential_of(draft.secret, deploy_key)
        if not self._was_checked(
            draft, prover_id=prover_id, deploy_key=deploy_key, credential=credential
        ):
            return SourceRefusal.NOT_CHECKED
        webhook_secret = self.webhook_secrets.new_secret()
        write = SourceWrite(
            name=named,
            url=address,
            ref=_ADDED_REF,
            owner_id=owner_id,
            access_secret=credential,
            hook_secret_hash=hash_webhook_secret(webhook_secret),
            folder=folder,
            public_key=None if deploy_key is None else deploy_key.public_key,
        )
        stored = self._stored(write, deploy_key, draft.key_draft_id, prover_id)
        if stored is None:
            return SourceRefusal.DUPLICATE_NAME
        self.refresh.refresh_named(stored.name)
        return AddedSource(source=stored, webhook_secret=webhook_secret)

    def _was_checked(
        self,
        draft: NewSourceDraft,
        *,
        prover_id: str,
        deploy_key: DeployKeyDraft | None,
        credential: str,
    ) -> bool:
        """Whether the draft carries the proof of a Check on exactly these values."""
        return compare_digest(
            draft.fingerprint,
            _connection_fingerprint(
                self.fingerprint_key,
                prover_id=prover_id,
                deploy_key=deploy_key,
                url=draft.url.strip(),
                secret=credential,
            ),
        )

    def _stored(
        self,
        write: SourceWrite,
        deploy_key: DeployKeyDraft | None,
        key_draft_id: str,
        prover_id: str,
    ) -> Source | None:
        """The stored source, or None for a taken name; SSH consumes its draft."""
        if deploy_key is None:
            return self.sources.add(write)
        return self.sources.add_from_draft(
            write, draft_id=key_draft_id, prover_id=prover_id
        )

    def _deploy_key_for(
        self,
        *,
        owner_id: str,
        draft_id: str,
    ) -> DeployKeyDraft | None:
        """The current draft only when it belongs to this account and form."""
        draft = self.key_drafts.unconsumed_for(
            owner_id,
            newer_than=self.clock.now() - DRAFT_MAX_AGE,
        )
        return draft if draft is not None and draft.id == draft_id else None

    def accept_hook(self, name: str, offered: str) -> bool:
        """Refresh that source when the offered secret matches the stored hash.

        A missing name and a wrong secret take the same compare against a dummy
        hash, so the time an answer takes does not say which names exist.
        """
        stored = self.sources.hook_secret_hash(name)
        matched = compare_digest(
            hash_webhook_secret(offered),
            stored if stored is not None else _NO_HASH,
        )
        if stored is None or not matched:
            return False
        self.refresh.refresh_named(name)
        return True
