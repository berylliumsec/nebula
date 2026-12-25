import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { parseExactJson } from "../../api/exactJson";
import { StructuredResultDashboard } from "./StructuredResultDashboard";

vi.mock("../../diagnostics", () => ({
  logCaughtDiagnostic: vi.fn(),
  DiagnosticErrorNotice: ({ error }: { error: string }) => <div role="alert">{error}</div>,
}));

const show = (value: unknown, hints?: unknown) =>
  render(<StructuredResultDashboard value={value} hints={hints} title="Result" />);

describe("exploring a previously unseen result", () => {
  it("leads with top-level values and collection counts, with no schema registered", async () => {
    show({
      name: "edge-01",
      status: "quarantined-unknown",
      port: 443,
      note: null,
      hosts: [{ ip: "10.0.0.1" }, { ip: "10.0.0.2" }],
    });
    expect(screen.getByText("edge-01")).toBeInTheDocument();
    // An unrecognised status renders as its own text, not as a pass or a fail.
    expect(screen.getByText("quarantined-unknown")).toBeInTheDocument();
    expect(screen.getByText("443")).toBeInTheDocument();
    expect(screen.getByText("null")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /hosts/ })).toHaveTextContent("array · 2 items");
  });

  it("offers a table for a homogeneous collection and sorts and filters it", async () => {
    const user = userEvent.setup();
    show({ hosts: [{ ip: "10.0.0.2", port: 80 }, { ip: "10.0.0.1", port: 443 }] });
    await user.click(screen.getByRole("tab", { name: "Table" }));

    const header = screen.getByRole("columnheader", { name: /^ip/ });
    expect(header).toHaveAttribute("aria-sort", "none");
    await user.click(within(header).getByRole("button"));
    expect(screen.getByRole("columnheader", { name: /^ip/ })).toHaveAttribute("aria-sort", "ascending");
    const [firstRow] = screen.getAllByRole("row").slice(1);
    expect(firstRow).toHaveTextContent("10.0.0.1");

    await user.type(screen.getByRole("searchbox", { name: /Filter/ }), "10.0.0.2");
    expect(screen.getAllByRole("row")).toHaveLength(2);
    expect(screen.getByText(/Rows 1–1 of 1/)).toBeInTheDocument();
  });

  it("reports a field a row does not carry instead of showing an empty cell", async () => {
    const user = userEvent.setup();
    show({ rows: [{ a: 1, b: 2 }, { a: 3 }] });
    await user.click(screen.getByRole("tab", { name: "Table" }));
    expect(screen.getAllByText("not present")).toHaveLength(1);
  });

  it("always provides a tree, and searches names and values in it", async () => {
    const user = userEvent.setup();
    show({ outer: { inner: { needle: "findme" } }, other: 1 });
    await user.click(screen.getByRole("tab", { name: "Tree" }));
    expect(screen.getByRole("button", { name: /^outer/ })).toBeInTheDocument();

    await user.type(screen.getByRole("searchbox", { name: /Search property names/ }), "findme");
    expect(await screen.findByText(/1 match/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^needle/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^other/ })).not.toBeInTheDocument();
  });

  it("always provides the unmodified raw result", async () => {
    const user = userEvent.setup();
    show({ spaced: "  keep  ", big: 9007199254740993 });
    await user.click(screen.getByRole("tab", { name: "Raw" }));
    const raw = screen.getByLabelText("Raw result text");
    // Asserted on the exact text: the matcher's whitespace normalisation would
    // hide the very thing this view exists to preserve.
    expect(raw.textContent).toContain('"spaced": "  keep  "');
    expect(raw.textContent).toContain('"big": 9007199254740992');
    expect(screen.getByText(/exactly as it was published/)).toBeInTheDocument();
  });

  it("opens the relationship view only for a recognisable graph, with a table beside it", async () => {
    const user = userEvent.setup();
    show({ nodes: [{ id: "a" }, { id: "b" }], edges: [{ source: "a", target: "b" }] });
    await user.click(screen.getByRole("tab", { name: "Relationships" }));

    expect(await screen.findByRole("group", { name: /Relationship graph/ })).toBeInTheDocument();
    // The picture is optional; the relationships are always readable as rows.
    const table = screen.getByRole("table", { name: /Relationships in/ });
    expect(within(table).getByRole("cell", { name: "a" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Hide the picture" }));
    expect(screen.queryByRole("group", { name: /Relationship graph/ })).not.toBeInTheDocument();
    expect(within(table).getByRole("cell", { name: "b" })).toBeInTheDocument();
  });

  it("does not offer relationships for something that only resembles a graph", () => {
    show({ nodes: [{ id: "a" }], edges: [{ from: "a" }] });
    expect(screen.queryByRole("tab", { name: "Relationships" })).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Tree" })).toBeInTheDocument();
  });

  it("renders unsafe URLs and embedded markup as text", async () => {
    const user = userEvent.setup();
    show({ link: "javascript:alert(1)", safe: "https://example.com/ok", markup: "<img src=x onerror=alert(1)>" });
    expect(screen.queryByRole("link", { name: "javascript:alert(1)" })).not.toBeInTheDocument();
    expect(screen.getByText("javascript:alert(1)")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "https://example.com/ok" })).toHaveAttribute("rel", expect.stringContaining("noopener"));
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(document.querySelector("img")).toBeNull();
    await user.click(screen.getByRole("tab", { name: "Raw" }));
    expect(document.querySelector("img")).toBeNull();
  });

  it("opens one inspector from any view and returns focus when it closes", async () => {
    const user = userEvent.setup();
    show({ hosts: [{ ip: "10.0.0.1", tags: ["edge"] }] });
    const opener = screen.getByRole("button", { name: /^hosts/ });
    await user.click(opener);

    const inspector = screen.getByRole("complementary", { name: "hosts" });
    expect(within(inspector).getByText("$.hosts")).toBeInTheDocument();
    expect(within(inspector).getAllByText("array · 1 item").length).toBeGreaterThan(0);
    expect(document.activeElement).toHaveTextContent("hosts");

    await user.click(screen.getByRole("button", { name: "Close detail" }));
    expect(screen.queryByText("$.hosts")).not.toBeInTheDocument();
    // Focus is restored on the frame after the inspector unmounts.
    await waitFor(() => expect(document.activeElement).toBe(opener));
  });

  it("routes from the inspector back to the value's place in the raw result", async () => {
    const user = userEvent.setup();
    show({ outer: { target: "here" } });
    await user.click(screen.getByRole("button", { name: /^outer/ }));
    await user.click(screen.getByRole("button", { name: /Show in raw result/ }));
    expect(screen.getByLabelText("Raw result text").textContent).toContain('"target": "here"');
  });

  it("keeps a large collection usable without rendering all of it", async () => {
    const user = userEvent.setup();
    const rows = Array.from({ length: 5_000 }, (_item, index) => ({ index, name: `row-${index}` }));
    show({ rows });
    await user.click(screen.getByRole("tab", { name: "Table" }));
    expect(screen.getAllByRole("row")).toHaveLength(26);
    expect(screen.getByText(/Rows 1–25 of 5,000/)).toBeInTheDocument();
    expect(screen.getByText(/Columns were inferred from the first 200 of 5,000 rows/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByText(/Rows 26–50 of 5,000/)).toBeInTheDocument();
  });

  it("handles empty, null-heavy and scalar results without a specialised view", () => {
    const { unmount } = show({});
    expect(screen.getByText(/empty object/)).toBeInTheDocument();
    unmount();

    const scalar = show("just text");
    expect(screen.getByText(/single string value/)).toBeInTheDocument();
    scalar.unmount();

    show({ a: null, b: null });
    expect(screen.getAllByText("null")).toHaveLength(2);
    expect(screen.queryByRole("tab", { name: "Table" })).not.toBeInTheDocument();
  });

  it("applies optional hints and ignores invalid ones without losing the result", async () => {
    const user = userEvent.setup();
    show(
      { secret: "hunter2", name: "edge-01", rows: [{ a: 1, b: 2 }] },
      { fieldOrder: ["name"], redactFields: ["secret"], labels: { name: "Host name" }, formats: { name: "hologram" } },
    );
    expect(screen.getByText("Host name")).toBeInTheDocument();
    expect(screen.queryByText("hunter2")).not.toBeInTheDocument();
    expect(screen.getByText(/1 presentation hint was not used/)).toBeInTheDocument();

    // Redaction masks a value; it never removes it.
    await user.click(screen.getByRole("button", { name: /Reveal/ }));
    expect(screen.getByText("hunter2")).toBeInTheDocument();
  });
});

