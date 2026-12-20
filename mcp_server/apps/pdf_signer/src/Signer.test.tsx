// Component tests for the signing ceremony UI. pdf.js is mocked (jsdom has
// no canvas); the McpAppLike surface is a hand-rolled mock whose shape is
// pinned against the real SDK in appContract.test.ts.
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("pdfjs-dist", () => ({
  GlobalWorkerOptions: { workerSrc: "" },
  AnnotationMode: { ENABLE_FORMS: 2 },
  getDocument: () => ({
    promise: Promise.resolve({
      numPages: 0, // page rasterization is exercised in the real browser only
      getPage: vi.fn(),
      destroy: vi.fn(async () => {}),
    }),
  }),
}));
vi.mock("pdfjs-dist/build/pdf.worker.min.mjs?url", () => ({ default: "" }));

import { highlightsFor, Signer, type McpAppLike, type SignerDocument } from "./Signer";

const DOC = {
  doc_id: "brave-doc",
  filename: "nda.pdf",
  status: "awaiting_signature",
  page_count: 1,
  current_signer: 0,
  ceremony_id: "c-1",
  signers: [
    {
      index: 0,
      role: "signer",
      label: "Signer",
      status: "awaiting",
      stamp_page: 1,
      stamp_rect: [102, 120, 302, 156],
    },
  ],
  data_base64: btoa("%PDF-fake"),
};

function makeApp(overrides: Partial<Record<string, unknown>> = {}) {
  const calls: { name: string; arguments: Record<string, unknown> }[] = [];
  const responses: Record<string, unknown> = {
    "pdf_signer.get_document": { structuredContent: DOC },
    "pdf_signer.sign": {
      structuredContent: {
        doc_id: DOC.doc_id,
        status: "signed",
        signed_by: "Eito Miyamura",
        signed_at_utc: "2026-07-05T12:00:00+00:00",
        message: "Signed by Eito Miyamura on 2026-07-05T12:00:00+00:00.",
      },
    },
    "pdf_signer.cancel": {
      structuredContent: { doc_id: DOC.doc_id, status: "open" },
    },
    ...overrides,
  };
  const app: McpAppLike & { calls: typeof calls } = {
    calls,
    callServerTool: vi.fn(async (args) => {
      calls.push(args);
      const value = responses[args.name];
      if (value instanceof Error) throw value;
      return value;
    }),
    openLink: vi.fn(async () => undefined),
    sendMessage: vi.fn(async () => undefined),
  };
  return app;
}

async function renderWithDocument(app: ReturnType<typeof makeApp>) {
  render(<Signer mcpApp={app} />);
  await act(async () => {
    app.ontoolresult?.({
      structuredContent: { doc_id: DOC.doc_id, status: "awaiting_user_signature" },
    });
  });
  await waitFor(() =>
    expect(screen.getByText("Awaiting your signature")).toBeInTheDocument()
  );
}

