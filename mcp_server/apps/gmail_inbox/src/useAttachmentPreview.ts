import { useCallback, useRef, useState } from "react";
import { base64ToBlobUrl, extractStructuredContent, isPreviewable } from "./helpers";
import type { PreviewData } from "./AttachmentPreview";
import type { McpAppLike } from "./types";

export type PreviewAttachment = {
  filename?: string;
  mime_type?: string;
  attachment_id?: string;
  message_id?: string;
  data?: string;
};

type PreviewState =
  | { kind: "idle" }
  | { kind: "loading" }
  | { kind: "ready"; data: PreviewData };

export function useAttachmentPreview(mcpApp: McpAppLike) {
  const [preview, setPreview] = useState<PreviewState>({ kind: "idle" });
  const generation = useRef(0);
  const blobUrl = useRef<string | null>(null);

  const release = useCallback(() => {
    generation.current++;
    if (blobUrl.current) URL.revokeObjectURL(blobUrl.current);
    blobUrl.current = null;
  }, []);

  const connectPreviewOwner = useCallback((node: HTMLDivElement | null) => {
    if (node) return release;
  }, [release]);

  const closePreview = () => {
    release();
    setPreview({ kind: "idle" });
  };

  const previewAttachment = async (attachment: PreviewAttachment) => {
    const { attachment_id, message_id, filename = "attachment" } = attachment;
    const mime_type = attachment.mime_type || "application/octet-stream";
    if (!isPreviewable(mime_type)) return;
    let data = attachment.data;
    if (!data && (!attachment_id || !message_id)) return;

    release();
    const request = generation.current;
    try {
      if (!data) {
        setPreview({ kind: "loading" });
        const raw = await mcpApp.callServerTool({
          name: "gmail_composer.get_attachment",
          arguments: { message_id, attachment_id },
        });
        data = extractStructuredContent<{ data_base64?: string }>(raw)?.data_base64;
      }
      if (request !== generation.current) return;
      if (data) {
        const url = base64ToBlobUrl(data, mime_type);
        blobUrl.current = url;
        setPreview({ kind: "ready", data: { url, filename, mime_type } });
        return;
      }
    } catch { /* Attachment preview is best-effort. */ }
    if (request === generation.current) setPreview({ kind: "idle" });
  };

  return {
    connectPreviewOwner,
    previewData: preview.kind === "ready" ? preview.data : null,
    previewLoading: preview.kind === "loading",
    closePreview,
    previewAttachment,
  };
}
