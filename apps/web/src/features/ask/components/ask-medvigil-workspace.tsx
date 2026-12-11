"use client";

import { useState, type FormEvent } from "react";

import {
  Alert,
  AlertDescription,
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  Label,
  Textarea,
} from "@medv/ui";
import {
  AlertCircle,
  BookOpen,
  FileText,
  Layers,
  MessageSquareText,
  Send,
  Sparkles,
} from "lucide-react";

interface MatchedChunk {
  chunk_id: string;
  document_id: string | null;
  document_name: string;
  document_title: string | null;
  section_heading: string | null;
  page_number: number | null;
  chunk_index: number;
  similarity: number;
  content: string;
}

interface AskSearchResponse {
  query: string;
  model: string;
  dimensions: number;
  chunks: MatchedChunk[];
}

const SAMPLE_QUERY =
  "What is the recommended gabapentin dosage for a patient on hemodialysis or with CrCl below 15 mL/min?";

export function AskMedVigilWorkspace() {
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [response, setResponse] = useState<AskSearchResponse | null>(null);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = query.trim();
    if (!trimmed) {
      setError("Please enter a question to search ingested documents.");
      return;
    }

    setError(null);
    setLoading(true);

    try {
      const res = await fetch("/api/v1/ask/search", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query: trimmed, top_k: 5 }),
      });

      if (!res.ok) {
        const payload = await res.json().catch(() => null);
        const detail =
          payload && typeof payload.detail === "string"
            ? payload.detail
            : `Search failed (${res.status}).`;
        throw new Error(detail);
      }

      const data: AskSearchResponse = await res.json();
      setResponse(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to search documents.");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="grid gap-6 xl:grid-cols-[minmax(0,0.92fr)_minmax(520px,1.08fr)]">
      {/* Left pane: query input */}
      <Card className="border-border shadow-xs h-fit">
        <CardHeader className="border-b bg-muted/30 pb-4">
          <div className="flex items-center justify-between gap-2">
            <div className="space-y-1">
              <Badge variant="secondary" className="text-[11px] font-semibold uppercase tracking-wider">
                Vector Retrieval Experiment
              </Badge>
              <CardTitle className="text-2xl font-bold tracking-tight">
                Ask MedVigil
              </CardTitle>
              <CardDescription className="text-xs">
                Embeds your question with the same Gemini model and retrieves the most similar chunks by cosine similarity.
              </CardDescription>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={loading}
              onClick={() => {
                setQuery(SAMPLE_QUERY);
                setError(null);
              }}
            >
              Sample Query
            </Button>
          </div>
        </CardHeader>

        <CardContent className="p-5 sm:p-6">
          <form onSubmit={handleSubmit} className="space-y-4">
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <Label
                  htmlFor="ask-query"
                  className="text-xs font-semibold uppercase tracking-wider text-muted-foreground flex items-center gap-1.5"
                >
                  <MessageSquareText className="h-3.5 w-3.5" /> Question
                </Label>
                <span className="text-[11px] text-muted-foreground font-mono">{query.length} chars</span>
              </div>
              <Textarea
                id="ask-query"
                placeholder="Ask a clinical question across uploaded documents..."
                className="min-h-40 text-sm leading-relaxed resize-y"
                disabled={loading}
                value={query}
                onChange={(event) => setQuery(event.target.value)}
              />
            </div>

            {error && (
              <Alert variant="destructive">
                <AlertCircle className="h-4 w-4" />
                <AlertDescription className="ml-2 text-xs font-medium">{error}</AlertDescription>
              </Alert>
            )}

            <div className="flex justify-end pt-1">
              <Button type="submit" size="lg" className="w-full sm:w-auto font-semibold shadow-xs" disabled={loading}>
                {loading ? (
                  <>
                    <Sparkles className="mr-2 h-4 w-4 animate-spin" />
                    Searching...
                  </>
                ) : (
                  <>
                    <Send className="mr-2 h-4 w-4" />
                    Send
                  </>
                )}
              </Button>
            </div>
          </form>
        </CardContent>
      </Card>

      {/* Right side pane: retrieved chunks */}
      <Card className="border-border shadow-xs">
        <CardHeader className="border-b bg-muted/30 pb-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="space-y-1">
              <div className="flex items-center gap-2">
                <Badge variant="outline" className="text-[11px] font-semibold uppercase tracking-wider">
                  Matched Chunks
                </Badge>
                {response && (
                  <Badge variant="secondary" className="font-mono text-[11px]">
                    {response.model} ({response.dimensions}d)
                  </Badge>
                )}
              </div>
              <CardTitle className="text-xl font-bold tracking-tight flex items-center gap-2">
                <Layers className="h-5 w-5 text-primary" />
                Top Cosine Similarity Results
              </CardTitle>
            </div>
            {response && (
              <Badge variant="outline" className="font-mono text-xs">
                {response.chunks.length} {response.chunks.length === 1 ? "chunk" : "chunks"}
              </Badge>
            )}
          </div>
        </CardHeader>

        <CardContent className="p-5 sm:p-6">
          {loading && !response && (
            <div className="flex flex-col items-center justify-center py-16 text-center text-muted-foreground space-y-3">
              <Sparkles className="h-8 w-8 animate-spin text-primary" />
              <p className="text-sm font-medium">Generating query embedding and computing cosine similarity...</p>
            </div>
          )}

          {!loading && !response && (
            <div className="flex flex-col items-center justify-center rounded-lg border border-dashed py-16 px-6 text-center text-muted-foreground space-y-2">
              <BookOpen className="h-8 w-8 opacity-60" />
              <p className="text-sm font-medium text-foreground">No chunks retrieved yet</p>
              <p className="text-xs max-w-md">
                Enter a question on the left and click Send to inspect the most similar document chunks, their source document name, and section heading.
              </p>
            </div>
          )}

          {response && response.chunks.length === 0 && (
            <div className="flex flex-col items-center justify-center rounded-lg border border-dashed py-14 px-6 text-center text-muted-foreground space-y-2">
              <FileText className="h-7 w-7 opacity-60" />
              <p className="text-sm font-medium text-foreground">No embedded chunks found</p>
              <p className="text-xs max-w-md">
                Upload and finish embedding at least one PDF document before running cosine similarity search.
              </p>
            </div>
          )}

          {response && response.chunks.length > 0 && (
            <div className="space-y-4" data-testid="ask-results-list">
              {response.chunks.map((chunk, index) => (
                <div
                  key={chunk.chunk_id}
                  className="rounded-lg border border-border/80 bg-card p-4 shadow-xs space-y-3"
                >
                  <div className="flex flex-wrap items-start justify-between gap-2 border-b pb-3">
                    <div className="space-y-1 min-w-0">
                      <div className="flex items-center gap-2 text-sm font-semibold text-foreground">
                        <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded bg-muted font-mono text-xs text-muted-foreground">
                          #{index + 1}
                        </span>
                        <FileText className="h-4 w-4 shrink-0 text-primary" />
                        <span className="truncate" title={chunk.document_name}>
                          {chunk.document_name}
                        </span>
                      </div>
                      <p className="text-xs text-muted-foreground pl-8">
                        <span className="font-semibold text-foreground/80">Section:</span>{" "}
                        {chunk.section_heading ?? "No section heading"}
                      </p>
                    </div>

                    <div className="flex items-center gap-2 shrink-0">
                      {chunk.page_number !== null && (
                        <Badge variant="outline" className="font-mono text-[11px]">
                          p. {chunk.page_number}
                        </Badge>
                      )}
                      <Badge
                        variant="secondary"
                        className="font-mono text-[11px] bg-primary/10 text-primary border border-primary/20"
                      >
                        sim {chunk.similarity.toFixed(4)}
                      </Badge>
                    </div>
                  </div>

                  <pre className="whitespace-pre-wrap break-words rounded-md bg-muted/30 p-3 font-mono text-xs leading-relaxed text-foreground">
                    {chunk.content}
                  </pre>
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
