# presentator

## Commands

- `uv run --locked pytest <module or -k expression>` from the root: runs the Python tests; run one module, CI runs the rest. A test that needs Postgres or Redis finds the server in `PRESENTATOR_TEST_POSTGRES_URL` or `PRESENTATOR_TEST_REDIS_URL` ([configuration](docs/configuration.md)) and fails without it.
- `pnpm exec vitest run <file>` from `packages/slidev/` or `frontend/`: runs one front-end test file; needs `pnpm install --frozen-lockfile` there first.
- `uv run --locked ruff check` and `uv run --locked ruff format --check` from the root: lint and format.
- `uv run --locked pyright` from the root: types.
- `uv run --locked python scripts/check_catalog_purity.py` from the root: finds literal page text.
- `pnpm lint` and `pnpm check` from `frontend/`: lint and types of the lobby pages.
- `uv run --locked design-catalogs` from the root, and `uv run --locked --project ../.. design-catalogs` from `packages/slidev/`: write the words of the lobby and of the overlay from their catalogs; `--check` holds them current.
- `pnpm lint` and `pnpm typecheck` from `packages/slidev/`: lint and types of the deck build.
- `mise run live:journeys --origin <origin> --storage-state <file>` from the root: runs the live journey through the lobby and the talk; platform's live-check runs it ([runbook](docs/runbooks/run-the-live-journeys.md)), CI never does.
- `uv run --locked python -m tests.support.lobby_drive openapi frontend/src/lib/api/openapi.json` from the root, then `pnpm generate:types` from `frontend/`: regenerates the OpenAPI document and the wire types.
- `pnpm generate:talk-frames` from `frontend/`: writes the overlay's frame types from the talk socket's frame models.

## Rules

- A new mandatory CI job is added to `quality/config.toml` by its display name.
- `sonar-project.properties` carries only the keys the quality gate allows.
- A new root entry is declared in `quality/config.toml` with a reason, or lives in its owner's directory.
- A change to the lobby API regenerates `openapi.json` and `types.ts`; CI diffs them.
- A changed frame of `src/presentator/api/copresenter_talk_frames.py` regenerates `packages/slidev/copresenter/talk-frames.ts`; CI diffs it.
- Page text comes from the generated words of `frontend/src/lib/catalogs/*.po` (`design-catalogs` writes `frontend/src/lib/words/` and `src/presentator/contracts/words.py`), never a literal in a `.svelte` file. The overlay is its own catalog owner: its words come from `packages/slidev/catalogs/*.po`, written to `packages/slidev/words/`, and never from the lobby's.
- `legal/` changes only by wording the operator released.

## Owners

- The operator decides product and legal wording.
- speech decides the speech service and its client.
- agents decides the agent client and gateway.
- webauth decides sign-in.
- quality decides the gate.
- platform decides deployment and the shared privacy sections.

## Documents

- `README.md`: read first, it routes each reader to a document.
- `docs/VISION.md`: read when you judge whether a change fits the product.
- `docs/ARCHITECTURE.md`: read when a change moves a part, a boundary or a guard.
- `docs/co-presenter.md`, `docs/configuration.md`, `docs/decks.md`, `docs/lobby.md`, `docs/people.md`, `docs/sign-in.md`, `docs/sources.md`: read the one whose area you change; each holds that area's ruled behaviour.
- `docs/runbooks/`: read when you run, configure or renew something by hand.
- `legal/`: read when a change alters what is processed.
