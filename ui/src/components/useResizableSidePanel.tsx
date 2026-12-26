import { useCallback, useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type PointerEvent as ReactPointerEvent } from "react";

interface ResizableSidePanelOptions {
  defaultWidth: number;
  defaultWidthRatio?: number;
  enabled?: boolean;
  label: string;
  maxWidth: number;
  minPrimaryWidth: number;
  minWidth: number;
  onWidthChange?: (width: number | undefined) => void;
  side?: "left" | "right";
  storageKey: string;
}

function storedWidth(key: string, fallback: number): number {
  try {
    const value = Number(globalThis.localStorage?.getItem(key));
    return Number.isFinite(value) && value > 0 ? value : fallback;
  } catch {
    // diagnostic-expected: device-local preferences may be blocked or unavailable.
    return fallback;
  }
}

/** Shared pointer- and keyboard-accessible sizing behavior for operator side panels. */
export function useResizableSidePanel({
  defaultWidth,
  defaultWidthRatio,
  enabled = true,
  label,
  maxWidth,
  minPrimaryWidth,
  minWidth,
  onWidthChange,
  side = "right",
  storageKey,
}: ResizableSidePanelOptions) {
  const panelRef = useRef<HTMLElement | null>(null);
  const drag = useRef<{ pointerId: number; startWidth: number; startX: number } | undefined>(undefined);
  // The chosen width; a window too narrow for it only limits what is shown.
  const [width, setWidth] = useState(() => storedWidth(storageKey, defaultWidth));
  const [userSized, setUserSized] = useState(() => {
    try { return globalThis.localStorage?.getItem(storageKey) !== null; }
    catch { /* diagnostic-expected: device-local sizing preferences may be unavailable. */ return false; }
  });
  const [, setViewportRevision] = useState(0);

  const bounds = useCallback(() => {
    const available = panelRef.current?.parentElement?.clientWidth || globalThis.innerWidth || maxWidth + minPrimaryWidth;
    return {
      min: minWidth,
      max: Math.max(minWidth, Math.min(maxWidth, available - minPrimaryWidth)),
    };
  }, [maxWidth, minPrimaryWidth, minWidth]);

  const resizeTo = useCallback((next: number) => {
    const { min, max } = bounds();
    setWidth(Math.round(Math.max(min, Math.min(max, next))));
  }, [bounds]);

  useLayoutEffect(() => {
    if (!enabled) return;
    const update = () => {
      const available = panelRef.current?.parentElement?.clientWidth;
      if (defaultWidthRatio && !userSized && available) resizeTo(available * defaultWidthRatio);
      setViewportRevision((value) => value + 1);
    };
    update();
    globalThis.addEventListener("resize", update);
    return () => globalThis.removeEventListener("resize", update);
  }, [defaultWidthRatio, enabled, resizeTo, userSized]);

  useEffect(() => {
    if (!enabled) return;
    if (defaultWidthRatio && !userSized) return;
    try { globalThis.localStorage?.setItem(storageKey, String(width)); } catch { /* diagnostic-expected: device-local preferences may be unavailable. */ }
  }, [defaultWidthRatio, enabled, storageKey, userSized, width]);

  const { min, max } = bounds();
  const effectiveWidth = Math.max(min, Math.min(max, width));

  const onPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!enabled || event.button !== 0) return;
    setUserSized(true);
    drag.current = { pointerId: event.pointerId, startWidth: effectiveWidth, startX: event.clientX };
    event.currentTarget.focus();
    event.currentTarget.setPointerCapture(event.pointerId);
    event.preventDefault();
  };

  const onPointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!drag.current || drag.current.pointerId !== event.pointerId) return;
    const delta = event.clientX - drag.current.startX;
    resizeTo(drag.current.startWidth + (side === "left" ? delta : -delta));
  };

  const endPointer = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (drag.current?.pointerId !== event.pointerId) return;
    drag.current = undefined;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
  };

  useEffect(() => {
    onWidthChange?.(enabled ? effectiveWidth : undefined);
  }, [effectiveWidth, enabled, onWidthChange]);
  const panelStyle: CSSProperties | undefined = enabled ? { flex: `0 0 ${effectiveWidth}px`, width: effectiveWidth } : undefined;
  const resizeHandle = enabled ? <div
    aria-label={label}
    aria-orientation="vertical"
    aria-valuemax={max}
    aria-valuemin={min}
    aria-valuenow={effectiveWidth}
    className={`side-panel-resize-handle panel-${side}`}
    onDoubleClick={() => {
      if (defaultWidthRatio) {
        setUserSized(false);
        try { globalThis.localStorage?.removeItem(storageKey); } catch { /* diagnostic-expected: device-local sizing preferences may be unavailable. */ }
        resizeTo((panelRef.current?.parentElement?.clientWidth ?? defaultWidth * 2) * defaultWidthRatio);
      } else resizeTo(defaultWidth);
    }}
    onKeyDown={(event) => {
      const step = event.shiftKey ? 80 : 24;
      if (event.key === "ArrowLeft") resizeTo(effectiveWidth + (side === "right" ? step : -step));
      else if (event.key === "ArrowRight") resizeTo(effectiveWidth + (side === "left" ? step : -step));
      else if (event.key === "Home") resizeTo(min);
      else if (event.key === "End") resizeTo(max);
      else return;
      setUserSized(true);
      event.preventDefault();
    }}
    onPointerCancel={endPointer}
    onPointerDown={onPointerDown}
    onLostPointerCapture={() => { drag.current = undefined; }}
    onPointerMove={onPointerMove}
    onPointerUp={endPointer}
    role="separator"
    tabIndex={0}
    aria-description="Drag to resize. Use Left and Right arrow keys when focused; double-click to reset."
  /> : null;

  return { panelRef, panelStyle, resizeHandle, width: effectiveWidth };
}
