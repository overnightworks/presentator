# Configuration

Audience: the operator whose deployment supplies the settings, and an engineer
looking one up. Settings are environment variables with the prefix
`PRESENTATOR_`, except the realm's names, which carry `REALM_`; both are read
from the process environment and, in development, from a gitignored `.env` at
the repository root. A refused setting ends the start of either console script
in one `process.failed` line with `reason` `configuration_refused` and the
refused variables in `setting`, never a value or a path, so a mistyped secret
does not land in the startup output; the exit status is 1 for `presentator`
and 2 for `presentator-worker`. Any other refused start of
`presentator-worker` ends in one such line with exit status 2: its `reason` is
`key`, `bind` or `listen` for the serving step that refused, or the self-check
predicate that failed. A refused command line, of `presentator` or of
`presentator-worker`, ends in one such line with exit status 2:
`argument_refused` names the missing or wrong argument in `argument`, such as
an empty or blank host or a `--port` outside 1 to 65535, and
`argument_unknown` stands for a word no argument takes, which the line leaves
out.

## Every run names

| Setting | Meaning |
| --- | --- |
| `PRESENTATOR_SECRET_KEY_FILE` | Absolute path of a file holding the master key, read once at start, minus one trailing newline; at least 32 characters. `webauth` signs the lobby's session cookie with it, signs the talk host's through a derivation of its own, and, through another, encrypts what a source's row holds. Without a readable key file the process refuses to start. Keep it in the deployment's secret store, apart from the database backup: an instance restored without it lists its decks and can pull none of them, and a source's secret is [renewed](runbooks/renew-a-source-secret.md) if it is unreadable. |
| `PRESENTATOR_PUBLIC_ORIGIN` | The one canonical https origin. An `http://` origin refuses the start, because a browser does not send a `Secure` cookie back over plain http. |
| `PRESENTATOR_REDIS_URL` | The `redis://` or `rediss://` URL of the Redis every pod shares, with a host, at most a database number and no query or fragment; the URL may carry the password, so it is a secret and no log or refusal quotes it. It holds the request budgets and the ask lease, nothing durable, and every key starts `presentator:`, the budgets under `presentator:v1:` and the ask lease under `presentator:tandem:v1:`. The start does not need it to answer, but `GET /health` answers 503 and every request but that one is refused while it does not. No default. |
| `PRESENTATOR_REDIS_PASSWORD_FILE` | Optional absolute path of a file holding the Redis password, read once at start, minus one trailing newline; unset for a Redis that asks for none. The password may ride the URL instead. |
| `PRESENTATOR_TALK_ORIGIN` | The talk host's canonical https origin, on another hostname than `PRESENTATOR_PUBLIC_ORIGIN`; talks are served and signed in there. |
| `PRESENTATOR_AGENT__GATEWAY__ORIGIN` | Where the LiteLLM gateway answers: one `http` or `https` origin, scheme, host and optional port, without a path, credentials, query or fragment. No default. |
| `PRESENTATOR_AGENT__GATEWAY__KEY_FILE` | Absolute path of the file holding this app's gateway key. It is read for every question, not at start, so a missing file refuses the question and not the start. The file holds the key alone on one line of printable ASCII without a space, 1024 bytes at most; the client strips one trailing `\n`, so any other control character, a `\r` from a Windows editor included, refuses every question with only `key_unusable` logged. No default. |
| `PRESENTATOR_AGENT__GATEWAY__CA_FILE` | Optional absolute path of the CA file an `https` gateway origin needs; an `http` origin forbids it. |
| `PRESENTATOR_SPEECH_SERVICE` | The one plain `http` origin of the shared speech service, without a path. No default. |
| `PRESENTATOR_SPEECH_VOICES` | The voice that speaks an answer, by the answer's offered language: a map from language tag to a voice id of the speech service's catalogue, the speech client's `VoiceId`, that speaks that language. One entry is set as `PRESENTATOR_SPEECH_VOICES__EN`, or the whole map as JSON. An entry set here replaces the shipped one of its language; the shipped ones are `de` to `de_DE-thorsten-medium` and `en` to `en_US-norman-medium`. Every language the catalogs offer needs an entry, so a further language is its catalog files plus one entry here; a missing entry, or a voice that does not speak its language, refuses the start. The co-presenter is ready to speak only when the service offers every named voice as ready; a voice of several languages, such as `ryan`, may stand in several entries. A `.env` that still names the removed `PRESENTATOR_SPEECH_VOICE`, `PRESENTATOR_SPEECH_VOICE_DE` or `PRESENTATOR_SPEECH_VOICE_EN` refuses the start, because `.env` forbids unknown `PRESENTATOR_` and `REALM_` entries; set in the process environment, as on the cluster, the same removed names are ignored and the shipped voice speaks. |
| `PRESENTATOR_OIDC_ISSUER` | The https URL of the Keycloak realm, without a trailing slash; exactly the `issuer` of its discovery document. |
| `PRESENTATOR_OIDC_CLIENT_SECRET_FILE` | Absolute path of a file holding the client secret, read once at start, minus one trailing newline. |

