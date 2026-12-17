// Document plumbing for the signing app: the server payload types, the
// hardened tool-result parser, pdf.js page rendering and stamp-highlight
// geometry. Kept out of Signer.tsx so the component stays reviewable.

import * as pdfjsLib from "pdfjs-dist";
// Static worker import: sandboxed host iframes (Goose's mcp-app-guest) block
// both spawning a Worker from the inlined data: URL AND the dynamic import
// pdf.js's "fake worker" fallback would do. Bundling the worker module and
// pre-seeding globalThis.pdfjsWorker makes the fallback synchronous-safe, so
// rendering works on the main thread wherever real workers are unavailable.
import * as pdfjsWorker from "pdfjs-dist/build/pdf.worker.min.mjs";
import pdfjsWorkerSrc from "pdfjs-dist/build/pdf.worker.min.mjs?url";
import { styles } from "./styles";

(globalThis as { pdfjsWorker?: unknown }).pdfjsWorker = pdfjsWorker;
pdfjsLib.GlobalWorkerOptions.workerSrc = pdfjsWorkerSrc;

export type McpAppLike = {
  // Method syntax on purpose: its parameter is checked bivariantly, so the
  // real App (whose setter takes typed tool-result params) still assigns here.
  ontoolresult?(result: unknown): void;
  callServerTool: (args: {
    name: string;
    arguments: Record<string, unknown>;
  }) => Promise<unknown>;
  openLink: (params: { url: string }) => Promise<unknown>;
  sendMessage?: (params: {
    role: "user";
    content: { type: "text"; text: string }[];
  }) => Promise<unknown>;
};

export type SignerStep = {
  index: number;
  role: "director" | "witness" | "signer";
  label: string;
  status: "signed" | "awaiting" | "pending";
  signed_by?: string | null;
  stamp_page: number;
  stamp_rect: number[];
  // Witness only: the presence statement they must confirm.
  witness_statement?: string | null;
};

export type SignerDocument = {
  doc_id: string;
  filename: string;
  status: "open" | "awaiting_signature" | "signed";
  page_count: number;
  // Every signer with their exact stamp footprint [x0, y0, x1, y1] in PDF
  // user space, resolved server-side so the highlight and the real stamp
  // share one geometry.
  signers?: SignerStep[];
  current_signer?: number | null;
  // The ceremony this view belongs to. Sent back with every sign/cancel so
  // a view left open from a cancelled ceremony cannot act on a newer one.
  ceremony_id?: string | null;
  data_base64: string;
};


// Same hardened CallToolResult parsing as the gmail apps (#183/#201): accept
// a structured object only from `structuredContent` or a real MCP TextContent
// block - never the raw envelope. Local copy pending the shared per-app
// helpers consolidation (issue #170).
export function extractStructuredContent<T>(raw: unknown): T | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  if (obj.structuredContent && typeof obj.structuredContent === "object") {
    return obj.structuredContent as T;
  }
  if (Array.isArray(obj.content)) {
    for (const item of obj.content) {
      if (!item || typeof item !== "object") continue;
      const candidate = item as { type?: unknown; text?: unknown };
      if (candidate.type !== "text" || typeof candidate.text !== "string") continue;
      try {
        const parsed = JSON.parse(candidate.text);
        if (parsed && typeof parsed === "object") return parsed as T;
      } catch { /* not JSON text content */ }
    }
  }
  return null;
}

export type RenderedPage = {
  pageNo: number;
  url: string;
  cssWidth: number;
  cssHeight: number;
  /** PDF user space -> CSS pixels for this page, rotation included
   *  (pdf.js viewport transform: [a, b, c, d, e, f]). */
  transform: number[];
};

/** A PDF-space rect [x0, y0, x1, y1] as a CSS box on its rendered page.
 *  Maps both corners through the page's own transform, so rotated pages and
 *  non-zero MediaBox origins put the highlight exactly over the stamp. */
export function cssBox(page: Pick<RenderedPage, "transform">, rect: number[]) {
  const [a, b, c, d, e, f] = page.transform;
  const at = (x: number, y: number) => [a * x + c * y + e, b * x + d * y + f];
  const [p0x, p0y] = at(rect[0], rect[1]);
  const [p1x, p1y] = at(rect[2], rect[3]);
  return {
    left: Math.min(p0x, p1x),
    top: Math.min(p0y, p1y),
    width: Math.abs(p1x - p0x),
    height: Math.abs(p1y - p0y),
  };
}

const PAGE_TARGET_WIDTH = 640;

export async function renderAllPages(dataBase64: string): Promise<RenderedPage[]> {
  const bytes = Uint8Array.from(atob(dataBase64), (c) => c.charCodeAt(0));
  const doc = await pdfjsLib.getDocument({ data: bytes })
    .promise;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const pages: RenderedPage[] = [];
  try {
    for (let pageNo = 1; pageNo <= doc.numPages; pageNo++) {
      const page = await doc.getPage(pageNo);
      const unscaled = page.getViewport({ scale: 1 });
      const scale = PAGE_TARGET_WIDTH / unscaled.width;
      const viewport = page.getViewport({ scale: scale * dpr });
      const canvas = document.createElement("canvas");
      canvas.width = viewport.width;
      canvas.height = viewport.height;
      const ctx = canvas.getContext("2d");
      if (!ctx) {
        // Never silently skip a page: the user must review the FULL document
        // before signing, so a page that cannot render fails the whole load.
        throw new Error(`could not create a rendering context for page ${pageNo}`);
      }
      await page.render({
        canvas: null,
        canvasContext: ctx,
        viewport,
        // Draw form-field values (filled by pdf_edit) even when the PDF only
        // carries /NeedAppearances instead of baked appearance streams.
        annotationMode: pdfjsLib.AnnotationMode.ENABLE_FORMS,
      }).promise;
      pages.push({
        pageNo,
        url: canvas.toDataURL("image/png"),
        cssWidth: unscaled.width * scale,
        cssHeight: unscaled.height * scale,
        transform: page.getViewport({ scale }).transform,
      });
    }
  } finally {
    // Each handoff reloads the document: free this copy and its worker.
    await doc.destroy();
  }
  return pages;
}

type Highlight = { key: string; rect: number[]; label: string; active: boolean };

// Who the signed badge names: every signer in order, with the last one taken
// from the final sign result (the loaded document predates that signature).
export function signedNames(steps: SignerStep[], lastSignedBy?: string | null): string[] {
  const names = steps.map((s) => s.signed_by).filter((n): n is string => !!n);
  // By count, not by name: two signers may share a full name, and each one
  // still signed. The final signer is missing only if a step is unsigned.
  if (lastSignedBy && (steps.length === 0 || names.length < steps.length)) {
    names.push(lastSignedBy);
  }
  return names;
}

export function listNames(names: string[]): string {
  if (names.length <= 2) return names.join(" and ");
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

/** Stamp footprints to outline on a page: the current signer's "Sign here"
 *  plus dimmed boxes for signers still to come. */
export function highlightsFor(doc: SignerDocument | null, pageNo: number): Highlight[] {
  if (!doc) return [];
  const steps = doc.signers ?? [];
  const multi = steps.length > 1;
  return steps
    .filter((s) => s.status !== "signed" && s.stamp_page === pageNo && s.stamp_rect.length === 4)
    .map((s) => ({
      key: `signer-${s.index}`,
      rect: s.stamp_rect,
      active: s.status === "awaiting",
      label:
        s.status === "awaiting"
          ? multi ? `Sign here (${s.label})` : "Sign here"
          : `${s.label} signs later`,
    }));
}

