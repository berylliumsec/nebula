import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { DiagnosticErrorNotice } from "./DiagnosticErrorNotice";
import { rememberDiagnosticErrorPresentation } from "./logger";

describe("DiagnosticErrorNotice", () => {
  it("dismisses on a notice click or close control while preserving the diagnostics link and later errors", () => {
    const { rerender } = render(<DiagnosticErrorNotice error="First failure" />);
    const diagnosticsLink = screen.getByRole("link", { name: "View diagnostics" });
    diagnosticsLink.addEventListener("click", (event) => event.preventDefault());
    fireEvent.click(diagnosticsLink);
    expect(screen.getByRole("alert")).toBeVisible();
    fireEvent.click(screen.getByText("First failure"));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    rerender(<DiagnosticErrorNotice error="Second failure" compact />);
    expect(screen.getByText("Second failure")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss error" }));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows a structured safe reason, retryability, code, and correlated diagnostics link", () => {
    const error = Object.assign(new Error("The report renderer was unavailable."), {
      errorId: "err_report_123",
      requestId: "req_report_123",
      retryable: true,
      code: "reports.render.failed",
    });

    render(<DiagnosticErrorNotice error={error} />);

    expect(screen.getByRole("alert")).toHaveAttribute("data-error-reference", "err_report_123");
    expect(screen.getByText("The report renderer was unavailable.")).toBeVisible();
    expect(screen.getByText("This operation can be retried.")).toBeVisible();
    expect(screen.getByText("Reference: err_report_123 · reports.render.failed")).toBeVisible();
    expect(screen.getByRole("link", { name: "View diagnostics" })).toHaveAttribute(
      "href",
      "/settings?diagnostic=err_report_123#diagnostics-settings",
    );
  });

  it("supports legacy string errors without duplicating their reference or redacting text", () => {
    rememberDiagnosticErrorPresentation("err_provider_456", {
      retryable: false,
      code: "providers.request.failed",
    });
    render(
      <DiagnosticErrorNotice
        error="Provider failed with Bearer top-secret-token-value. Reference: err_provider_456."
        compact
      />,
    );

    const alert = screen.getByRole("alert");
    expect(alert.tagName).toBe("SPAN");
    expect(alert).toHaveTextContent("Provider failed with Bearer top-secret-token-value");
    expect(alert).not.toHaveTextContent("[REDACTED]");
    expect(screen.getByText("No verified retry procedure is available.")).toBeVisible();
    expect(screen.getByText("Reference: err_provider_456 · providers.request.failed")).toBeVisible();
  });

  it("fails safely when no verified recovery or reference is available", () => {
    render(<DiagnosticErrorNotice error={{}} fallback="A safe local failure occurred." />);

    expect(screen.getByText("A safe local failure occurred.")).toBeVisible();
    // Nothing more is known, so the link to Diagnostics is all that follows.
    expect(screen.getByRole("link", { name: "View diagnostics" })).toBeVisible();
    expect(screen.queryByText(/Reference:/)).toBeNull();
    expect(screen.getByRole("alert").querySelectorAll("small")).toHaveLength(0);
  });

  it("shows the correlated exact cause and impact inline", () => {
    const error = Object.assign(new Error("Harness transport failed."), {
      errorId: "err_harness_shared",
      reasonCode: "transport_closed",
      operatorDetail: "Codex app-server closed stdout before turn completion.",
      impact: "The harness turn did not complete.",
      retryable: true,
    });

    render(<DiagnosticErrorNotice error={error} />);

    expect(screen.getByText("Cause:").closest("small")).toHaveTextContent(error.operatorDetail);
    expect(screen.getByText("Impact:").closest("small")).toHaveTextContent(error.impact);
    expect(screen.getByText("Reference: err_harness_shared · transport closed")).toBeVisible();
  });

  it("bounds compact validation failures so raw payloads cannot dominate mobile chat", () => {
    const oversized = JSON.stringify([
      { type: "string_too_long", input: "x".repeat(8_000) },
    ]);
    render(<DiagnosticErrorNotice error={oversized} compact />);

    const alert = screen.getByRole("alert");
    const headline = alert.querySelector("strong");
    expect(headline?.textContent?.length).toBeLessThanOrEqual(180);
    expect(alert).not.toHaveTextContent("x".repeat(500));
  });

  it("comes into view inside a dialog, whose fixed footer hides what is below", () => {
    const scroll = vi.fn();
    const original = HTMLElement.prototype.scrollIntoView;
    HTMLElement.prototype.scrollIntoView = scroll;
    try {
      const { rerender } = render(<DiagnosticErrorNotice error="On the page" />);
      expect(scroll).not.toHaveBeenCalled();
      rerender(<div role="dialog"><DiagnosticErrorNotice error="Save refused" /></div>);
      expect(scroll).toHaveBeenCalledTimes(1);
      rerender(<div role="dialog"><DiagnosticErrorNotice error="Refused again" /></div>);
      expect(scroll).toHaveBeenCalledTimes(2);
    } finally {
      HTMLElement.prototype.scrollIntoView = original;
    }
  });

  it("says what a revision conflict means for the operator, with Core's words as the cause", () => {
    render(<DiagnosticErrorNotice error="revision conflict on findings 36b0a715: expected 3, found 4 Reference: err_conflict_1" compact />);
    expect(screen.getByRole("alert").querySelector("strong")).toHaveTextContent(/changed elsewhere .* nothing was saved/);
    expect(screen.getByText("Cause:").closest("small")).toHaveTextContent("revision conflict on findings 36b0a715: expected 3, found 4");
  });

  it("keeps the title of every error and explains a conflict below it", () => {
    const { rerender } = render(<DiagnosticErrorNotice error={new Error("Disk is full")} title="Could not save" fallback="Failed" />);
    expect(screen.getByRole("alert")).toHaveTextContent("Could not save");
    expect(screen.getByRole("alert")).toHaveTextContent("Disk is full");
    expect(screen.getByRole("alert")).not.toHaveTextContent("changed elsewhere");
    rerender(<DiagnosticErrorNotice error={new Error("revision conflict for report 1")} title="Could not save" fallback="Failed" />);
    expect(screen.getByRole("alert").querySelector("strong")).toHaveTextContent("Could not save");
    expect(screen.getByRole("alert").querySelector("small")).toHaveTextContent("changed elsewhere");
  });
});
