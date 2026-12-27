# ModelWatch — agent notes

## Architecture

- **Python (`modelwatch/`)**: fetches OpenRouter public APIs, diffs pricing and lifecycle vs `data/snapshots/previous.json`, writes `web/public/data/*.json` and the compact `web/public/data/v1/` contract feed. Generated data and snapshots are not committed to `main`; CI restores/publishes them in the rolling `snapshot-latest` release asset.
- **React SPA (`web/`)**: lean static landing/events page; loads `data/v1/index.json`, `events/active.json` and `events/recent.jsonl` at runtime. No live OpenRouter calls in the browser.
- **CLI (`modelwatch.cli`)**: `modelwatch init|check|diff` evaluates `modelwatch.toml` against the v1 feed; `action.yml` wraps `check` for GitHub Actions.

## Commands

```powershell
uv sync --extra dev
uv run pytest
uv run python -m modelwatch.build
uv run modelwatch --help

# Public API health
uv run python -m modelwatch.api_health
uv run python -m modelwatch.check_build_health

cd web
npm install
npm run dev
npm run build
npm run lint
npm run test
```

CI: `setup-uv` caches the uv package cache (`enable-cache`, `prune-cache: false`); invalidates on `uv.lock` / `pyproject.toml`. Uses system Python on `ubuntu-latest`. Build uses `uv sync --frozen --no-dev`.

## Lifecycle and price-change rules

Implemented in `modelwatch/lifecycle.py`, `price_change_state.py`, `price_baselines.py`:

- **Lifecycle events** (`lifecycle-events.jsonl`, state in `data/snapshots/lifecycle-state.json`): `model_added`, `model_relisted`, `model_delisted`, `params_removed/add`, `field_removed/add`, `expiration_set/approaching/passed/cleared`, `endpoint_added/removed/price_change/uptime_degraded`. Variant IDs (`:` suffix) are excluded from default lifecycle events.
- **Per-endpoint pricing**: lifecycle endpoints are compared per `(provider_name, name, context_length)`; exact `1.10×` top-level surcharge deltas with no endpoint movement are quarantined as `unverified_top_level_delta` and do not drive top-level episodes.
- **Top-level price state machine** (`price-change-state.json`) only runs for base models with a single distinct endpoint price; multi-price models and variants are re-anchored silently. Thresholds are checked against both the 7-day MA and the episode anchor (≥10% and ≥$0.05/M). Settlement: 2 builds. Recovery (5% hysteresis, 2 builds) takes priority over the 7-day TTL settle. Orphaned active rows heal to `recovered`; delisted/dropped-field states are reconciled out each build.
- **Time-of-day pricing** (`pricing_schedule.py`): `pricing.overrides` time windows (`utc_days/utc_start/utc_end`) define `standard` (highest rate) and `minimum`; long-context `min_prompt_tokens` tiers are not schedules. Scheduled models get an off-peak track (`prompt_offpeak`, …) without MA gating.
- **Zero-price guard** (`pricing_glitch.py`): paid models never alert down to $0; run `uv run python -m modelwatch.data_repair` after OpenRouter $0 glitches.
- **JSON output** (`json_output.py`): compact sorted JSON by default for compact diffs/artifacts.

## v1 feed and CLI

- `contract_api.py` publishes `web/public/data/v1/index.json`, `contracts/<encoded-id>.json`, `events/recent.jsonl` (90d), `events/active.json` (active price changes + 24h lifecycle), `events/feed.atom`.
- `policy.py` loads `modelwatch.toml`; checks missing/delisted models, price ceilings, required parameters, endpoint count, uptime, expiration, active hike %. Exits `0` pass/warn, `1` fail, `2` config/feed error.
- `cli.py` supports local directories or HTTP(S) feed bases. Default feed: `https://tartaruscode.github.io/ModelWatch/data/v1`.

## GitHub Pages

