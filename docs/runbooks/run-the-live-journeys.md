# Runbook: run the live journey of the lobby and the talk

Symptom: a rollout or release must be shown to keep the lobby's pages, the talk
and the session whole on the live system. Impact: without the run, a page load
that loses its files or a session that ends mid-rollout goes unseen.

The journey signs in as the test person with the cookies of a storage state,
takes that person's first ready deck and loops for a span; each round reads the
lobby and then the talk, in one browser context:

- the lobby: it opens the lobby page and loads every file the page requests,
  reads `GET /api/session`, which must be signed in, and reads
  `GET /api/decks`, where an empty list passes;
- the talk: it opens the deck on the lobby host (`/deck/<slug>` and
  `GET /api/decks/<slug>`) and on the talk host (`/deck/<slug>/`), loading every
  file, and reads `GET /auth/session` on the talk host, which must be signed in,
  and `GET /copresenter/who?deck=<slug>`, the co-presenter route the journey
  proves.

A round holds when every answer is a success and the session survives. One
hearing opens on `/copresenter/talk`, for the deck and the language `who` names,
before the first round and stays open for the whole span, sending no audio and no
slide; the journey reopens it when a rollout closes it with 1012
([CP-16](../co-presenter.md)). It never asks or talks. Without a
ready deck of the test person it ends with exit 3, its message naming the
person's decks by state, such as `decks=1 building=1`.

The journey counts the requests of every round and waits after a round until
its requests fit half of the lobby's per-address budget (the policy the lobby
passes to webauth, read from `LOBBY_RATE_LIMIT`), so the person's other
requests keep room; a wait that would end past the span ends the run. It is a
`live`-marked test under `tests/e2e/live`; CI collects it and never runs it.

## Check

The task `live:journeys` ends with exit 0 when every round held, 1 when a round
failed, 3 when the test person owns no ready deck (the failure message in the
report counts the decks per state), and a non-zero exit with no round run when
`--origin` or `--storage-state` is missing (mise's exit 1) or the state names no
readable file (exit 4). Its output is codes and counts only, such as
`rounds=<count> failed=0 reconnected=<count>`, or the failing steps as
`step=status` counts. The JUnit report `reports/live-journeys.xml` lands in the
git-ignored `reports/`, so a run through live-check, which keeps only the exit
code and that file, still names its counts: a run that held carries `rounds`,
`requests` and `reconnected` as properties of the test suite, and a failed run
carries its line of rounds and failing steps as its failure message.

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
   (default 900; platform's cap for the run with its sign-in is 1270 seconds,
   OPS-25 in platform's `docs/operations.md`). Delete the file after.

## Escalate

A failed round names its step and status: `lobby-page`, `lobby-file`,
`session`, `decks`, `deck-lobby-page`, `deck-lobby-file`, `deck`,
`deck-talk-page`, `deck-talk-file`, `talk-session` (the talk host's session),
`who` or `hear` with the status (for `hear`
the close code, 1006 for a refused socket), 0 for no answer, or
`session=signed-out`. A `-file` or `-page`
failure during a rollout is a pod that served a page without the files of its
build; the owner of the deployment is platform. A `session=signed-out` with a
fresh state is sign-in's, see [sign in](../sign-in.md).
