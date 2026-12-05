"""One app process: the composition root served over an issuer it fakes.

Run with `python -m <module> <port> [<migrations directory>]` in the environment
a deployment gives the app. The parent signs a person in by writing one JSON
line to its standard input, naming the authorization address the app sent the
browser to and who signed in; the process answers with one line of the query
the issuer sends the browser back with. A line naming an authorized party asks
for an access token that client holds, answered the same way. A line that only
names who signed in elsewhere makes this issuer know that person's refresh token,
and is answered with an empty line. A migrations
directory replaces this release's history, as a release with a longer one would.
"""

import json
import os
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from webauth.web_auth import IssuerCalls
from webauth_testing import ABSENT, FakeIssuer

from presentator.adapters.postgres.migrate import MIGRATIONS_DIRECTORY
from presentator.host.main import main
from tests.support.sign_in_support import (
    AccessTokenClaims,
    an_access_token,
    hands_out_the_refresh_token,
    knows_the_person_signed_in_elsewhere,
    the_query_of_signing_in,
)

ANSWER_PREFIX: Final = "issuer-answer "
# Names the refresh token the issuer hands every sign-in, so a session can renew.
REFRESH_TOKEN_VARIABLE: Final = "PRESENTATOR_TEST_REFRESH_TOKEN"  # noqa: S105 - a variable name


def directory_name_of(port: str | int) -> str:
    """The directory under the working directory that the app on `port` writes."""
    return f"port-{port}"


def _answer_the_parent(
    issuer: FakeIssuer, realm: str, client_id: str, refresh_token: str | None
) -> None:
    for line in sys.stdin:
        question = json.loads(line)
        if "signed_in_elsewhere" in question:
            assert refresh_token is not None
            knows_the_person_signed_in_elsewhere(
                issuer,
                refresh_token,
                subject=question["subject"],
                groups=question["groups"],
                username=question["subject"],
            )
            answer = ""
        elif "authorized_party" in question:
            answer = an_access_token(
                issuer,
                datetime.now(UTC),
                AccessTokenClaims(
                    realm=realm,
                    client_id=client_id,
                    subject=question["subject"],
                    groups=question["groups"],
                    authorized_party=question["authorized_party"],
                ),
            )
        else:
            answer = the_query_of_signing_in(
                issuer,
                question["authorization_url"],
                subject=question["subject"],
                groups=question["groups"],
                username=question["subject"],
            )
        print(ANSWER_PREFIX + answer, flush=True)  # noqa: T201 - the parent reads this line


def _migrations_directory() -> Path:
    return Path(sys.argv[2]) if len(sys.argv) > 2 else MIGRATIONS_DIRECTORY  # noqa: PLR2004 - the optional second argument


def run() -> None:
    """Serve on the given port until killed.

    The mirrors and builds are this process's own directories, as each pod has
    its own disk, unless the environment names the builds directory the pods
    share; only the database is shared otherwise.
    """
    os.environ["PRESENTATOR_PORT"] = sys.argv[1]
    for name in ("mirrors", "builds"):
        os.environ.setdefault(
            f"PRESENTATOR_{name.upper()}",
            str(Path.cwd() / directory_name_of(sys.argv[1]) / name),
        )
    realm = os.environ["PRESENTATOR_OIDC_ISSUER"]
    client_id = os.environ["REALM_CLIENT_ID"]
    issuer = FakeIssuer(issuer=realm, client_id=client_id)
    refresh_token = os.environ.pop(REFRESH_TOKEN_VARIABLE, None)
    if refresh_token:
        hands_out_the_refresh_token(issuer, refresh_token)
        # Every process of the person's session renews the same token.
        issuer.refresh_answer_members["refresh_token"] = ABSENT
    threading.Thread(
        target=_answer_the_parent,
        args=(issuer, realm, client_id, refresh_token),
        daemon=True,
    ).start()
    main(
        [],
        migrations_directory=_migrations_directory(),
        issuer_calls=IssuerCalls(
            post_token_request=issuer.post_token_request,
            fetch_key_set=issuer.fetch_key_set,
        ),
    )


if __name__ == "__main__":
    run()
