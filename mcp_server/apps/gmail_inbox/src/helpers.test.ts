import { describe, expect, it, vi } from "vitest";
import {
  bufferToolResults,
  curationToThreads,
  errMsg,
  splitHtmlAtQuote,
  splitTextAtQuote,
} from "./helpers";

describe("bufferToolResults", () => {
  it("replays a result delivered before the handler is installed", () => {
    const app: { ontoolresult?: (raw: unknown) => void } = {};
    const buffer = bufferToolResults(app);

    // Host delivers before the component mounts.
    app.ontoolresult?.({ id: "early" });

    const handler = vi.fn();
    buffer.drainInto(handler);

    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler).toHaveBeenCalledWith({ id: "early" });
  });

  it("replays multiple pre-mount results oldest-first, then delivers live", () => {
    const app: { ontoolresult?: (raw: unknown) => void } = {};
    const buffer = bufferToolResults(app);
    app.ontoolresult?.({ n: 1 });
    app.ontoolresult?.({ n: 2 });

    const seen: unknown[] = [];
    buffer.drainInto((raw) => seen.push(raw));
    // After draining, the live handler is installed and receives new results.
    app.ontoolresult?.({ n: 3 });

    expect(seen).toEqual([{ n: 1 }, { n: 2 }, { n: 3 }]);
  });

  it("no-ops cleanly when nothing was buffered", () => {
    const app: { ontoolresult?: (raw: unknown) => void } = {};
    const buffer = bufferToolResults(app);
    const handler = vi.fn();
    buffer.drainInto(handler);
    expect(handler).not.toHaveBeenCalled();
    app.ontoolresult?.({ id: "later" });
    expect(handler).toHaveBeenCalledWith({ id: "later" });
  });
});

describe("errMsg", () => {
  const cloudflare502 =
    'MCP error -32603: Error POSTing to endpoint: {"type":"https://developers.cloudflare.com/x","title":"Error 502: Bad gateway","status":502,"detail":"The origin web server returned an invalid or incomplete response."}';

  it("keeps only the title of a host's Cloudflare error body", () => {
    expect(errMsg(new Error(cloudflare502))).toBe("Error 502: Bad gateway");
  });

  it("finds the body even with text after it", () => {
    expect(errMsg(new Error(`${cloudflare502} (retry later)`))).toBe("Error 502: Bad gateway");
  });

  it("falls back to the status when the body has no title", () => {
    expect(errMsg(new Error('Error POSTing to endpoint: {"status":504}'))).toBe("HTTP 504");
  });

  it("cuts an unparseable body short", () => {
    const text = errMsg(new Error(`Error POSTing to endpoint: {${"x".repeat(300)}}`));
    expect(text).toHaveLength(120);
    expect(text.endsWith("...")).toBe(true);
  });

  it("passes ordinary messages through, however long", () => {
    const long = "This draft is no longer in Gmail. ".repeat(6);
    expect(errMsg(new Error(long))).toBe(long);
    expect(errMsg("request timed out")).toBe("request timed out");
  });
});

describe("curationToThreads", () => {
  const rec = { thread_id: "t1", bucket: "needs_reply", summary: "Olga offered 9 Dec", suggested_action: "reply" };

  it("shows the bucket and suggested action for a fresh verdict", () => {
    const [t] = curationToThreads([{ ...rec, ledger_status: "curated" }]);
    expect(t.labels?.map((l) => l.name)).toEqual(["Needs reply"]);
    expect(t.from).toBe("Suggested: reply");
  });

  it("replaces Needs reply with Replied once the user has answered", () => {
    const [t] = curationToThreads([{ ...rec, ledger_status: "replied" }]);
    expect(t.labels?.map((l) => l.name)).toEqual(["Replied"]);
    expect(t.from).toBeUndefined();
    expect(t.subject).toBe("Olga offered 9 Dec");
  });

  it("keeps a non-reply suggestion once replied", () => {
    const [t] = curationToThreads([{ ...rec, suggested_action: "archive", ledger_status: "replied" }]);
    expect(t.labels?.map((l) => l.name)).toEqual(["Replied"]);
    expect(t.from).toBe("Suggested: archive");
  });
});

