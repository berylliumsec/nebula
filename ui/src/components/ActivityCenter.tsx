import { lazy, Suspense, useState } from "react";
import {
  Activity,
  Bot,
  Check,
  Clock3,
  FileCheck2,
  ShieldAlert,
  TerminalSquare,
  X,
} from "lucide-react";
import type { ApprovalDecisionRequest, RunEventKind } from "../api/types";
import { useWorkspace, useWorkspaceEvents, useWorkspaceMissions } from "../state/WorkspaceContext";
import { ModalSurface } from "./DialogSystem";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../diagnostics";
import { ResourceActionMenu } from "./ResourceActionMenu";

export type ActivityCenterView = "activity" | "approvals";

const AssistantMarkdown = lazy(() => import("./AssistantMarkdown").then((module) => ({ default: module.AssistantMarkdown })));

const eventIcons: Partial<Record<RunEventKind, typeof Activity>> = {
  "approval.requested": ShieldAlert,
  "finding.updated": FileCheck2,
  "tool.completed": TerminalSquare,
  "tool.failed": X,
  "task.blocked": ShieldAlert,
  "task.turn_completed": Bot,
  "task.continuing": Bot,
  "task.retry_scheduled": Clock3,
  "task.verification_failed": X,
  "agent.message": Bot,
};

function shortTime(value: string): string {
  return new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(new Date(value));
}

interface ActivityCenterProps {
  open: boolean;
  onClose: () => void;
  view: ActivityCenterView;
  onViewChange: (view: ActivityCenterView) => void;
}

