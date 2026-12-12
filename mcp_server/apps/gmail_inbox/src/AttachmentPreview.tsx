import { useCallback, useState } from "react";
import { CaretLeft, CaretRight } from "@phosphor-icons/react";
import * as pdfjsLib from "pdfjs-dist";
import pdfjsWorkerSrc from "pdfjs-dist/build/pdf.worker.min.mjs?url";
import {
  pdfNavBtn,
  previewBodyStyle,
  previewCloseBtn,
  previewHeaderStyle,
  previewModalStyle,
  previewOverlayStyle,
} from "./messageStyles";

pdfjsLib.GlobalWorkerOptions.workerSrc = pdfjsWorkerSrc;

export type PreviewData = { url: string; filename: string; mime_type: string };

export function PdfViewer({ url }: { url: string }) {
  return <PdfPreview key={url} url={url} />;
}

function PdfPreview({ url }: { url: string }) {
  const [page, setPage] = useState(1);
  const [pdfDoc, setPdfDoc] = useState<pdfjsLib.PDFDocumentProxy | null>(null);
  const [error, setError] = useState<string | null>(null);
  const numPages = pdfDoc?.numPages ?? 0;

  const loadPdf = useCallback((node: HTMLDivElement | null) => {
    if (!node) return;
    const controller = new AbortController();
    let task: ReturnType<typeof pdfjsLib.getDocument> | undefined;

    void (async () => {
      try {
        const response = await fetch(url, { signal: controller.signal });
        const bytes = await response.arrayBuffer();
        if (controller.signal.aborted) return;
        task = pdfjsLib.getDocument({ data: new Uint8Array(bytes) });
        const doc = await task.promise;
        if (!controller.signal.aborted) setPdfDoc(doc);
      } catch {
        if (!controller.signal.aborted) setError("Failed to load PDF");
      }
    })();

    return () => {
      controller.abort();
      void task?.destroy().catch(() => {});
    };
  }, [url]);

  const drawPage = useCallback((canvas: HTMLCanvasElement | null) => {
    if (!canvas || !pdfDoc) return;
    let cancelled = false;
    let rendering: pdfjsLib.RenderTask | undefined;

    void (async () => {
      try {
        const pg = await pdfDoc.getPage(page);
        if (cancelled) return;
        const container = canvas.parentElement;
        const containerWidth = container ? container.clientWidth - 16 : 600;
        const unscaled = pg.getViewport({ scale: 1 });
        const viewport = pg.getViewport({ scale: containerWidth / unscaled.width });
        canvas.width = viewport.width;
        canvas.height = viewport.height;
        const ctx = canvas.getContext("2d");
        if (!ctx) return;
        rendering = pg.render({ canvas: null, canvasContext: ctx, viewport });
        await rendering.promise;
      } catch {
        if (!cancelled) setError("Failed to render this page");
      }
    })();

    return () => {
      cancelled = true;
      rendering?.cancel();
    };
  }, [pdfDoc, page]);

  if (!pdfDoc) {
    return (
      <div ref={loadPdf} style={{ padding: 32, textAlign: "center", color: error ? "#d93025" : "#5f6368" }}>
        {error ?? "Loading PDF…"}
      </div>
    );
  }

  const goToPage = (nextPage: number) => {
    setError(null);
    setPage(nextPage);
  };

  return (
    <div ref={loadPdf} style={{ width: "100%", height: "100%", display: "flex", flexDirection: "column" }}>
      {numPages > 1 && (
        <div style={{ display: "flex", alignItems: "center", justifyContent: "center", gap: 12, padding: "6px 0", borderBottom: "1px solid #e0e0e0", flexShrink: 0 }}>
          <button onClick={() => goToPage(page - 1)} disabled={page <= 1} style={pdfNavBtn} title="Previous page">
            <CaretLeft size={16} />
          </button>
          <span style={{ fontSize: 13, color: "#444" }}>{page} / {numPages}</span>
          <button onClick={() => goToPage(page + 1)} disabled={page >= numPages} style={pdfNavBtn} title="Next page">
            <CaretRight size={16} />
          </button>
        </div>
      )}
      <div style={{ flex: 1, overflow: "auto", display: "flex", justifyContent: "center", padding: 8 }}>
        {error ? (
          <p role="alert" style={{ color: "#d93025" }}>{error}</p>
        ) : (
          <canvas key={page} ref={drawPage} style={{ maxWidth: "100%" }} />
        )}
      </div>
    </div>
  );
}

// Shared attachment-preview modal, used identically by the reader and the
// inline composer. Renders a PDF, an image, or an "unsupported" placeholder.
export function PreviewModal({ preview, onClose }: { preview: PreviewData; onClose: () => void }) {
  return (
    <div style={previewOverlayStyle} onClick={onClose}>
      <div style={previewModalStyle} onClick={(e) => e.stopPropagation()}>
        <div style={previewHeaderStyle}>
          <span style={{ fontSize: 14, fontWeight: 500, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
            {preview.filename}
          </span>
          <button onClick={onClose} style={previewCloseBtn} aria-label="Close preview">×</button>
        </div>
        <div style={previewBodyStyle}>
          {preview.mime_type === "application/pdf" ? (
            <PdfViewer url={preview.url} />
          ) : preview.mime_type.startsWith("image/") ? (
            <img
              src={preview.url}
              alt={preview.filename}
              style={{ maxWidth: "100%", maxHeight: "100%", objectFit: "contain" }}
            />
          ) : (
            <div style={{ padding: 32, textAlign: "center", color: "#5f6368" }}>
              Preview not available for this file type.
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