There is no `/setup` and no first admin ([sign-in](sign-in.md), SI-2).

## The realm's names

The platform names the Keycloak realm's client, groups and scope and hands them
to every app under these nine keys. They are read from the process
environment and from `.env` under `REALM_`, are not `PRESENTATOR_` keys, and
none has a default: a missing, empty or malformed one, or an admin group that
does not lie strictly below the login group, refuses the start naming only its
`REALM_` variable. `PRESENTATOR_REALM__*` is no setting, and no value of it
reaches the realm. `presentator migrate` and `presentator-worker` read none.

| Setting | Meaning |
| --- | --- |
| `REALM_CLIENT_ID` | The Keycloak client the lobby and the talk host sign people in as. |
| `REALM_LOGIN_GROUP` | The group path whose members enter, such as `/apps/name`: it starts with `/` and has no empty segment, no whitespace around a segment and no control character. |
| `REALM_ADMIN_GROUP` | The group path of the admins, strictly below `REALM_LOGIN_GROUP`. |
| `REALM_MCP_GROUP` | The group path whose members' agents may reach `/mcp`. |
| `REALM_MCP_SCOPE` | The one scope token the realm grants for `/mcp`. |
| `REALM_MCP_CLIENT_ID` | The one public client whose tokens act as the person who signed in at `/mcp`. |
| `REALM_AGENT_GROUP` | The group path of the agents' own accounts, admitted from any client. |
| `REALM_AI_GROUP` | The group path whose members the co-presenter answers; any other person is answered "not enabled". |
| `REALM_SPEECH_SCOPE` | The one scope token that names the speech service at the issuer; both sign-ins and the workload grant ask for it. |

A `.env` that still names the removed `PRESENTATOR_OIDC_CLIENT_ID` refuses the
start naming it; set in the process environment the same name is ignored.

## The database

Every store is served from the Postgres database these two settings name; both
are required, and a start without either ends in one `process.failed` line with
`reason` `configuration_refused` naming it. `presentator migrate` brings the
database to the newest revision and exits; it runs apart from serving, as a step
before it, and needs only these two settings. Serving creates no table.

| Setting | Meaning |
| --- | --- |
| `PRESENTATOR_DATABASE_URL` | A `postgresql://` URL naming a host, a user and a database, with no password, query or fragment. |
| `PRESENTATOR_DATABASE_PASSWORD_FILE` | Absolute path of a file holding the user's password, read once at start, minus one trailing newline. |

