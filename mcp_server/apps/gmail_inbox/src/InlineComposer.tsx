import { useImperativeHandle, useState } from "react";
import { useConversation } from "./hooks";
import { CheckCircle, PaperclipHorizontal, Trash, Warning } from "@phosphor-icons/react";
import type { ComposerDraft, McpAppLike, Thread } from "./types";
import {
  draftFieldsEqual,
  formatFileSize,
  isPreviewable,
} from "./helpers";
import { useComposerAttachments } from "./useComposerAttachments";
import { useDraftWriter } from "./useDraftWriter";
import { draftNeedsHydration, useDraftHydration } from "./useDraftHydration";
import { ComposerThreadPanel, renderComposerStatus } from "./ComposerThread";
import { PreviewModal } from "./AttachmentPreview";
import { attachmentChipStyle, attachmentRejectedChipStyle } from "./messageStyles";
import {
  attachmentRemoveBtn,
  composerAgentApplyBtn,
  composerAgentBanner,
  composerAgentKeepBtn,
  composerBackBtnStyle,
  composerCardStyle,
  composerCcBccToggle,
  composerFieldDivider,
  composerFieldLabel,
  composerFieldRow,
  composerInputStyle,
  composerSaveStatusStyle,
  composerSendBtnStyle,
  composerSentStyle,
  composerSubjectStyle,
  composerTextareaStyle,
  composerToolbarIconBtn,
  composerToolbarLeft,
  composerToolbarRight,
  composerToolbarStyle,
  composerTrashBtn,
} from "./composerStyles";

export type DraftEditor = { receiveDraft: (draft: ComposerDraft) => void };

