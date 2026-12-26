import { IconAction } from "./IconAction";
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, ArrowLeft, MessageSquareQuote, NotebookPen, Plus, RefreshCw, Save, Sparkles, Trash2 } from "lucide-react";
import type { ApiClient } from "../api/client";
import { isProjectNoteType } from "../api/noteTypes";
import type {
  ObservationCreateRequest,
  ObservationSummary,
  ObservationUpdateRequest,
  HarnessProfile,
  ProviderHealth,
  ObservationDependencies,
} from "../api/types";
import { ModalSurface, useConfirmation } from "./DialogSystem";
import { AIWritingDialog } from "./AIWritingDialog";
import type { SelectionActionDraft } from "./selection";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../diagnostics";
import { aiRuntimeOptions } from "./aiRuntimes";
import { LoadingSurface, StandardEmptyState } from "./SurfacePrimitives";
import { randomId } from "../randomId";

interface LinkOption {
  id: string;
  label: string;
}

interface NotesPanelProps {
  api: ApiClient;
  engagementId: string;
  initialNotes?: ObservationSummary[];
  initialNotesReady?: boolean;
  initialNotesLoading?: boolean;
  panelSessionKey?: string;
  requestedNoteId?: string;
  compactEditor?: boolean;

  evidenceOptions?: LinkOption[];
  assetOptions?: LinkOption[];
  linksLoading?: boolean;
  providers?: ProviderHealth[];
  harnesses?: HarnessProfile[];
  initialDraft?: SelectionActionDraft;
  onInitialDraftConsumed?: () => void;
  createObservation?: (request: ObservationCreateRequest) => Promise<ObservationSummary>;
  updateObservation?: (id: string, request: ObservationUpdateRequest) => Promise<ObservationSummary>;
  deleteObservation?: (id: string, expectedRevision: number) => Promise<void>;
  onAskNebula?: (context: {
    text: string;
    sourceKind: "note";
    sourceId?: string;
    sourceLabel: string;
  }) => void;
}

const blank = {
  title: "",
  body: "",
  evidenceIds: [] as string[],
  assetIds: [] as string[],
  metadata: {} as Record<string, unknown>,
};
const LINK_RESULT_LIMIT = 40;
const CAPTURE_RESULT_LIMIT = 40;
const CAPTURE_HISTORY_LIMIT = 16;

function appendedNoteBody(body: string, selection: string) {
  return body.trim() ? `${body.trimEnd()}\n\n${selection}` : selection;
}

function captureIds(note: ObservationSummary) {
  const ids = note.metadata.selection_capture_ids;
  return Array.isArray(ids) ? ids.filter((id): id is string => typeof id === "string").slice(-CAPTURE_HISTORY_LIMIT) : [];
}

function matchingLinkOptions(options: LinkOption[], query: string, selectedIds: string[]) {
  const selected = new Set(selectedIds);
  const selectedMatches: LinkOption[] = [];
  const otherMatches: LinkOption[] = [];
  let total = 0;
  const listed = new Set<string>();
  for (const option of options) {
    listed.add(option.id);
    if (query && !option.label.toLowerCase().includes(query)) continue;
    total += 1;
    if (selected.has(option.id)) selectedMatches.push(option);
    else if (otherMatches.length < LINK_RESULT_LIMIT) otherMatches.push(option);
  }
  // Evidence loads newest first, a page at a time: a linked record older than
  // the loaded pages stays listed so it can still be unlinked.
  for (const id of selected) {
    if (listed.has(id) || (query && !id.toLowerCase().includes(query))) continue;
    total += 1;
    selectedMatches.push({ id, label: id });
  }
  return { total, items: [...selectedMatches, ...otherMatches].slice(0, LINK_RESULT_LIMIT) };
}

function noteDraft(note: ObservationSummary): typeof blank {
  return { title: note.title, body: note.body, evidenceIds: note.evidenceIds, assetIds: note.assetIds, metadata: note.metadata };
}

function noteKey(note: ObservationSummary) {
  return `${note.id}:${note.revision}`;
}

/** A list read before a save finished must not put the older revision back. */
function newestNotes(shown: ObservationSummary[], incoming: ObservationSummary[]) {
  const known = new Map(shown.map((note) => [note.id, note]));
  return incoming.map((note) => {
    const current = known.get(note.id);
    return current && current.revision > note.revision ? current : note;
  });
}

/** `replaced` counts the times the panel itself put new text in, which may equal the last text it put in. */
const NoteBodyEditor = memo(function NoteBodyEditor({ body, replaced, onChange }: { body: string; replaced: number; onChange: (body: string) => void }) {
  const [value, setValue] = useState(body);
  useEffect(() => setValue(body), [body, replaced]);
  return <textarea aria-label="Note body" rows={18} value={value} placeholder="Capture observations, test ideas, or conclusions…" onChange={(event) => {
    setValue(event.target.value);
    onChange(event.target.value);
  }} />;
});
interface NotePanelState {
  selectedId?: string;
  creating: boolean;
  draft: typeof blank;
  syncedNoteKey?: string;
  /** The draft as Core last held it, so a reopened panel knows whether its draft is saved. */
  savedSnapshot: string;
}

