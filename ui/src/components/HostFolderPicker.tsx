import { useEffect, useRef, useState, type FormEvent } from "react";
import { createPortal } from "react-dom";
import { ArrowUp, ChevronRight, Folder, FolderOpen, FolderPlus, LoaderCircle, Search, Server, X } from "lucide-react";
import type { ApiClient } from "../api/client";
import { logCaughtDiagnostic } from "../diagnostics";
import { ModalSurface } from "./DialogSystem";

interface FolderListing {
  path: string;
  parent?: string;
  directories: Array<{ name: string; path: string }>;
  files?: Array<{ name: string; path: string }>;
  truncated: boolean;
  nextOffset?: number;
}

export function HostFolderPicker({ api, value, onSelect, purpose = "workspace" }: {
  api?: ApiClient;
  value?: string;
  onSelect: (path: string) => void;
  purpose?: "workspace" | "account" | "index";
}) {
  const [open, setOpen] = useState(false);
  const [listing, setListing] = useState<FolderListing>();
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string>();
  const [newFolderOpen, setNewFolderOpen] = useState(false);
  const [newFolderName, setNewFolderName] = useState("");
  const [creatingFolder, setCreatingFolder] = useState(false);
  const [createError, setCreateError] = useState<string>();
  const [loadMoreError, setLoadMoreError] = useState<string>();
  const [folderFilter, setFolderFilter] = useState("");
  const browseButtonRef = useRef<HTMLButtonElement>(null);
  const folderListRef = useRef<HTMLDivElement>(null);
  const newFolderInputRef = useRef<HTMLInputElement>(null);
  const retryButtonRef = useRef<HTMLButtonElement>(null);
  const retryLoadMoreButtonRef = useRef<HTMLButtonElement>(null);
  const selectButtonRef = useRef<HTMLButtonElement>(null);
  const filterTimerRef = useRef<number | undefined>(undefined);
  const loadSequenceRef = useRef(0);
  // Filtering rereads the folder already shown, so typing can continue meanwhile.
  const [openingFolder, setOpeningFolder] = useState(false);

  useEffect(() => () => window.clearTimeout(filterTimerRef.current), []);

  // A failed read offers its retry button, but never takes focus from someone typing.
  const focusRetry = (button: { current: HTMLButtonElement | null }) => requestAnimationFrame(() => {
    if (!(document.activeElement instanceof HTMLInputElement)) button.current?.focus();
  });

  const load = async (path?: string, moveFocus = false, filter = "") => {
    if (!api) return;
    const sequence = ++loadSequenceRef.current;
    if (moveFocus) {
      window.clearTimeout(filterTimerRef.current);
      setFolderFilter("");
      setNewFolderOpen(false);
      setNewFolderName("");
      setCreateError(undefined);
    }
    setLoading(true);
    setOpeningFolder(moveFocus || !listing || path !== listing.path);
    setLoadingMore(false);
    setError(undefined);
    setLoadMoreError(undefined);
    try {
      const nextListing = purpose === "index"
        ? await api.listHostWorkspaceFolders(path, 0, filter, true)
        : filter ? await api.listHostWorkspaceFolders(path, 0, filter) : await api.listHostWorkspaceFolders(path);
      if (sequence !== loadSequenceRef.current) return;
      setListing(nextListing);
      if (moveFocus) requestAnimationFrame(() => {
        const firstFolder = folderListRef.current?.querySelector<HTMLButtonElement>("button");
        if (firstFolder) firstFolder.focus();
        else selectButtonRef.current?.focus();
      });
    } catch (caught) {
      if (sequence !== loadSequenceRef.current) return;
      logCaughtDiagnostic("interface.host_folder.list_failed", "A host workspace folder could not be listed.", caught, "host-folder-picker");
      setError(caught instanceof Error ? caught.message : "Folder could not be listed.");
      focusRetry(retryButtonRef);
    } finally {
      if (sequence === loadSequenceRef.current) setLoading(false);
    }
  };

  const loadMore = async () => {
    if (!api || !listing?.truncated || listing.nextOffset === undefined) return;
    const { path, nextOffset } = listing;
    const sequence = loadSequenceRef.current;
    setLoadingMore(true);
    setLoadMoreError(undefined);
    try {
      const page = purpose === "index"
        ? await api.listHostWorkspaceFolders(path, nextOffset, folderFilter, true)
        : folderFilter.trim() ? await api.listHostWorkspaceFolders(path, nextOffset, folderFilter) : await api.listHostWorkspaceFolders(path, nextOffset);
      // A newer read, such as another filter, replaced the listing this page belongs to.
      if (sequence !== loadSequenceRef.current) return;
      setListing((current) => {
        if (!current || current.path !== page.path) return current;
        const known = new Set(current.directories.map((directory) => directory.path));
        return {
          ...page,
          directories: [...current.directories, ...page.directories.filter((directory) => !known.has(directory.path))],
          files: [...(current.files ?? []), ...(page.files ?? []).filter(file => !(current.files ?? []).some(existing => existing.path === file.path))],
        };
      });
    } catch (caught) {
      if (sequence !== loadSequenceRef.current) return;
      logCaughtDiagnostic("interface.host_folder.page_failed", "More host workspace folders could not be listed.", caught, "host-folder-picker");
      setLoadMoreError(caught instanceof Error ? caught.message : "More folders could not be listed.");
      focusRetry(retryLoadMoreButtonRef);
    } finally {
      if (sequence === loadSequenceRef.current) setLoadingMore(false);
    }
  };

  const openBrowser = () => {
    setFolderFilter("");
    setOpen(true);
    const start = purpose === "index" && value ? value.slice(0, value.lastIndexOf("/")) : value?.trim();
    void load(start || listing?.path, false, "");
  };

  const closeBrowser = () => {
    setOpen(false);
    setError(undefined);
    setNewFolderOpen(false);
    setNewFolderName("");
    setCreateError(undefined);
    setLoadMoreError(undefined);
    setFolderFilter("");
    window.clearTimeout(filterTimerRef.current);
    loadSequenceRef.current += 1;
    // The superseded read no longer reports its end.
    setLoading(false);
    setLoadingMore(false);
    requestAnimationFrame(() => browseButtonRef.current?.focus());
  };

  const filterFolders = (value: string) => {
    setFolderFilter(value);
    window.clearTimeout(filterTimerRef.current);
    filterTimerRef.current = window.setTimeout(() => {
      void load(listing?.path, false, value.trim());
    }, 180);
  };

  const clearFolderFilter = () => {
    setFolderFilter("");
    window.clearTimeout(filterTimerRef.current);
    void load(listing?.path, false, "");
  };

  const beginCreateFolder = () => {
    setNewFolderOpen(true);
    setCreateError(undefined);
    requestAnimationFrame(() => newFolderInputRef.current?.focus());
  };

  const cancelCreateFolder = () => {
    setNewFolderOpen(false);
    setNewFolderName("");
    setCreateError(undefined);
  };

  const createFolder = async (event: FormEvent) => {
    event.preventDefault();
    event.stopPropagation();
    if (!api || !listing || creatingFolder || !newFolderName.trim()) return;
    setCreatingFolder(true);
    setCreateError(undefined);
    try {
      const created = await api.createHostWorkspaceFolder(listing.path, newFolderName);
      setListing(created);
      setNewFolderOpen(false);
      setNewFolderName("");
      requestAnimationFrame(() => selectButtonRef.current?.focus());
    } catch (caught) {
      logCaughtDiagnostic("interface.host_folder.create_failed", "A host workspace folder could not be created.", caught, "host-folder-picker");
      setCreateError(caught instanceof Error ? caught.message : "Folder could not be created.");
      requestAnimationFrame(() => newFolderInputRef.current?.focus());
    } finally {
      setCreatingFolder(false);
    }
  };

  const selectCurrentFolder = () => {
    if (!listing || listing.path === "/") return;
    onSelect(listing.path);
    closeBrowser();
  };

  return <div className="host-folder-picker">
    <button ref={browseButtonRef} className="button secondary" type="button" disabled={!api || loading} onClick={openBrowser}>
      {loading ? <LoaderCircle className="spin" size={14} /> : <FolderOpen size={14} />} {purpose === "index" ? "Browse index files" : "Browse folders"}
    </button>
    {!open && error && <small role="alert">{error}</small>}
    {open && createPortal(
      <ModalSurface labelledBy="host-folder-dialog-title" className="host-folder-dialog" onClose={closeBrowser}>
        <header role="presentation">
          <div>
            <span className="host-folder-dialog-kicker"><Server size={14} /> Nebula host</span>
            <h2 id="host-folder-dialog-title">{purpose === "index" ? "Choose file index" : purpose === "account" ? "Choose account folder" : "Choose project folder"}</h2>
            <p>{purpose === "index" ? "Choose a SQLite repository file index on the Nebula host." : purpose === "account" ? "This folder stores the selected harness account’s sign-in and settings on the Nebula host." : "This folder becomes the shared working directory for Grok, Codex, and Kali."}</p>
          </div>
          <button className="icon-button subtle" type="button" aria-label="Close folder browser" onClick={closeBrowser}><X size={18} /></button>
        </header>
        <div className="host-folder-location">
          <span>Current folder</span>
          <code title={listing?.path}>{(listing?.path ?? value?.trim()) || "Loading home folder…"}</code>
        </div>
        {purpose !== "index" && <div className="host-folder-create">
          {newFolderOpen ? <form onSubmit={(event) => void createFolder(event)}>
            <label><span>New folder name</span><input ref={newFolderInputRef} required maxLength={255} value={newFolderName} onChange={(event) => { setNewFolderName(event.target.value); if (createError) setCreateError(undefined); }} /></label>
            <button className="button quiet" type="button" disabled={creatingFolder} onClick={cancelCreateFolder}>Cancel</button>
            <button className="button primary" type="submit" disabled={creatingFolder || !newFolderName.trim()}>{creatingFolder ? <LoaderCircle className="spin" size={14} /> : <FolderPlus size={14} />} {creatingFolder ? "Creating…" : "Create folder"}</button>
          </form> : <button className="button secondary" type="button" disabled={!listing || loading} onClick={beginCreateFolder}><FolderPlus size={14} /> New folder</button>}
          {createError && <small role="alert">{createError}</small>}
        </div>}
        <label className="host-folder-filter">
          <Search size={15} aria-hidden="true" />
          <span className="sr-only">Filter folders</span>
          <input type="search" value={folderFilter} placeholder="Filter folders by name" autoComplete="off" spellCheck={false} disabled={!listing || (loading && openingFolder)} onChange={(event) => filterFolders(event.target.value)} />
          {folderFilter && <button className="icon-button subtle" type="button" aria-label="Clear folder filter" disabled={loading && openingFolder} onClick={clearFolderFilter}><X size={14} /></button>}
        </label>
        <div ref={folderListRef} className="host-folder-list" aria-busy={loading}>
          {loading && <div className="host-folder-state" role="status"><LoaderCircle className="spin" size={20} /><span>Loading folders…</span></div>}
          {!loading && error && <div className="host-folder-state error" role="alert"><strong>Folder unavailable</strong><span>{error}</span><button ref={retryButtonRef} className="button secondary" type="button" onClick={() => void load(listing?.path, true)}>Try again</button></div>}
          {!loading && !error && listing?.directories.map((directory) => <button type="button" key={directory.path} title={directory.path} onClick={() => void load(directory.path, true)}><Folder size={18} /><span>{directory.name}</span><ChevronRight size={16} /></button>)}
          {purpose === "index" && !loading && !error && listing?.files?.map((file) => <button type="button" key={file.path} title={file.path} onClick={() => {onSelect(file.path); closeBrowser();}}><span>{file.name}</span></button>)}
          {!loading && !error && listing && !listing.directories.length && !(purpose === "index" && listing.files?.length) && <div className="host-folder-state"><FolderOpen size={20} /><span>{folderFilter.trim() ? `No folders match “${folderFilter.trim()}”.` : purpose === "index" ? "No SQLite indexes in this folder." : "This folder has no child folders."}</span></div>}
        </div>
        {!loading && !error && listing?.truncated && <div className={`host-folder-truncated${loadMoreError ? " error" : ""}`}>
          {loadMoreError
            ? <><span role="alert">More {purpose === "index" ? "index entries" : "folders"} could not be loaded. {loadMoreError}</span><button ref={retryLoadMoreButtonRef} className="button quiet" type="button" aria-label="Try loading more again" disabled={loadingMore} onClick={() => void loadMore()}>{loadingMore ? <LoaderCircle className="spin" size={14} /> : null} Try again</button></>
            : <><span>{(listing.directories.length + (purpose === "index" ? listing.files?.length ?? 0 : 0)).toLocaleString()} {purpose === "index" ? "entries" : "folders"} shown.</span><button className="button quiet" type="button" aria-label={purpose === "index" ? "Load more index entries" : "Load more folders"} disabled={loadingMore} onClick={() => void loadMore()}>{loadingMore ? <LoaderCircle className="spin" size={14} /> : null} {loadingMore ? "Loading more…" : "Load more"}</button></>}
        </div>}
        <footer>
          <button className="button secondary" type="button" disabled={!listing?.parent || loading} onClick={() => void load(listing?.parent, true)}><ArrowUp size={16} /> Up one level</button>
          <span>{purpose === "index" ? "Select a database file above." : listing?.path === "/" ? "The filesystem root cannot be used as a project folder." : "Select the folder shown above."}</span>
          {purpose !== "index" && <button ref={selectButtonRef} className="button primary" type="button" disabled={!listing || listing.path === "/" || loading} onClick={selectCurrentFolder}>Select folder</button>}
        </footer>
      </ModalSurface>,
      document.body,
    )}
  </div>;
}
