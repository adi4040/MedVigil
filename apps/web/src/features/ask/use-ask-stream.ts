"use client";

import { startTransition, useCallback, useEffect, useRef, useState } from "react";

export interface MatchedChunk {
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

export interface AskStreamEvent {
  event: "status" | "retrieval" | "token" | "done" | "error";
  message?: string | null;
  text?: string | null;
  chunks?: MatchedChunk[] | null;
  answer?: string | null;
  cited_chunk_indices?: number[] | null;
  insufficient_evidence?: boolean | null;
  model?: string | null;
  error?: string | null;
}

export const PROGRESSIVE_ASK_STATUSES = [
  "Looking into the clinical guidelines...",
  "Searching uploaded drug labels & dosing tables...",
  "Reranking top evidence with hybrid search...",
  "Verifying clinical citations and drafting response...",
] as const;

function parseSseBlock(block: string): AskStreamEvent | null {
  const dataLines: string[] = [];
  for (const rawLine of block.split(/\r?\n/)) {
    if (rawLine.startsWith("data:")) {
      dataLines.push(rawLine.slice(5).trimStart());
    }
  }
  if (dataLines.length === 0) return null;
  return JSON.parse(dataLines.join("\n")) as AskStreamEvent;
}

export function useAskStream() {
  const [active, setActive] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [chunks, setChunks] = useState<MatchedChunk[] | null>(null);
  const [answer, setAnswer] = useState("");
  const [citedIndices, setCitedIndices] = useState<number[]>([]);
  const [insufficientEvidence, setInsufficientEvidence] = useState(false);
  const [model, setModel] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const controllerRef = useRef<AbortController | null>(null);
  const firstTokenRef = useRef(false);

  // Rotate reassuring clinical progress messages until token streaming begins.
  useEffect(() => {
    if (!active) return;
    let step = 0;
    const timer = window.setInterval(() => {
      if (firstTokenRef.current) return;
      step = (step + 1) % PROGRESSIVE_ASK_STATUSES.length;
      setStatusMessage(PROGRESSIVE_ASK_STATUSES[step]);
    }, 1500);
    return () => window.clearInterval(timer);
  }, [active]);

  useEffect(() => () => controllerRef.current?.abort(), []);

  const start = useCallback(async (query: string, topK = 5) => {
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    firstTokenRef.current = false;

    setActive(true);
    setStatusMessage(PROGRESSIVE_ASK_STATUSES[0]);
    setChunks(null);
    setAnswer("");
    setCitedIndices([]);
    setInsufficientEvidence(false);
    setModel(null);
    setError(null);

    try {
      const response = await fetch("/api/v1/ask/answer/stream", {
        method: "POST",
        headers: {
          Accept: "text/event-stream",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ query, top_k: topK }),
        cache: "no-store",
        signal: controller.signal,
      });

      if (!response.ok) {
        const payload = await response.json().catch(() => null);
        const detail =
          payload && typeof payload.detail === "string"
            ? payload.detail
            : `Search failed (${response.status}).`;
        throw new Error(detail);
      }

      if (!response.body) {
        throw new Error("The Ask MedVigil stream returned an empty response body.");
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      const handleEvent = (evt: AskStreamEvent) => {
        if (evt.event === "status" && evt.message) {
          if (!firstTokenRef.current) {
            setStatusMessage(evt.message);
          }
          return;
        }
        if (evt.event === "retrieval" && Array.isArray(evt.chunks)) {
          setChunks(evt.chunks);
          return;
        }
        if (evt.event === "token" && evt.text) {
          firstTokenRef.current = true;
          setStatusMessage(null);
          startTransition(() => {
            setAnswer((prev) => prev + evt.text!);
          });
          return;
        }
        if (evt.event === "done") {
          firstTokenRef.current = true;
          setStatusMessage(null);
          if (typeof evt.answer === "string") setAnswer(evt.answer);
          setCitedIndices(evt.cited_chunk_indices ?? []);
          setInsufficientEvidence(Boolean(evt.insufficient_evidence));
          if (evt.model) setModel(evt.model);
          return;
        }
        if (evt.event === "error") {
          setStatusMessage(null);
          setError(evt.error ?? "Ask MedVigil stream failed.");
        }
      };

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const parts = buffer.split(/\r?\n\r?\n/);
        buffer = parts.pop() ?? "";
        for (const block of parts) {
          const parsed = parseSseBlock(block);
          if (parsed) handleEvent(parsed);
        }
      }
      buffer += decoder.decode();
      if (buffer.trim()) {
        const parsed = parseSseBlock(buffer);
        if (parsed) handleEvent(parsed);
      }
    } catch (err) {
      if (!(err instanceof DOMException && err.name === "AbortError")) {
        setError(err instanceof Error ? err.message : "Failed to query Ask MedVigil.");
      }
      setStatusMessage(null);
    } finally {
      setActive(false);
      if (controllerRef.current === controller) {
        controllerRef.current = null;
      }
    }
  }, []);

  const cancel = useCallback(() => {
    controllerRef.current?.abort();
  }, []);

  return {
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
  };
}