Concurrent `migrate` runs wait for one another on an advisory lock, and each
ends at the newest revision. A database whose revision this release does not
know was migrated by a newer release: `migrate` leaves it as it is and exits 0.
A migration drops a column only one release after its last reader, so the
release before the newest still serves it; revision 0005 is the one exception.
It recreates `sessions` in one step, so every person signs in once again, and
the release before it fails every session read and every sign-in until it rolls
forward or the old table shape is restored by hand. Serving refuses a database with no revision row and
one behind this release's head, and `GET /health` answers 503 while the
database does not answer or fails that rule, or while Redis does not answer. A start the database refuses, and a store fault in a start, a `migrate` or a
`presentator unpin-host`, end in one `process.failed` line with exit status 1.
Its `reason` is `no_revision` or `behind_this_release`, both cured by
`presentator migrate`, or the store fault's, named the same at every command:
`login_refused` means the server's port accepted a connection but the server
refused the password, the role or the database; `not_answering` means the host
did not resolve or its port did not accept; `statement_cancelled` means the
server cancelled a statement past its statement or lock timeout, as one behind
another session's lock is; `store_unavailable` names any other statement the
database failed, a connection lost under a statement among them. A store
fault carries the driver's error class in `error_type`. The refusals and the
log name the kind of failure and never the URL or the password.
The tests find their server in `PRESENTATOR_TEST_POSTGRES_URL`, a URL of a
server whose user may create databases; every test creates one of its own.
The tests that reach Redis find theirs in `PRESENTATOR_TEST_REDIS_URL`; each
test worker empties a database of its own on it.

## The object store

Every build is kept in the S3 bucket `PRESENTATOR_S3_BUCKET` names, which every
process of the instance shares; a start without it is refused like one without
the database. The S3 client reads the endpoint, the region and the key from
`AWS_ENDPOINT_URL_S3`, `AWS_DEFAULT_REGION` and `AWS_SHARED_CREDENTIALS_FILE`,
which the platform gives the web, and addresses the bucket by path. A store that
does not answer fails each call with one `object_store.failed` warning naming
the operation and the error class: a build it does not take ends the deck's
attempt failed, naming the store, and is tried again by the next refresh; a
talk this process already holds is still served.
The tests that reach the store find a Garage through the same three variables
and the bucket in `PRESENTATOR_TEST_S3_BUCKET`; they hold it one at a time and
empty it first.

## Defaults

The value in brackets is what a direct run uses; the container image replaces
some of them.