// Saved notes live in Core for the project. Draft and selection stay with a chat.
const notePanelStates = new Map<string, NotePanelState>();

export function adoptNotePanelState(from: string, to: string) {
  if (from === to || !notePanelStates.has(from) || notePanelStates.has(to)) return;
  notePanelStates.set(to, notePanelStates.get(from)!);
  notePanelStates.delete(from);
}


export function NotesPanel({
  api,
  engagementId,
  initialNotes = [],
  initialNotesReady = false,
  initialNotesLoading = false,
  panelSessionKey,
  requestedNoteId,
  compactEditor = false,

  evidenceOptions = [],
  assetOptions = [],
  linksLoading = false,
  providers = [],
  harnesses = [],
  initialDraft,
  onInitialDraftConsumed,
  createObservation,
  updateObservation,
  deleteObservation,
  onAskNebula,
}: NotesPanelProps) {
  const confirm = useConfirmation();
  const cachedNotesReady = initialNotesReady && !requestedNoteId;
  const [editingOnPhone, setEditingOnPhone] = useState(false);
  const [noteQuery, setNoteQuery] = useState("");
  const [notes, setNotes] = useState<ObservationSummary[]>(() => cachedNotesReady
    ? initialNotes.filter((note) => note.engagementId === engagementId && isProjectNoteType(note.observationType))
    : []);
  const restoredPanel = panelSessionKey ? notePanelStates.get(panelSessionKey) : undefined;
  const [selectedId, setSelectedId] = useState<string | undefined>(requestedNoteId ?? restoredPanel?.selectedId ?? notes[0]?.id);
  const [creating, setCreating] = useState(restoredPanel?.creating ?? false);
  const [draft, setDraft] = useState(restoredPanel?.draft ?? (notes[0] ? noteDraft(notes[0]) : blank));
  const draftBodyRef = useRef(draft.body);
  const draftRef = useRef(draft);
  draftRef.current = draft;
  const savedSnapshotRef = useRef(restoredPanel?.savedSnapshot ?? JSON.stringify(draft));
  const autosaveTimerRef = useRef<number | undefined>(undefined);
  const saveRef = useRef<() => Promise<boolean>>(async () => false);
  const isDirty = useCallback(() => JSON.stringify({ ...draftRef.current, body: draftBodyRef.current }) !== savedSnapshotRef.current, []);
  const [bodyReplaced, setBodyReplaced] = useState(0);
  const replaceDraft = useCallback((next: typeof blank) => {
    draftBodyRef.current = next.body;
    setDraft(next);
    setHasBody(Boolean(next.body.trim()));
    setBodyReplaced((count) => count + 1);
  }, []);
  // A note created by autosave keeps the editor it was typed in, with its focus.
  const [newNoteCount, setNewNoteCount] = useState(0);
  const [createdHere, setCreatedHere] = useState<{ id: string; editorKey: string }>();
  // The selected note has a newer saved version while this text is unsaved.
  const [conflict, setConflict] = useState(false);
  // The text is unsaved because its note was deleted elsewhere.
  const [deletedElsewhere, setDeletedElsewhere] = useState(false);
  // The operator tried to leave a note that cannot be saved without a title.
  const [titleNeeded, setTitleNeeded] = useState(false);
  const titleRef = useRef<HTMLInputElement>(null);
  const deletingRef = useRef(false);
  const [saveStatus, setSaveStatus] = useState<"saved" | "unsaved" | "saving" | "failed">(() => JSON.stringify(draft) === savedSnapshotRef.current ? "saved" : "unsaved");
  const queueAutosave = useCallback(() => {
    window.clearTimeout(autosaveTimerRef.current);
    setSaveStatus("unsaved");
    autosaveTimerRef.current = window.setTimeout(() => void saveRef.current(), 700);
  }, []);
  const [hasBody, setHasBody] = useState(Boolean(draft.body.trim()));
  const onBodyChange = useCallback((body: string) => {
    draftBodyRef.current = body;
    if (panelSessionKey) {
      const panel = notePanelStates.get(panelSessionKey);
      if (panel) notePanelStates.set(panelSessionKey, { ...panel, draft: { ...panel.draft, body } });
    }
    setHasBody((current) => current === Boolean(body.trim()) ? current : Boolean(body.trim()));
    queueAutosave();
  }, [panelSessionKey, queueAutosave]);
  const [loading, setLoading] = useState(!cachedNotesReady);

  const [saving, setSaving] = useState(false);
  const savingRef = useRef(false);
  const [error, setError] = useState<string>();
  const [writingOpen, setWritingOpen] = useState(false);
  const [linksOpen, setLinksOpen] = useState(false);
  const [linkQuery, setLinkQuery] = useState("");
  const [deleteBlocker, setDeleteBlocker] = useState<ObservationDependencies>();
  const consumedInitialDraftRef = useRef<SelectionActionDraft | undefined>(undefined);
  const [captureDraft, setCaptureDraft] = useState<SelectionActionDraft>();
  const [captureTargetId, setCaptureTargetId] = useState("");
  const [captureTitle, setCaptureTitle] = useState("");
  const [captureQuery, setCaptureQuery] = useState("");
  const [captureSaving, setCaptureSaving] = useState(false);
  const captureSavingRef = useRef(false);
  const captureIdRef = useRef("");
  const [captureError, setCaptureError] = useState<string>();
  const capturedNoteRef = useRef<ObservationSummary | undefined>(undefined);
  const creatingRef = useRef(false);
  creatingRef.current = creating;
  const selectedIdRef = useRef(selectedId);
  selectedIdRef.current = selectedId;
  const syncedNoteRef = useRef<string | undefined>(restoredPanel?.syncedNoteKey);
  /** Show a list Core returned without moving the operator off the note they are writing. */
  const adoptNotes = useCallback((incoming: ObservationSummary[], preferredId?: string) => {
    const current = selectedIdRef.current;
    const listed = creatingRef.current || Boolean(current && incoming.some((item) => item.id === current));
    if (!listed && current && savingRef.current) {
      // Its save is still running and decides what happens to it.
      setNotes((shown) => [...shown.filter((item) => item.id === current), ...newestNotes(shown, incoming)]);
      return;
    }
    setNotes((shown) => newestNotes(shown, incoming));
    if (listed) return;
    if (current && !deletingRef.current && syncedNoteRef.current?.startsWith(`${current}:`) && isDirty()) {
      // Deleted elsewhere while being edited: the text stays, as a note only the operator can save.
      window.clearTimeout(autosaveTimerRef.current);
      autosaveTimerRef.current = undefined;
      creatingRef.current = true;
      setCreating(true);
      setSelectedId(undefined);
      replaceDraft({ ...draftRef.current, body: draftBodyRef.current });
      setConflict(false);
      setDeletedElsewhere(true);
      setSaveStatus("unsaved");
      return;
    }
    setSelectedId(incoming.find((item) => item.id === preferredId)?.id ?? incoming[0]?.id);
  }, [isDirty, replaceDraft]);
  useEffect(() => () => {
    if (autosaveTimerRef.current !== undefined) {
      window.clearTimeout(autosaveTimerRef.current);
      void saveRef.current();
    }
  }, []);
  useEffect(() => {
    if (!panelSessionKey) return;
    if (!notePanelStates.has(panelSessionKey) && notePanelStates.size >= 64) notePanelStates.delete(notePanelStates.keys().next().value!);
    notePanelStates.set(panelSessionKey, { selectedId, creating, draft: { ...draft, body: draftBodyRef.current }, syncedNoteKey: syncedNoteRef.current, savedSnapshot: savedSnapshotRef.current });
  }, [panelSessionKey, selectedId, creating, draft]);
  const createNote = useCallback(
    (request: ObservationCreateRequest) => createObservation ? createObservation(request) : api.createObservation(request),
    [api, createObservation],
  );
  const updateNote = useCallback(
    (id: string, request: ObservationUpdateRequest) => updateObservation ? updateObservation(id, request) : api.updateObservation(id, request),
    [api, updateObservation],
  );
  const deleteNote = useCallback(
    (id: string, expectedRevision: number) => deleteObservation ? deleteObservation(id, expectedRevision) : api.deleteObservation(id, expectedRevision),
    [api, deleteObservation],
  );

  const selected = useMemo(
    () => notes.find((note) => note.id === selectedId),
    [notes, selectedId],
  );
  const writingRuntimes = useMemo(
    () => aiRuntimeOptions(providers, harnesses),
    [harnesses, providers],
  );
  const normalizedLinkQuery = linkQuery.trim().toLowerCase();
  const matchingEvidence = useMemo(() => linksOpen
    ? matchingLinkOptions(evidenceOptions, normalizedLinkQuery, draft.evidenceIds)
    : { total: 0, items: [] }, [linksOpen, evidenceOptions, normalizedLinkQuery, draft.evidenceIds]);
  const matchingAssets = useMemo(() => linksOpen
    ? matchingLinkOptions(assetOptions, normalizedLinkQuery, draft.assetIds)
    : { total: 0, items: [] }, [linksOpen, assetOptions, normalizedLinkQuery, draft.assetIds]);

  useEffect(() => setDeleteBlocker(undefined), [selectedId]);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(undefined);
    try {
      const response = await api.listObservations(engagementId, signal);
      const next = response.items.filter((item) => item.engagementId === engagementId && isProjectNoteType(item.observationType));
      if (requestedNoteId && !next.some((item) => item.id === requestedNoteId)) {
        try {
          const linked = await api.getObservation(requestedNoteId, signal);
          if (!signal?.aborted && linked.engagementId === engagementId && isProjectNoteType(linked.observationType)) next.unshift(linked);
          else if (!signal?.aborted) setError("This note is not available in the selected project.");
        } catch (linkError) {
          if (signal?.aborted) return;
          void logCaughtDiagnostic("interface.notes_panel.link_failed", "The linked project note could not be loaded.", linkError, "notes_panel");
          setError("Could not open the linked note. Refresh notes to try again.");
        }
      }
      if (signal?.aborted) return;
      const captured = capturedNoteRef.current;
      const merged = captured && !next.some((item) => item.id === captured.id) ? [captured, ...next] : next;
      adoptNotes(merged, requestedNoteId);
    } catch (loadError) {
      void logCaughtDiagnostic("interface.notes_panel.caught_failure_01", "A handled interface operation failed.", loadError, "notes_panel");
      if (!signal?.aborted) {
        setError(loadError instanceof Error ? loadError.message : "Could not load notes.");
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [adoptNotes, api, engagementId, requestedNoteId]);

  useEffect(() => {
    if (!requestedNoteId && (initialNotesReady || initialNotesLoading)) return;
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [initialNotesReady, initialNotesLoading, load, requestedNoteId]);

  useEffect(() => {
    if (!cachedNotesReady) return;
    const next = initialNotes.filter((note) => note.engagementId === engagementId && isProjectNoteType(note.observationType));
    adoptNotes(next);
    setLoading(false);
  }, [adoptNotes, cachedNotesReady, initialNotes, engagementId]);

  useEffect(() => {
    if (creating) {
      syncedNoteRef.current = undefined;
      return;
    }
    setDeletedElsewhere(false);
    if (!selected) {
      // A reopened panel's unsaved text waits here for its note to load.
      if (selectedIdRef.current && (loading || isDirty())) return;
      syncedNoteRef.current = undefined;
      savedSnapshotRef.current = JSON.stringify(blank);
      setConflict(false);
      setSaveStatus("saved");
      replaceDraft(blank);
      return;
    }
    // A reload returns a new object for the same saved note; only a different
    // note or a new revision may replace what the editor shows.
    const key = noteKey(selected);
    if (syncedNoteRef.current === key) return;
    // A save in flight settles first; this runs again when it ends.
    if (savingRef.current) return;
    const latest = JSON.stringify(noteDraft(selected));
    if (syncedNoteRef.current?.startsWith(`${selected.id}:`) && isDirty()) {
      if (latest === savedSnapshotRef.current) {
        // Only the revision moved: the unsaved text still builds on this content.
        syncedNoteRef.current = key;
        queueAutosave();
        return;
      }
      if (latest !== JSON.stringify({ ...draftRef.current, body: draftBodyRef.current })) {
        // Saved elsewhere since: neither version replaces the other until the operator chooses.
        window.clearTimeout(autosaveTimerRef.current);
        autosaveTimerRef.current = undefined;
        setSaveStatus("unsaved");
        setError(undefined);
        setConflict(true);
        return;
      }
    }
    syncedNoteRef.current = key;
    savedSnapshotRef.current = latest;
    setConflict(false);
    setTitleNeeded(false);
    setSaveStatus("saved");
    replaceDraft(noteDraft(selected));
  }, [creating, isDirty, loading, queueAutosave, replaceDraft, saving, selected]);

  const useSavedVersion = () => {
    if (!selected) return;
    syncedNoteRef.current = noteKey(selected);
    savedSnapshotRef.current = JSON.stringify(noteDraft(selected));
    window.clearTimeout(autosaveTimerRef.current);
    autosaveTimerRef.current = undefined;
    setConflict(false);
    setTitleNeeded(false);
    setError(undefined);
    setSaveStatus("saved");
    replaceDraft(noteDraft(selected));
  };

  const keepMyVersion = () => {
    if (!selected) return;
    // Saving over the version shown is now the operator's choice, against exactly that revision.
    syncedNoteRef.current = noteKey(selected);
    savedSnapshotRef.current = JSON.stringify(noteDraft(selected));
    setConflict(false);
    void save();
  };

  const discardNewNote = () => {
    window.clearTimeout(autosaveTimerRef.current);
    autosaveTimerRef.current = undefined;
    creatingRef.current = false;
    setCreating(false);
    setTitleNeeded(false);
    setError(undefined);
    setSelectedId(notes[0]?.id);
    setEditingOnPhone(false);
  };

  useEffect(() => {
    if (!initialDraft || consumedInitialDraftRef.current === initialDraft) return;
    consumedInitialDraftRef.current = initialDraft;
    captureIdRef.current = randomId();
    const label = initialDraft.source.label.trim() || "selected text";
    setCaptureDraft(initialDraft);
    setCaptureTargetId("");
    setCaptureTitle(`Note from ${label}`.slice(0, 500));
    setCaptureQuery("");
    setCaptureError(undefined);
  }, [initialDraft]);

  const closeCapture = () => {
    if (captureSavingRef.current) return;
    setCaptureDraft(undefined);
    setCaptureError(undefined);
    onInitialDraftConsumed?.();
  };

  const saveCapture = async () => {
    if (!captureDraft || !captureTargetId || captureSavingRef.current || (captureTargetId === "new" && !captureTitle.trim())) return;
    captureSavingRef.current = true;
    setCaptureSaving(true);
    setCaptureError(undefined);
    try {
      if (saveStatus === "unsaved" || saveStatus === "failed" || savingRef.current) {
        if (!(await leaveNote())) throw new Error("Save the current note before adding selected text. Retry after its save completes.");
      }
      let saved: ObservationSummary;
      const currentNotes = (await api.listObservations(engagementId)).items;
      const alreadySaved = currentNotes.find((item) => captureIds(item).includes(captureIdRef.current));
      if (alreadySaved) {
        saved = alreadySaved;
      } else if (captureTargetId === "new") {
        saved = await createNote({
          engagementId,
          observationType: "note",
          title: captureTitle,
          body: captureDraft.text,
          source: "selection-note",
          metadata: { selection_source: {
            kind: captureDraft.source.kind,
            id: captureDraft.source.id,
            label: captureDraft.source.label,
            truncated: captureDraft.truncated,
            original_length: captureDraft.originalLength,
          }, selection_capture_ids: [captureIdRef.current] },
        });
      } else {
        // Read the current revision and body before appending. The list visible
        // in this panel can be older than edits from another device.
        const current = currentNotes.find((item) => item.id === captureTargetId);
        if (!current || !isProjectNoteType(current.observationType)) {
          throw new Error("This note is no longer available. Refresh the list and choose another note.");
        }
        saved = await updateNote(current.id, {
          body: appendedNoteBody(current.body, captureDraft.text),
          metadata: { ...current.metadata, selection_capture_ids: [...captureIds(current).slice(-(CAPTURE_HISTORY_LIMIT - 1)), captureIdRef.current] },
          expectedRevision: current.revision,
        });
      }
      capturedNoteRef.current = saved;
      setNotes((current) => [saved, ...current.filter((item) => item.id !== saved.id)]);
      setCreating(false);
      setSelectedId(saved.id);
      setCaptureDraft(undefined);
      onInitialDraftConsumed?.();
    } catch (saveError) {
      void logCaughtDiagnostic("interface.notes_panel.selection_capture_failed", "Selected text could not be added to a note.", saveError, "notes_panel");
      setCaptureError(saveError instanceof Error ? saveError.message : "Could not add the selected text. Retry or choose another note.");
    } finally {
      captureSavingRef.current = false;
      setCaptureSaving(false);
    }
  };

  /** Save what is on screen before moving off it; when that is not possible, the editor says why. */
  const leaveNote = async (): Promise<boolean> => {
    if (savingRef.current || conflict) return false;
    const draftNow = draftRef.current;
    const empty = !draftNow.title.trim() && !draftBodyRef.current.trim() && !draftNow.evidenceIds.length && !draftNow.assetIds.length;
    if ((creating && empty) || (saveStatus !== "failed" && !isDirty())) {
      window.clearTimeout(autosaveTimerRef.current);
      autosaveTimerRef.current = undefined;
      setSaveStatus("saved");
      setTitleNeeded(false);
      if (creating && empty) {
        savedSnapshotRef.current = JSON.stringify(blank);
        replaceDraft(blank);
      }
      return true;
    }
    if (!creating && !selected) {
      setError("A note with unsaved text has not loaded yet. Refresh notes, then try again.");
      return false;
    }
    if (!draftNow.title.trim()) {
      setTitleNeeded(true);
      titleRef.current?.focus();
      return false;
    }
    return (await save()) && !isDirty();
  };

  const startNote = async () => {
    if (!(await leaveNote())) return;
    window.clearTimeout(autosaveTimerRef.current);
    autosaveTimerRef.current = undefined;
    creatingRef.current = true;
    setCreating(true);
    setNewNoteCount((count) => count + 1);
    setSelectedId(undefined);
    replaceDraft(blank);
    savedSnapshotRef.current = JSON.stringify(blank);
    setSaveStatus("saved");
    setDeletedElsewhere(false);
    setError(undefined);
    setEditingOnPhone(true);
  };

  const save = async (): Promise<boolean> => {
    window.clearTimeout(autosaveTimerRef.current);
    autosaveTimerRef.current = undefined;
    const current = draftRef.current;
    if (!current.title.trim() || savingRef.current || deletingRef.current) return false;
    // This text was not written on the version Core now holds; the operator chooses first.
    if (!creating && selectedId && (!selected || syncedNoteRef.current !== noteKey(selected))) return false;
    const bodyAtSave = draftBodyRef.current;
    const snapshot = JSON.stringify({ ...current, body: bodyAtSave });
    if (snapshot === savedSnapshotRef.current && saveStatus !== "failed") return true;
    savingRef.current = true;
    setSaving(true);
    setSaveStatus("saving");
    setError(undefined);
    // Also runs for a save that finishes after the panel closed.
    const keepSaved = (saved: ObservationSummary) => {
      const panel = panelSessionKey ? notePanelStates.get(panelSessionKey) : undefined;
      if (!panelSessionKey || !panel || panel.creating !== creating || panel.selectedId !== selectedId) return;
      notePanelStates.set(panelSessionKey, { ...panel, creating: false, selectedId: saved.id, syncedNoteKey: `${saved.id}:${saved.revision}`, savedSnapshot: snapshot });
    };
    try {
      if (creating || !selected) {
        const created = await createNote({
          engagementId,
          observationType: "note",
          title: current.title,
          body: bodyAtSave,
          evidenceIds: current.evidenceIds,
          assetIds: current.assetIds,
          source: "operator-note",
          metadata: current.metadata,
        });
        syncedNoteRef.current = noteKey(created);
        keepSaved(created);
        setCreatedHere({ id: created.id, editorKey });
        setNotes((current) => [created, ...current.filter((item) => item.id !== created.id)]);
        setSelectedId(created.id);
        setCreating(false);
      } else {
        const updated = await updateNote(selected.id, {
          title: current.title,
          body: bodyAtSave,
          evidenceIds: current.evidenceIds,
          assetIds: current.assetIds,
          metadata: current.metadata,
          expectedRevision: selected.revision,
        });
        syncedNoteRef.current = noteKey(updated);
        keepSaved(updated);
        setNotes((current) => current.map((item) => item.id === updated.id && item.revision <= updated.revision ? updated : item));
      }
      savedSnapshotRef.current = snapshot;
      if (JSON.stringify({ ...draftRef.current, body: draftBodyRef.current }) === snapshot) setSaveStatus("saved");
      else queueAutosave();
      return true;
    } catch (saveError) {
      void logCaughtDiagnostic("interface.notes_panel.caught_failure_02", "A handled interface operation failed.", saveError, "notes_panel");
      if (!creating && selected && (saveError as { status?: unknown })?.status === 409) {
        // Someone else saved this note. Read their version so the operator can choose.
        const latest = await api.getObservation(selected.id).catch((readError) => {
          void logCaughtDiagnostic("interface.notes_panel.conflict_read_failed", "The newer saved version of a note could not be read.", readError, "notes_panel");
          return undefined;
        });
        if (latest && latest.revision > selected.revision) {
          setNotes((current) => current.map((item) => item.id === latest.id ? latest : item));
          setSaveStatus("unsaved");
          return false;
        }
      }
      setError(saveError instanceof Error ? saveError.message : "Could not save the note.");
      setSaveStatus("failed");
      return false;
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  };
  saveRef.current = save;

  const selectNote = async (id: string) => {
    if (id !== selectedId && !(await leaveNote())) return;
    creatingRef.current = false;
    setCreating(false);
    setSelectedId(id);
    setEditingOnPhone(true);
  };

  const remove = async () => {
    if (!selected || savingRef.current || deletingRef.current) return;
    // Autosave waits: a save during the confirmation would move the revision being deleted.
    deletingRef.current = true;
    const deleted = await removeSelected(selected).finally(() => { deletingRef.current = false; });
    if (!deleted && !conflict && isDirty()) queueAutosave();
  };

  const removeSelected = async (selected: ObservationSummary): Promise<boolean> => {
    setError(undefined);
    setDeleteBlocker(undefined);
    try {
      const dependencies = await api.observationDependencies(selected.id);
      if (!dependencies.deletable) {
        setDeleteBlocker(dependencies);
        return false;
      }
    } catch (dependencyError) {
      void logCaughtDiagnostic("interface.notes_panel.dependencies_failed", "Note dependencies could not be checked.", dependencyError, "notes_panel");
      setError(dependencyError instanceof Error ? dependencyError.message : "Could not check whether this note is used by a report.");
      return false;
    }
    const approved = await confirm({
      title: "Delete this note?",
      message: "This removes the mutable note. Linked immutable evidence is retained.",
      confirmLabel: "Delete note",
      tone: "danger",
    });
    if (!approved) return false;
    try {
      await deleteNote(selected.id, selected.revision);
      if (capturedNoteRef.current?.id === selected.id) capturedNoteRef.current = undefined;
      const next = notes.filter((item) => item.id !== selected.id);
      setNotes(next);
      window.clearTimeout(autosaveTimerRef.current);
      autosaveTimerRef.current = undefined;
      setConflict(false);
      setTitleNeeded(false);
      setSelectedId(next[0]?.id);
      return true;
    } catch (deleteError) {
      void logCaughtDiagnostic("interface.notes_panel.caught_failure_03", "A handled interface operation failed.", deleteError, "notes_panel");
      setError(deleteError instanceof Error ? deleteError.message : "Could not delete the note.");
      return false;
    }
  };

  const toggleLink = (field: "evidenceIds" | "assetIds", id: string) => {
    setDraft((current) => ({
      ...current,
      [field]: current[field].includes(id)
        ? current[field].filter((value) => value !== id)
        : [...current[field], id],
    }));
    queueAutosave();
  };

  const editorKey = creating ? `new:${newNoteCount}` : createdHere && createdHere.id === selected?.id ? createdHere.editorKey : selected?.id ?? "";
  const captureMatches = captureDraft ? notes.filter((note) => note.title.toLowerCase().includes(captureQuery.trim().toLowerCase())) : [];

  return (
    <div className="notes-panel">
      <aside hidden={compactEditor && editingOnPhone} className="notes-list" aria-label="Project notes">
        <header>
          <strong>Notes</strong>
          <div>
            <button className="button quiet square" type="button" aria-label="Refresh notes" disabled={loading} onClick={() => void load()}><RefreshCw className={loading ? "spin" : undefined} size={14} /></button>
            <button className="button quiet square" type="button" aria-label="Create note" disabled={saving} onClick={() => void startNote()}><Plus size={15} /></button>
          </div>
        </header>
        <input className="note-list-search" type="search" aria-label="Search notes" placeholder="Search notes" value={noteQuery} onChange={(event) => setNoteQuery(event.target.value)} />
        {notes.filter((note) => note.title.toLocaleLowerCase().includes(noteQuery.trim().toLocaleLowerCase())).map((note) => <button type="button" className={note.id === selectedId ? "active" : undefined} key={note.id} disabled={saving} onClick={() => void selectNote(note.id)}><strong>{note.title}</strong><small>{note.observationType === "ai_execution_note" ? "AI-generated · Operator accepted · " : note.observationType === "ai_tool_note" ? "AI-generated · " : ""}{new Date(note.updatedAt).toLocaleString()}</small></button>)}
        {loading && notes.length > 0 && <p className="notes-load-status" role="status">Refreshing notes…</p>}
        {!notes.length && !loading && <p>No notes yet.</p>}
      </aside>
      <section hidden={compactEditor && !editingOnPhone && !error} className={`note-editor${creating || selected ? "" : " is-empty"}`} aria-label={creating ? "New note" : selected ? `Edit ${selected.title}` : "Note editor"}>
        {compactEditor && editingOnPhone && <button className="button quiet notes-back" type="button" disabled={saving} onClick={async () => {
          if (await leaveNote()) setEditingOnPhone(false);
        }}><ArrowLeft size={16} aria-hidden="true" /> Project notes</button>}
        {error && <DiagnosticErrorNotice error={error} fallback="The operation could not be completed." compact />}
        {deleteBlocker && <div className="callout note-dependency-blocker" role="alert"><AlertTriangle size={18} /><div><strong>This note is retained by {deleteBlocker.reports.length === 1 ? "a report" : "reports"}</strong><p>{deleteBlocker.reports.some((report) => report.status === "final") ? `Final report ${deleteBlocker.reports.filter((report) => report.status === "final").map((report) => `“${report.title}”`).join(", ")} is immutable, so Nebula retains this source note to protect its lineage.` : `Remove this note from ${deleteBlocker.reports.map((report) => `“${report.title}”`).join(", ")} before deleting it.`}</p></div><a className="button secondary" href="/reports">Open Reports</a></div>}
        {conflict && selected && <div className="callout note-dependency-blocker note-draft-notice" role="alert"><AlertTriangle size={18} /><div><strong>This note was changed elsewhere</strong><p>Your text is not saved. Choose which version to keep before you leave this note.</p><details><summary>Show the saved version</summary><pre className="note-capture-preview">{`${selected.title}\n\n${selected.body}`}</pre></details></div><div className="note-draft-actions"><button className="button secondary" type="button" onClick={useSavedVersion}>Use saved version</button><button className="button primary" type="button" disabled={!draft.title.trim()} onClick={keepMyVersion}>Keep my version</button></div></div>}
        {deletedElsewhere && creating && <div className="callout note-dependency-blocker note-draft-notice" role="alert"><AlertTriangle size={18} /><div><strong>This note was deleted elsewhere</strong><p>Your text is still here. Save it to keep it as a new note.</p></div><div className="note-draft-actions"><button className="button secondary" type="button" onClick={discardNewNote}>Discard text</button></div></div>}
        {titleNeeded && !conflict && (creating || selected) && <div className="callout note-dependency-blocker note-draft-notice" role="alert"><AlertTriangle size={18} /><div><strong>Add a title to save this note</strong><p>Or discard {creating ? "the new note" : "your changes"} to leave it.</p></div><div className="note-draft-actions"><button className="button secondary" type="button" onClick={creating ? discardNewNote : useSavedVersion}>{creating ? "Discard note" : "Discard changes"}</button></div></div>}
        {(creating || selected) ? <>
          <header>
            <input ref={titleRef} aria-label="Note title" value={draft.title} placeholder="Note title" maxLength={500} onChange={(event) => { setDraft((current) => ({ ...current, title: event.target.value })); if (event.target.value.trim()) setTitleNeeded(false); queueAutosave(); }} />
            <div>
              {selected && <IconAction icon={Trash2} label="Delete" title="Delete note" disabled={saving} onClick={() => void remove()} />}
              <button className="button quiet note-action" type="button" title="Transform with AI" disabled={!hasBody || !writingRuntimes.length} onClick={() => setWritingOpen(true)}><Sparkles size={14} /> <span>Transform with AI</span></button>
              <button className="button quiet note-action" type="button" title="Ask Nebula" disabled={!hasBody || !onAskNebula} onClick={() => onAskNebula?.({ text: draftBodyRef.current, sourceKind: "note", sourceId: selected?.id, sourceLabel: draft.title || "Untitled note" })}><MessageSquareQuote size={14} /> <span>Ask Nebula</span></button>
              <button className="button primary" type="button" disabled={saving || conflict || !draft.title.trim() || saveStatus === "saved"} onClick={() => void save()}><Save size={14} /> {saveStatus === "failed" ? "Retry save" : "Save"}</button>
            </div>
          </header>
          <div className="note-editor-body">
            <div className="note-editor-caption"><span>Markdown</span><span className="note-save-status" role="status" aria-live="polite">{saving ? "Saving…" : saveStatus === "failed" ? "Save failed" : saveStatus === "unsaved" ? draft.title.trim() ? "Unsaved changes" : "Not saved: add a title" : creating ? "Not saved" : "Saved"}</span></div>
            <NoteBodyEditor key={editorKey} body={draft.body} replaced={bodyReplaced} onChange={onBodyChange} />
          </div>
          {(linksLoading || evidenceOptions.length > 0 || assetOptions.length > 0 || draft.evidenceIds.length > 0 || draft.assetIds.length > 0) && <details onToggle={(event) => setLinksOpen(event.currentTarget.open)}><summary>Links · {draft.evidenceIds.length} evidence · {draft.assetIds.length} assets</summary>
            {linksOpen && <div className="note-link-picker">
              <input type="search" aria-label="Search note links" placeholder="Search evidence and assets" value={linkQuery} onChange={(event) => setLinkQuery(event.target.value)} />
              {linksLoading && <p role="status">Loading links…</p>}
              {matchingEvidence.items.length > 0 && <div className="note-link-results" role="group" aria-label="Evidence links">{matchingEvidence.items.map((option) => <label key={option.id}><input type="checkbox" checked={draft.evidenceIds.includes(option.id)} onChange={() => toggleLink("evidenceIds", option.id)} /> {option.label}</label>)}</div>}
              {matchingEvidence.total > matchingEvidence.items.length && <p>Showing {matchingEvidence.items.length} of {matchingEvidence.total} evidence matches. Search to narrow.</p>}
              {matchingAssets.items.length > 0 && <div className="note-link-results" role="group" aria-label="Asset links">{matchingAssets.items.map((option) => <label key={option.id}><input type="checkbox" checked={draft.assetIds.includes(option.id)} onChange={() => toggleLink("assetIds", option.id)} /> {option.label}</label>)}</div>}
              {matchingAssets.total > matchingAssets.items.length && <p>Showing {matchingAssets.items.length} of {matchingAssets.total} asset matches. Search to narrow.</p>}
              {!linksLoading && matchingEvidence.total + matchingAssets.total === 0 && <p>No matching links.</p>}
            </div>}
          </details>}
        </> : <div className="note-initial-state">
          {loading ? <LoadingSurface label="Loading saved notes" /> : <StandardEmptyState className="note-empty-state" icon={<NotebookPen size={24} aria-hidden="true" />} title="Start a project note" explanation="Capture working thoughts in Markdown. Preserve exact files and screenshots as Evidence." />}
          <button className="button primary" type="button" onClick={() => void startNote()}><Plus size={14} /> New note</button>
        </div>}
      </section>
      {captureDraft && <ModalSurface className="provider-dialog note-capture-dialog" labelledBy="note-capture-title" onClose={closeCapture}>
        <header><div><small>Selected text</small><h2 id="note-capture-title">Add to a note</h2></div></header>
        <p className="provider-dialog-note">From {captureDraft.source.label}. Choose where to save it.</p>
        <pre className="note-capture-preview">{captureDraft.text}</pre>
        <label>Find a note<input type="search" data-autofocus value={captureQuery} onChange={(event) => setCaptureQuery(event.target.value)} placeholder="Search note titles" /></label>
        <div className="note-capture-targets" role="radiogroup" aria-label="Destination note">
          {captureMatches.slice(0, CAPTURE_RESULT_LIMIT).map((note) => <label key={note.id}><input type="radio" name="capture-target" value={note.id} checked={captureTargetId === note.id} onChange={() => setCaptureTargetId(note.id)} /><span>{note.title}</span></label>)}
          {loading && <p role="status">Loading saved notes…</p>}
          {!loading && captureMatches.length === 0 && <p>{notes.length ? "No notes match that title." : "No saved notes yet."}</p>}
          {captureMatches.length > CAPTURE_RESULT_LIMIT && <p>Showing {CAPTURE_RESULT_LIMIT} of {captureMatches.length} notes. Search to narrow.</p>}
          <label><input type="radio" name="capture-target" value="new" checked={captureTargetId === "new"} onChange={() => setCaptureTargetId("new")} /><span>New note</span></label>
        </div>
        {captureTargetId === "new" && <label>Note title<input required maxLength={500} value={captureTitle} onChange={(event) => setCaptureTitle(event.target.value)} /></label>}
        {captureError && <DiagnosticErrorNotice error={captureError} fallback="The selected text could not be saved." compact />}
        {error && !loading && <button className="button quiet" type="button" onClick={() => void load()}>Retry loading notes</button>}
        <footer><button className="button secondary" type="button" disabled={captureSaving} onClick={closeCapture}>Cancel</button><button className="button primary" type="button" disabled={captureSaving || saving || !captureTargetId || (captureTargetId === "new" && !captureTitle.trim())} onClick={() => void saveCapture()}>{captureSaving ? "Saving…" : captureTargetId === "new" ? "Create note" : "Add to note"}</button></footer>
      </ModalSurface>}
      {writingOpen && <AIWritingDialog
        api={api}
        engagementId={engagementId}
        providers={providers}
        harnesses={harnesses}
        purpose="note"
        title="Transform note with AI"
        description="Tell Nebula how to organize or rewrite this note. The generated text remains editable and is not persisted until you save the note."
        sourceLabel={draft.title || "Untitled note"}
        sourceText={draftBodyRef.current}
        initialInstruction="Turn this into a concise analyst note. Preserve exact observations, separate hypotheses, and keep useful technical details."
        onClose={() => setWritingOpen(false)}
        onApply={(result) => {
          queueAutosave();
          replaceDraft({ ...draftRef.current, body: result.content, metadata: { ...draftRef.current.metadata, ai_writing: result.provenance } });
          setWritingOpen(false);
        }}
      />}
    </div>
  );
}
