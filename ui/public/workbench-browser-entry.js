(() => {
  function startBrowserEntry() {
    if (window.nebulaWorkbenchEntryClaimed || "__TAURI_INTERNALS__" in window || "nebulaDesktop" in window
      || !/^https?:$/.test(location.protocol) || location.hash
      || !/(?:^|;\s*)nebula_csrf=[^;]/.test(document.cookie)) return;

    const url = new URL(location.href);
    const project = /^\/projects\/([^/]+)\/workbench$/.exec(url.pathname)?.[1];
    const session = url.searchParams.get("session");
    if (!project || !session || url.searchParams.get("view") !== "chat") return;

    const apiBase = `${url.origin}/api/v1`;
    const paths = [
      `engagements/${project}/chat-sessions/${encodeURIComponent(session)}/workbench`,
      "health",
      "engagements?limit=1000&offset=0",
      "runtime/identity",
    ];
    const controller = new AbortController();
    window.addEventListener("pagehide", () => controller.abort(), {once: true});
    const requests = new Map(paths.map(path => {
      const requestUrl = `${apiBase}/${path}`;
      const requestController = new AbortController();
      controller.signal.addEventListener("abort", () => requestController.abort(), {once: true});
      const response = fetch(requestUrl, {
        credentials: "same-origin", redirect: "error", cache: "no-store",
        headers: {Accept: "application/json"}, signal: requestController.signal,
      }).catch(() => undefined);
      return [requestUrl, {response, controller: requestController}];
    }));
    return {url, apiBase, controller, requests};
  }

  window.nebulaWorkbenchEntry = startBrowserEntry();
})();
