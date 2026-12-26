import { useEffect, useState } from "react";
import {
  type ActiveFeed,
  type FeedEvent,
  type FeedIndex,
  formatPrice,
  parseJsonl,
} from "./lib/feed";

function dataUrl(path: string): string {
  const base = import.meta.env.BASE_URL.endsWith("/")
    ? import.meta.env.BASE_URL
    : `${import.meta.env.BASE_URL}/`;
  return `${base}data/${path}`;
}

async function fetchText(path: string): Promise<string> {
  const response = await fetch(dataUrl(path));
  if (!response.ok) {
    throw new Error(`${path}: HTTP ${response.status}`);
  }
  return response.text();
}

export function App() {
  const [index, setIndex] = useState<FeedIndex | null>(null);
  const [active, setActive] = useState<ActiveFeed | null>(null);
  const [recent, setRecent] = useState<FeedEvent[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    Promise.all([
      fetchText("v1/index.json").then((text) => JSON.parse(text) as FeedIndex),
      fetchText("v1/events/active.json").then(
        (text) => JSON.parse(text) as ActiveFeed,
      ),
      fetchText("v1/events/recent.jsonl").then(parseJsonl),
    ])
      .then(([nextIndex, nextActive, nextRecent]) => {
        setIndex(nextIndex);
        setActive(nextActive);
        setRecent(nextRecent);
      })
      .catch((err: unknown) => {
        setError(err instanceof Error ? err.message : "Unknown error");
      });
  }, []);

  if (error) {
    return (
      <main className="shell">
        <h1>ModelWatch</h1>
        <p className="error">Failed to load the v1 feed: {error}</p>
        <p>
          Run <code>uv run python -m modelwatch.build</code> to generate data
          under <code>web/public/data/v1/</code>.
        </p>
      </main>
    );
  }

  if (!index || !active) {
    return (
      <main className="shell">
        <p>Loading ModelWatch feed…</p>
      </main>
    );
  }

  const expiringSoon = index.models
    .filter((model) => model.expiration_date)
    .sort((a, b) =>
      (a.expiration_date ?? "").localeCompare(b.expiration_date ?? ""),
    )
    .slice(0, 8);

  return (
    <main className="shell">
      <header className="hero">
        <p className="eyebrow">Contract feed</p>
        <h1>ModelWatch</h1>
        <p className="lede">
          Track hosted LLM model lifecycle and pricing drift — silent delistings,
          dropped parameters, expiration dates, endpoint changes and
          price changes — without a model catalog dashboard.
        </p>
        <p className="muted">
          Feed generated {new Date(index.generated_at).toLocaleString()} ·{" "}
          {index.model_count.toLocaleString()} models tracked
        </p>
        <nav className="links" aria-label="Feed files">
          <a href={dataUrl("v1/index.json")}>index.json</a>
          <a href={dataUrl("v1/events/recent.jsonl")}>recent.jsonl</a>
          <a href={dataUrl("v1/events/active.json")}>active.json</a>
          <a href={dataUrl("v1/events/feed.atom")}>feed.atom</a>
        </nav>
      </header>

      <section className="cards" aria-label="Feed summary">
        <article className="card">
          <h2>Models</h2>
          <p className="big">{index.model_count}</p>
        </article>
        <article className="card">
          <h2>Active price changes</h2>
          <p className="big">{active.price_changes.length}</p>
        </article>
        <article className="card">
          <h2>Lifecycle events (24h)</h2>
          <p className="big">{active.lifecycle_events.length}</p>
        </article>
        <article className="card">
          <h2>Events (90d)</h2>
          <p className="big">{recent.length}</p>
        </article>
      </section>

      <section className="panel">
        <h2>Check a repo in CI</h2>
        <pre>
          <code>{`uv run modelwatch init --feed https://tartaruscode.github.io/ModelWatch/data/v1
uv run modelwatch check --config modelwatch.toml
uv run modelwatch diff --model anthropic/claude-sonnet-4.6`}</code>
        </pre>
        <p className="muted">
          <code>modelwatch check</code> reads <code>modelwatch.toml</code> and
          fails on missing/delisted models, price ceilings, required parameters,
          endpoint count or uptime, and expiry. Warnings do not fail the build.
        </p>
      </section>

      <section className="panel">
        <h2>Active price changes</h2>
        {active.price_changes.length === 0 ? (
          <p className="muted">No active changes.</p>
        ) : (
          <ul className="events">
            {active.price_changes.map((event, indexKey) => (
              <li key={`${event.model_id}-${event.field ?? ""}-${indexKey}`}>
                <strong>{event.model_id}</strong>{" "}
                <span>
                  {event.field ?? "price"} · {event.old_value} →{" "}
                  {event.new_value}
                </span>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="panel">
        <h2>Recent lifecycle events</h2>
        <ul className="events">
          {recent.slice(0, 60).map((event, indexKey) => (
            <li key={`${event.model_id}-${event.event}-${indexKey}`}>
              <time dateTime={event.detected_at}>
                {event.detected_at.slice(0, 16).replace("T", " ")}Z
              </time>{" "}
              <strong>{event.event}</strong> <span>{event.model_id}</span>
              {event.provider_name ? (
                <span className="muted"> · {event.provider_name}</span>
              ) : null}
            </li>
          ))}
        </ul>
      </section>

      <section className="panel">
        <h2>Upcoming expirations</h2>
        <ul className="events">
          {expiringSoon.map((model) => (
            <li key={model.id}>
              <strong>{model.id}</strong>{" "}
              <span className="muted">expires {model.expiration_date}</span>{" "}
              <span>
                {formatPrice(model.prompt_per_million)} /{" "}
                {formatPrice(model.completion_per_million)} per 1M
              </span>
            </li>
          ))}
        </ul>
      </section>

      <footer className="footer">
        <p className="muted">
          Data is fetched at build time; not affiliated with or endorsed by
          OpenRouter. See <code>README.md</code> and <code>docs/</code>.
        </p>
      </footer>
    </main>
  );
}
