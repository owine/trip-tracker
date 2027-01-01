# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Self-hosted itinerary aggregator (TripIt replacement). Forwarded confirmation
emails → parsed segments → day-by-day trip timeline, with search, documents,
ICS feed, maps/weather, and expenses. Python 3.15, FastAPI, server-rendered
Jinja + Tailwind (no JS framework — Leaflet on map pages is the only exception).

`README.md` is the operator-facing manual (env var reference, Authelia OIDC
setup, ForwardEmail wiring, per-phase feature docs). Read it before changing
anything deploy-adjacent.

Releases are `vX.Y.Z` GitHub Releases (fresh start at `v1.0.0`; the old
`v0.x` tags/releases were deleted). Publishing one runs `release.yml`, which
**retags** the image CI already built, signed and scanned for that commit on
`main` (`:sha-<long>`) as `X.Y.Z`/`X.Y`/`X`/`latest` — it never rebuilds, and
`X.Y`/`X`/`latest` only move forward. Pushes to `main` publish `:main` and
`:sha-<long>` only. Because a release is a retag, nothing inside the image
knows its release number: the footer and `/healthz` report commit SHA + build
date (`build_info.py`), and `pyproject.toml`'s `version` is a `0.0.0`
packaging placeholder — never bump it. release-drafter keeps one draft
release current from merged PR titles (shared config in
`owine/renovate-config`); cut a release by publishing that draft by hand —
a release published with `GITHUB_TOKEN` would not trigger `release.yml`. The
README status block says the same for operators; if this story changes,
update both.

## Commands

```bash
uv sync --all-groups                  # install (dev group included)
uv run pytest                         # full suite
uv run pytest tests/test_worker.py    # one file
uv run pytest tests/test_worker.py::test_name -x       # one test
uv run pytest -k "dedup and not llm"  # by expression
uv run pytest --cov --cov-report=term # with coverage (fail_under = 94)
uv run ruff check . && uv run ruff format --check .
uv run mypy                           # strict; `files = ["src"]` — tests aren't typechecked
uv run djlint src/trip_tracker/templates --check
uv run pre-commit run --all-files
uvx arbitre@3.2.0 --profile correctness
bash scripts/build-tailwind.sh        # regenerate static/tailwind.css (committed artifact)
```

Local dev stack (app + postgres + redis + meilisearch, port 8000):

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

Admin CLI subcommands (run inside the app container in prod):

```bash
python -m trip_tracker parse_pending [--max-emails=N] [--dry-run]  # re-enqueue stuck RawEmails
python -m trip_tracker reindex [--batch-size=N] [--dry-run]        # rebuild all 3 Meili indexes
python -m trip_tracker.documents.sweep --dry-run                   # preview the hourly orphan-file sweep
python -m trip_tracker.documents.backfill [--dry-run]              # save PDFs missed in already-parsed emails
```

Migrations: `uv run alembic revision --autogenerate -m "..."` then review. The
container runs `alembic upgrade head` before serving (see Dockerfile `CMD`).

### Running tests requires a real Postgres *server* on PATH

`tests/conftest.py` uses `pytest-postgresql`, which spawns its own ephemeral
cluster via `initdb`/`pg_ctl` — whichever is first on PATH is the version
under test. Client tools alone aren't enough — CI installs
`postgresql-$PG_MAJOR` (server, currently 19) from PGDG for exactly this
reason; there is deliberately no Postgres service container. Keep `PG_MAJOR`
in `ci.yml` in step with the `postgres:` image major in `docker-compose.yml`.
Locally, put the matching `postgresql@N` first on PATH. Tests marked
`live_llm` are excluded by default via `addopts`.

## Architecture

### Two processes, one image

`docker-compose.yml` runs the same image twice:

- **app** — `python -m trip_tracker` → uvicorn → `create_app()` in `app.py`
- **worker** — `saq trip_tracker.worker.settings` → the task functions in `worker.py`

Config mirrors this split (`config.py`): `WorkerSettings` holds DB/Redis/LLM/
Meili/docs/logging; `Settings(WorkerSettings)` adds session/OIDC/webhook/upload
fields. The worker container is deliberately *not* given OIDC or session
secrets. Anything typed `WorkerSettings` accepts a `Settings`, never the
reverse — keep worker-side code typed against `WorkerSettings`.

`worker.py` instantiates `WorkerSettings()` at **module import time**, so a
missing worker env var is a boot failure, not a first-job failure.

### Storage roles

- **Postgres** — source of truth. Async SQLAlchemy 2.0 (`asyncpg`), declarative
  models in `models/`, Alembic migrations in `migrations/versions/`.
- **Meilisearch** — *derived* index only (`trips`, `segments`, `documents`).
  Never read from it for correctness; `reindex` rebuilds it from Postgres.
