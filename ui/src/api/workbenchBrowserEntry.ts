interface BrowserEntry {
  url: URL;
  apiBase: string;
  controller: AbortController;
  requests: Map<string, {response: Promise<Response | undefined>; controller: AbortController}>;
}

declare global {
  interface Window {
    nebulaWorkbenchEntry?: BrowserEntry;
    nebulaWorkbenchEntryClaimed?: boolean;
  }
}

/** Hand the authenticated startup reads to the normal API client for this navigation. */
export function browserEntryFetch(baseUrl: string | undefined, token: string | undefined): typeof fetch | undefined {
  window.nebulaWorkbenchEntryClaimed = true;
  const entry = window.nebulaWorkbenchEntry;
  delete window.nebulaWorkbenchEntry;
  if (!entry) return;
  if (token || (baseUrl && baseUrl.replace(/\/$/, "") !== entry.apiBase)
    || entry.url.href !== location.href) {
    entry.controller.abort();
    return;
  }
  return async (input, init) => {
    if (typeof input === "string" && (!init?.method || init.method === "GET")
      && entry.url.href === location.href && !new Headers(init?.headers).has("Authorization")) {
      const pending = entry.requests.get(input);
      if (pending) {
        entry.requests.delete(input);
        const cancel = () => pending.controller.abort();
        const signal = init?.signal;
        if (signal?.aborted) cancel();
        signal?.throwIfAborted();
        signal?.addEventListener("abort", cancel, {once: true});
        try {
          const response = await pending.response;
          signal?.throwIfAborted();
          if (response) return response;
        } finally {
          signal?.removeEventListener("abort", cancel);
        }
      }
    }
    return fetch(input, init);
  };
}
