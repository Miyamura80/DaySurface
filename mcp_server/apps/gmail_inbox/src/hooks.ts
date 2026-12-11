import { useMemo, useSyncExternalStore } from "react";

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