| Setting | Default | Meaning |
| --- | --- | --- |
| `PRESENTATOR_MIRRORS` | `mirrors` | Where this process keeps its bare mirrors of the deck sources, a cache each pull rebuilds. |
| `PRESENTATOR_HOST` | `127.0.0.1` | Listen address. |
| `PRESENTATOR_PORT` | `8000` | Listen port, 0 to 65535; another number refuses the start, and a start that cannot listen on it ends in logline's one `server_bind.failed` line with `reason` `port_taken` (or `os_error`) and exit status 3. |
| `PRESENTATOR_TRUSTED_PROXIES` | empty | Comma-separated addresses or networks; see below. |
| `LOG_LEVEL` | `info` | The root log level (`debug`, `info`, `warning`, `error`, `critical`); the request line is written at `info` whatever it says, and anything else refuses the start. |
| `PRESENTATOR_TOKEN_CLIENTS` | empty | Comma-separated client ids (`azp`) whose access tokens may call `/api/` as the person and the people routes as an admin; empty serves no route for a token client's token. While it names a client, `REALM_LOGIN_GROUP` must be `/apps/<name>`, the shape the people routes require, or the start refuses. See [people](people.md). |
| `PRESENTATOR_SOURCE_POLL_SECONDS` | `300` | Interval of the source poll; a source taken in within it waits for the next tick. |
| `PRESENTATOR_SOURCE_TIMEOUT_SECONDS` | `180` | Bound of one pull and of one Check connection. |
| `PRESENTATOR_DATABASE_STATEMENT_TIMEOUT_SECONDS` | `10` | Bound of every Postgres statement served; Postgres cancels one past it, so a chore held by a lock ends and shutdown does not wait for it. A wait for the refresh lock gets `PRESENTATOR_BUILD_TIMEOUT_SECONDS` on top, and the two together stay within the 2147483.647 seconds Postgres holds. `presentator unpin-host` runs under it too; `presentator migrate` runs unbounded. |
| `PRESENTATOR_TALK_DRAIN_SECONDS` | `20` | Above 0 and finite. How long a stopping pod lets a decision running on `/copresenter/talk` end before it cuts it and closes the talk with 1012. Keep it below the pod's termination grace period, which the platform's manifest sets, so the drain ends before the process is killed. |
| `PRESENTATOR_TOOLCHAIN` | `packages/slidev` | The project carrying Slidev. Read once at start under either runner; a project that cannot be read refuses to start. |
| `PRESENTATOR_LOBBY_BUILD` | `frontend/build` | The lobby app's `pnpm build` output; an instance without a build it can serve refuses to start. |
| `PRESENTATOR_BUILDS` | `builds` | Where talks are built, and where this process keeps its copies of the stored builds it serves. |
| `PRESENTATOR_BUILD_CACHE_BYTES` | `4294967296` | Past this many bytes, the copies served least recently leave `PRESENTATOR_BUILDS` and are fetched again when asked for; set it below the size of the volume that holds it. |
| `PRESENTATOR_BUILD_TIMEOUT_SECONDS` | `300` | Bound of each build step; the build worker reads it too. A removal waits for a refresh this long, and so does a new refresh holder for the writes the old one has open. |
| `PRESENTATOR_BUILD_OUTPUT_MEGABYTES` | `300` | Size bound of the talk a build leaves, in whole megabytes above 0: a talk of more bytes than that is refused, on either runner. The build worker reads it too. |
| `PRESENTATOR_BUILD_RUNNER` | `worker` | Builds through the build workers and starts whether or not one answers; a build that finds none within 70 seconds fails as a worker outage. `host` builds on this machine instead, for a development run (without the sandbox, whose reason is in [constraints and reasons](ARCHITECTURE.md#6-constraints-and-reasons)). |
| `PRESENTATOR_BUILD_WORKER_ADDRESS` | none | `host:port` of the build workers' Service; required with the `worker` runner and set together with the key file. |
| `PRESENTATOR_BUILD_WORKER_KEY_FILE` | none | File holding the key (32 to 4096 bytes, minus one trailing newline) that proves the web in the worker's hello; the worker reads the same secret through `--key-file`, as root only. |

## Trusted proxies and the client address

The client address is the ASGI peer. Empty `PRESENTATOR_TRUSTED_PROXIES` is
correct for a direct run. Behind a proxy every request shares the proxy's address.
Setting the list to that peer makes the host's one client-address writer, which
wraps the router that holds both the lobby and the talk host, read
`X-Forwarded-For` and `X-Forwarded-Proto`: the per-address rate limit counts the
real client instead of the proxy, the fetch-now hook address the Sources page
shows names the https the proxy saw, not the plain http the app itself is served
over, and every answer's request line, the router's own 404 and 405 included,
names the forwarded client. A request from a peer outside the list is logged
and counted as that peer, whatever it forwards.
The guard against another site's form does not depend on this list
(webauth's [host contract](https://github.com/overnightworks/webauth/blob/main/docs/host-contract.md)).

## In the container image

These rows are a fact of the image's filesystem and network, so the image sets
them and the defaults above do not apply.

| Setting | In this image |
| --- | --- |
| `PRESENTATOR_MIRRORS` | `/data/mirrors` |
| `PRESENTATOR_BUILDS` | `/data/builds` |
| `PRESENTATOR_TOOLCHAIN` | `/app/slidev` |
| `PRESENTATOR_LOBBY_BUILD` | `/app/lobby` |
| `PRESENTATOR_HOST` | `0.0.0.0`, reached through a proxy |
| `SERVICE_VERSION` | The release the image is built from, written as `version` on every log line; a direct run leaves it unset and the line says `null`. |

## Ruled sentences

Ruled by the operator.

This section holds the configuration rulings, each with the ID its test cites.

- CF-2: The talk origin is configuration, on its own canonical https
  hostname. Proven by `test_the_talk_origin_must_be_another_canonical_https_hostname`
  in `tests/presentator/host/test_oidc.py`.
- CF-3: The talk-session key is derived from the master key under its own
  purpose; there is no second secret. Proven by
  `test_the_talk_session_secret_is_long_and_shares_no_bytes_with_another_purpose`
  in `tests/presentator/adapters/test_secrets.py`.
- CF-5: The co-presenter's backend takes exactly `litellm`, with no default.
  Proven by the tests of `tests/presentator/host/test_config_agent.py` whose
  docstring cites CF-5.
