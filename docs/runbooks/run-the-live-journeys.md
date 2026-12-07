# Runbook: run the live journeys of the lobby and the talk

Symptom: a rollout or release must be shown to keep the lobby's pages and
session whole on the live system. Impact: without the run, a page load that
loses its files or a session that ends mid-rollout goes unseen.

The journey signs in as the test person with the cookies of a storage state and
loops the lobby flow for a span: it opens the lobby page and loads every file
the page requests, reads `GET /api/session`, which must be signed in, and reads
`GET /api/decks`, where an empty list passes. A round holds when every answer
is a success and the session survives.

The talk journey, in the same run, takes the test person's first ready deck and
each round opens it on the lobby host (`/deck/<slug>` and `GET /api/decks/<slug>`)
and on the talk host (`/deck/<slug>/`), loading every file, and reads
`GET /auth/session` on the talk host, which must be signed in, and
`GET /copresenter/who?deck=<slug>`, the co-presenter route the journey proves.
It holds one hearing open on `/copresenter/hear`, sending no audio, and reopens
it when a rollout closes it with 1012 ([CP-16](../co-presenter.md)). It never
asks or talks. Without a ready deck of the test person it ends with exit 3.
Each journey counts the requests of every round and waits after a round until
its requests fit half of the lobby's per-address budget (the policy the lobby
passes to webauth, read from `LOBBY_RATE_LIMIT`), so the person's other
requests keep room and the rounds stay within half the budget. A round waits
until its requests fit that half, so a 120 s span holds fewer rounds than
back-to-back looping would. A wait that would end past the span ends the run.
Both journeys are `live`-marked tests under `tests/e2e/live`; CI collects them
and never runs them.

## Check

The task `live:journeys` ends with exit 0 when every round held, 1 when a round
failed, 3 when the test person owns no ready deck (the talk journey), and a
non-zero exit with no round run when `--origin` or
`--storage-state` is missing (mise's exit 1) or the state names no readable file
(exit 4). Its output is codes and counts only, such as
`rounds=32 failed=0` (the talk's adds `reconnected=<count>`), or the failing steps as `step=status` counts. The JUnit
report lands in the git-ignored `reports/`; a failed run carries the same line
as its failure message, so a run through live-check, which keeps only the exit
code and `reports/live-journeys.xml`, still names its rounds and failing steps.

## Fix

1. Prepare the checkout: run `uv sync --locked` at the root, then
   `uv run --no-sync playwright install chromium`. The task changes nothing in
   the checkout and installs no browser. Rollback: delete `.venv` and the
   browser under `~/.cache/ms-playwright`.
2. Run the journey through platform's live-check command, which signs the test
   person in, passes the cookies as the storage state and deletes the file on
   every exit: `mise run live:check presentator --tier journeys --checkout <dir>`
   from the platform checkout. Rollback: none, the run only reads.
3. To run the task by hand against an origin, with a storage state of your own
   that only you can read: `mise run live:journeys --origin <origin>
   --storage-state <file>`, with `--loop-span <seconds>` to change the span
   (default 120, and well inside platform's cap of 1830). Delete the file after.

## Escalate

A failed round names its step and status: `lobby-page`, `lobby-file`,
`session`, `decks`, `deck-lobby-page`, `deck-lobby-file`, `deck`,
`deck-talk-page`, `deck-talk-file`, `who` or `hear` with the status (for `hear`
the close code, 1006 for a refused socket), 0 for no answer, or
`session=signed-out`. A `-file` or `-page`
failure during a rollout is a pod that served a page without the files of its
build; the owner of the deployment is platform. A `session=signed-out` with a
fresh state is sign-in's, see [sign in](../sign-in.md).
