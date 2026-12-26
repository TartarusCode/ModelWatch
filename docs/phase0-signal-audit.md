# ModelWatch — Phase 0 Signal Audit (Gate 0)

- **Status:** Published 2026-12-26. Demand validation was intentionally skipped to proceed to Phase 1 Week 2.
- **Run date:** 2026-12-26
- **Source data snapshot:** `meta.json` `generated_at: 2026-12-26T22:31:52Z` (commit `51eb9eee2`)
- **Dataset:** 463 live models · 1,529 historical episodes (`2026-05-29` → `2026-12-26`) · 52 active changes · 500-line `new-model-events.jsonl` tail
- **Gate 0 Verdict:** **ADJUST** — Raw alert stream fails the ≤25% noise bar catastrophically. **Do not ship `modelwatch check` alerts or Slack/Atom feeds on top of OpenRouter's top-level `/api/v1/models` `pricing` field.** The clean underlying signal exists, and the fix is straightforward: track **per-endpoint** contracts instead of OpenRouter's rotating headline price.

---

## 1. Headline Finding

OpenRouter's top-level `pricing` field on `/api/v1/models` is **not a canonical vendor price**. Across 425 live models with endpoint listings:
- **330** match the cheapest-prompt endpoint, **331** match the first listed endpoint, and **2** match *no* listed endpoint at all (`openai/gpt-5.6-sol`, `google/gemini-3.8-flash` — both sitting at an exact **1.10×** multiplier above listed standard endpoints).
- Multi-price models (`≥2` distinct `(prompt, completion)` endpoint prices) are only **32.4% of the live catalog (150 / 463)**, yet they generate **80.6% of all 1,529 episodes (1,233 / 1,529)**.
- In the last 90 days, the pipeline emitted **922 episodes (~71.7/week)**. Only **74 (~5.8/week)** were on single-price base models (**122 / ~9.5/week** including single-price `:batch`/`:tee` variants).

Shipping CI/Slack alerts against the current episode stream would flood developers with ~81–88% non-repricing noise and get muted within a week.

---

## 2. Mutually Exclusive Classification — All 1,529 Episodes

| Bucket | Count | Share | Recovered (reversed) | Settled | Active |
|---|---:|---:|---:|---:|---:|
| `A_delisted_ghost_active` (absent from live catalog) | 4 | 0.3% | 0 (0.0%) | 0 | 4 |
| `B_dropped_field_ghost_active` (field now `null`) | 1 | 0.1% | 0 (0.0%) | 0 | 1 |
| `C_delisted_model_historical` (now absent from catalog) | 80 | 5.2% | 12 (15.0%) | 68 | 0 |
| `D_endpoint_swap_proven` (both `old` & `new` match current endpoints) | 287 | 18.8% | 57 (19.9%) | 205 | 25 |
| `E_multi_price_endpoint_churn_probable` (`≥2` distinct endpoint prices, incl. cache fields & past endpoint churn) | 946 | 61.9% | **498 (52.6%)** | 435 | 13 |
| `F_variant_single_price` (`:batch`/`:tee`/`:thinking`, single price tier) | 74 | 4.8% | 10 (13.5%) | 60 | 4 |
| `G_base_single_provider` (single provider, single price tier) | 132 | 8.6% | **10 (7.6%)** | 117 | 5 |
| `H_base_multi_prov_uniform_price` (≥2 providers, identical price) | 5 | 0.3% | **0 (0.0%)** | 5 | 0 |
| **Total** | **1,529** | **100.0%** | **587 (38.4%)** | **890** | **52** |

Key diagnostic split:
- **Multi-price / endpoint-churn / ghosts (`A+B+D+E`):** **1,238 / 1,529 (81.0%)**
- **Clean base single/uniform-price (`G+H`):** **137 / 1,529 (9.0%)** — reversal rate only **7.3%**
- **Clean including single-price variants (`F+G+H`):** **211 / 1,529 (13.8%)** — reversal rate only **9.5%**
- **Currently active alerts (52 total):** 25 proven endpoint swaps (**48.1%**), 13 multi-price models (**25.0%**), 9 single-provider (**17.3%**), 4 delisted ghosts (**7.7%**), 1 dropped-field ghost (**1.9%**).