- **Redis** — saq job queue plus caches: weather forecasts (1h), FX rates (24h).

### The ingest → segment pipeline

1. `POST /api/ingest/email` (HMAC, `ingest/webhook.py`) or
   `POST /api/ingest/forwardemail` (shared-secret token, `ingest/forwardemail.py`)
   persists a `RawEmail` (dedup on `Message-ID` via `INSERT … ON CONFLICT`) and
   enqueues `parse_raw_email`.
2. `worker.parse_raw_email` resolves the recipient local-part → `ForwardingAlias`
   → owner user, persists PDF attachments, then calls `parsers.dispatch.dispatch_parse`.
3. `dispatch_parse` runs three strategies in order, keeping the best result:
   **JSON-LD** (`extruct`, ~0.95) → **vendor rule packs** (matched on the
   `From:` header, ~0.9) → **Anthropic Haiku tool-use** (clamped to 0.85, gated
   by a daily cent budget in `parsers/budget.py`).
4. `parsers/dedup.py` partitions drafts into already-seen vs fresh; all-duplicate
   → `parse_status='duplicate'`, partial → `'review'`.
5. `parsers/cluster.py` attaches each fresh draft to an existing trip
   (geo-distance via bundled `airports.csv`, ±1 day adjacency) or creates one.
6. `parse_status` lands as `parsed` / `review` / `duplicate` / `no_segments`.
   Anything below `LLM_CONFIDENCE_FLOOR` routes to `/inbox` for human confirmation.
7. Meili sync + document text extraction are enqueued as separate saq tasks
   **after** commit, so the picking worker can see the rows.

`effective_from()` (`parsers/forwarded.py`) unwraps user-forwarded mail so the
outer `From:` (the user) doesn't defeat vendor matching.

### Adding a vendor parser

Subclass `VendorParser` in `parsers/vendors/<name>/__init__.py` (registration is
automatic via `__init_subclass__`; you must define `name` and `sender_patterns`),
add the import to `parsers/vendors/__init__.py`. Emails print local times: return
them as **naive** datetimes with `start_tz="UTC"` (or the real zone, if the vendor
implies it), never labelled as UTC. `parsers/timezones.py` works out the zone. Then drop a
`fixtures/<scenario>.eml` + `<scenario>.expected.json` pair.
`tests/test_parsers_vendors.py` discovers fixture pairs by globbing. The only
test code to change is the expected local time in `tests/test_parsers_timezones.py`.

### Web layer

Routers in `routes/` are plain FastAPI returning `HTMLResponse` from Jinja
templates. Each route module builds its own `Jinja2Templates` and must call
`templating.register_globals(templates)` so shared filters/globals (`money`,
`k_format`, `category_labels`, `git_sha_short`, `build_day`) exist. Auth is
cookie-session (`itsdangerous`) established via Authelia OIDC; the guards live in
`auth/deps.py` — `require_user`, `require_admin`, `require_traveler`
(404s on soft-merged trips) and `require_traveler_including_merged` (read-only
handlers that must distinguish 410 from 404 — never use it on mutations).

## Conventions and landmines

- **Declare every index in the model and create it in a migration, under the
  same explicit name.** Use `Index("ix_...", ...)` in `__table_args__`, not
  `index=True`, whose generated name often differs from the migration's.
  `tests/test_migrations_drift.py` fails on any drift autogenerate can see. It
  doesn't compare an index's method (GIN) or partial `WHERE`, so
  check those by hand and add them to that file's index-options test.
  Constraint names come from the naming convention in `models/base.py` so
  autogenerate diffs stay stable.
- **JSONB columns must be rebound, not mutated.** `raw.headers = {**raw.headers,
  ...}` — in-place mutation won't mark the column dirty.
- **`/api/ingest/forwardemail` must return 200.** ForwardEmail treats any other
  status (including 202) as failure and bounces the email back to the sender.
- **Money is integer minor units** (`bigint`) with `Decimal` math and a
  `numeric(20,10)` frozen `fx_rate`. Use `expenses/currencies.py::minor_digits`
  — JPY has 0 decimals, BHD has 3. FX is frozen at entry; if Frankfurter is
  unreachable with a cold cache the save 503s rather than storing a wrong rate.
- **`requires-python` is an exact pin** (`==X.Y.Z`) and must match the
  Dockerfile's `python:X.Y.Z-slim` base. Drift makes uv build the venv against
  a uv-managed interpreter under `/root`, unreachable by the non-root runtime
  user — a past production outage. `UV_PYTHON_PREFERENCE=only-system` in the
  builder stage now fails the build loudly instead. Renovate's `python runtime`
  group (shared `owine/renovate-config:python` preset) bumps both in one PR;
  never push to that branch, or Renovate stops updating it.
