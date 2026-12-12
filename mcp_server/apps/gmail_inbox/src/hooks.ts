import { extractStructuredContent } from "./helpers";
import type { McpAppLike, Thread } from "./types";
import { useCallback, useMemo, useState, useSyncExternalStore } from "react";

const noMatch = () => false;

// Tracks whether the app is rendered in a narrow viewport (e.g. a phone-sized
// chat client). Drives the Gmail-mobile-style single-column navigation: the
// list and the reader occupy the full width and you navigate between them,
// instead of the cramped side-by-side two-pane layout used on wide screens.
export function useIsNarrow(breakpoint = 640): boolean {
  const { subscribe, getSnapshot } = useMemo(() => {
    const query = typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia(`(max-width: ${breakpoint}px)`)
      : null;
    return {
      subscribe(onChange: () => void) {
        if (!query) return () => {};
        if (typeof query.addEventListener === "function") {
          query.addEventListener("change", onChange);
          return () => query.removeEventListener("change", onChange);
        }
        query.addListener(onChange);
        return () => query.removeListener(onChange);
      },
      getSnapshot: () => query?.matches ?? false,
    };
  }, [breakpoint]);
  return useSyncExternalStore(subscribe, getSnapshot, noMatch);
}

export function useConversation(mcpApp: McpAppLike, threadId: string | undefined, thread: Thread | null) {
  const suppliedThread = !threadId || thread?.thread_id === threadId ? thread : null;
  const needsThread = Boolean(threadId && !suppliedThread);
  const request = useMemo(() => ({ mcpApp, threadId, needsThread }), [mcpApp, threadId, needsThread]);
  const [threadResult, setThreadResult] = useState<{ request: typeof request; thread: Thread | null } | null>(null);
  const matchingResult = threadResult?.request === request ? threadResult : null;
  const loadingThread = needsThread && !matchingResult;
  const effectiveThread = suppliedThread ?? matchingResult?.thread;
  const loadConversation = useCallback((node: HTMLHeadingElement | null) => {
    const { mcpApp, threadId, needsThread } = request;
    if (!node || !threadId || !needsThread) return;
    let cancelled = false;
    void (async () => {
      let loaded: Thread | null = null;
      try {
        const result = await mcpApp.callServerTool({
          name: "gmail_composer.get_thread",
          arguments: { thread_id: threadId },
        });
        const data = extractStructuredContent<Thread>(result);
        if (data && Array.isArray(data.messages)) loaded = data;
      } catch { /* thread context is optional */ }
      if (!cancelled) setThreadResult({ request, thread: loaded });
    })();
    return () => { cancelled = true; };
  }, [request]);
  return { effectiveThread, loadingThread, loadConversation };
}
