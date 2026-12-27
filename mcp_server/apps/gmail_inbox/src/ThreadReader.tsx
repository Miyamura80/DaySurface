import { useState } from "react";
import {
  Archive,
  ArrowCounterClockwise,
  EnvelopeOpen,
  Sparkle,
} from "@phosphor-icons/react";
import type { Draft, McpAppLike, Thread, ThreadMessage } from "./types";
import {
  CollapsibleMessage,
  DraftCard,
  MarkDoneButton,
} from "./MessageComponents";
import { PreviewModal } from "./AttachmentPreview";
import { useAttachmentPreview } from "./useAttachmentPreview";
import { actionsStyle, iconBtnStyle, mutedStyle, replyContextInputStyle } from "./styles";

export function ThreadReader({
  thread,
  mcpApp,
  onRefresh,
  onMarkRead,
  onArchive,
  onMarkDone,
  onFastReply,
  onSmartReply,
  onForward,
  onEditDraft,
}: {
  thread: Thread;
  mcpApp: McpAppLike;
  onRefresh: () => void;
  onMarkRead: () => void;
  onArchive: () => void;
  onMarkDone: () => void;
  onFastReply: (context?: string) => void;
  onSmartReply: (context?: string) => void;
  onForward: (message: ThreadMessage) => void;
  onEditDraft: (draft: Draft) => void;
}) {
  const [replyContext, setReplyContext] = useState("");
  const { connectPreviewOwner, previewData, previewLoading, closePreview, previewAttachment } =
    useAttachmentPreview(mcpApp);
  const displayMsgs = thread.messages;
  const first = displayMsgs[0] ?? thread.messages[0];
  const subject = first?.subject || "(no subject)";
  return (
    <>
      <div ref={connectPreviewOwner} style={actionsStyle}>
        <button onClick={onRefresh} style={iconBtnStyle} title="Refresh">
          <ArrowCounterClockwise size={16} />
        </button>
        <button onClick={onMarkRead} style={iconBtnStyle} title="Mark read">
          <EnvelopeOpen size={16} />
        </button>
        <button onClick={onArchive} style={iconBtnStyle} title="Archive">
          <Archive size={16} />
        </button>
        <MarkDoneButton onClick={onMarkDone} size="action" />
      </div>
      <h3 style={{ margin: "8px 0 4px 0" }}>{subject}</h3>
      <div style={mutedStyle}>
        {displayMsgs.length} message{displayMsgs.length === 1 ? "" : "s"}
      </div>
      <div style={{ marginTop: 12 }}>
        {displayMsgs.map((m, i) => (
          <CollapsibleMessage
            key={m.message_id}
            message={m}
            mcpApp={mcpApp}
            onReply={onFastReply}
            onForward={() => onForward(m)}
            onPreview={previewAttachment}
            defaultExpanded={i === displayMsgs.length - 1}
          />
        ))}
        {thread.draft && <DraftCard draft={thread.draft} onEdit={() => onEditDraft(thread.draft!)} onPreview={previewAttachment} />}
      </div>
      <div style={{ marginTop: 12 }}>
        <textarea
          value={replyContext}
          onChange={(e) => setReplyContext(e.target.value)}
          placeholder="Add context for the AI reply (optional)…"
          style={replyContextInputStyle}
          rows={2}
        />
        <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
          <button onClick={() => { onFastReply(replyContext || undefined); setReplyContext(""); }} className="fast-reply-btn" title="Quick reply using thread context only">
            <Sparkle size={16} weight="fill" className="fast-sparkle" />
            Quick reply
          </button>
          <button onClick={() => { onSmartReply(replyContext || undefined); setReplyContext(""); }} className="ai-reply-btn" title="Research context across all available sources, then draft a reply">
            <Sparkle size={18} weight="fill" className="ai-sparkle" />
            Deep context reply
            <Sparkle size={14} weight="fill" className="ai-sparkle ai-sparkle-sm" />
          </button>
        </div>
      </div>
      {previewLoading && (
        <div style={{ position: "fixed", top: 16, right: 16, padding: "8px 16px", background: "#fff", borderRadius: 8, boxShadow: "0 2px 8px rgba(0,0,0,0.15)", fontSize: 13, color: "#5f6368", zIndex: 10001 }}>
          Loading preview…
        </div>
      )}
      {previewData && <PreviewModal preview={previewData} onClose={closePreview} />}
    </>
  );
}