export function ActivityCenter({ open, onClose, view, onViewChange }: ActivityCenterProps) {
  const [busyIds, setBusyIds] = useState<ReadonlySet<string>>(new Set());
  const [decisionError, setDecisionError] = useState<{ id: string; message: string }>();
  const [editingId, setEditingId] = useState<string>();
  const [editedArguments, setEditedArguments] = useState("");
  const [selectedApprovalId, setSelectedApprovalId] = useState<string>();
  const { engagement, approvals, previewMode, resolveApproval } = useWorkspace();
  const { streamState } = useWorkspaceMissions();
  const events = useWorkspaceEvents();
  const selectedApproval = approvals.find((approval) => approval.id === selectedApprovalId);

  const decide = async (id: string, request: ApprovalDecisionRequest) => {
    setBusyIds((current) => new Set(current).add(id));
    setDecisionError(undefined);
    try {
      await resolveApproval(id, request);
      // Another review may be open by now, with its own edit.
      setEditingId((current) => current === id ? undefined : current);
      setSelectedApprovalId((current) => current === id ? undefined : current);
    } catch (error) {
      void logCaughtDiagnostic("interface.activity_center.caught_failure_01", "A handled interface operation failed.", error, "activity_center");
      setDecisionError({ id, message: error instanceof Error ? error.message : "Could not record the approval decision." });
    } finally {
      setBusyIds((current) => { const next = new Set(current); next.delete(id); return next; });
    }
  };

  const approveEdited = async (id: string) => {
    let parsed: unknown;
    try {
      parsed = JSON.parse(editedArguments);
    } catch (caughtError) {
      void logCaughtDiagnostic("interface.activity_center.caught_failure_02", "A handled interface operation failed.", caughtError, "activity_center");
      setDecisionError({ id, message: "Edited arguments must be valid JSON." });
      return;
    }
    if (!parsed || Array.isArray(parsed) || typeof parsed !== "object") {
      setDecisionError({ id, message: "Edited arguments must be one JSON object." });
      return;
    }
    await decide(id, {
      decision: "approve",
      editedArguments: parsed as Record<string, unknown>,
    });
  };

  return (
    <>
    <aside id="activity-center" className={`activity-center${open ? " open" : ""}`} aria-label="Activity inspector">
      <header className="activity-center-header">
        <div>
          <span className={`live-dot ${streamState}`} aria-hidden="true" />
          <strong>Activity</strong>
        </div>
        <button className="icon-button subtle" type="button" onClick={onClose} aria-label="Close activity center">
          <X size={17} aria-hidden="true" />
        </button>
      </header>

      <div className="segmented-control" role="tablist" aria-label="Activity inspector views">
        <button
          type="button"
          role="tab"
          aria-selected={view === "activity"}
          onClick={() => onViewChange("activity")}
        >
          Activity
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={view === "approvals"}
          onClick={() => onViewChange("approvals")}
        >
          Approvals
          {approvals.length > 0 && <span className="count-badge">{approvals.length}</span>}
        </button>
      </div>

      {previewMode && (
        <p className="preview-notice">Preview data is shown while Nebula Core is unavailable.</p>
      )}

      <div className="activity-scroll" role="tabpanel">
        {view === "activity" ? (
          <ol className="event-list">
            {events.map((event) => {
              const Icon = eventIcons[event.kind] ?? Activity;
              return (
                <li key={event.id}>
                  <span className={`event-icon ${event.kind.split(".")[0]}`}>
                    <Icon size={15} aria-hidden="true" />
                  </span>
                  <div className="event-summary">
                    <Suspense fallback={<p>{event.summary}</p>}><AssistantMarkdown content={event.summary} durable={false} runnableLanguages={new Set()} onRun={() => undefined} /></Suspense>
                    <small>
                      {event.actor ?? "Nebula"} · {shortTime(event.occurredAt)} · #{event.sequence}
                    </small>
                  </div>
                </li>
              );
            })}
            {events.length === 0 && (
              <li className="empty-row">Run events will appear here as work is persisted.</li>
            )}
          </ol>
        ) : (
          <div className="approval-list">
            {decisionError && <DiagnosticErrorNotice error={decisionError.message} fallback="The approval decision could not be saved." compact />}
            {approvals.map((approval) => (
              <article className="approval-card" key={approval.id}>
                <div className="approval-card-heading">
                  <span className={`risk-badge ${approval.risk}`}>{approval.risk}</span>
                  <span className="approval-time">
                    <Clock3 size={13} aria-hidden="true" /> waiting
                  </span>
                </div>
                <h3>{approval.toolName}</h3>
                <dl className="approval-facts">
                  <div>
                    <dt>Agent</dt>
                    <dd>{approval.agentName}</dd>
                  </div>
                  <div>
                    <dt>Target</dt>
                    <dd>{approval.target}</dd>
                  </div>
                  {approval.credentialClass && <div>
                    <dt>Credential</dt>
                    <dd>{approval.credentialClass}</dd>
                  </div>}
                </dl>
                <p>{approval.rationale}</p>
                <div className="approval-actions">
                  <button
                    className="button secondary full"
                    type="button"
                    onClick={() => {
                      setDecisionError(undefined);
                      setEditingId(undefined);
                      setSelectedApprovalId(approval.id);
                    }}
                  >
                    Review exact request
                  </button>
                </div>
              </article>
            ))}
            {approvals.length === 0 && (
              <div className="empty-state compact">
                <Check size={22} aria-hidden="true" />
                <strong>No pending approvals</strong>
                <p>Blocked mission steps will appear here with their exact scope and effects.</p>
              </div>
            )}
          </div>
        )}
      </div>
    </aside>
    {selectedApproval && (
      <ModalSurface labelledBy="approval-review-title" className="approval-review-dialog" onClose={() => setSelectedApprovalId(undefined)}>
        <header className="approval-review-header">
          <div>
            <span className={`risk-badge ${selectedApproval.risk}`}>{selectedApproval.risk}</span>
            <h2 id="approval-review-title">Review {selectedApproval.toolName}</h2>
            <p>{selectedApproval.rationale}</p>
          </div>
          <button className="icon-button subtle" type="button" aria-label="Close approval review" onClick={() => setSelectedApprovalId(undefined)}><X size={17} /></button>
        </header>
        <div className="approval-review-body">
          {engagement && <ResourceActionMenu resource={{ projectId: engagement.id, kind: "approval", id: selectedApproval.id }} />}
          {decisionError?.id === selectedApproval.id && <DiagnosticErrorNotice error={decisionError.message} fallback="The approval decision could not be saved." compact />}
          <dl className="approval-review-facts">
            <div><dt>Agent</dt><dd>{selectedApproval.agentName}</dd></div>
            <div><dt>Target</dt><dd>{selectedApproval.target}</dd></div>
            {selectedApproval.credentialClass && <div><dt>Credential</dt><dd>{selectedApproval.credentialClass}</dd></div>}
            {selectedApproval.image && <div><dt>Image</dt><dd><code>{selectedApproval.image}</code></dd></div>}
            {selectedApproval.runtimeDigest && <div><dt>Runtime</dt><dd><code>{selectedApproval.runtimeDigest}</code></dd></div>}
          </dl>
          <section>
            <h3>Exact arguments</h3>
            {editingId === selectedApproval.id ? (
              <div className="approval-editor">
                <label htmlFor={`approval-arguments-${selectedApproval.id}`}>Edited arguments</label>
                <textarea id={`approval-arguments-${selectedApproval.id}`} rows={9} spellCheck={false} value={editedArguments} onChange={(event) => setEditedArguments(event.target.value)} />
                <div className="approval-editor-actions">
                  <button className="button quiet" type="button" onClick={() => setEditingId(undefined)}>Cancel edit</button>
                  <button className="button primary" type="button" disabled={busyIds.has(selectedApproval.id) || previewMode} onClick={() => void approveEdited(selectedApproval.id)}>Approve edited</button>
                </div>
              </div>
            ) : <pre>{JSON.stringify(selectedApproval.arguments, null, 2)}</pre>}
          </section>
          {selectedApproval.command && <section><h3>Command argv</h3><pre>{JSON.stringify(selectedApproval.command, null, 2)}</pre></section>}
          <section><h3>Expected effects</h3><p>{selectedApproval.expectedEffects}</p></section>
        </div>
        {editingId !== selectedApproval.id && <footer className="approval-review-actions">
          <button className="button danger-quiet" type="button" disabled={previewMode || busyIds.has(selectedApproval.id)} onClick={() => void decide(selectedApproval.id, { decision: "reject" })}><X size={15} /> Reject</button>
          <button className="button quiet" type="button" title={selectedApproval.argumentEditing === false ? "Harness approvals apply to the exact request" : undefined} disabled={previewMode || busyIds.has(selectedApproval.id) || selectedApproval.argumentEditing === false} onClick={() => { setDecisionError(undefined); setEditingId(selectedApproval.id); setEditedArguments(JSON.stringify(selectedApproval.arguments, null, 2)); }}>Edit request</button>
          <span />
          <button className="button danger-quiet" type="button" disabled={previewMode || busyIds.has(selectedApproval.id)} onClick={() => void decide(selectedApproval.id, { decision: "stop" })}>{selectedApproval.origin === "chat" ? "Stop response" : "Stop mission"}</button>
          <button className="button primary" type="button" disabled={previewMode || busyIds.has(selectedApproval.id)} onClick={() => void decide(selectedApproval.id, { decision: "approve" })}><Check size={15} /> Approve once</button>
        </footer>}
      </ModalSurface>
    )}
    </>
  );
}
