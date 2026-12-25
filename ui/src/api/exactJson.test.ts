import { expect, it, vi } from "vitest";
import { renderRaw } from "../components/structured-result/rawText";
import { ApiClient } from "./client";
import { compareNumeric, ExactNumber, parseExactJson, stringifyExactJson } from "./exactJson";

it("round-trips every number as written and leaves strings and ordinary numbers alone", () => {
  const text = `{
  "id": 9007199254740993,
  "ratio": 1.0,
  "tiny": 1E-400,
  "plain": 42,
  "text": "id 9007199254740993, \\"1.0\\" \\\\",
  "list": [
    -0,
    12345678901234567890
  ],
  "__proto__": 1.50
}`;
  const value = parseExactJson(text) as Record<string, unknown>;
  expect(stringifyExactJson(value)).toBe(text);
  expect(value.plain).toBe(42);
  expect(value.id).toBeInstanceOf(ExactNumber);
  expect(() => parseExactJson("[1.0")).toThrow();
  expect(() => parseExactJson("[01]")).toThrow();
});

it("reads a published result with the digits Core sent", async () => {
  const wire = '{"id":"r","engagement_id":"p","title":"t","revision":1,"stats":{},"labels":[],"result":{"account_id":9007199254740993}}';
  const client = new ApiClient({ baseUrl: "http://core.invalid/api/v1", fetch: vi.fn(async () => new Response(wire, { headers: { "content-type": "application/json" } })) });
  const record = await client.getStructuredResult("p", "r");
  expect(record.revision).toBe(1);
  expect(renderRaw(record.result).lines).toContain('  "account_id": 9007199254740993');
});

it("orders integers a double cannot tell apart", () => {
  expect(compareNumeric(new ExactNumber("9007199254740993"), 9007199254740992)).toBe(1);
  expect(compareNumeric(2, new ExactNumber("10.0"))).toBe(-1);
});