describe("splitHtmlAtQuote", () => {
  const reply = '<div dir="ltr">Next Friday works best for me.<br>Kind regards,<br>Eito</div><br>';

  it("folds Gmail's multi-class quote container", () => {
    const quote =
      '<div class="gmail_quote gmail_quote_container"><div dir="ltr" class="gmail_attr">On Sun, 29 Nov 2026 at 22:18, Olga &lt;<a href="mailto:o@x.com">o@x.com</a>&gt; wrote:<br></div><blockquote class="gmail_quote">Dear Eito</blockquote></div>';
    const { main, quoted } = splitHtmlAtQuote(reply + quote);
    expect(main).toBe(reply);
    expect(quoted).toBe(quote);
  });

  it("folds Apple Mail cite blockquotes", () => {
    const { quoted } = splitHtmlAtQuote(reply + '<blockquote type="cite">old</blockquote>');
    expect(quoted).toBe('<blockquote type="cite">old</blockquote>');
  });

  it("folds an attribution whose address is a link", () => {
    const quote = '<br>On Sun, 29 Nov 2026 at 22:18, Olga Kuznetsova &lt;<a href="mailto:olga@example.com">olga@example.com</a>&gt; wrote:<br>Dear Eito';
    expect(splitHtmlAtQuote(reply + quote).quoted).toBe(quote);
  });

  it("folds Yahoo's id container and an attribution followed by &nbsp;", () => {
    const yahoo = '<div id="yahoo_quoted_8459713458" class="ydp1yahoo_quoted">old</div>';
    expect(splitHtmlAtQuote(reply + yahoo).quoted).toBe(yahoo);
    const nbsp = "<br>On Sun, 29 Nov 2026 at 22:18, Olga wrote:&nbsp;<br>Dear Eito";
    expect(splitHtmlAtQuote(reply + nbsp).quoted).toBe(nbsp);
  });

  it("does not treat a class that merely contains gmail_quote as the quote", () => {
    expect(splitHtmlAtQuote(reply + '<div class="foo-gmail_quote">kept</div>').quoted).toBeNull();
    expect(splitHtmlAtQuote(reply + '<div data-class="gmail_quote">kept</div>').quoted).toBeNull();
    expect(splitHtmlAtQuote(reply + '<div data-id="divRplyFwdMsg">kept</div>').quoted).toBeNull();
  });

  it("keeps an undated 'On ... wrote:' paragraph in the message", () => {
    const html = reply + "<p>On reflection, as Bob wrote: the plan holds.</p>";
    expect(splitHtmlAtQuote(html).quoted).toBeNull();
  });

  it("leaves a message without history whole", () => {
    expect(splitHtmlAtQuote(reply)).toEqual({ main: reply, quoted: null });
  });
});

describe("splitTextAtQuote", () => {
  it("folds an attribution that Gmail wrapped onto two lines", () => {
    const text = [
      "Next Friday works best for me.",
      "",
      "Kind regards,",
      "Eito",
      "",
      "On Sun, 29 Nov 2026 at 22:18, Olga Kuznetsova <olga@example.com>",
      "wrote:",
      "> Dear Joseph and Eito,",
    ].join("\n");
    const { main, quoted } = splitTextAtQuote(text);
    expect(main).toBe("Next Friday works best for me.\n\nKind regards,\nEito\n");
    expect(quoted).toBe(
      "On Sun, 29 Nov 2026 at 22:18, Olga Kuznetsova <olga@example.com>\nwrote:\n> Dear Joseph and Eito,",
    );
  });

  it("folds a wrapped attribution in a CRLF body", () => {
    const text = "Thanks!\r\n\r\nOn Sun, 29 Nov 2026 at 22:18, Olga Kuznetsova <olga@example.com>\r\nwrote:\r\n> Dear Eito,";
    expect(splitTextAtQuote(text).main).toBe("Thanks!\r\n\r");
  });

  it("does not fold prose that ends a line with wrote:", () => {
    const text = "Hi,\nOn reflection, the report Bob wrote:\nit needs work.";
    expect(splitTextAtQuote(text).quoted).toBeNull();
  });

  it("does not fold a sentence that merely starts with On", () => {
    const text = "Hi,\nOn Friday I am free all afternoon.\nThanks";
    expect(splitTextAtQuote(text).quoted).toBeNull();
  });
});