describe("values a hint hides", () => {
  const openTab = (name: string | RegExp) => fireEvent.click(screen.getByRole("tab", { name }));
  const search = (text: string) => fireEvent.change(screen.getByRole("searchbox"), { target: { value: text } });
  const pem = "-----BEGIN KEY-----\nSYNTHETICSECRET\n-----END KEY-----";

  it("masks a multi-line value in every view, and shows it only after Reveal", () => {
    const { container } = show({ key: pem, name: "edge" }, { redactFields: ["key"] });
    for (const view of ["Overview", "Tree", "Raw"]) {
      openTab(view);
      expect(container.innerHTML).not.toContain("SYNTHETICSECRET");
    }
    expect(screen.getByText("1 hidden value is masked here. Copy and Download include it.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy raw JSON, including hidden values" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Reveal" }));
    expect(screen.getByLabelText("Raw result text").textContent).toContain("SYNTHETICSECRET");

    openTab("Tree");
    expect(screen.getByRole("button", { name: "Copy value of key (hidden)" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Reveal" }));
    expect(container.textContent).toContain("SYNTHETICSECRET");
    fireEvent.click(screen.getByRole("button", { name: "Hide" }));
    expect(container.textContent).not.toContain("SYNTHETICSECRET");
  });

  it("reveals one field in the inspector without revealing the next one", () => {
    const { container } = show({ one: "FIRSTVALUE", two: "SECONDVALUE" }, { redactFields: ["one", "two"] });
    openTab("Tree");
    fireEvent.click(screen.getByRole("button", { name: "Inspect one" }));
    const value = () => within(within(screen.getByRole("complementary")).getByRole("region", { name: "Value" }));
    fireEvent.click(value().getByRole("button", { name: "Reveal" }));
    expect(container.textContent).toContain("FIRSTVALUE");
    fireEvent.click(screen.getByRole("button", { name: "Inspect two" }));
    expect(container.textContent).not.toContain("SECONDVALUE");
  });

  it.each([
    ["the whole result", "ROOTSECRET", ["$"]],
    ["everything under a hidden container", { auth: { token: "ROOTSECRET", list: ["ROOTSECRET"] } }, ["auth"]],
    ["a path written without its root", { a: { k: "ROOTSECRET" } }, ["a.k"]],
    ["a field past the 200th hint", { last: "ROOTSECRET" }, [...Array.from({ length: 250 }, (_item, index) => `f${index}`), "last"]],
  ])("masks %s", (_case, value, redactFields) => {
    const { container } = show(value, { redactFields });
    expect(container.innerHTML).not.toContain("ROOTSECRET");
    openTab("Tree");
    for (const name of [/^auth/, /^list/, /^a\b/]) {
      const row = screen.queryAllByRole("button", { name, expanded: false })[0];
      if (row) fireEvent.click(row);
    }
    expect(container.innerHTML).not.toContain("ROOTSECRET");
    openTab("Raw");
    expect(container.innerHTML).not.toContain("ROOTSECRET");
  });

  it("does not answer a search, a filter or a sort from a hidden value", async () => {
    show({ rows: [{ n: "a", pin: "222" }, { n: "b", pin: "111" }] }, { redactFields: ["pin"] });
    openTab("Tree");
    search("111");
    expect(await screen.findByText(/^0 matches/)).toBeInTheDocument();
    openTab("Table");
    expect(within(screen.getByRole("columnheader", { name: "pin" })).queryByRole("button")).toBeNull();
    search("111");
    expect(screen.getByText(/No row matches/)).toBeInTheDocument();
  });

  it("keeps hidden values out of relationships, references and the language label", async () => {
    const { container } = show(
      { nodes: [{ id: "ID-ONE", name: "alpha" }, { id: "ID-TWO", name: "beta" }], edges: [{ source: "ID-ONE", target: "ID-TWO" }], code: "a\nb", language: "HIDDENLANG" },
      { redactFields: ["id", "source", "target", "language"] },
    );
    expect(container.innerHTML).not.toContain("HIDDENLANG");
    openTab("Relationships");
    const table = await screen.findByRole("table", { name: /Relationships in/ });
    expect(within(table).getAllByRole("cell", { name: "Hidden value" })).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "alpha" }));
    expect(screen.queryByText("References")).toBeNull();
    expect(container.innerHTML).not.toMatch(/ID-(ONE|TWO)/);
  });
});

describe("showing exactly what was published", () => {
  const openTab = (name: string | RegExp) => fireEvent.click(screen.getByRole("tab", { name }));

  it.each(["Overview", "Tree", "Table"])("shows fields named __proto__ and constructor in the %s", (view) => {
    show(JSON.parse('{"__proto__":"p","constructor":"c","rows":[{"__proto__":"p","constructor":"c"},{"x":1}]}'));
    openTab(view);
    expect(screen.queryByRole("alert")).toBeNull();
    for (const name of ["__proto__", "constructor"]) expect(screen.getAllByText(name).length).toBeGreaterThan(0);
    // The second row carries neither, and does not claim an inherited one.
    if (view === "Table") expect(within(screen.getAllByRole("row")[2]).getAllByText("not present")).toHaveLength(2);
  });

  it("keeps large integers exact in the views and orders them", () => {
    show(parseExactJson('{"rows":[{"id":9007199254740993},{"id":9007199254740992}]}'));
    openTab("Table");
    fireEvent.click(within(screen.getByRole("columnheader", { name: /^id/ })).getByRole("button"));
    expect(screen.getAllByRole("row").slice(1).map((row) => within(row).getByRole("cell", { name: /^\d+$/ }).textContent)).toEqual(["9007199254740992", "9007199254740993"]);
    openTab("Raw");
    expect(screen.getByLabelText("Raw result text").textContent).toContain('"id": 9007199254740993');
  });

  it("starts another collection with its own columns, filter and sort", () => {
    show(
      { hosts: [{ ip: "10.0.0.1", port: 1 }, { ip: "10.0.0.2", port: 2 }], users: [{ user: "ann", age: 1 }, { user: "bob", age: 2 }] },
      { tableColumns: { "$.users": ["user"] } },
    );
    openTab("Tables (2)");
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "10.0.0.1" } });
    fireEvent.change(screen.getByRole("combobox", { name: "Collection" }), { target: { value: "$.users" } });
    expect(screen.getByRole("searchbox")).toHaveValue("");
    expect(screen.getAllByRole("row")).toHaveLength(3);
    expect(screen.queryByRole("columnheader", { name: /^age/ })).toBeNull();
  });

  it("sorts missing values last in both directions", () => {
    show({ rows: [{ a: 1, b: 5 }, { a: 2 }, { a: 3, b: 9 }, { a: 4, b: null }] });
    openTab("Table");
    const order = () => screen.getAllByRole("row").slice(1).map((row) => within(row).getAllByRole("cell")[0].textContent);
    const sort = () => fireEvent.click(within(screen.getByRole("columnheader", { name: /^b/ })).getByRole("button"));
    sort();
    expect(order()).toEqual(["1", "3", "2", "4"]);
    sort();
    expect(order()).toEqual(["3", "1", "2", "4"]);
  });

  it("shows a tree match past child 5,000, in published order", async () => {
    show({ list: Array.from({ length: 6_000 }, (_item, index) => (index === 5_500 || index === 3 ? "needle" : `v${index}`)) });
    openTab("Tree");
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "needle" } });
    expect(await screen.findByText(/^2 matches/, {}, { timeout: 5_000 })).toBeInTheDocument();
    expect([...document.querySelectorAll('[data-match="true"] .structured-tree-name')].map((item) => item.textContent)).toEqual(["3", "5500"]);
  });

  it("goes to the first raw match, then to the next", () => {
    show(Object.fromEntries(Array.from({ length: 4_000 }, (_item, index) => [`k${index}`, index === 2_500 || index === 3_900 ? "needle" : index])));
    openTab("Raw");
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "needle" } });
    const current = () => document.querySelector('.structured-raw-line[aria-current="true"]')?.textContent;
    expect(screen.getByText("Match 1 of 2")).toBeInTheDocument();
    expect(current()).toContain('"k2500"');
    fireEvent.click(screen.getByRole("button", { name: "Next match" }));
    expect(current()).toContain('"k3900"');
  });

  it("lists every relationship, including those the picture leaves out", async () => {
    show({
      nodes: Array.from({ length: 900 }, (_item, index) => ({ id: `n${index}`, name: `node ${index}` })),
      edges: [{ source: "n0" }, ...Array.from({ length: 899 }, (_item, index) => ({ source: `n${index}`, target: `n${index + 1}` }))],
    });
    openTab("Relationships");
    const table = await screen.findByRole("table", { name: /Relationships in/ }, { timeout: 5_000 });
    expect(screen.getByText(/The picture shows 299 of 900 relationships/)).toBeInTheDocument();
    expect(within(table).getAllByRole("row")).toHaveLength(801);
    expect(within(table).getByText("not present")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show 100 more of 900 relationships" }));
    expect(within(table).getAllByRole("row")).toHaveLength(901);
    expect(within(table).getByRole("cell", { name: "node 899" })).toBeInTheDocument();
  }, 20_000);
});
