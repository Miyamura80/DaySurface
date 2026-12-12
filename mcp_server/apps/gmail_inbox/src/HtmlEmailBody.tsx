/**
 * Renders sanitized email HTML with remote images blocked by default and a
 * Gmail-style "Show images" action.
 *
 * Blocking + sanitization happen in one DOMPurify pass (see remoteImages.ts
 * for the why). On "Show images" each unresolved URL is fetched server-side
 * through the app-only `gmail_inbox.fetch_image` tool and the HTML is
 * re-derived from the ORIGINAL untrusted source with the resolved map - the
 * transform never re-ingests its own output.
 *
 * State model: `resolved === null` means nothing fetched yet; a Map (possibly
 * with misses) accumulates fetched data: URIs across clicks. The banner stays
 * visible while any URL remains unresolved, so failures and the per-click
 * fetch cap surface as a "Retry" instead of a silent dead end. Each source has
 * its own image state, including during a lean-thread to full-thread upgrade.
 */

import { useMemo, useState } from "react";
import { extractStructuredContent, splitHtmlAtQuote } from "./helpers";
import { sanitizeEmailHtml } from "./remoteImages";

/** Minimal slice of the ext-apps App surface this component needs. */
export type ServerToolCaller = {
  callServerTool: (args: {
    name: string;
    arguments: Record<string, unknown>;
  }) => Promise<unknown>;
};

// Cap per-click proxy fetches so a pathological newsletter can't fan out
// into hundreds of parallel gmail_inbox.fetch_image calls. Remaining images
// stay blocked and the banner offers another round.
const MAX_REMOTE_IMAGES_PER_FETCH = 20;

type HtmlEmailBodyProps = {
  html: string;
  mcpApp: ServerToolCaller;
  htmlStyle: React.CSSProperties;
  quoteToggleStyle: React.CSSProperties;
  onClick?: (e: React.MouseEvent<HTMLElement>) => void;
};

type ImageState = {
  source: { html: string };
  resolved: Map<string, string> | null;
  loading: boolean;
};

function imageState(html: string): ImageState {
  return { source: { html }, resolved: null, loading: false };
}

export function HtmlEmailBody({
  html,
  mcpApp,
  htmlStyle,
  quoteToggleStyle,
  onClick,
}: HtmlEmailBodyProps) {
  const [showQuoted, setShowQuoted] = useState(false);
  const [images, setImages] = useState(() => imageState(html));
  if (images.source.html !== html) setImages(imageState(html));
  const { resolved, loading: loadingImages } = images;

  const { main, quoted } = useMemo(() => splitHtmlAtQuote(html), [html]);
  const mainOut = useMemo(() => sanitizeEmailHtml(main, resolved), [main, resolved]);
  const quotedOut = useMemo(
    () => (quoted ? sanitizeEmailHtml(quoted, resolved) : null),
    [quoted, resolved],
  );
  const unresolvedUrls = useMemo(() => {
    const all = new Set([...mainOut.remoteUrls, ...(quotedOut?.remoteUrls ?? [])]);
    return [...all].filter((u) => !resolved?.has(u));
  }, [mainOut, quotedOut, resolved]);

  const showImages = async () => {
    setImages({ ...images, loading: true });
    const entries = await Promise.all(
      unresolvedUrls.slice(0, MAX_REMOTE_IMAGES_PER_FETCH).map(
        async (url): Promise<[string, string] | null> => {
          try {
            const raw = await mcpApp.callServerTool({
              name: "gmail_inbox.fetch_image",
              arguments: { url },
            });
            const parsed = extractStructuredContent<{
              mime_type?: string;
              data_base64?: string;
            }>(raw);
            if (parsed?.data_base64 && parsed.mime_type?.startsWith("image/")) {
              return [url, `data:${parsed.mime_type};base64,${parsed.data_base64}`];
            }
          } catch {
            // Per-image best effort: failures stay blocked; banner offers Retry.
          }
          return null;
        },
      ),
    );
    setImages((current) => {
      if (current.source !== images.source) return current;
      const resolved = new Map(current.resolved ?? []);
      for (const entry of entries) if (entry) resolved.set(entry[0], entry[1]);
      return { ...current, resolved, loading: false };
    });
  };

  return (
    <div>
      {unresolvedUrls.length > 0 && (
        <div style={showImagesBannerStyle} data-testid="show-images-banner">
          <span>Remote images are hidden ({unresolvedUrls.length}).</span>
          <button
            onClick={showImages}
            style={showImagesBtnStyle}
            disabled={loadingImages}
            data-testid="show-images-btn"
          >
            {loadingImages ? "Loading…" : resolved === null ? "Show images" : "Retry"}
          </button>
        </div>
      )}
      <div
        style={htmlStyle}
        dangerouslySetInnerHTML={{ __html: mainOut.html }}
        onClick={onClick}
      />
      {quotedOut !== null && (
        <>
          <button
            onClick={() => setShowQuoted((visible) => !visible)}
            style={quoteToggleStyle}
            title={showQuoted ? "Hide quoted text" : "Show quoted text"}
          >
            •••
          </button>
          {showQuoted && (
            <div
              style={{ ...htmlStyle, borderLeft: "3px solid #dadce0", paddingLeft: 10, marginTop: 4 }}
              dangerouslySetInnerHTML={{ __html: quotedOut.html }}
              onClick={onClick}
            />
          )}
        </>
      )}
    </div>
  );
}

const showImagesBannerStyle: React.CSSProperties = {
  display: "flex",
  alignItems: "center",
  justifyContent: "space-between",
  gap: 8,
  padding: "6px 10px",
  marginBottom: 8,
  background: "#f8f9fa",
  border: "1px solid #ebebeb",
  borderRadius: 6,
  fontSize: 12,
  color: "#5f6368",
};

const showImagesBtnStyle: React.CSSProperties = {
  border: "1px solid #dadce0",
  borderRadius: 4,
  background: "#fff",
  padding: "3px 10px",
  fontSize: 12,
  fontWeight: 600,
  color: "#1a73e8",
  cursor: "pointer",
  flexShrink: 0,
};
