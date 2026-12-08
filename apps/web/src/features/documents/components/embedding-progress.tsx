import type { components } from "@medv/api-client";
import { Badge, Progress } from "@medv/ui";

export type EmbeddingProgress = components["schemas"]["DocumentEmbeddingProgress"];
export type EmbeddingJob = components["schemas"]["DocumentEmbeddingJob"];

const statusLabels: Record<EmbeddingProgress["status"], string> = {
  pending: "Pending",
  queued: "Queued",
  processing: "Generating embeddings",
  retrying: "Retrying Gemini requests",
  interrupted: "Interrupted",
  ready: "Embeddings complete",
  failed: "Embedding failed",
  skipped: "Skipped",
  cancelled: "Cancelled",
};

export function isEmbeddingActive(progress: EmbeddingProgress | undefined) {
  return progress !== undefined && ["queued", "processing", "retrying"].includes(progress.status);
}

export function EmbeddingProgressView({
  progress,
  label = "Embedding progress",
}: {
  progress: EmbeddingProgress;
  label?: string;
}) {
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
        <Badge variant={progress.status === "failed" ? "destructive" : "outline"}>
          {statusLabels[progress.status]}
        </Badge>
        <span className="text-muted-foreground" role="status">
          {progress.embedded_chunks} of {progress.total_chunks} chunks embedded
        </span>
      </div>
      <Progress value={progress.progress_pct} aria-label={label} className="h-2" />
      {progress.error_message && (
        <p className={progress.status === "failed" ? "text-xs text-destructive" : "text-xs text-muted-foreground"}>
          {progress.error_message}
        </p>
      )}
    </div>
  );
}
