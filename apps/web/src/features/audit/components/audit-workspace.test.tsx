import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AuditWorkspace } from "./audit-workspace";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("AuditWorkspace", () => {
  it("renders the synthetic case without placing report HTML into the document", () => {
    render(<AuditWorkspace />);

    expect(screen.getByRole("heading", { name: /test the record/i })).toBeInTheDocument();
    expect((screen.getByLabelText("Clinical note") as HTMLTextAreaElement).value).toContain(
      "lower-back pain for eight weeks",
    );
    expect(screen.getByRole("button", { name: /start clinical audit/i })).toBeEnabled();
    expect(screen.getByText(/evidence before inference/i)).toBeInTheDocument();
  });

  it("switches to Stage 2 Renal Safety Auditor from the sidebar", () => {
    render(<AuditWorkspace />);

    const stage2Button = screen.getByRole("button", { name: /renal safety auditor/i });
    fireEvent.click(stage2Button);

    expect(screen.getByRole("heading", { name: /verify renal dosing safety/i })).toBeInTheDocument();
    expect(screen.getByLabelText("Discharge JSON")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /run renal safety audit/i })).toBeEnabled();
    expect(screen.getByText(/renal audit report/i)).toBeInTheDocument();
  });

  it("collapses and expands the desktop sidebar as a vertical icon rail", () => {
    render(<AuditWorkspace />);

    const collapseBtn = screen.getByRole("button", { name: /collapse sidebar/i });
    fireEvent.click(collapseBtn);

    const sidebar = screen.getByRole("complementary", { name: /primary sidebar/i });
    expect(sidebar.className).toContain("lg:w-16");

    const expandBtn = screen.getByRole("button", { name: /expand sidebar/i });
    fireEvent.click(expandBtn);
    expect(sidebar.className).toContain("lg:w-72");
  });

  it("switches to Document Upload from the sidebar and validates PDF selection", () => {
    render(<AuditWorkspace />);

    const docsButton = screen.getByRole("button", { name: /document upload/i });
    fireEvent.click(docsButton);

    expect(screen.getByRole("heading", { name: /upload clinical pdf/i })).toBeInTheDocument();
    const submitBtn = screen.getByRole("button", { name: /upload pdf to supabase s3/i });
    expect(submitBtn).toBeDisabled();

    const fileInput = screen.getByLabelText(/pdf document/i) as HTMLInputElement;
    const txtFile = new File(["hello"], "notes.txt", { type: "text/plain" });
    fireEvent.change(fileInput, { target: { files: [txtFile] } });
    expect(screen.getByText(/only \.pdf files are supported/i)).toBeInTheDocument();
    expect(submitBtn).toBeDisabled();

    const pdfFile = new File(["%PDF-1.4"], "discharge.pdf", { type: "application/pdf" });
    fireEvent.change(fileInput, { target: { files: [pdfFile] } });
    expect(submitBtn).toBeEnabled();
  });

  it("slows polling for long uploads and reports embedding failures after parsing completes", async () => {
    vi.useFakeTimers();
    let phase: "parsing" | "embedding" | "failed" = "parsing";

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/embedding-jobs?")) {
        return Response.json({ items: [], has_more: false });
      }
      if (url.endsWith("/upload")) {
        return new Response(
          JSON.stringify({
            document_id: "doc-123",
            patient_id: null,
            filename: "discharge.pdf",
            content_type: "application/pdf",
            size_bytes: 120,
            sha256: "abc",
            reused_content: true,
            celery_task_id: "task-123",
            ingestion_status: "queued",
            uploaded_at: "2026-12-07T12:00:00Z",
          }),
          { status: 201, headers: { "Content-Type": "application/json" } },
        );
      }

      if (phase === "parsing") {
        return new Response(
          JSON.stringify({
            document_id: "doc-123",
            ingestion_status: "processing",
            ingestion_stage: "parsing",
            progress_pct: 50,
            celery_task_id: "task-123",
            page_count: null,
            chunk_count: null,
            error_message: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }

      return new Response(
        JSON.stringify({
          document_id: "doc-123",
          ingestion_status: "ready",
          ingestion_stage: "ready",
          progress_pct: 100,
          celery_task_id: "task-123",
          page_count: 2,
          chunk_count: 5,
          error_message: null,
          embedding: {
            status: phase === "failed" ? "failed" : "processing",
            embedded_chunks: 2,
            total_chunks: 5,
            progress_pct: 40,
            error_message: phase === "failed" ? "Gemini returned an invalid embedding vector." : null,
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<AuditWorkspace />);
    fireEvent.click(screen.getByRole("button", { name: /document upload/i }));

    const fileInput = screen.getByLabelText(/pdf document/i) as HTMLInputElement;
    const pdfFile = new File(["%PDF-1.4"], "discharge.pdf", { type: "application/pdf" });
    fireEvent.change(fileInput, { target: { files: [pdfFile] } });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /upload pdf to supabase s3/i }));
    });

    expect(screen.getByTestId("pdf-upload-receipt")).toBeInTheDocument();
    expect(screen.getByText("Existing PDF reused")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /download pdf/i })).toHaveAttribute("href", "/api/v1/documents/doc-123/download");

    // Advance past the point where status polling slows down.
    for (let i = 0; i < 31; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
    }

    expect(screen.getByRole("progressbar", { name: /docling ingestion progress/i })).toBeInTheDocument();
    expect(screen.getByText(/parsing pdf layout & tables with docling/i)).toBeInTheDocument();
    expect(screen.getByText(/checking for updates less often/i)).toBeInTheDocument();
    const countStatusCalls = () => fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/doc-123")).length;
    const slowPollCalls = countStatusCalls();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(4_000);
    });
    expect(countStatusCalls()).toBe(slowPollCalls);
    phase = "embedding";
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /check status/i }));
    });
    expect(screen.getByText(/chunks: 5/i)).toBeInTheDocument();
    expect(screen.getByText(/2 of 5 chunks embedded/i)).toBeInTheDocument();

    phase = "failed";
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(screen.getByText(/invalid embedding vector/i)).toBeInTheDocument();
    expect(screen.getByText(/2 of 5 chunks embedded/i)).toBeInTheDocument();
  });

  it("switches to Ask MedVigil from the sidebar and renders similar chunks in the right pane", async () => {
    const fetchMock = vi.fn(async () =>
      new Response(
        JSON.stringify({
          query: "gabapentin hemodialysis dosing",
          model: "gemini-embedding-2",
          dimensions: 1536,
          chunks: [
            {
              chunk_id: "chunk-1",
              document_id: "doc-1",
              document_name: "neurontin_label.pdf",
              document_title: "NEURONTIN (gabapentin)",
              section_heading: "2.3 Dosage in Renal Impairment",
              page_number: 5,
              chunk_index: 12,
              similarity: 0.9412,
              content: "Patients on hemodialysis should receive supplemental post-dialysis doses.",
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    render(<AuditWorkspace />);

    fireEvent.click(screen.getByRole("button", { name: /ask medvigil/i }));

    expect(screen.getByRole("heading", { name: /ask medvigil/i })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /top cosine similarity results/i })).toBeInTheDocument();

    const textbox = screen.getByLabelText(/question/i);
    fireEvent.change(textbox, { target: { value: "gabapentin hemodialysis dosing" } });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^send$/i }));
    });

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/ask/search",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ query: "gabapentin hemodialysis dosing", top_k: 5 }),
      }),
    );

    expect(screen.getByText("neurontin_label.pdf")).toBeInTheDocument();
    expect(screen.getByText(/2\.3 Dosage in Renal Impairment/i)).toBeInTheDocument();
    expect(screen.getByText(/sim 0\.9412/i)).toBeInTheDocument();
    expect(screen.getByText(/supplemental post-dialysis doses/i)).toBeInTheDocument();
  });
});