- **Dependency pinning:** every runtime and dev dep is patch-pinned in
  `pyproject.toml`; GitHub Actions and Docker bases are SHA-pinned. Renovate
  (via the shared `owine/renovate-config` presets) does the bumping. Don't
  loosen a pin to fix a conflict.
- **pre-commit runs ruff/mypy/djlint through `uv run`** (`repo: local` hooks), so
  the hook version is always the `pyproject.toml` pin. Don't reintroduce mirror
  repos with their own `rev:` — that skew used to break CI after clean hook runs.
  Requires `uv sync` first.
- **Pin remote pre-commit hooks to a commit SHA**, as
  `rev: <sha>  # frozen: vX.Y.Z`; zizmor fails on a tag. Renovate updates the
  SHA and comment together but can't convert a tag, so pin new hooks by hand.
  For an annotated tag, use the commit it points to, not the tag object's SHA.
- **Ruff targets `py313`; mypy has no `python_version`.** mypy infers it from
  the interpreter `uv run` provides, i.e. the exact `requires-python` pin, so
  Renovate's python-runtime bumps carry it along. Don't re-add it. Ruff's target
  is pinned on purpose: a py314+ target makes `ruff format` strip the parens
  from `except (A, B):` (PEP 758), so moving it is a separate decision. mypy is
  `strict = true` with `warn_unreachable`.
- **`filterwarnings = ["error"]`** — a new library DeprecationWarning fails the
  suite until explicitly ignored.
- **`tests/conftest.py` is shared infrastructure.** Autouse fixtures set every
  required env var and mock the saq queues, Meili client, and Redis so no test
  touches a real service. Editing it to make one test pass has broken hundreds
  of others; fix the test instead. Same for CI workflows, the Dockerfile, and
  the pre-commit config — treat them as out of scope unless that's the task.

## CI

`.github/workflows/ci.yml`: `lint`, `typecheck`, `security-python`
(pip-audit; Bandit's checks run as Ruff `S` in `lint`), `security-secrets` (gitleaks), `security-semgrep` all
gate `docker-build`. `test` runs alongside the build and gates
`manifest-merge` instead, so untested code is never tagged or signed. amd64 and arm64 each build on a native runner
(`ubuntu-26.04` / `ubuntu-26.04-arm`, no QEMU), on PRs and main alike. PRs
build with `push=false` and skip entirely for doc-only changes (paths-filter);
pushes to main push both by digest, merge a multi-arch manifest, cosign-sign
it, and Trivy-scan the published digest.
GHCR package is **private** — pulls need auth.

`lint` runs hadolint (Dockerfile) and arbitre (workflow correctness; security
is zizmor's job, below) before the uv install, then ruff and djlint. Keep
arbitre's `--shellcheck=shellcheck`: without it, a missing shellcheck skips
the `run:` script checks and the step still passes. The local command above
uses whichever shellcheck is on PATH, and a newer one than the runner's can
report more. Renovate bumps the action and that command together, and tracks
only the command's exact spelling.

`.github/workflows/release.yml` (on `release: published`): strict `vX.Y.Z`
tag, tagged commit must be on `main`, waits ≤45 min for that commit's `main`
CI run to succeed, then copies the `:sha-<long>` digest (walking back ≤50
commits to the nearest built one) to the semver tags + `latest`, verifies all
tags resolve to that digest, and verifies ci.yml's cosign signature on it.
Keep ci.yml's `type=sha,format=long` tag in sync with that lookup.

`.github/workflows/zizmor.yml` is a verbatim copy of `owine/renovate-config`'s
canonical file (see that README's "zizmor" section): GitHub Actions security
lint, failing on medium+ findings, and a required check on `main`. Never give
it `paths:`/`paths-ignore:` (a skipped required check blocks the PR forever),
never set the action's `version:` input, and fix new findings from a zizmor
bump in a PR to `main`, not on Renovate's branch.

Two semgrep `p/python` supply-chain rules are `--exclude-rule`'d because the
protections they check for live in the Renovate preset, not this repo. Don't
"fix" them by adding uv `exclude-newer` or a local `minimumReleaseAge`.

## Docs

Design specs and implementation plans live in
`docs/superpowers/specs/YYYY-MM-DD-<phase>-design.md` and
`docs/superpowers/plans/YYYY-MM-DD-<phase>.md`. The master spec is
`docs/superpowers/specs/2026-04-26-trip-tracker-design.md`; route and model
docstrings reference it by section (e.g. "Spec §6.4"). Operator setup for the
free-plan ForwardEmail path is `docs/forwardemail-setup.md`.
