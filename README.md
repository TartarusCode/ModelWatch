# ModelWatch

Unofficial model lifecycle and pricing drift feed for [OpenRouter](https://openrouter.ai), published on GitHub Pages with a CLI/CI gate.

Repository: [github.com/TartarusCode/ModelWatch](https://github.com/TartarusCode/ModelWatch)

Live site (after enabling Pages): [tartaruscode.github.io/ModelWatch](https://tartaruscode.github.io/ModelWatch/)

## Features

- Compact **v1 contract feed**: per-model pricing, capabilities, expiry, endpoints, active changes and recent events
- **Lifecycle drift detection**: delistings, relistings, dropped parameters/fields, expirations and endpoint additions/removals
- **Per-endpoint pricing changes** without top-level endpoint-rotation noise
- **`modelwatch check` CLI / GitHub Action**: fails CI on missing models, price ceilings, required parameters, low endpoint count/uptime, expiry and active hikes
- **Atom/RSS and JSONL event feeds** for scripts and dashboards

## Data sources

| Endpoint | Purpose |
|----------|---------|
| `GET https://openrouter.ai/api/v1/models` | Pricing, config, capabilities |
| `GET https://openrouter.ai/api/frontend/v1/stats/benchmark-scores?permaslug={id}` | Provider routing benchmark scores |
| `GET https://openrouter.ai/api/frontend/v1/stats/effective-pricing?permaslug={id}&variant=standard` | Observed effective pricing |
| `GET https://openrouter.ai/api/v1/models/{author}/{slug}/endpoints` | Provider endpoints, list prices, uptime |

Data is fetched at **build time** (every ~30 minutes via [cron-job.org → GitHub Actions](docs/cron-job-org.md)), not in the browser.

## Contract checks and v1 feed

Each build also publishes a compact versioned feed under `web/public/data/v1/`:

- `v1/index.json` — summary of every live model
- `v1/contracts/<encoded-id>.json` — pricing, capabilities, expiry, endpoints, active changes and recent events for one model
- `v1/events/recent.jsonl` — lifecycle + price events from the last 90 days
- `v1/events/active.json` — active price changes and recent lifecycle events
- `v1/events/feed.atom` — global Atom feed of recent events
- `v1/events/providers/<provider>.atom` — per-provider Atom feeds
- `v1/events/models/<encoded-id>.atom` — per-model Atom feeds

Scan a repo for pinned model IDs and check them in CI:

```bash
uv run modelwatch init --feed https://tartaruscode.github.io/ModelWatch/data/v1
uv run modelwatch check --config modelwatch.toml
uv run modelwatch check --config modelwatch.toml --format sarif
uv run modelwatch diff --model anthropic/claude-sonnet-4.6
```

HTTP contract fetches support ETag / `Last-Modified` caching (`--cache-dir` / `MODELWATCH_CACHE_DIR`, `--offline`, `--no-cache`). `modelwatch check` exits `0` on pass (warnings allowed), `1` on policy failure, and `2` on config/feed errors. The reusable `action.yml` wraps the check for GitHub Actions, and the root `Dockerfile` runs `modelwatch` without a local Python install.

See [docs/recipes.md](docs/recipes.md) for copy-paste CI, Slack webhook, and Atom feed subscription recipes.

Feed base URL: `https://tartaruscode.github.io/ModelWatch/data/v1`.

## Monitoring

Two layers catch stale public API URLs or error spikes before bad data ships:

| Layer | Command / workflow | When |
|-------|-------------------|------|
| Daily probe | `uv run python -m modelwatch.api_health` / **Benchmark monitoring** | cron-job.org daily |
| Build gate | `uv run python -m modelwatch.check_build_health` | every build (in CI) |

See [docs/cron-job-org.md](docs/cron-job-org.md).

## Local development

### Prerequisites

- [uv](https://docs.astral.sh/uv/)
- Node.js 22+

### Refresh data

```powershell
uv sync
uv run python -m modelwatch.build
```

Optional: set `OPENROUTER_API_KEY` for authenticated API access.

### Run the SPA

```powershell
cd web
npm install
npm run dev
```

Open the dev server URL (Vite serves under `/ModelWatch/`).

### Tests

```powershell
uv sync --extra dev
uv run pytest
```

## GitHub Pages setup

1. Clone or push to [TartarusCode/ModelWatch](https://github.com/TartarusCode/ModelWatch) (repo name must stay `ModelWatch` for the configured Pages base path, or update `base` in `web/vite.config.ts`).
2. **Settings → Pages → Build and deployment → GitHub Actions**.
3. Optionally add repository secret `OPENROUTER_API_KEY`.
4. Configure [external cron (cron-job.org)](docs/cron-job-org.md) or run the **Build and deploy** workflow manually.

The workflow:

1. Restores prior snapshot state from the rolling prerelease asset `snapshot-latest` (`modelwatch-state.tar.gz`)
2. Fetches OpenRouter data, validates `meta.json` and the `v1/` feed schema, and overwrites the rolling `snapshot-latest` asset via `gh release upload --clobber` (no generated data or `data` branch in git; `main` stays code-only)
3. Builds the Vite app and deploys `web/dist` to GitHub Pages

Generated `web/public/data/` and `data/snapshots/` directories are gitignored and populated locally by running `uv run python -m modelwatch.build`.

## Project layout

```
modelwatch/          Python fetch + price-diff pipeline
web/                 Vite + React SPA
data/snapshots/      Local previous pricing/lifecycle state (gitignored; CI uses snapshot-latest release asset)
.github/workflows/   workflow_dispatch build + deploy (cron via cron-job.org)
docs/                Setup guides (external cron)
```

## Disclaimer

This is not affiliated with or endorsed by OpenRouter. Benchmark and pricing data may be incomplete or delayed. Use [openrouter.ai](https://openrouter.ai) for authoritative information.

## License

MIT
