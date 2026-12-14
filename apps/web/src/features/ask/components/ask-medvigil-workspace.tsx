"use client";

import { Fragment, useRef, useState, type FormEvent } from "react";

import {
  Alert,
  AlertDescription,
  AlertTitle,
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
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  FileText,
  Layers,
  MessageSquareText,
  Send,
  Sparkles,
  Square,
} from "lucide-react";

import { useAskStream } from "../use-ask-stream";

const SAMPLE_QUERY =
  "What is the recommended gabapentin dosage for a patient on hemodialysis or with CrCl below 15 mL/min?";

export function AskMedVigilWorkspace() {
  const [query, setQuery] = useState("");
  const [highlightedIndex, setHighlightedIndex] = useState<number | null>(null);
  const chunkRefs = useRef<Record<number, HTMLDivElement | null>>({});
  const {
    active,
    statusMessage,
    chunks,
    answer,
    citedIndices,
    insufficientEvidence,
    model,
    error,
    setError,
    start,
    cancel,
  } = useAskStream();

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = query.trim();
    if (!trimmed) {
      setError("Please enter a question to search ingested documents.");
      return;
    }
    setHighlightedIndex(null);
    void start(trimmed, 5);
  }

  function focusCitedChunk(index: number) {
    setHighlightedIndex(index);
    chunkRefs.current[index]?.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
  }

  function renderAnswerWithCitations(text: string) {
    const maxIndex = chunks?.length ?? 0;
    const parts = text.split(/(\[\d+\])/g);
    return parts.map((part, idx) => {
      const match = /^\[(\d+)\]$/.exec(part);
      if (match) {
        const num = Number(match[1]);
        if (num >= 1 && num <= maxIndex) {
          return (
            <button
              key={`cite-${idx}-${num}`}
              type="button"
              onClick={() => focusCitedChunk(num)}
              className="mx-0.5 inline-flex items-center rounded border border-primary/30 bg-primary/10 px-1.5 py-0 font-mono text-xs font-semibold text-primary hover:bg-primary/20 transition-colors"
            >
              {part}
            </button>
          );
        }
      }
      return <Fragment key={`txt-${idx}`}>{part}</Fragment>;
    });
  }

  const hasResult = active || answer.length > 0 || chunks !== null || error !== null;

  return (
    <div className="grid gap-6 xl:grid-cols-[minmax(0,0.92fr)_minmax(520px,1.08fr)]">
      {/* Left pane: query input */}
      <Card className="border-border shadow-xs h-fit">
        <CardHeader className="border-b bg-muted/30 pb-4">
          <div className="flex items-center justify-between gap-2">
            <div className="space-y-1">
              <Badge variant="secondary" className="text-[11px] font-semibold uppercase tracking-wider">
                Hybrid RAG Assistant
              </Badge>
              <CardTitle className="text-2xl font-bold tracking-tight">
                Ask MedVigil
              </CardTitle>
              <CardDescription className="text-xs">
                Combines dense pgvector and ParadeDB BM25 retrieval (RRF top-5) to synthesize an evidence-grounded clinical answer.
              </CardDescription>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={active}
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
                disabled={active}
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

            <div className="flex items-center justify-end gap-2 pt-1">
              {active && (
                <Button type="button" variant="destructive" size="lg" onClick={cancel}>
                  <Square className="mr-2 h-4 w-4" />
                  Stop
                </Button>
              )}
              <Button type="submit" size="lg" className="w-full sm:w-auto font-semibold shadow-xs" disabled={active}>
                {active ? (
                  <>
                    <Sparkles className="mr-2 h-4 w-4 animate-spin" />
                    Answering...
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

      {/* Right side pane: streamed LLM answer + retrieved supporting chunks */}
      <div className="space-y-6">
        <Card className="border-border shadow-xs">
          <CardHeader className="border-b bg-muted/30 pb-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="space-y-1">
                <div className="flex items-center gap-2">
                  <Badge variant="outline" className="text-[11px] font-semibold uppercase tracking-wider">
                    Grounded Answer
                  </Badge>
                  {model && (
                    <Badge variant="secondary" className="font-mono text-[11px]">
                      {model}
                    </Badge>
                  )}
                </div>
                <CardTitle className="text-xl font-bold tracking-tight flex items-center gap-2">
                  <Sparkles className="h-5 w-5 text-primary" />
                  Evidence-Based Response
                </CardTitle>
              </div>
              {!active && answer && (
                insufficientEvidence ? (
                  <Badge variant="unclear" className="text-xs font-semibold">
                    <AlertTriangle className="mr-1 h-3.5 w-3.5" />
                    Insufficient Evidence
                  </Badge>
                ) : (
                  <Badge variant="met" className="text-xs font-semibold">
                    <CheckCircle2 className="mr-1 h-3.5 w-3.5" />
                    Evidence-Grounded
                  </Badge>
                )
              )}
            </div>
          </CardHeader>

          <CardContent className="p-5 sm:p-6">
            {!hasResult && (
              <div className="flex flex-col items-center justify-center rounded-lg border border-dashed py-12 px-6 text-center text-muted-foreground space-y-2">
                <BookOpen className="h-8 w-8 opacity-60" />
                <p className="text-sm font-medium text-foreground">Ask a clinical question</p>
                <p className="text-xs max-w-md">
                  MedVigil retrieves the top-5 matching chunks via hybrid dense + BM25 search and streams an answer grounded strictly in those sources.
                </p>
              </div>
            )}

            {active && statusMessage && !answer && (
              <div
                data-testid="ask-status-banner"
                className="flex items-center gap-3 rounded-lg border border-primary/20 bg-primary/5 px-4 py-3 text-sm text-foreground"
              >
                <Sparkles className="h-4 w-4 shrink-0 animate-spin text-primary" />
                <span className="font-medium">{statusMessage}</span>
              </div>
            )}

            {answer && (
              <div className="space-y-4">
                <div
                  data-testid="ask-answer-text"
                  className="whitespace-pre-wrap text-sm leading-relaxed text-foreground"
                >
                  {renderAnswerWithCitations(answer)}
                </div>

                {citedIndices.length > 0 && (
                  <div className="flex flex-wrap items-center gap-2 pt-2 border-t">
                    <span className="text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
                      Cited Sources:
                    </span>
                    {citedIndices.map((idx) => (
                      <button
                        key={idx}
                        type="button"
                        aria-pressed={highlightedIndex === idx}
                        onClick={() => focusCitedChunk(idx)}
                        className={`inline-flex items-center rounded-md border px-2 py-0.5 font-mono text-xs font-semibold transition-colors ${
                          highlightedIndex === idx
                            ? "border-primary bg-primary text-primary-foreground"
                            : "border-primary/30 bg-primary/10 text-primary hover:bg-primary/20"
                        }`}
                      >
                        [{idx}]
                      </button>
                    ))}
                  </div>
                )}

                {!active && insufficientEvidence && (
                  <Alert
                    data-testid="ask-insufficient-alert"
                    variant="warning"
                    className="border-amber-500/40 bg-amber-500/15 text-amber-950 py-2.5"
                  >
                    <AlertTriangle className="h-4 w-4 text-amber-600" />
                    <AlertTitle className="text-xs font-semibold ml-2">Insufficient Document Evidence</AlertTitle>
                    <AlertDescription className="text-xs ml-2 text-amber-900/90">
                      Uploaded excerpts do not fully support an answer. MedVigil abstained rather than inventing clinical information.
                    </AlertDescription>
                  </Alert>
                )}

                {!active && !insufficientEvidence && (
                  <Alert variant="warning" className="border-amber-500/30 bg-amber-500/10 text-amber-950 py-2.5">
                    <AlertTriangle className="h-4 w-4 text-amber-600" />
                    <AlertTitle className="text-xs font-semibold ml-2">Clinical Review Notice</AlertTitle>
                    <AlertDescription className="text-xs ml-2 text-amber-900/90">
                      Generated strictly from retrieved excerpts. Always verify dosing and contraindications against the source label below.
                    </AlertDescription>
                  </Alert>
                )}
              </div>
            )}
          </CardContent>
        </Card>

        {chunks !== null && (
          <Card className="border-border shadow-xs">
            <CardHeader className="border-b bg-muted/30 pb-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle className="text-lg font-bold tracking-tight flex items-center gap-2">
                  <Layers className="h-5 w-5 text-primary" />
                  Supporting Evidence Chunks
                </CardTitle>
                <Badge variant="outline" className="font-mono text-xs">
                  {chunks.length} {chunks.length === 1 ? "chunk" : "chunks"}
                </Badge>
              </div>
            </CardHeader>

            <CardContent className="p-5 sm:p-6">
              {chunks.length === 0 ? (
                <div className="flex flex-col items-center justify-center rounded-lg border border-dashed py-10 px-6 text-center text-muted-foreground space-y-2">
                  <FileText className="h-7 w-7 opacity-60" />
                  <p className="text-sm font-medium text-foreground">No embedded chunks found</p>
                  <p className="text-xs max-w-md">
                    Upload and finish embedding at least one PDF document before running Ask MedVigil.
                  </p>
                </div>
              ) : (
                <div className="space-y-4" data-testid="ask-results-list">
                  {chunks.map((chunk, index) => {
                    const sourceNumber = index + 1;
                    const isCited = citedIndices.includes(sourceNumber);
                    const isHighlighted = highlightedIndex === sourceNumber;
                    return (
                      <div
                        key={chunk.chunk_id}
                        ref={(el) => {
                          chunkRefs.current[sourceNumber] = el;
                        }}
                        data-highlighted={isHighlighted ? "true" : "false"}
                        className={`rounded-lg border p-4 shadow-xs space-y-3 transition-colors ${
                          isHighlighted
                            ? "border-primary bg-primary/5"
                            : "border-border/80 bg-card"
                        }`}
                      >
                        <div className="flex flex-wrap items-start justify-between gap-2 border-b pb-3">
                          <div className="space-y-1 min-w-0">
                            <div className="flex items-center gap-2 text-sm font-semibold text-foreground">
                              <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded bg-muted font-mono text-xs text-muted-foreground">
                                [{sourceNumber}]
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
                            {isCited && (
                              <Badge variant="met" className="text-[11px] font-semibold">
                                Cited
                              </Badge>
                            )}
                            {chunk.page_number !== null && (
                              <Badge variant="outline" className="font-mono text-[11px]">
                                p. {chunk.page_number}
                              </Badge>
                            )}
                            <Badge
                              variant="secondary"
                              className="font-mono text-[11px] bg-primary/10 text-primary border border-primary/20"
                            >
                              rrf {chunk.similarity.toFixed(4)}
                            </Badge>
                          </div>
                        </div>

                        <pre className="whitespace-pre-wrap break-words rounded-md bg-muted/30 p-3 font-mono text-xs leading-relaxed text-foreground">
                          {chunk.content}
                        </pre>
                      </div>
                    );
                  })}
                </div>
              )}
            </CardContent>
          </Card>
        )}
      </div>
    </div>
  );
}
