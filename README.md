# strata-reels

An AI-guided video editor: it works out what is in your footage and proposes an editable cut that you correct. First for digitised family VHS tapes, then race videos. The plan is in [docs/overview.md](docs/overview.md) and [docs/implementation-plan.md](docs/implementation-plan.md); the original spec in [docs/spec.md](docs/spec.md).

It was made from python-app-template: a full-stack Python + React project template, extracted from [strata-360](https://github.com/jburnhams/strata-360) and [strata-stills](https://github.com/jburnhams/strata-stills). Includes a FastAPI backend and CLI (`src/app/`), a React 19 + TypeScript frontend (`web/`) built on [strata-react](https://github.com/jburnhams/strata-react) that builds directly into the Python package, hermetic unit and integration test suites (uv run pytest + hypothesis on Python, Vitest + Testing Library + MSW on web), Storybook, screenshot tests in Chromium (`strata-visual`), ratcheting coverage gates, and multi-OS GitHub Actions CI.

The web app is meant to be read as well as run: each screen in `web/src/screens/` opens with the question it answers and the strata-react patterns it shows (loading, empty and error states; a sortable table with its sort in the URL; a one-field form with the server's refusal under it; a polled status page; light and dark). The template's sample (greetings, a paged log, sample settings) was left out: the first screen is the list of sources, each opening its tape's page (`TapeScreen`: the player, the sound, and the tape's chapters, each named, with their scenes' thumbnails, descriptions, the people in them and speech, a People tab where the person names the tape's faces a group at a time, a Speakers tab where the person corrects who speaks when against the diarization models' answers (named blind, each scored) and downloads the marks as an Audacity label track, a Tracks tab where the separated stems and the voices in the whole video, a chapter, a scene or a cut play and a voice is assigned to a person, and where a person starts, joins, renames and confirms chapters), the Reels page lists highlight reels and makes one from a tape and a length, each reel's page (`ReelScreen`) plays the version shown as one film with no gap at the cuts, lists its clips, accepts or rejects proposals and renders a version to a file to download, and the jobs page shows the queue with Cancel and Run again.

## Quick start

```bash
uv sync                              # creates .venv from uv.lock (install uv: https://docs.astral.sh/uv/)
uv run app doctor                         # check the environment
uv run app add /path/to/tape.mkv          # read a file (video, sound or picture) with ffprobe and keep it as a source (~/.reels/reels.db); the web app can also upload files into a project
uv run app sources                        # the sources kept so far, with their content hash once it is read
uv run app jobs                           # the job queue: one job per tape, which runs its pipeline's stages in turn
uv run app work                           # run the queued jobs here until none is left, and print each tape's stages (the server runs them while it is up)
uv run app scenes 1                       # source 1's scenes, with each one's summary and faces (strata-models must be running)
uv run app chapters 1                     # source 1's chapters: its scenes grouped by occasion, each with its name (or yours)
uv run app fit-chapters                   # what your chapter marks and confirmed tapes say the grouping's weights should be
uv run app reel 1 --target 2:00           # a highlight reel of source 1, 2 minutes long (a proposal; --accept makes it current, --seed N another version)
uv run app reels                          # every reel, with its current revision
uv run app serve                          # starts the FastAPI + React app on http://127.0.0.1:8360/
```

The server code comes from [strata-python](https://github.com/jburnhams/strata-python) on PyPI (`strata-python[db]`): settings, the server skeleton, shared error answers, `/api/system`, the database layer and the CLI commands. Sources are kept in a SQLite file in the app's home unless `STRATA_DB_URL` or `REELS_DATABASE_URL` names a database (the shared Postgres in a deployment). The API is typed end to end: `uv run app openapi` writes `web/openapi.json` and `cd web && npm run api-types` turns it into `web/src/api.generated.ts`.

For hot-reload frontend development, run `./app serve` in one terminal and `cd web && npm run dev` in another (Vite proxies `/api` to `127.0.0.1:8360`).

## Using this template for a new project

1. Create a new repository from `python-app-template` on GitHub (or clone it).
2. Rename `src/app` and the `./app` / `app.cmd` launchers if you want a project-specific package name, and update `pyproject.toml` (`source = ["src/<pkg>"]`), `web/vite.config.ts` (`outDir`), and the settings prefix (`Settings("app", ...)`, which names the `APP_*` variables and the `~/.app` home; here `reels`) in `src/<pkg>/settings.py`, `strata_env_prefix` in `pyproject.toml`, and `app = ...` and `models = ...` in `src/<pkg>/strata-db.toml`.
3. Replace the sample records (`src/app/models.py`, then start the migrations afresh with `uv run strata-db revision -m "..."`) and the sample module and screens (`web/src/screens/`) with your own (in reels: done, `src/app/sources.py` and `SourcesScreen`), keeping the shape: one question per screen, every read through `useLoad`/`DataView`, mock handlers in `web/src/mocks/` for every endpoint.
4. Give the app its own look: regenerate `web/src/styles/theme.generated.css` with ux-research's `palette.mjs` from seeds that come from your subject, then re-solve the status roles and faces in `theme.css` (the header of each file has the command and the checks).
5. Rewrite the visual baselines once the screens are yours: `cd web && npm run test:visual:update`, look at every PNG, commit them.

## Documentation

| Document | What it is |
|---|---|
| [docs/overview.md](docs/overview.md) | The design brief: goals, architecture, layout. |
| [docs/implementation-plan.md](docs/implementation-plan.md) | Milestones and what to build next, in order. |
| [docs/progress.md](docs/progress.md) | The log of what was tried, measured and decided. |
| [AGENTS.md](AGENTS.md) | Repository conventions and commands (for people and coding agents). |

## Tests

```bash
uv sync                                 # runtime + dev dependencies from uv.lock
uv run pytest tests/unit --cov                 # unit tests + coverage (CI gates on fail_under in pyproject.toml)
uv run pytest tests/integration -n auto        # CLI and HTTP API end-to-end
uv run pytest tests/unit --pg                  # the unit suite on a throwaway Postgres (needs Postgres installed)
uv run strata-db check                         # the migrations match the models
scripts/check                           # the whole gate (strata-check from strata-python): lockfile, ruff lint + format, pyright strict, ty, unit tests + coverage
cd web && npm run lint                  # Biome, then oxlint with type information
cd web && npm run api-types:check       # api.generated.ts matches web/openapi.json
cd web && npm run test:coverage:gate    # web unit + jsdom integration tests against coverage-floor.json
cd web && npm run storybook             # every screen in every server state, on :6006
cd web && npm run test:visual           # build the app and Storybook, then screenshot both light and dark against tests/visual/baselines/
```

The web app needs Node 26 (`.nvmrc`). The visual suite needs the Chromium of the pinned Playwright: `cd web && npx playwright install chromium`. Write baselines on Linux in that Chromium (as CI does); look at the diffs in `web/tests/visual/output/` before accepting any.

See [tests/README.md](tests/README.md) and [web/tests/README.md](web/tests/README.md) for the test layout, hermetic fixtures, and file-ownership conventions.