---

## 3. Smoking-Gun Root Causes (Verified Against Git Commits)

### 3.1 New Endpoint Launch Reported as `-50%` Price Cut
- **`moonshotai/kimi-k3.1-pro:tee` (`6237480cf9`, `2026-12-26T16:02Z`):**
  - Before 16:02Z: 1 endpoint (`Tinfoil`, `$4.00 / $20.00`).
  - At 16:02Z: **`Chutes` launched a second endpoint at `$2.00 / $10.00`**. `Tinfoil` never changed its price.
  - OpenRouter switched top-level `pricing` to `Chutes`, and ModelWatch emitted **3 active `-50%` cut alerts** (`prompt`, `completion`, `input_cache_read`).

### 3.2 Loss-Leader Endpoint Ping-Pong (Extreme Episode Concentration)
- Top 20 of 185 models with episodes produce **767 / 1,529 (50.2%)** of all episodes; top 50 produce **73.0%**.
- Four open-weight multi-provider families (`z-ai` 295, `qwen` 284, `deepseek` 282, `moonshotai` 152) account for **1,013 / 1,529 episodes (66.2%)** despite representing only ~22% of the catalog.
- **`z-ai/glm-5.2` (101 episodes, 77 recovered):** toggles between `Wafer` (`$0.007` prompt / `$5.80–$7.00` completion) and `CoreWeave` (`$0.62` prompt / `$2.42` completion) roughly every 2 weeks.
- **Exact `A → B → A` ping-pong:** 250 / 1,529 episodes (**16.4%**) reverse back to within 5% of the prior price.
- **Fast reversals:** of 587 recovered episodes, **30.8% reverse in <12h**, **45.5% in <24h**, and **56.0% in <48h** (median `33.0h`, p10 `2.0h`).
- **Simultaneous opposite-direction prompt/completion moves:** 33 events (74 episodes, 4.8%) — signature of swapping between asymmetric providers (cheap prompt / expensive completion vs. balanced).
- **Churn concentration:** 845 / 1,529 episodes (**55.2%**) come from `(model_id, field)` pairs that have already triggered **7+ times** (508 episodes = **33.2%** triggered **13+ times**).

### 3.3 The `01:01 UTC` Exact `1.10×` Surcharge Flap
- **311 of 1,529 episodes (20.3%)** fire in the `01:xx UTC` hour — **244 at `01:01 UTC` alone** (2-build confirmation after changes appearing at `00:31 UTC`).
- **`openai/gpt-5.6-sol` (`295423d8f` → `ed5df8dc7`, `2026-12-23`):**
  - Top-level pricing flipped `$5.00/$30.00` → **`$5.50/$33.00`** (`+10.0%` across prompt, completion, cache read, and cache write) at `00:31 UTC` while **all 5 listed endpoints remained unchanged** (`Amazon Bedrock $5/$30`, `Azure $5/$30`, `OpenAI $2.50/$15`, `$5/$30`, `$10/$60`).
  - Its history repeats this exact `+10%` flip at `00:31 UTC` on `2026-11-12`, `11-14`, `11-15`, `11-16`, `12-07`, `12-08`, `12-12`, and `12-23`.
