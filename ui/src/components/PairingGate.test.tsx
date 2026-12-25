import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { PairingGate } from "./PairingGate";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.location.hash = ""; });

it.each([
  ["a validation failure", 422, JSON.stringify({ detail: [{ type: "string_too_short", loc: ["body", "secret"], msg: "String should have at least 20 characters" }] }), /pairing link is incomplete/],
  ["a refusal", 409, JSON.stringify({ detail: "Pairing link expired" }), /^Pairing link expired/],
  ["an answer without JSON", 502, "<html>Bad gateway</html>", /^Pairing was rejected\./],
])("explains %s", async (_name, status, body, message) => {
  window.location.hash = "#pair=short&code=123456";
  vi.stubGlobal("fetch", vi.fn(async () => new Response(body, { status })));
  render(<PairingGate><p>app</p></PairingGate>);
  fireEvent.click(screen.getByRole("button", { name: "Pair device" }));
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toMatch(message);
  expect(screen.getByRole("button", { name: "Pair device" })).toBeEnabled();
});
