# ModelWatch Recipes

Copy-paste setups for integrating the static `v1` contract feed and `modelwatch` CLI into CI, chat alerts, and feed readers.

Feed base URL: `https://tartaruscode.github.io/ModelWatch/data/v1`

---

## 1. OpenRouter repo CI check

Scan your repository once to generate `modelwatch.toml`:

```bash
uvx --from git+https://github.com/TartarusCode/ModelWatch \
  modelwatch init --feed https://tartaruscode.github.io/ModelWatch/data/v1
```

Edit thresholds in `modelwatch.toml`:

```toml
feed = "https://tartaruscode.github.io/ModelWatch/data/v1"
fail_on = ["model_missing", "expired", "price_ceiling", "missing_parameter", "insufficient_endpoints"]
warn_on = ["expiration_soon", "low_uptime", "price_hike_pct"]
max_hike_pct = 15

[[models]]
id = "anthropic/claude-sonnet-4.6"
max_prompt_per_m = 3.50
max_completion_per_m = 16.00
require_parameters = ["tools", "structured_outputs"]
min_endpoints = 2
min_uptime_30m = 98.0
warn_expiration_days = 30
```

Add `.github/workflows/modelwatch.yml`:

```yaml
name: Model contract check

on:
  pull_request:
  schedule:
    - cron: "0 9 * * *"

jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
      - uses: TartarusCode/ModelWatch@main
        with:
          config: modelwatch.toml
          feed: https://tartaruscode.github.io/ModelWatch/data/v1
```

For GitHub Code Scanning / Security tab alerts, emit SARIF 2.1.0:

```bash
modelwatch check --config modelwatch.toml --format sarif > modelwatch.sarif
```

For JS/TS or non-Python repos using Docker:

```bash
docker build -t modelwatch https://github.com/TartarusCode/ModelWatch.git
docker run --rm -v "$PWD:/workspace" modelwatch check --config modelwatch.toml
```

Tip: HTTP contract fetches cache ETag / `Last-Modified` headers under `~/.cache/modelwatch/feed-cache` (override with `MODELWATCH_CACHE_DIR` or `--cache-dir`). Use `--offline` to evaluate against cached contracts without network access, or `--no-cache` to bypass conditional headers.

---

## 2. Slack webhook alerts via GitHub Actions cron

Add a repository secret named `SLACK_WEBHOOK_URL`, then create `.github/workflows/modelwatch-slack.yml`:

```yaml
name: ModelWatch Slack alerts

on:
  schedule:
    - cron: "0 * * * *"
  workflow_dispatch:

jobs:
  notify:
    runs-on: ubuntu-latest
    steps:
      - name: Fetch active drift events and notify Slack
        env:
          SLACK_WEBHOOK_URL: ${{ secrets.SLACK_WEBHOOK_URL }}
        run: |
          ACTIVE="$(curl -fsSL https://tartaruscode.github.io/ModelWatch/data/v1/events/active.json)"
          MESSAGE="$(python3 - <<'PY' <<< "$ACTIVE"
          import json, sys

          data = json.load(sys.stdin)
          lines = []
          for change in data.get("price_changes", []):
              lines.append(
                  f"• *price_change* `{change['model_id']}` ({change.get('field', 'price')}): "
                  f"{change.get('old_value')} → {change.get('new_value')}"
              )
          for event in data.get("lifecycle_events", []):
              provider = f" ({event['provider_name']})" if event.get("provider_name") else ""
              lines.append(f"• *{event['event']}* `{event['model_id']}`{provider}")
          if lines:
              print("ModelWatch drift update:\n" + "\n".join(lines[:20]))
          PY
          )"
          if [ -n "$MESSAGE" ]; then
            python3 - "$MESSAGE" <<'PY' | curl -fsS -X POST -H "Content-Type: application/json" -d @- "$SLACK_WEBHOOK_URL"
          import json, sys
          print(json.dumps({"text": sys.argv[1]}))
          PY
          fi
```

To alert only on models your repo pins, run `modelwatch check --config modelwatch.toml --format json` instead and post non-empty findings.

---

## 3. Atom feed subscriptions

ModelWatch publishes static Atom feeds alongside `recent.jsonl`:

- **Global feed:**
  `https://tartaruscode.github.io/ModelWatch/data/v1/events/feed.atom`
- **Per-provider (model author prefix):**
  `https://tartaruscode.github.io/ModelWatch/data/v1/events/providers/<provider>.atom`
  Example: `.../events/providers/anthropic.atom`
- **Per-model (`/` and `:` encoded as `__`):**
  `https://tartaruscode.github.io/ModelWatch/data/v1/events/models/<encoded-model-id>.atom`
  Example: `.../events/models/anthropic__claude-sonnet-4.6.atom`

Subscribe directly in any RSS/Atom reader (NetNewsWire, Feedbin, Miniflux, FreshRSS, Slack RSS app), or inspect recent entries from the shell:

```bash
curl -fsSL https://tartaruscode.github.io/ModelWatch/data/v1/events/providers/anthropic.atom \
  | python3 -c '
import sys, xml.etree.ElementTree as ET
ns = {"a": "http://www.w3.org/2005/Atom"}
root = ET.fromstring(sys.stdin.read())
for entry in root.findall("a:entry", ns)[:10]:
    print(entry.findtext("a:updated", "", ns), entry.findtext("a:title", "", ns))
'
```
