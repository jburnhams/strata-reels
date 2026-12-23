# Python tests

pytest, pytest-cov, **hypothesis**, **pytest-randomly**, **pytest-timeout**, pytest-xdist (all through `strata-python[dev]`) and diff-cover (`uv sync` installs the `dev` dependency group). The web tests are in `web/tests` (see `web/tests/README.md`).

This file holds only what **both** Python suites share, and it is rarely edited. Each suite keeps its own notes so that parallel work on them does not collide:

| Suite | Notes and fixtures |
| --- | --- |
| Unit (`tests/unit/`) | [`tests/unit/README.md`](unit/README.md): conventions, coverage ledger, known issues |
| Integration (`tests/integration/`) | [`tests/integration/README.md`](integration/README.md): fixtures, conventions, known issues |
| Web (`web/tests/`) | [`web/tests/README.md`](../web/tests/README.md) |

```
uv run pytest tests/unit --cov                    # unit suite + coverage (what CI gates on: fail_under in pyproject.toml, only ratchets up)
uv run pytest tests/unit -n auto                  # in parallel
uv run pytest tests/integration -n auto           # the CLI and HTTP API end-to-end
uv run pytest tests/unit --pg                     # the same unit tests on a throwaway Postgres (needs the server binaries; CI runs it)
uv run pytest -p randomly -p "randomly_seed=N"    # reproduce a failure from a CI run (the seed is in the header of every run)
uv run pytest tests/unit/test_x.py -k name        # one test
scripts/check                              # lint, format, types, lockfile, unit tests: the gate
diff-cover coverage.xml --compare-branch origin/main    # after `--cov-report=xml`: coverage of just the lines your change touches
```

CI (`.github/workflows/`): `unit.yml` (lint, unit tests with coverage on Linux for Python 3.11-3.13 plus macOS and Windows; web typecheck, coverage gate and build) and `integration.yml` (integration tests on Linux, macOS and Windows; the web component tests; also weekly and on demand). macOS runs apart, in `macos.yml` (the same steps), which no merge or release waits for; a failure there is still a failure to fix.

## Layout

- `unit/`: fast and isolated; the database is a migrated SQLite copy per test (`db_session`, `db_env`), the HTTP API the `client` fixture; no external services or network.
- `integration/`: the CLI (in process and as a real process) and the HTTP API over real on-disk files. Not part of the coverage gate.
- Both suites are hermetic (the strata-python plugin, autouse): `~` and `REELS_HOME` point into a fresh folder outside `tmp_path`, tuning/override variables (none yet, `strata_tuning_vars` in `pyproject.toml`) are removed, and any outbound (non-loopback) connection fails the test.
- Fixtures from the plugin: `http_server` (a real HTTP server on loopback, scripted per test: use it for anything that makes outbound requests), `live_app` (the app under uvicorn on a real port), `db_session`/`db_engine`/`db_url`/`db_env`, and the last-resort doubles `fake_urlopen`, `fake_popen`, `fake_run`, `no_sleep` (see the testing policy in `AGENTS.md`: real requests, real databases and real programs by default). `tests/conftest.py` adds `client`.
- `utils/`: the app's own helpers, importable by name in any test (`tests/utils` is on `pythonpath`); none yet. Tests import in importlib mode, so `unit/` and `integration/` may hold files of the same name.
- One test file per module (`sources.py` -> `unit/test_sources.py`; add to the existing file if there is one).

## Who owns which files (so parallel branches don't conflict)

| Area | Unit work | Integration work |
| --- | --- | --- |
| Tests | `tests/unit/**` | `tests/integration/**` |
| Fixtures | `tests/conftest.py`, `tests/unit/conftest.py` | `tests/integration/conftest.py` only |
| Helpers | `tests/utils/<topic>.py` | `tests/utils/integration_<topic>.py` |
| Notes | `tests/unit/README.md` | `tests/integration/README.md` |
| Coverage gate | `fail_under` in `pyproject.toml` (the only writer) | none: integration coverage is informational |

Don't edit `tests/README.md` (this file), `AGENTS.md`, `CLAUDE.md`, `pyproject.toml` (dependency groups) or `.github/workflows/*` unless the task cannot be done without it; say why in the PR.

## Shared conventions

- pytest style: `def test_...`, plain `assert`, `pytest.raises(..., match=...)`, `@pytest.mark.parametrize`. No `sys.path` hacks, no `if __name__ == '__main__'` runners.
- Test behaviour through the public function, CLI or HTTP endpoint, with specific assertions (exact values, not `is not None`).
- A test must pass in any order, alone and in parallel (pytest-randomly shuffles every run) and must not touch the real home folder or the network. Use `monkeypatch` and `tmp_path`, not module globals and `tempfile`.
- No `time.sleep` in tests (poll with a bound, or inject the clock).
- Never "fix" the code to make a test pass in a test-only change. A bug found while testing: write the test for the correct behaviour with `@pytest.mark.xfail(strict=True, reason='...')` and say so in the PR.
