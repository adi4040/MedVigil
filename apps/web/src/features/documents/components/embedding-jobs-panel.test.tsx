import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { DocumentUploadWorkspace } from "./document-upload-workspace";
import type { EmbeddingJob } from "./embedding-progress";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("recovers an interrupted job without uploading again and preserves progress on cancel", async () => {
  const job: EmbeddingJob = {
    document_id: "doc-123",
    filename: "interrupted.pdf",
    embedding: {
      status: "interrupted",
      embedded_chunks: 2,
      total_chunks: 5,
      progress_pct: 40,
      error_message: "The embedding worker stopped responding. Select Continue to resume.",
      can_continue: true,
      can_cancel: true,
    },
  };
  const requests: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const url = String(input);
    if (options?.method === "POST") {
      requests.push(url);
      const running = url.endsWith("/continue");
      job.embedding = {
        ...job.embedding,
        status: running ? "processing" : "cancelled",
        error_message: null,
        can_continue: !running,
        can_cancel: running,
      };
      return Response.json(job);
    }
    return Response.json({ items: [job], has_more: false });
  }));

  render(<DocumentUploadWorkspace />);
  expect(await screen.findByText(/worker stopped responding/i)).toBeInTheDocument();
  expect(screen.getByText(/no pdf uploaded yet/i)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: /continue embeddings for interrupted.pdf/i }));
  expect(await screen.findByText("Generating embeddings")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: /cancel embeddings for interrupted.pdf/i }));
  expect(await screen.findByText("Cancelled")).toBeInTheDocument();
  expect(screen.getByText("2 of 5 chunks embedded")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /continue embeddings for interrupted.pdf/i })).toBeEnabled();
  expect(requests).toEqual([
    "/api/v1/documents/doc-123/embeddings/continue",
    "/api/v1/documents/doc-123/embeddings/cancel",
  ]);
});
