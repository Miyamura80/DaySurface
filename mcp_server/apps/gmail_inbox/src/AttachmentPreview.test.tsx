import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { getDocument } from "pdfjs-dist";
import { afterEach, expect, it, vi } from "vitest";
import { PdfViewer } from "./AttachmentPreview";

vi.mock("pdfjs-dist", () => ({
  GlobalWorkerOptions: {},
  getDocument: vi.fn(),
}));

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("keeps navigation available after a page fails to load", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(new Uint8Array())));
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({} as CanvasRenderingContext2D);
  const renderPage = vi.fn(() => ({ promise: Promise.resolve(), cancel: vi.fn() }));
  const getPage = vi.fn(async (page: number) => {
    if (page === 2) throw new Error("Unreadable page");
    return { getViewport: () => ({ width: 600, height: 800 }), render: renderPage };
  });
  vi.mocked(getDocument).mockReturnValue({
    promise: Promise.resolve({ numPages: 2, getPage }),
    destroy: vi.fn(async () => {}),
  } as unknown as ReturnType<typeof getDocument>);

  render(<PdfViewer url="blob:attachment" />);
  const nextPage = await screen.findByTitle("Next page");
  await waitFor(() => expect(renderPage).toHaveBeenCalledTimes(1));
  fireEvent.click(nextPage);
  expect(await screen.findByRole("alert")).toHaveTextContent("Failed to render this page");

  fireEvent.click(screen.getByTitle("Previous page"));
  await waitFor(() => expect(renderPage).toHaveBeenCalledTimes(2));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(getPage.mock.calls).toEqual([[1], [2], [1]]);
});
