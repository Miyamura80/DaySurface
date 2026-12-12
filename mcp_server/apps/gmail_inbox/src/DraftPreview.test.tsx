import { act, fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { Inbox } from "./Inbox";

it("shows only the latest saved attachment and releases its blob on close", async () => {
  const createObjectURL = vi.fn(() => "blob:preview");
  const revokeObjectURL = vi.fn();
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = createObjectURL;
    static revokeObjectURL = revokeObjectURL;
  });
  let resolveFirst!: (data: unknown) => void;
  let resolveSecond!: (data: unknown) => void;
  const first = new Promise<unknown>((resolve) => { resolveFirst = resolve; });
  const second = new Promise<unknown>((resolve) => { resolveSecond = resolve; });
  const app = {
    ontoolresult: undefined as ((raw: unknown) => void) | undefined,
    openLink: vi.fn(async () => ({})),
    callServerTool: vi.fn(async ({ arguments: args }: { arguments: Record<string, unknown> }) =>
      args.attachment_id === "first" ? first : second,
    ),
  };
  try {
    const { unmount } = render(<Inbox mcpApp={app} />);
    const attachment = (id: string) => ({
      attachment_id: id, filename: id + ".png", mime_type: "image/png", message_id: "msg",
    });
    act(() => app.ontoolresult?.({ structuredContent: {
      draft_id: "draft", body: "Draft body", attachments: [attachment("first"), attachment("second")],
    } }));
    fireEvent.click(screen.getByText("first.png"));
    fireEvent.click(screen.getByText("second.png"));
    expect(screen.getByText("Loading preview…")).toBeInTheDocument();
    const payload = { structuredContent: { data_base64: "AAAA" } };
    await act(async () => resolveSecond(payload));
    expect(screen.getByRole("img", { name: "second.png" })).toHaveAttribute("src", "blob:preview");
    expect(screen.queryByText("Loading preview…")).toBeNull();

    await act(async () => resolveFirst(payload));
    expect(screen.queryByRole("img", { name: "first.png" })).toBeNull();
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Close preview" }));
    expect(revokeObjectURL).toHaveBeenCalledExactlyOnceWith("blob:preview");
    unmount();
    expect(revokeObjectURL).toHaveBeenCalledTimes(1);
  } finally {
    vi.unstubAllGlobals();
  }
});