- Repo: https://github.com/TartarusCode/ModelWatch · Site: https://tartaruscode.github.io/ModelWatch/
- Vite `base` is `/ModelWatch/` — change in `web/vite.config.ts` if renamed.
- Builds are dispatched every ~30 minutes by [cron-job.org](https://cron-job.org) calling `workflow_dispatch` on `.github/workflows/build-and-deploy.yml` — see [docs/cron-job-org.md](docs/cron-job-org.md).
- Workflow restores snapshot state from the rolling prerelease asset `snapshot-latest` (`modelwatch-state.tar.gz`), then uploads updated `web/public/data/`, `data/snapshots/previous.json`, `data/snapshots/price-change-state.json`, and `data/snapshots/lifecycle-state.json` back via `gh release upload --clobber` before deploying `web/dist`. No generated data is committed to `main`.
- Optional secret: `OPENROUTER_API_KEY`.

## Gotchas

- OpenRouter uses per-token price `-1` for routers/variable pricing. Treat as "Varies", never multiply by 1M.
- Price history in `web/public/data/price-history/` — per-model JSON under `models/`; append on price change + 24h heartbeat; up to 500 points per model. Packaged inside the rolling `snapshot-latest` release asset, not committed to `main`. Orphan history files are archived to `archived-models/`, not deleted.
- **Latest aliases** (`~provider/model-latest`, `*/gpt-chat-latest`) are excluded at build time; `data_repair` strips historical rows.
- First build has no price history → no price changes until ≥3 points in 7 days.
- **Providers:** `provider_stats.py` normalizes slug/name keys (strips ` (N)` suffixes, aliases `google-vertex`→`google`, `claude-on-aws`→`claudeplatformonaws`, `Alibaba Cloud Int.`→`alibaba`), and keeps the highest-volume effective-pricing summary when a provider appears multiple times.
- **Health/monitoring:** `api_health.py` probes public `/v1/models` and a couple of `/v1/models/{author}/{slug}/endpoints` URLs. `check_build_health.py` gates when `benchmark_errors / (model_count * 2) > 0.5` (benchmark-scores + effective-pricing sources) or `endpoint_errors / model_count > 0.5`. `meta.json` carries `endpoint_errors`.
- **CI gates:** `build-and-deploy.yml` runs `pytest`, `mypy modelwatch tests`, `ruff`/format check, plus web `lint`/`test` before build/deploy.
- **Frontend:** only `web/src/lib/feed.ts` + test remain; table/virtualization and benchmark panels were removed in Phase 1.
- **Removed in Phase 1:** Design Arena / Artificial Analysis mirrors (`aa_scores.py`), Playwright URL discovery (`discover_benchmark_urls.py`, `discover` extra/workflow job).

## OpenRouter stats (build-time)

| Source | URL pattern | Key | Stored on |
|--------|-------------|-----|-----------|
| Provider benchmark scores | `frontend/v1/stats/benchmark-scores?permaslug=` | `canonical_slug` | `benchmarks.benchmark_scores` |
| Effective pricing | `frontend/v1/stats/effective-pricing?permaslug=&variant=standard` | `canonical_slug` | `provider_stats.effective_pricing` |
| List endpoints | `/v1/models/{author}/{slug}/endpoints` | `model.id` | `provider_stats.provider_endpoints` |

- **Effective pricing** is cache-aware observed $/M (not list price); cached benchmark payloads are reused for `MODELWATCH_BENCHMARK_REFRESH_HOURS` (default 24h) while effective pricing + endpoints stay per-build.
- **Benchmark scores** are per-provider routing benchmarks, distinct from model capability scores.
- **List endpoints** supply catalog list prices and `uptime_last_30m` (a percentage, e.g. 99.38; effective-pricing cache-hit rates are 0-1 fractions).
- Build cost per run: 2 slug-keyed requests (`benchmark-scores`, `effective-pricing`) + 1 per `model.id` endpoints request.