describe("Signer ceremony", () => {
  beforeEach(() => vi.clearAllMocks());

  it("waits for a tool result, then loads the document", async () => {
    const app = makeApp();
    render(<Signer mcpApp={app} />);
    expect(screen.getByText(/Waiting for a document/)).toBeInTheDocument();
    await act(async () => {
      app.ontoolresult?.({ structuredContent: { doc_id: DOC.doc_id } });
    });
    await waitFor(() => expect(screen.getByText("nda.pdf")).toBeInTheDocument());
    expect(app.calls[0]).toEqual({
      name: "pdf_signer.get_document",
      arguments: { doc_id: DOC.doc_id },
    });
  });

  it("keeps Sign disabled until name AND consent are provided", async () => {
    const app = makeApp();
    await renderWithDocument(app);
    const signBtn = screen.getByRole("button", { name: /Sign document/ });
    expect(signBtn).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/Sign as/), {
      target: { value: "Eito Miyamura" },
    });
    expect(signBtn).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox"));
    expect(signBtn).toBeEnabled();
    // Unticking consent disables it again.
    fireEvent.click(screen.getByRole("checkbox"));
    expect(signBtn).toBeDisabled();
  });

  it("signs with the typed name and shows the signed badge", async () => {
    const app = makeApp();
    await renderWithDocument(app);
    fireEvent.change(screen.getByLabelText(/Sign as/), {
      target: { value: "  Eito Miyamura  " },
    });
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: /Sign document/ }));
    await waitFor(() =>
      expect(screen.getByTestId("signed-badge")).toBeInTheDocument()
    );
    const signCall = app.calls.find((c) => c.name === "pdf_signer.sign");
    expect(signCall?.arguments).toEqual({
      doc_id: DOC.doc_id,
      ceremony_id: "c-1",
      typed_name: "Eito Miyamura",
      consent: true,
      signer_index: 0,
    });
    expect(screen.getByTestId("signed-badge").textContent).toContain(
      "Signed by Eito Miyamura"
    );
    // The ceremony inputs are gone once signed.
    expect(screen.queryByLabelText(/Sign as/)).not.toBeInTheDocument();
    // The model is nudged to continue via sendMessage (best-effort).
    expect(app.sendMessage).toHaveBeenCalled();
  });

  it("declined host confirmation keeps the ceremony open with a notice", async () => {
    const app = makeApp({
      "pdf_signer.sign": {
        structuredContent: {
          doc_id: DOC.doc_id,
          status: "declined",
          message: "Signing was not confirmed in the host dialog.",
        },
      },
    });
    await renderWithDocument(app);
    fireEvent.change(screen.getByLabelText(/Sign as/), {
      target: { value: "Eito Miyamura" },
    });
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: /Sign document/ }));
    await waitFor(() => expect(screen.getByRole("alert")).toBeInTheDocument());
    expect(screen.getByRole("alert").textContent).toContain("not confirmed");
    expect(
      screen.getByRole("button", { name: /Sign document/ })
    ).toBeInTheDocument();
    expect(app.sendMessage).not.toHaveBeenCalled();
  });

  it("sign errors surface as a banner and allow retry", async () => {
    const app = makeApp({
      "pdf_signer.sign": new Error("boom"),
    });
    await renderWithDocument(app);
    fireEvent.change(screen.getByLabelText(/Sign as/), {
      target: { value: "Eito Miyamura" },
    });
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: /Sign document/ }));
    await waitFor(() => expect(screen.getByRole("alert")).toBeInTheDocument());
    expect(screen.getByRole("alert").textContent).toContain("Signing failed");
    expect(screen.getByRole("button", { name: /Sign document/ })).toBeInTheDocument();
  });

  it("cancel calls pdf_signer.cancel and shows the cancelled state", async () => {
    const app = makeApp();
    await renderWithDocument(app);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.getByText("Signing cancelled")).toBeInTheDocument()
    );
    expect(app.calls.some((c) => c.name === "pdf_signer.cancel")).toBe(true);
    expect(
      screen.getByText(/can be edited again/)
    ).toBeInTheDocument();
  });

  it("an already-signed document shows the badge instead of the ceremony", async () => {
    const app = makeApp({
      "pdf_signer.get_document": {
        structuredContent: { ...DOC, status: "signed" },
      },
    });
    render(<Signer mcpApp={app} />);
    await act(async () => {
      app.ontoolresult?.({ structuredContent: { doc_id: DOC.doc_id } });
    });
    await waitFor(() =>
      expect(screen.getByTestId("signed-badge")).toBeInTheDocument()
    );
    expect(screen.queryByLabelText(/Sign as/)).not.toBeInTheDocument();
  });
});

const STEP = (index: number, role: "director" | "witness", status: string, extra = {}) => ({
  index,
  role,
  label: role === "director" ? "Director" : "Witness",
  status,
  stamp_page: 1,
  stamp_rect: role === "director" ? [74, 304, 274, 336] : [322, 296, 522, 336],
  ...extra,
});

