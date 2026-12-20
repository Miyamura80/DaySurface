// pdf_signer MCP App - the human half of the signing ceremony.
//
// The host renders this iframe when pdf_request_signature locks a document.
// A ceremony can have several signers (e.g. a director, then a witness who is
// physically present) who sign in turn on this device. Each signer reviews every page (all pages render into one scrollable column,
// with the signature placement highlighted), types their full legal name,
// ticks the consent checkbox, and clicks Sign - which calls the app-only
// pdf_signer.sign tool. The model never sees this UI and cannot drive it;
// on elicitation-capable hosts the server additionally asks the host to
// show a native confirmation dialog before sealing.

import "./polyfills";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  extractStructuredContent,
  highlightsFor,
  renderAllPages,
  type McpAppLike,
  type RenderedPage,
  type SignerDocument,
  listNames,
  cssBox,
  signedNames,
} from "./document";
import { styles } from "./styles";

export { highlightsFor };
export type { McpAppLike, SignerDocument, SignerStep } from "./document";

type SignOutcome = {
  status?: string;
  next_signer?: number | null;
  signed_by?: string;
  signed_at_utc?: string;
  message?: string;
};

/** How a load ended; "superseded" means a newer load owns the view. */
type LoadOutcome = "loaded" | "failed" | "superseded";

type Phase =
  | "waiting"
  | "loading"
  | "review"
  | "signing"
  | "signed"
  | "cancelled"
  | "error";

