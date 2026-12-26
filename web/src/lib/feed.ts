export interface FeedIndexModel {
  id: string;
  name: string;
  prompt_per_million: string | null;
  completion_per_million: string | null;
  expiration_date: string | null;
  active_change_count: number;
  endpoint_count?: number;
}

export interface FeedIndex {
  schema_version: string;
  generated_at: string;
  model_count: number;
  models: FeedIndexModel[];
}

export interface FeedEvent {
  detected_at: string;
  event: string;
  model_id: string;
  field?: string | null;
  provider_name?: string | null;
  endpoint_name?: string | null;
  old_value?: string | null;
  new_value?: string | null;
  details?: Record<string, unknown>;
}

export interface ActiveFeed {
  schema_version: string;
  generated_at: string;
  price_changes: FeedEvent[];
  lifecycle_events: FeedEvent[];
}

export function formatPrice(value: string | null | undefined): string {
  if (value === null || value === undefined) {
    return "—";
  }
  return `$${value}`;
}

export function formatEvent(event: FeedEvent): string {
  const parts = [event.event, event.model_id];
  if (event.field) {
    parts.push(event.field);
  }
  if (event.provider_name) {
    parts.push(event.provider_name);
  }
  return parts.join(" · ");
}

export function parseJsonl(text: string): FeedEvent[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line.length > 0)
    .map((line) => JSON.parse(line) as FeedEvent);
}
