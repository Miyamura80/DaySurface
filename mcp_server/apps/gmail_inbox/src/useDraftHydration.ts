import { useCallback, useState } from "react";
import { extractDraft } from "./helpers";
import type { ComposerDraft, McpAppLike } from "./types";

/** Draft references carry an ID and may have a thread, but no editable data. */
export function draftNeedsHydration(draft: ComposerDraft) {
  return draft.attachments === undefined &&
    [draft.to, draft.cc, draft.bcc, draft.subject, draft.body].every((field) => field === undefined);
}

export function useDraftHydration(
  mcpApp: McpAppLike,
  draft: ComposerDraft,
  applyDraft: (draft: ComposerDraft) => void,
) {
  const [attempt, setAttempt] = useState(0);
  const [hydrationFailed, setHydrationFailed] = useState(false);
  const loadingDraft = draftNeedsHydration(draft);
  const hydrateDraft = useCallback((node: HTMLDivElement | null) => {
    if (!node || !loadingDraft) return;
    let cancelled = false;
    void (async () => {
      try {
        const raw = await mcpApp.callServerTool({
          name: "gmail_composer.refresh",
          arguments: { draft_id: draft.draft_id },
        });
        if (cancelled) return;
        const full = extractDraft(raw);
        if (full?.draft_id === draft.draft_id && !draftNeedsHydration(full)) {
          applyDraft({ ...full, thread_id: full.thread_id ?? draft.thread_id });
          return;
        }
      } catch {
        if (cancelled) return;
      }
      setHydrationFailed(true);
    })();
    return () => { cancelled = true; };
  }, [applyDraft, attempt, draft.draft_id, draft.thread_id, loadingDraft, mcpApp]);

  const retryHydration = () => {
    setHydrationFailed(false);
    setAttempt((value) => value + 1);
  };
  return { loadingDraft, hydrationFailed, retryHydration, hydrateDraft };
}