export function Signer({
  mcpApp,
  resultBuffer,
}: {
  mcpApp: McpAppLike;
  resultBuffer?: { drainInto: (handler: (raw: unknown) => void) => void };
}) {
  const [phase, setPhase] = useState<Phase>("waiting");
  const [doc, setDoc] = useState<SignerDocument | null>(null);
  const [pages, setPages] = useState<RenderedPage[]>([]);
  const [typedName, setTypedName] = useState("");
  const [consent, setConsent] = useState(false);
  const [address, setAddress] = useState("");
  const [present, setPresent] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  // In-app confirm before discarding signatures: window.confirm() is a no-op
  // returning false in host iframes sandboxed without allow-modals.
  const [confirmingCancel, setConfirmingCancel] = useState(false);
  const [outcome, setOutcome] = useState<SignOutcome | null>(null);
  const [error, setError] = useState<string | null>(null);
  const loadedDocId = useRef<string | null>(null);
  // Monotonic load generation: a newer signing request invalidates any load
  // still awaiting, so stale pages can never render under a newer doc/sign
  // target (the user must only ever sign what they are looking at).
  const loadGeneration = useRef(0);
  // The ceremony and signer the inputs were typed for. A reload that lands on
  // a different one clears them, so one signer's name and consent can never be
  // submitted as the next signer's (e.g. after another view signed a step).
  const inputsFor = useRef<string | null>(null);

  // The last document asked for, so a failed load can be retried.
  const requestedDocId = useRef<string | null>(null);

  /**
   * Load (or reload) a document. "superseded" means a newer load started
   * meanwhile and owns the view: the caller must not touch the state.
   */
  const loadDocument = useCallback(
    async (docId: string): Promise<LoadOutcome> => {
      requestedDocId.current = docId;
      const generation = ++loadGeneration.current;
      const stale = () => generation !== loadGeneration.current;
      setPhase("loading");
      setError(null);
      try {
        const raw = await mcpApp.callServerTool({
          name: "pdf_signer.get_document",
          arguments: { doc_id: docId },
        });
        if (stale()) return "superseded";
        const data = extractStructuredContent<SignerDocument>(raw);
        if (data === null) {
          throw new Error("malformed pdf_signer.get_document result");
        }
        const rendered = await renderAllPages(data.data_base64);
        if (stale()) return "superseded";
        const stepKey = `${data.ceremony_id ?? ""}:${data.current_signer ?? ""}`;
        if (inputsFor.current !== null && inputsFor.current !== stepKey) {
          setTypedName("");
          setConsent(false);
          setAddress("");
          setPresent(false);
        }
        inputsFor.current = stepKey;
        setDoc(data);
        loadedDocId.current = data.doc_id;
        setPages(rendered);
        if (data.status === "signed") {
          setOutcome({ status: "signed", message: "This document is already signed." });
          setPhase("signed");
        } else {
          setPhase("review");
        }
        return "loaded";
      } catch (err) {
        if (stale()) return "superseded";
        // Drop the old pages: they may no longer be what the server holds.
        setPages([]);
        setError(`Could not load the document: ${err}`);
        setPhase("error");
        return "failed";
      }
    },
    [mcpApp]
  );

  // The pdf_request_signature tool result carries the doc_id to review. The
  // entry point buffers results delivered before this effect runs (host can
  // race the mount); drainInto replays them and takes over live delivery.
  useEffect(() => {
    const handler = (result: unknown) => {
      const data = extractStructuredContent<{ doc_id?: unknown }>(result);
      const docId = typeof data?.doc_id === "string" ? data.doc_id : null;
      if (docId && docId !== loadedDocId.current) {
        void loadDocument(docId);
      }
    };
    if (resultBuffer) {
      resultBuffer.drainInto(handler);
    } else {
      mcpApp.ontoolresult = handler;
    }
    return () => {
      if (mcpApp.ontoolresult === handler) mcpApp.ontoolresult = undefined;
    };
  }, [mcpApp, resultBuffer, loadDocument]);

  const steps = doc?.signers ?? [];
  const current =
    doc?.current_signer != null ? steps[doc.current_signer] ?? null : null;
  const isWitness = current?.role === "witness";
  const multi = steps.length > 1;
  const signedCount = steps.filter((s) => s.status === "signed").length;
  const ceremonyId = doc?.ceremony_id ?? null;
  const signerNames = multi
    ? signedNames(steps, outcome?.signed_by)
    : outcome?.signed_by
      ? [outcome.signed_by]
      : [];
  const canSign =
    current !== null &&
    ceremonyId !== null &&
    typedName.trim().length > 0 &&
    consent &&
    phase === "review" &&
    (!isWitness || (present && address.trim().length > 0));

  const resetInputs = () => {
    setTypedName("");
    setConsent(false);
    setAddress("");
    setPresent(false);
  };

  const handleSign = async () => {
    if (!doc || !canSign || current === null || ceremonyId === null) return;
    setPhase("signing");
    setError(null);
    try {
      const raw = await mcpApp.callServerTool({
        name: "pdf_signer.sign",
        arguments: {
          doc_id: doc.doc_id,
          // What this view was shown: the server refuses a step aimed at a
          // ceremony or signer that is no longer current.
          ceremony_id: ceremonyId,
          signer_index: current.index,
          typed_name: typedName.trim(),
          consent,
          ...(isWitness
            ? { witness: { address: address.trim(), present } }
            : {}),
        },
      });
      const result = extractStructuredContent<SignOutcome>(raw);
      if (result === null) {
        throw new Error("malformed pdf_signer.sign result");
      }
      setOutcome(result);
      if (result.status === "step_signed") {
        // Next signer's turn: reload so they review the document WITH the
        // signatures given so far, then hand over the device.
        resetInputs();
        setNotice(result.message ?? "Signed. Next signer, please.");
        loadedDocId.current = null;
        await loadDocument(doc.doc_id);
        return;
      }
      if (result.status === "signed") {
        setNotice(null);
        setPhase("signed");
        try {
          await mcpApp.sendMessage?.({
            role: "user",
            content: [
              {
                type: "text",
                text: multi
                  ? `All ${steps.length} signers signed ${doc.filename}. The document is sealed - please continue.`
                  : `I signed ${doc.filename} as "${result.signed_by}". The document is sealed - please continue.`,
              },
            ],
          });
        } catch {
          // sendMessage is best-effort; the signature itself already succeeded.
        }
      } else {
        // Host confirmation declined - the document is still awaiting.
        setPhase("review");
        setError(result.message ?? "Signing was not confirmed.");
      }
    } catch (err) {
      // The server may have refused because the ceremony moved on (another
      // signer, a cancel, a new request): reload so this view shows the
      // step, status and fields that are current, not the stale ones. The
      // reload clears errors, so the reason is set after it.
      loadedDocId.current = null;
      const reload = await loadDocument(doc.doc_id);
      if (reload === "loaded") {
        setError(`Signing failed: ${err}`);
      } else if (reload === "failed") {
        // The reload failed too: the error view offers Reload.
        setError(`Signing failed: ${err}. The document could not be reloaded.`);
      }
      // "superseded": a newer load owns the view; leave its state alone.
    }
  };

  const handleCancel = async () => {
    if (!doc || ceremonyId === null) return;
    if (signedCount > 0 && !confirmingCancel) {
      setConfirmingCancel(true);
      return;
    }
    setConfirmingCancel(false);
    try {
      const raw = await mcpApp.callServerTool({
        name: "pdf_signer.cancel",
        // What the user was shown: the server refuses if more have signed since.
        arguments: {
          doc_id: doc.doc_id,
          ceremony_id: ceremonyId,
          signed_count: signedCount,
        },
      });
      // A resolved-but-error tool result (isError) must not show as
      // cancelled: only the server confirming status "open" reopens the doc.
      const result = extractStructuredContent<{ status?: string }>(raw);
      if (result?.status !== "open") {
        throw new Error("the server did not confirm the cancellation");
      }
      setPhase("cancelled");
    } catch (err) {
      // Most likely someone signed meanwhile: show the current state. As
      // after a refused sign, a host hand-off for this doc may now reload it.
      loadedDocId.current = null;
      const reload = await loadDocument(doc.doc_id);
      if (reload === "loaded") {
        setError(`Could not cancel: ${err}`);
      } else if (reload === "failed") {
        setError(`Could not cancel: ${err}. The document could not be reloaded.`);
      }
      // "superseded": a newer load owns the view; leave its state alone.
    }
  };

  if (phase === "waiting") {
    return <div style={styles.centered}>Waiting for a document to sign…</div>;
  }
  if (phase === "loading") {
    return <div style={styles.centered}>Loading document…</div>;
  }
  if (phase === "error" && !doc) {
    return <div style={{ ...styles.centered, color: "#b3261e" }}>{error}</div>;
  }

  return (
    <div style={styles.shell}>
      <header style={styles.header}>
        <span style={styles.filename}>{doc?.filename}</span>
        {phase === "signed" && outcome ? (
          <span style={styles.signedBadge} data-testid="signed-badge">
            ✓ Signed{signerNames.length ? ` by ${listNames(signerNames)}` : ""}
            {outcome.signed_at_utc ? ` · ${outcome.signed_at_utc}` : ""}
          </span>
        ) : phase === "cancelled" ? (
          <span style={styles.cancelledBadge}>Signing cancelled</span>
        ) : (
          <span style={styles.pendingBadge} data-testid="pending-badge">
            {multi && current
              ? `Signer ${current.index + 1} of ${steps.length}: ${current.label}`
              : "Awaiting your signature"}
          </span>
        )}
      </header>

      {phase === "error" && (
        <div style={{ ...styles.errorBanner, margin: "12px 16px 0" }} role="alert">
          {error}
          {requestedDocId.current !== null && (
            <button
              type="button"
              style={{ ...styles.cancelBtn, marginLeft: 8 }}
              onClick={() => {
                if (requestedDocId.current !== null) {
                  void loadDocument(requestedDocId.current);
                }
              }}
            >
              Reload
            </button>
          )}
        </div>
      )}
      <div style={styles.pagesScroller} data-testid="pages">
        {pages.map((p) => (
          <div
            key={p.pageNo}
            style={{
              ...styles.pageWrap,
              width: p.cssWidth,
              height: p.cssHeight,
            }}
          >
            <img
              src={p.url}
              alt={`Page ${p.pageNo}`}
              width={p.cssWidth}
              height={p.cssHeight}
              style={{ display: "block" }}
            />
            {phase !== "signed" &&
              highlightsFor(doc, p.pageNo).map((h) => (
                <div
                  key={h.key}
                  data-testid={h.active ? "stamp-highlight" : "stamp-pending"}
                  style={{
                    ...styles.highlight,
                    ...(h.active ? {} : styles.highlightPending),
                    ...cssBox(p, h.rect),
                  }}
                >
                  <span style={styles.highlightLabel}>{h.label}</span>
                </div>
              ))}
          </div>
        ))}
      </div>

      {(phase === "review" || phase === "signing") && (
        <footer style={styles.ceremony}>
          {error && (
            <div style={styles.errorBanner} role="alert">
              {error}
            </div>
          )}
          {notice && (
            <div style={styles.noticeBanner} role="status" data-testid="handover">
              {notice}
            </div>
          )}
          <label style={styles.fieldLabel} htmlFor="sign-as">
            {multi && current
              ? `${current.label}: sign as (your own full legal name)`
              : "Sign as (full legal name)"}
          </label>
          <input
            id="sign-as"
            type="text"
            value={typedName}
            onChange={(e) => setTypedName(e.target.value)}
            placeholder="Your full legal name"
            style={styles.nameInput}
            disabled={phase === "signing"}
          />
          {isWitness && (
            <>
              <label style={styles.fieldLabel} htmlFor="witness-address">
                Witness address
              </label>
              <textarea
                id="witness-address"
                value={address}
                onChange={(e) => setAddress(e.target.value)}
                placeholder="Your full address"
                rows={2}
                style={styles.nameInput}
                disabled={phase === "signing"}
              />
              <label style={styles.consentRow}>
                <input
                  type="checkbox"
                  data-testid="witness-present"
                  checked={present}
                  onChange={(e) => setPresent(e.target.checked)}
                  disabled={phase === "signing"}
                />
                <span>{current?.witness_statement}</span>
              </label>
            </>
          )}
          <label style={styles.consentRow}>
            <input
              type="checkbox"
              checked={consent}
              onChange={(e) => setConsent(e.target.checked)}
              disabled={phase === "signing"}
            />
            <span>
              I agree that typing my name constitutes my electronic signature.
            </span>
          </label>
          {confirmingCancel && (
            <div role="alert" style={styles.warningBanner}>
              Cancel the whole signing? {signedCount} signature
              {signedCount === 1 ? "" : "s"} already given here will be discarded.
            </div>
          )}
          <div style={styles.buttonRow}>
            {confirmingCancel && (
              <button onClick={() => setConfirmingCancel(false)} style={styles.cancelBtn}>
                Keep signing
              </button>
            )}
            <button
              onClick={handleCancel}
              style={styles.cancelBtn}
              disabled={phase === "signing"}
            >
              {confirmingCancel ? "Discard and cancel" : "Cancel"}
            </button>
            <button
              onClick={handleSign}
              style={{
                ...styles.signBtn,
                opacity: canSign ? 1 : 0.5,
                cursor: canSign ? "pointer" : "not-allowed",
              }}
              disabled={!canSign}
            >
              {phase === "signing"
                ? "Signing…"
                : multi && current && current.index < steps.length - 1
                  ? `Sign as ${current.label}`
                  : "Sign document"}
            </button>
          </div>
        </footer>
      )}
      {phase === "cancelled" && (
        <footer style={styles.ceremony}>
          <div>
            Signing cancelled - the document can be edited again
            {signedCount > 0 ? " and signatures given here were discarded" : ""}.
          </div>
        </footer>
      )}
      {phase === "signed" && outcome?.message && (
        <footer style={styles.ceremony}>
          <div data-testid="signed-message">{outcome.message}</div>
        </footer>
      )}
    </div>
  );
}
