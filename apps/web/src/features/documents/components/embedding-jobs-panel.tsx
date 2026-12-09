"use client";

import { useEffect, useState } from "react";
import type { components } from "@medv/api-client";
import { Alert, AlertDescription, Button, Card, CardContent, CardDescription, CardHeader, CardTitle } from "@medv/ui";

import { EmbeddingProgressView, type EmbeddingJob } from "./embedding-progress";

type JobsPage = components["schemas"]["DocumentEmbeddingJobsResponse"];
type Action = "continue" | "cancel";
const PAGE_SIZE = 20;
const JOB_POLL_MS = 5000;

export function EmbeddingJobsPanel({ onJobChange }: { onJobChange: (job: EmbeddingJob) => void }) {
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<JobsPage | null>(null);
  const [busy, setBusy] = useState<{ id: string; action: Action } | null>(null);
  const [loadError, setLoadError] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  useEffect(() => {
    if (busy) return;
    const controller = new AbortController();
    let timer: number | undefined;

    async function refresh() {
      try {
        const response = await fetch(`/api/v1/documents/embedding-jobs?offset=${offset}&limit=${PAGE_SIZE}`, {
          cache: "no-store",
          signal: controller.signal,
        });
        if (!response.ok) throw new Error("Could not load jobs");
        const next = await response.json() as JobsPage;
        if (!Array.isArray(next.items)) throw new Error("Invalid jobs response");
        if (controller.signal.aborted) return;
        setLoadError(false);
        if (offset > 0 && next.items.length === 0) {
          setOffset(Math.max(0, offset - PAGE_SIZE));
          return;
        }
        setPage(next);
      } catch {
        if (!controller.signal.aborted) setLoadError(true);
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(() => void refresh(), JOB_POLL_MS);
      }
    }

    void refresh();
    return () => {
      controller.abort();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [offset, busy]);

  async function updateJob(job: EmbeddingJob, action: Action) {
    if (busy) return;
    setBusy({ id: job.document_id, action });
    setActionError(null);
    try {
      const response = await fetch(`/api/v1/documents/${encodeURIComponent(job.document_id)}/embeddings/${action}`, {
        method: "POST",
      });
      if (!response.ok) throw new Error(`Could not ${action} embeddings. Please try again.`);
      const updated = await response.json() as EmbeddingJob;
      setPage((current) => current && {
        ...current,
        items: current.items.map((item) => item.document_id === updated.document_id ? updated : item),
      });
      onJobChange(updated);
    } catch {
      setActionError(`Could not ${action} embeddings. Please try again.`);
    } finally {
      setBusy(null);
    }
  }

  function changePage(nextOffset: number) {
    setPage(null);
    setOffset(nextOffset);
  }

  return (
    <Card className="border-border shadow-xs xl:col-span-2">
      <CardHeader className="border-b bg-muted/30 pb-4">
        <CardTitle className="text-xl font-bold tracking-tight">Embedding jobs</CardTitle>
        <CardDescription className="text-xs">
          Identical PDFs share a job. Continue embeds missing chunks; Cancel stops the shared job and keeps saved vectors.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 p-5 sm:p-6">
        {(loadError || actionError) && (
          <Alert variant="destructive">
            <AlertDescription>
              {actionError ?? "Could not check embedding jobs. The list will retry automatically."}
            </AlertDescription>
          </Alert>
        )}
        {page === null && !loadError && <p className="text-sm text-muted-foreground">Checking embedding jobs…</p>}
        {page?.items.length === 0 && !loadError && <p className="text-sm text-muted-foreground">No unfinished embedding jobs.</p>}
        {page?.items.map((job) => (
          <div key={job.document_id} className="flex flex-wrap items-center gap-4 rounded-lg border p-3">
            <div className="min-w-48 flex-1 space-y-2">
              <p className="break-all text-sm font-medium">{job.filename}</p>
              <EmbeddingProgressView progress={job.embedding} label={`Embedding progress for ${job.filename}`} />
            </div>
            <div className="flex flex-wrap gap-2">
              {job.embedding.can_continue && (
                <Button type="button" variant="outline" size="sm" disabled={busy !== null}
                  aria-label={`Continue embeddings for ${job.filename}`} onClick={() => void updateJob(job, "continue")}>
                  {busy?.id === job.document_id && busy.action === "continue" ? "Continuing…" : "Continue"}
                </Button>
              )}
              {job.embedding.can_cancel && (
                <Button type="button" variant="outline" size="sm" disabled={busy !== null}
                  aria-label={`Cancel embeddings for ${job.filename}`} onClick={() => void updateJob(job, "cancel")}>
                  {busy?.id === job.document_id && busy.action === "cancel" ? "Cancelling…" : "Cancel"}
                </Button>
              )}
            </div>
          </div>
        ))}
        {(offset > 0 || page?.has_more) && (
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" size="sm" disabled={offset === 0 || busy !== null}
              onClick={() => changePage(Math.max(0, offset - PAGE_SIZE))}>Previous jobs</Button>
            <Button type="button" variant="outline" size="sm" disabled={!page?.has_more || busy !== null}
              onClick={() => changePage(offset + PAGE_SIZE)}>Next jobs</Button>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