const CERT_STEP0 = {
  ...DOC,
  filename: "cert.pdf",
  current_signer: 0,
  signers: [STEP(0, "director", "awaiting"), STEP(1, "witness", "pending")],
};
const CERT_STEP1 = {
  ...CERT_STEP0,
  current_signer: 1,
  signers: [
    STEP(0, "director", "signed", { signed_by: "Eito Miyamura" }),
    STEP(1, "witness", "awaiting", {
      witness_statement: "I confirm I was physically present when Eito Miyamura signed.",
    }),
  ],
};

describe("Director then witness ceremony", () => {
  beforeEach(() => vi.clearAllMocks());

  it("hands over to the witness, who must confirm presence and give an address", async () => {
    const docs = [CERT_STEP0, CERT_STEP1];
    const signs = [
      { doc_id: DOC.doc_id, status: "step_signed", signed_by: "Eito Miyamura",
        next_signer: 1, message: "Signed by Eito Miyamura. Next: Witness." },
      { doc_id: DOC.doc_id, status: "signed", signed_by: "Jane Witness",
        message: "Signed by Jane Witness." },
    ];
    const app = makeApp();
    app.callServerTool = vi.fn(async (args) => {
      app.calls.push(args);
      if (args.name === "pdf_signer.get_document") return { structuredContent: docs.shift() };
      return { structuredContent: signs.shift() };
    });
    render(<Signer mcpApp={app} />);
    await act(async () => {
      app.ontoolresult?.({ structuredContent: { doc_id: DOC.doc_id } });
    });
    await waitFor(() =>
      expect(screen.getByTestId("pending-badge")).toHaveTextContent("Signer 1 of 2: Director")
    );
    expect(screen.queryByLabelText("Witness address")).toBeNull();
    fireEvent.change(screen.getByLabelText(/Director: sign as/), {
      target: { value: "Eito Miyamura" },
    });
    fireEvent.click(screen.getByLabelText(/constitutes my electronic signature/));
    fireEvent.click(screen.getByRole("button", { name: "Sign as Director" }));

    await waitFor(() =>
      expect(screen.getByTestId("pending-badge")).toHaveTextContent("Signer 2 of 2: Witness")
    );
    expect(screen.getByTestId("handover")).toHaveTextContent("Next: Witness");
    // Inputs were cleared for the witness - the director's name must not carry over.
    expect(screen.getByLabelText(/Witness: sign as/)).toHaveValue("");
    fireEvent.change(screen.getByLabelText(/Witness: sign as/), {
      target: { value: "Jane Witness" },
    });
    fireEvent.click(screen.getByLabelText(/constitutes my electronic signature/));
    const signBtn = screen.getByRole("button", { name: "Sign document" });
    expect(signBtn).toBeDisabled(); // presence + address still missing
    // Each requirement on its own is not enough.
    const presence = screen.getByText(/physically present when Eito Miyamura signed/);
    fireEvent.click(presence);
    expect(signBtn).toBeDisabled(); // present, no address
    fireEvent.click(presence);
    fireEvent.change(screen.getByLabelText("Witness address"), {
      target: { value: "1 Example Street, London" },
    });
    expect(signBtn).toBeDisabled(); // address, not present
    fireEvent.click(presence);
    expect(signBtn).toBeEnabled();
    fireEvent.click(signBtn);
    await waitFor(() => expect(screen.getByTestId("signed-badge")).toBeInTheDocument());
    // The badge names both signers, not just the last one.
    expect(screen.getByTestId("signed-badge")).toHaveTextContent(
      "Signed by Eito Miyamura and Jane Witness"
    );

    const signCalls = app.calls.filter((c) => c.name === "pdf_signer.sign");
    expect(signCalls[0].arguments).toEqual({
      doc_id: DOC.doc_id, ceremony_id: "c-1", typed_name: "Eito Miyamura",
      consent: true, signer_index: 0,
    });
    expect(signCalls[1].arguments).toEqual({
      doc_id: DOC.doc_id, ceremony_id: "c-1", typed_name: "Jane Witness",
      consent: true, signer_index: 1,
      witness: { address: "1 Example Street, London", present: true },
    });
  });

  it("outlines the current signer and dims later ones", () => {
    const hs = highlightsFor(CERT_STEP0 as SignerDocument, 1);
    expect(hs.map((h) => [h.label, h.active])).toEqual([
      ["Sign here (Director)", true],
      ["Witness signs later", false],
    ]);
    expect(highlightsFor(CERT_STEP1 as SignerDocument, 1)).toHaveLength(1);
    expect(highlightsFor(DOC as SignerDocument, 1)[0].label).toBe("Sign here");
  });

  it("a refused cancel that reloads onto the next signer clears the inputs", async () => {
    // Another view signed step 0 meanwhile: this view's cancel is refused and
    // the reload lands on step 1, which must not inherit step 0's name/consent.
    const docs = [CERT_STEP0, CERT_STEP1];
    const app = makeApp();
    app.callServerTool = vi.fn(async (args) => {
      app.calls.push(args);
      if (args.name === "pdf_signer.get_document") return { structuredContent: docs.shift() };
      return { structuredContent: { status: "awaiting_user_signature" } };
    });
    render(<Signer mcpApp={app} />);
    await act(async () => {
      app.ontoolresult?.({ structuredContent: { doc_id: DOC.doc_id } });
    });
    await waitFor(() =>
      expect(screen.getByTestId("pending-badge")).toHaveTextContent("Signer 1 of 2")
    );
    fireEvent.change(screen.getByLabelText(/Director: sign as/), {
      target: { value: "Eito Miyamura" },
    });
    fireEvent.click(screen.getByLabelText(/constitutes my electronic signature/));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.getByTestId("pending-badge")).toHaveTextContent("Signer 2 of 2")
    );
    expect(screen.getByLabelText(/Witness: sign as/)).toHaveValue("");
    expect(screen.getByLabelText(/constitutes my electronic signature/)).not.toBeChecked();
  });

  it("a sign refused because another view moved on reloads the current step", async () => {
    const docs = [CERT_STEP0, CERT_STEP1];
    const app = makeApp();
    app.callServerTool = vi.fn(async (args) => {
      app.calls.push(args);
      if (args.name === "pdf_signer.get_document") return { structuredContent: docs.shift() };
      throw new Error("Signer 1 is not the current signer");
    });
    render(<Signer mcpApp={app} />);
    await act(async () => {
      app.ontoolresult?.({ structuredContent: { doc_id: DOC.doc_id } });
    });
    await waitFor(() =>
      expect(screen.getByTestId("pending-badge")).toHaveTextContent("Signer 1 of 2")
    );
    fireEvent.change(screen.getByLabelText(/Director: sign as/), {
      target: { value: "Eito Miyamura" },
    });
    fireEvent.click(screen.getByLabelText(/constitutes my electronic signature/));
    fireEvent.click(screen.getByRole("button", { name: "Sign as Director" }));
    await waitFor(() =>
      expect(screen.getByTestId("pending-badge")).toHaveTextContent("Signer 2 of 2")
    );
    expect(screen.getByText(/Signing failed/)).toBeInTheDocument();
    expect(screen.getByLabelText(/Witness: sign as/)).toHaveValue("");
  });

  it.each([
    ["sign", /Signing failed/],
    ["cancel", /Could not cancel/],
  ] as const)("a refused %s whose reload was superseded leaves the newer view alone", async (action, banner) => {
    // The refused action's reload (load 2) hangs; a hand-off's load 3 wins.
    let releaseLoad2: () => void = () => {};
    const load2 = new Promise<void>((resolve) => (releaseLoad2 = resolve));
    let loads = 0;
    const app = makeApp();
    app.callServerTool = vi.fn(async (args) => {
      app.calls.push(args);
      if (args.name !== "pdf_signer.get_document") throw new Error("ceremony moved on");
      loads += 1;
      if (loads === 2) {
        await load2;
        return { structuredContent: CERT_STEP0 };
      }
      return { structuredContent: loads === 1 ? CERT_STEP0 : CERT_STEP1 };
    });
    render(<Signer mcpApp={app} />);
    await act(async () => {
      app.ontoolresult?.({ structuredContent: { doc_id: DOC.doc_id } });
    });
    await waitFor(() =>
      expect(screen.getByTestId("pending-badge")).toHaveTextContent("Signer 1 of 2")
    );
    if (action === "sign") {
      fireEvent.change(screen.getByLabelText(/Director: sign as/), {
        target: { value: "Eito Miyamura" },
      });
      fireEvent.click(screen.getByLabelText(/constitutes my electronic signature/));
      fireEvent.click(screen.getByRole("button", { name: "Sign as Director" }));
    } else {
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    }
    await waitFor(() => expect(loads).toBe(2));
    await act(async () => {
      app.ontoolresult?.({ structuredContent: { doc_id: DOC.doc_id } });
    });
    await waitFor(() =>
      expect(screen.getByTestId("pending-badge")).toHaveTextContent("Signer 2 of 2")
    );
    await act(() => (releaseLoad2(), load2));
    expect(screen.queryByText(banner)).toBeNull();
    expect(screen.getByTestId("pending-badge")).toHaveTextContent("Signer 2 of 2");
  });

  it("a refused sign whose reload also fails offers Reload instead of a stale view", async () => {
    // First load works; the reload after the refusal fails; Reload works.
    const loads: (typeof CERT_STEP0 | Error)[] = [
      CERT_STEP0,
      new Error("network down"),
      CERT_STEP1,
    ];
    const app = makeApp();
    app.callServerTool = vi.fn(async (args) => {
      app.calls.push(args);
      if (args.name !== "pdf_signer.get_document") throw new Error("ceremony moved on");
      const next = loads.shift();
      if (next instanceof Error) throw next;
      return { structuredContent: next };
    });
    render(<Signer mcpApp={app} />);
    await act(async () => {
      app.ontoolresult?.({ structuredContent: { doc_id: DOC.doc_id } });
    });
    await waitFor(() =>
      expect(screen.getByTestId("pending-badge")).toHaveTextContent("Signer 1 of 2")
    );
    fireEvent.change(screen.getByLabelText(/Director: sign as/), {
      target: { value: "Eito Miyamura" },
    });
    fireEvent.click(screen.getByLabelText(/constitutes my electronic signature/));
    fireEvent.click(screen.getByRole("button", { name: "Sign as Director" }));
    await waitFor(() =>
      expect(screen.getByText(/could not be reloaded/)).toBeInTheDocument()
    );
    // No stale signing form left behind the error.
    expect(screen.queryByRole("button", { name: "Sign as Director" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    await waitFor(() =>
      expect(screen.getByTestId("pending-badge")).toHaveTextContent("Signer 2 of 2")
    );
    expect(screen.getByLabelText(/Witness: sign as/)).toHaveValue("");
  });

  it("cancel after a signature asks in-app, then discards", async () => {
    const confirmSpy = vi.spyOn(window, "confirm");
    const app = makeApp({ "pdf_signer.get_document": { structuredContent: CERT_STEP1 } });
    render(<Signer mcpApp={app} />);
    await act(async () => {
      app.ontoolresult?.({ structuredContent: { doc_id: DOC.doc_id } });
    });
    await waitFor(() =>
      expect(screen.getByTestId("pending-badge")).toHaveTextContent("Signer 2 of 2")
    );
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    // First click only asks: nothing sent, and no browser modal (sandboxed
    // iframes without allow-modals make confirm() a silent "no").
    expect(app.calls.some((c) => c.name === "pdf_signer.cancel")).toBe(false);
    expect(confirmSpy).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent("1 signature already given");

    fireEvent.click(screen.getByRole("button", { name: "Keep signing" }));
    expect(screen.queryByRole("alert")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Discard and cancel" }));
    await waitFor(() =>
      expect(screen.getByText(/signatures given here were discarded/)).toBeInTheDocument()
    );
    const cancels = app.calls.filter((c) => c.name === "pdf_signer.cancel");
    expect(cancels).toHaveLength(1);
    // The server refuses the cancel if more signatures exist than were shown.
    expect(cancels[0].arguments.signed_count).toBe(1);
    expect(cancels[0].arguments.ceremony_id).toBe("c-1");
  });
});