export function InlineComposer({
  ref,
  draft,
  thread,
  mcpApp,
  onDraftChange,
  onBack,
  onDiscard,
  onSent,
}: {
  ref?: React.Ref<DraftEditor>;
  draft: ComposerDraft;
  thread: Thread | null;
  mcpApp: McpAppLike;
  onDraftChange: (d: ComposerDraft) => void;
  onBack: () => void;
  onDiscard: () => void;
  onSent: () => void;
}) {
  const [showCcBcc, setShowCcBcc] = useState(false);
  const [discardHover, setDiscardHover] = useState(false);
  const [pendingAgent, setPendingAgent] = useState<ComposerDraft | null>(null);
  const writer = useDraftWriter({ draft, mcpApp, onDraftChange, onDiscard, onSent });
  const { saveStatus, slots, updateField, fieldsRef, localDirtyRef, applyDraft } = writer;
  const {
    fileInputRef,
    connectPreviewOwner,
    rejected,
    previewData,
    previewLoading,
    handleFileSelect,
    dismissRejected,
    closePreview,
    previewAttachment,
  } = useComposerAttachments(mcpApp, writer.slotsRef, writer.addFile);
  // Frozen while a send is in flight: the send carries what was on screen at
  // the click, so nothing typed, picked or removed after it may look included.
  const sending = saveStatus.kind === "sending";

  useImperativeHandle(ref, () => ({
    receiveDraft(incoming) {
      if (saveStatus.kind === "sending" || saveStatus.kind === "sent") return;
      const current = fieldsRef.current;
      const sameDraft = current.draft_id === incoming.draft_id;
      if (sameDraft && draftNeedsHydration(incoming)) return;
      if (localDirtyRef.current) {
        if (!sameDraft || !draftFieldsEqual(current, incoming)) setPendingAgent(incoming);
        return;
      }
      setPendingAgent(null);
      applyDraft(incoming);
    },
  }), [applyDraft, fieldsRef, localDirtyRef, saveStatus.kind]);

  const { loadingDraft, hydrationFailed, retryHydration, hydrateDraft } =
    useDraftHydration(mcpApp, draft, applyDraft);

  const { effectiveThread, loadingThread, loadConversation } = useConversation(mcpApp, draft.thread_id, thread);

  const switchingDraft = pendingAgent && pendingAgent.draft_id !== draft.draft_id;
  const applyAgentUpdate = () => {
    if (!pendingAgent) return;
    writer.applyDraft(pendingAgent);
    setPendingAgent(null);
  };

  if (loadingDraft) {
    return (
      <div ref={hydrateDraft}>
        <button onClick={onBack} style={composerBackBtnStyle}>← Back to inbox</button>
        {hydrationFailed ? (
          <p role="alert">Unable to load draft. <button onClick={retryHydration}>Retry</button></p>
        ) : <p role="status">Loading draft…</p>}
      </div>
    );
  }

  if (saveStatus.kind === "sent") {
    return (
      <div style={{ padding: 16 }}>
        <div style={composerSentStyle}>
          <CheckCircle size={20} weight="fill" style={{ marginRight: 6, verticalAlign: "middle" }} />
          Message sent
        </div>
      </div>
    );
  }

  const allMsgs = effectiveThread?.messages ?? [];
  const sentMessages = allMsgs;
  const first = sentMessages[0] ?? allMsgs[0];
  const subject = first?.subject || draft.subject || "(no subject)";

  return (
    <div style={{ fontFamily: "'Google Sans', Roboto, Arial, sans-serif" }}>
      <button onClick={onBack} style={composerBackBtnStyle}>
        ← Back to inbox
      </button>

      <h2 ref={loadConversation} style={composerSubjectStyle}>{subject}</h2>

      {loadingThread && (
        <div style={{ color: "#5f6368", fontSize: 13, padding: "8px 0" }}>Loading conversation…</div>
      )}
      {sentMessages.length > 0 && (
        <ComposerThreadPanel thread={{ ...effectiveThread!, messages: sentMessages }} mcpApp={mcpApp} />
      )}

      {pendingAgent && (
        <div style={composerAgentBanner}>
          <span>{switchingDraft ? "The agent opened another draft. Switching discards your unsaved edits." : "Agent updated this draft."}</span>
          <button onClick={applyAgentUpdate} style={composerAgentApplyBtn}>{switchingDraft ? "Switch draft" : "Apply"}</button>
          <button onClick={() => setPendingAgent(null)} style={composerAgentKeepBtn}>Keep mine</button>
        </div>
      )}

      {/* --- Compose card (Gmail Material 3 elevation) --- */}
      <div ref={connectPreviewOwner} style={composerCardStyle}>
        <div style={composerFieldRow}>
          <span style={composerFieldLabel}>To</span>
          <input
            type="text"
            value={draft.to ?? ""}
            onChange={(e) => updateField("to", e.target.value)}
            readOnly={sending}
            style={composerInputStyle}
            aria-label="To"
          />
          {!showCcBcc && (
            <button onClick={() => setShowCcBcc(true)} style={composerCcBccToggle}>Cc/Bcc</button>
          )}
        </div>

        {showCcBcc && (
          <>
            <div style={composerFieldRow}>
              <span style={composerFieldLabel}>Cc</span>
              <input type="text" value={draft.cc ?? ""} onChange={(e) => updateField("cc", e.target.value)} readOnly={sending} style={composerInputStyle} aria-label="Cc" />
            </div>
            <div style={composerFieldRow}>
              <span style={composerFieldLabel}>Bcc</span>
              <input type="text" value={draft.bcc ?? ""} onChange={(e) => updateField("bcc", e.target.value)} readOnly={sending} style={composerInputStyle} aria-label="Bcc" />
            </div>
          </>
        )}

        <div style={composerFieldDivider} />

        <textarea
          value={draft.body ?? ""}
          onChange={(e) => updateField("body", e.target.value)}
          readOnly={sending}
          rows={12}
          style={composerTextareaStyle}
          aria-label="Body"
          placeholder="Compose your reply…"
        />

        {/* Attachments: confirmed files and picks still uploading, in order. */}
        {slots.length > 0 && (
          <div style={{ padding: "8px 16px", display: "flex", flexWrap: "wrap", gap: 6 }}>
            {slots.map((att) => (
              <div
                key={att.key}
                style={{ ...attachmentChipStyle, cursor: isPreviewable(att.mime_type) ? "pointer" : "default" }}
                onClick={() => isPreviewable(att.mime_type) && previewAttachment(att)}
                title={isPreviewable(att.mime_type) ? "Click to preview" : att.filename}
              >
                <PaperclipHorizontal size={12} style={{ marginRight: 4, flexShrink: 0 }} />
                <span style={{ fontSize: 12, maxWidth: 150, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  {att.filename}
                </span>
                {att.size != null && (
                  <span style={{ fontSize: 11, color: "#5f6368", marginLeft: 4 }}>
                    {formatFileSize(att.size)}
                  </span>
                )}
                {/* A file Gmail stores without an id is kept by every write but can't be removed. */}
                {!sending && (att.kind === "pending" || att.attachment_id) && (
                  <button onClick={(e) => { e.stopPropagation(); writer.removeFile(att.key); }} style={attachmentRemoveBtn} title="Remove">×</button>
                )}
              </div>
            ))}
          </div>
        )}

        {/* Files refused before they left the browser (too large / empty). */}
        {rejected.length > 0 && (
          <div style={{ padding: "0 16px 8px", display: "flex", flexWrap: "wrap", gap: 6 }}>
            {rejected.map((r, i) => (
              <div key={`rejected-${i}`} style={attachmentRejectedChipStyle} title={`${r.filename}: ${r.reason}`}>
                <Warning size={12} weight="fill" style={{ marginRight: 4, flexShrink: 0 }} />
                <span style={{ fontSize: 12, maxWidth: 150, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  {r.filename}
                </span>
                <span style={{ fontSize: 11, marginLeft: 4 }}>{r.reason}</span>
                <button onClick={() => dismissRejected(i)} style={attachmentRemoveBtn} title="Dismiss">×</button>
              </div>
            ))}
          </div>
        )}

        {previewLoading && (
          <div style={{ padding: "8px 16px", fontSize: 13, color: "#5f6368" }}>Loading preview…</div>
        )}

        {/* Hidden file input */}
        <input
          ref={fileInputRef}
          type="file"
          multiple
          style={{ display: "none" }}
          onChange={handleFileSelect}
        />

        {/* Toolbar */}
        <div style={composerToolbarStyle}>
          <div style={composerToolbarLeft}>
            <button onClick={writer.send} style={composerSendBtnStyle}>
              {sending ? "Sending…" : "Send"}
            </button>
            <button style={composerToolbarIconBtn} title="Attach files" disabled={sending} onClick={() => fileInputRef.current?.click()}>
              <PaperclipHorizontal size={18} />
            </button>
          </div>
          <div style={composerToolbarRight}>
            <span style={composerSaveStatusStyle(saveStatus)}>
              {renderComposerStatus(saveStatus)}
            </span>
            <button
              onClick={writer.discard}
              disabled={sending}
              style={{
                ...composerTrashBtn,
                color: discardHover ? "#d93025" : "#5f6368",
                background: discardHover ? "#fce8e6" : "transparent",
              }}
              title="Discard draft"
              onMouseEnter={() => setDiscardHover(true)}
              onMouseLeave={() => setDiscardHover(false)}
            >
              <Trash size={18} />
            </button>
          </div>
        </div>
      </div>

      {/* Attachment preview modal */}
      {previewData && <PreviewModal preview={previewData} onClose={closePreview} />}
    </div>
  );
}