- **`google/gemini-3.8-flash`:** same exact **1.10×** gap right now — top-level `$0.825/$4.125` vs. listed standard endpoints `$0.75/$3.75` (neither matches!).
- Likely cause: an unlisted OpenRouter regional/data-residency/service-tier override or daily pricing sync applying a 10% surcharge without appearing in `/endpoints`. (To confirm against OpenRouter's live API/docs before treating as settled fact.)

### 3.4 Single-Provider Multi-Tier Flapping
- Of 266 single-provider live models, **22 carry ≥2 price tiers under that same provider** (e.g., `DeepInfra`, `Alibaba`), producing **70 episodes**:
  - `z-ai/glm-4.7` (14×), `nvidia/nemotron-3-super-120b-a12b` (12×), `deepseek/deepseek-v4-flash-vision-exp` (12×), `z-ai/glm-4.6` (12×), `qwen/qwen3.7-plus` (9×).
- Even the 9 "single-provider" active changes include 2 non-obvious discrepancies:
  - `deepseek/deepseek-v4.1-flash-1017:tee` reports active prompt cut `$0.30 → $0.21` (`-30%`) while sole endpoint `Near AI` still lists `$0.30 / $1.20`.
  - `amazon/ergo-1.0:batch` reports active prompt hike `$0.413 → $0.485` while sole endpoint `Morph` lists `$0.477 / $1.427`.

### 3.5 Sub-Threshold Episodes (`|pct_change| < 10%`)
- **33 / 1,529 episodes (2.2%)** have `|pct_change| < 10%` (ratio `< 0.10`), and **40 (2.6%)** have `|delta| < $0.05/M`.
- Recent examples: `z-ai/glm-5.1` (`2026-12-19`, `$2.9524 → $2.9500`, `-0.08%`), `moonshotai/kimi-k3.1-pro` (`2026-12-23`, `$1.35 → $1.41`, `+4.4%`), `amazon/ergo-1.0:batch` (`2026-12-26`, `$1.35 → $1.286`, `-4.7%`).
- Needs code check in `price_change_state.py` (likely triggered by `anchor` or prior-build step diverging from `episode_start`, or a legacy rule before `episode_start` was recorded). Note also: `pct_change` in `price-changes.json` is stored as a decimal **ratio** (`0.1` = `+10%`), not a percentage — document clearly before exposing any public CLI/API.

### 3.6 `new-model-events.jsonl` Flapping
- 500 lines contain only **363 unique model IDs**: **92 IDs repeat** → **137 extra duplicate lines (27.4% noise)**.
- **67 of the 92 flapping IDs (72.8%) are `:batch` variants**, plus 18 base, 6 `:free`, 1 `:tee`.
- Worst flapper: `liquid/lfm-2.5-2.6b:free` (9×), `z-ai/glm-5.2:batch` (5×), `z-ai/glm-5.2:free` (5×), `openai/gpt-5.5:batch` (4×), `openai/gpt-5:batch` (4×).

---

## 4. High-Value Signal We *Aren't* Surfacing Yet

While auditing the catalog, one **immediately actionable, zero-noise** signal jumped out: **`expiration_date`**.

**25 live models currently carry an explicit `expiration_date` — 8 expire within the next 5 days:**

| Expiration Date | Model ID | Days from 2026-12-26 |
|---|---|---:|
| `2026-12-28` | `anthropic/claude-opus-4.1:batch` | **2 days** |
| `2026-12-28` | `google/gemini-2.5-pro-preview` | **2 days** |
| `2026-12-28` | `google/gemini-3-pro-image-preview` | **2 days** |
| `2026-12-28` | `google/gemini-3.1-flash-image-preview` | **2 days** |
| `2026-12-28` | `google/gemini-3.1-flash-lite-preview` | **2 days** |
| `2026-12-31` | `microsoft/phi-4` | **5 days** |
| `2026-12-31` | `mistralai/codestral-2508` | **5 days** |
| `2026-12-31` | `mistralai/codestral-2508:batch` | **5 days** |
| `2027-01-08` | `anthropic/claude-opus-4.1` | 13 days |
| `2027-01-13` | `openai/gpt-4o-2024-05-13` | 18 days |
| `2027-01-14` | `openai/gpt-4.1-mini` & `:batch` | 19 days |
| `2027-01-19` | `fireworks/ember-1`, `qwen/qwen3.8-2.4t-a95b` | 24 days |
| `2027-01-20` | `openai/gpt-audio`, `openai/gpt-audio-mini` | 25 days |
| `2027-01-26` | `moonshotai/kimi-k2.5` | 31 days |
| `2027-01-28` | `google/gemini-3.6-flash` & `:batch`, `gemini-3.7-flash` & `:batch` | 33 days |
| `2027-02-09` | `openai/gpt-5`, `openai/gpt-5-nano` | 45 days |
| `2027-03-15` | `google/gemini-2.5-flash-image` | 79 days |

ModelWatch **already fetches and stores `expiration_date`**, yet emits zero alerts, zero countdowns, and zero CI checks for it. Compare that to `mistralai/mistral-medium-3` / `-3.1` silently disappearing 39 days ago.

---

## 5. Genuine Signal Examples (What Good Alerts Look Like)

From the clean single-provider / uniform-price bucket (`G+H`, 137 episodes, 7.3% reversal rate) and real `web_search` changes:
- `inclusionai/ling-3.1-flash` (`2026-12-15`): `-75.0%` prompt (`$0.30 → $0.075`) & completion (`$0.90 → $0.225`) [settled]
- `upstage/solar-mini-4-5` (`2026-12-16`): `+200.0%` completion (`$0.04 → $0.12`) [settled]
- `radixark/daisyrose-27b` (`2026-12-17`): `+33.3%` prompt & completion [settled]
- `thinkingmachines/inkling` (`2026-12-09`): `+25.0%` prompt & completion, `+27.1%` cache read [settled]
- `cognitivecomputations/dolphin-mistral-24b-venice-edition` (`2026-12-21`): `-50.0%` prompt & completion [active]
- `juice/juice-1` (`2026-12-23`): `+25.0%` prompt & completion (`$17.60 → $22.00`) [active]
- `sakana/fugu-max` (`2026-12-25`): `web_search` `-30.0%` (`$0.01 → $0.007/search`) [active]
- `openai/gpt-5.6-luna` / `terra` (`2026-07-27`): `web_search` `-50.0%` (`$0.01 → $0.005/search`) [settled]

These average **~5–6 real base-model repricings per week** (plus ~3–4 single-price `:batch`/`:tee` moves), alongside **~1–2 real delistings/expirations per week**. That is the exact cadence developers *will* keep unmuted in Slack and CI.

---

## 6. Design Changes Required Before Shipping Phase 1 Alerts

1. **Diff per `(model_id, provider_name, endpoint_name)`, not top-level `pricing`.**
   - When `Chutes` enters at `$2/$10` next to `Tinfoil` at `$4/$20`, emit **`endpoint_added`**, NOT a `-50%` price cut.
   - Keep `model_price_change` strictly for: (a) a specific endpoint changing its own rate, or (b) the **minimum/median across stable providers** shifting sustainedly (labelled explicitly as `effective_floor_change`).
2. **Exclude `:batch` / `:tee` / `:free` variants from default noise** (opt-in flags per variant) and suppress re-listed IDs for 30 days in `new-model-events.jsonl` (cuts 27.4% duplicate noise immediately).
3. **Quarantine the `01:01 UTC` `1.10×` phantom surcharge.** Flag any exact `+10%` top-level move where *zero* listed endpoints moved as `unverified_top_level_delta` (not a user-facing price hike) until confirmed against OpenRouter's live API behavior.
4. **Promote `expiration_date` and `model_delisted` / `field_removed` / `capability_removed` to first-class events.** These are higher-signal and lower-noise than price diffs for CI contract checks.
5. **Fix H1 + the 33 sub-10% episodes** before exposing any public webhook or Action.

---

## 7. Next Phase 0 Steps (Still Remaining)

1. Run the 100-line GitHub code-search scanner for active public repos pinning:
   - Upcoming expirations (next 5–19 days): `google/gemini-2.5-pro-preview`, `microsoft/phi-4`, `mistralai/codestral-2508`, `anthropic/claude-opus-4.1`, `openai/gpt-4o-2024-05-13`, `openai/gpt-4.1-mini`
   - Already-delisted ghosts: `mistralai/mistral-medium-3`, `mistralai/mistral-medium-3.1`, `moonshotai/kimi-k3:tee`
   - Real clean hikes: `juice/juice-1`, `thinkingmachines/inkling`, `upstage/solar-mini-4-5`
2. Post the concise empirical findings (with the `1.10×` surcharge mystery, the endpoint-swap insight, and the expiring-model hit counts) to test developer pull (**Gate 0**).
3. Back up the 7,029 git snapshot commits to Parquet/NDJSON outside `main` and clean up `export-*.json` (L8) + commit `.gitattributes` (M2).
