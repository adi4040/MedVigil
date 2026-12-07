"use client";

import { useRef, useState, type ChangeEvent, type FormEvent } from "react";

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
  Input,
  Label,
} from "@medv/ui";
import {
  AlertCircle,
  CheckCircle2,
  ExternalLink,
  FileText,
  FileUp,
  RotateCcw,
  Upload,
} from "lucide-react";

interface PdfUploadResponse {
  document_id: string;
  patient_id: string | null;
  filename: string;
  content_type: string;
  size_bytes: number;
  sha256: string;
  bucket: string;
  object_key: string;
  uploaded_at: string;
}

interface PresignedUrlResponse {
  document_id: string;
  object_key: string;
  url: string;
  expires_in_seconds: number;
}

const MAX_PDF_BYTES = 10 * 1024 * 1024;

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function DocumentUploadWorkspace() {
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [patientId, setPatientId] = useState("");
  const [uploading, setUploading] = useState(false);
  const [loadingUrl, setLoadingUrl] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [uploadedDoc, setUploadedDoc] = useState<PdfUploadResponse | null>(null);
  const [downloadUrl, setDownloadUrl] = useState<string | null>(null);

  function handleFileChange(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0] ?? null;
    setError(null);
    setDownloadUrl(null);
    if (!file) {
      setSelectedFile(null);
      return;
    }

    if (!file.name.toLowerCase().endsWith(".pdf")) {
      setSelectedFile(null);
      setError("Only .pdf files are supported.");
      return;
    }

    if (file.size > MAX_PDF_BYTES) {
      setSelectedFile(null);
      setError("PDF file must be 10 MB or smaller.");
      return;
    }

    setSelectedFile(file);
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selectedFile) {
      setError("Please select a PDF file to upload.");
      return;
    }

    setError(null);
    setUploading(true);
    setUploadedDoc(null);
    setDownloadUrl(null);

    try {
      const formData = new FormData();
      formData.append("file", selectedFile);
      if (patientId.trim()) {
        formData.append("patient_id", patientId.trim());
      }

      const response = await fetch("/api/v1/documents/upload", {
        method: "POST",
        body: formData,
      });

      if (!response.ok) {
        const errBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errBody?.detail ?? `Upload failed with status ${response.status}`);
      }

      const data = (await response.json()) as PdfUploadResponse;
      setUploadedDoc(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to upload PDF document.");
    } finally {
      setUploading(false);
    }
  }

  async function handleFetchDownloadUrl() {
    if (!uploadedDoc) return;
    setError(null);
    setLoadingUrl(true);
    try {
      const response = await fetch(`/api/v1/documents/${uploadedDoc.document_id}/download-url`);
      if (!response.ok) {
        const errBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errBody?.detail ?? `Failed to fetch download URL (${response.status})`);
      }
      const data = (await response.json()) as PresignedUrlResponse;
      setDownloadUrl(data.url);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create presigned URL.");
    } finally {
      setLoadingUrl(false);
    }
  }

  function handleReset() {
    setSelectedFile(null);
    setPatientId("");
    setError(null);
    setUploadedDoc(null);
    setDownloadUrl(null);
    if (fileInputRef.current) {
      fileInputRef.current.value = "";
    }
  }

  return (
    <div className="grid gap-6 xl:grid-cols-[minmax(0,0.92fr)_minmax(520px,1.08fr)]">
      {/* Left: PDF Upload Form */}
      <Card className="border-border shadow-xs">
        <CardHeader className="border-b bg-muted/30 pb-4">
          <div className="flex items-center justify-between gap-3">
            <div className="space-y-1">
              <Badge variant="secondary" className="text-[11px] font-semibold uppercase tracking-wider">
                Supabase S3 Intake
              </Badge>
              <CardTitle className="text-2xl font-bold tracking-tight">
                Upload clinical PDF.
              </CardTitle>
              <CardDescription className="text-xs">
                Validate and store clinical PDF documents securely in Supabase S3 object storage.
              </CardDescription>
            </div>
            <Button variant="outline" size="sm" onClick={handleReset} type="button" disabled={uploading}>
              <RotateCcw className="h-3.5 w-3.5 mr-1.5" />
              Clear
            </Button>
          </div>
        </CardHeader>

        <CardContent className="p-5 sm:p-6">
          <form onSubmit={handleSubmit} className="space-y-5">
            <div className="space-y-1.5">
              <Label htmlFor="pdf-patient-id" className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                Patient ID (Optional)
              </Label>
              <Input
                id="pdf-patient-id"
                placeholder="e.g. patient-001"
                className="font-mono text-xs"
                value={patientId}
                disabled={uploading}
                onChange={(event) => setPatientId(event.target.value)}
              />
            </div>

            <div className="space-y-1.5">
              <Label
                htmlFor="pdf-file-input"
                className="text-xs font-semibold uppercase tracking-wider text-muted-foreground flex items-center gap-1.5"
              >
                <FileUp className="h-3.5 w-3.5" /> PDF Document (max 10 MB)
              </Label>
              <div className="rounded-xl border border-dashed border-border bg-muted/20 p-6 text-center space-y-3">
                <Upload className="h-7 w-7 mx-auto text-muted-foreground" />
                <div className="space-y-1">
                  <p className="text-xs font-medium text-foreground">
                    {selectedFile ? selectedFile.name : "Choose a clinical PDF file"}
                  </p>
                  <p className="text-[11px] text-muted-foreground">
                    {selectedFile ? formatBytes(selectedFile.size) : "Accepted format: .pdf up to 10 MB"}
                  </p>
                </div>
                <Input
                  ref={fileInputRef}
                  id="pdf-file-input"
                  type="file"
                  accept="application/pdf,.pdf"
                  disabled={uploading}
                  onChange={handleFileChange}
                  className="cursor-pointer text-xs"
                />
              </div>
            </div>

            {error && (
              <Alert variant="destructive">
                <AlertCircle className="h-4 w-4" />
                <AlertTitle className="text-xs font-semibold">Upload Error</AlertTitle>
                <AlertDescription className="text-xs">{error}</AlertDescription>
              </Alert>
            )}

            <Button type="submit" className="w-full" disabled={uploading || !selectedFile}>
              <FileUp className="h-4 w-4 mr-2" />
              {uploading ? "Uploading to Supabase S3..." : "Upload PDF to Supabase S3"}
            </Button>
          </form>
        </CardContent>
      </Card>

      {/* Right: Upload Metadata & Retrieval */}
      <Card className="border-border shadow-xs">
        <CardHeader className="border-b bg-muted/30 pb-4">
          <div className="flex items-center justify-between">
            <div className="space-y-1">
              <Badge variant="outline" className="text-[11px] font-semibold uppercase tracking-wider">
                Storage Receipt
              </Badge>
              <CardTitle className="text-xl font-bold tracking-tight">
                Supabase S3 Object Metadata
              </CardTitle>
              <CardDescription className="text-xs">
                Verified checksum, S3 object key, and presigned download access.
              </CardDescription>
            </div>
            {uploadedDoc && (
              <Badge variant="outline" className="border-emerald-500/30 bg-emerald-500/15 text-emerald-700 px-3 py-1 text-xs font-semibold">
                <CheckCircle2 className="mr-1.5 h-3.5 w-3.5" />
                Stored
              </Badge>
            )}
          </div>
        </CardHeader>

        <CardContent className="p-5 sm:p-6">
          {!uploadedDoc && !uploading && (
            <div className="rounded-xl border border-dashed border-border bg-muted/20 p-8 text-center space-y-2">
              <FileText className="h-8 w-8 mx-auto text-muted-foreground/70" />
              <p className="text-sm font-semibold text-foreground">
                No PDF Uploaded Yet
              </p>
              <p className="text-xs text-muted-foreground max-w-md mx-auto leading-relaxed">
                Select a PDF file and submit to store it in Supabase S3 and view its object key,
                SHA-256 checksum, and presigned download link.
              </p>
            </div>
          )}

          {uploading && (
            <div className="rounded-xl border border-border bg-muted/20 p-8 text-center space-y-2">
              <p className="text-sm font-semibold text-foreground animate-pulse">
                Validating &amp; Uploading PDF to Supabase S3...
              </p>
              <p className="text-xs text-muted-foreground">
                Computing SHA-256 digest and persisting document metadata.
              </p>
            </div>
          )}

          {uploadedDoc && (
            <div className="space-y-4" data-testid="pdf-upload-receipt">
              <div className="grid grid-cols-2 gap-3">
                <div className="rounded-lg border bg-muted/20 p-3">
                  <p className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
                    Document ID
                  </p>
                  <p className="mt-1 text-xs font-mono font-semibold text-foreground break-all">
                    {uploadedDoc.document_id}
                  </p>
                </div>
                <div className="rounded-lg border bg-muted/20 p-3">
                  <p className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
                    Bucket
                  </p>
                  <p className="mt-1 text-xs font-mono font-semibold text-foreground">
                    {uploadedDoc.bucket}
                  </p>
                </div>
                <div className="rounded-lg border bg-muted/20 p-3">
                  <p className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
                    Filename
                  </p>
                  <p className="mt-1 text-xs font-semibold text-foreground truncate">
                    {uploadedDoc.filename}
                  </p>
                </div>
                <div className="rounded-lg border bg-muted/20 p-3">
                  <p className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
                    Size
                  </p>
                  <p className="mt-1 text-xs font-mono font-semibold text-foreground">
                    {formatBytes(uploadedDoc.size_bytes)}
                  </p>
                </div>
              </div>

              <div className="rounded-lg border bg-card p-3 space-y-1">
                <p className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
                  S3 Object Key
                </p>
                <p className="text-xs font-mono text-foreground break-all">{uploadedDoc.object_key}</p>
              </div>

              <div className="rounded-lg border bg-card p-3 space-y-1">
                <p className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
                  SHA-256 Checksum
                </p>
                <p className="text-xs font-mono text-foreground break-all">{uploadedDoc.sha256}</p>
              </div>

              <div className="flex flex-wrap items-center gap-3 pt-1">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={loadingUrl}
                  onClick={handleFetchDownloadUrl}
                >
                  {loadingUrl ? "Generating Link..." : "Generate Presigned Download URL"}
                </Button>
                {downloadUrl && (
                  <a
                    href={downloadUrl}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex items-center gap-1.5 text-xs font-semibold text-primary hover:underline"
                  >
                    Open Presigned PDF <ExternalLink className="h-3.5 w-3.5" />
                  </a>
                )}
              </div>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
