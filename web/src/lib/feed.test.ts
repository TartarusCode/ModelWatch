import { describe, expect, it } from "vitest";
import { formatEvent, formatPrice, parseJsonl } from "./feed";

describe("feed helpers", () => {
  it("formats missing and present prices", () => {
    expect(formatPrice(null)).toBe("—");
    expect(formatPrice("1.25")).toBe("$1.25");
  });

  it("formats an event label", () => {
    expect(
      formatEvent({
        detected_at: "2026-12-26T16:02:00Z",
        event: "endpoint_added",
        model_id: "acme/demo",
        field: null,
        provider_name: "Chutes",
      }),
    ).toBe("endpoint_added · acme/demo · Chutes");
  });

  it("parses JSONL and skips blank lines", () => {
    const events = parseJsonl(
      '{"detected_at":"2026-12-26T16:02:00Z","event":"a","model_id":"m"}\n\n{"detected_at":"2026-12-26T17:02:00Z","event":"b","model_id":"n"}\n',
    );
    expect(events.map((event) => event.event)).toEqual(["a", "b"]);
  });
});
