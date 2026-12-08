"use client";

/**
 * Where a sender (a slicer) lands after pushing a file: it follows that one Job
 * and then shows the revision. `then=print` only preselects the print dialog;
 * nothing here ever submits a print.
 */

import { lazy, Suspense, useEffect, useState, useSyncExternalStore } from "react";
import { useQuery } from "@tanstack/react-query";
import { useParams } from "@tanstack/react-router";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Localized } from "@/components/ui/localized";
import { PageContainer } from "@/components/ui/page-container";
import { Spinner } from "@/components/ui/spinner";
import { modelDetailOptions, modelPrinterFilesOptions } from "@/features/library/model-detail";
import { getJobStatus } from "@/lib/api/jobs";
import { INGEST_TIMEOUT_MS } from "@/lib/ingest-timeout";
import { onAuthChange } from "@/lib/auth-store";
import { useAuth } from "@/lib/auth-context";
import { ApiError, getErrorMessage, userMessage } from "@/lib/errors";
import { isEventSocketOpen, subscribeEvents } from "@/lib/events";
import { useUiLocale } from "@/lib/i18n";
import { Link } from "@/lib/link";
import { uiText } from "@/lib/locale";
import { useSearchParams } from "@/lib/navigation";
import { getSessionVersion } from "@/lib/session-transport";
import type { JobStatus } from "@/types";

const SendToButtons = lazy(() =>
  import("@/components/model-detail/send-to-buttons").then((module) => ({
    default: module.SendToButtons,
  })),
);

const DISCONNECTED_REFETCH_MS = 3_000;

// `interrupted` is not here: the reconciler submits that Job again.
function isTerminal(job: JobStatus | undefined): boolean {
  return job?.state === "completed" || job?.state === "failed" || job?.state === "cancelled";
}

function isHidden(error: Error | null): boolean {
  return error instanceof ApiError && (error.status === 403 || error.status === 404);
}

export default function IngestPage() {
  const { jobId = "" } = useParams({ strict: false });
  const then = useSearchParams().get("then") === "print" ? "print" : "save";
  return <IngestJob key={jobId} jobId={jobId} then={then} />;
}

function IngestJob({ jobId, then }: { jobId: string; then: "print" | "save" }) {
  useUiLocale();
  const session = useSyncExternalStore(onAuthChange, getSessionVersion, getSessionVersion);
  const [timedOut, setTimedOut] = useState(false);
  const query = useQuery({
    queryKey: ["ingest-job", session, jobId],
    queryFn: ({ signal }) => getJobStatus(jobId, { signal }),
    retry: false,
    staleTime: 0,
    // Notices drive the reads; this only covers a socket that is not open.
    refetchInterval: ({ state }) =>
      timedOut || isTerminal(state.data) || isHidden(state.error) || isEventSocketOpen()
        ? false
        : DISCONNECTED_REFETCH_MS,
  });
  const job = query.data;
  const done = isTerminal(job) || isHidden(query.error);
  const { refetch } = query;

  useEffect(() => {
    if (done || timedOut) return;
    return subscribeEvents((notice) => {
      if (notice.type === "resync" || (notice.type === "job" && notice.job_id === jobId))
        void refetch();
    });
  }, [done, timedOut, jobId, refetch]);

  useEffect(() => {
    if (done) return;
    const timer = setTimeout(() => setTimedOut(true), INGEST_TIMEOUT_MS);
    return () => clearTimeout(timer);
  }, [done]);

  return (
    <Localized>
      <PageContainer>
        <IngestBody
          job={job}
          error={query.error}
          timedOut={timedOut}
          then={then}
          retry={() => void refetch()}
        />
      </PageContainer>
    </Localized>
  );
}

function NotFound() {
  return (
    <EmptyState
      title={uiText("Ingest not found")}
      description={uiText("This ingest does not exist or belongs to another account.")}
    />
  );
}

function IngestBody({
  job,
  error,
  timedOut,
  then,
  retry,
}: {
  job: JobStatus | undefined;
  error: Error | null;
  timedOut: boolean;
  then: "print" | "save";
  retry: () => void;
}) {
  if (isHidden(error)) return <NotFound />;
  if (job?.state === "completed") {
    return job.model_id !== null && job.file_id !== null ? (
      <IngestResult modelId={job.model_id} fileId={job.file_id} then={then} />
    ) : (
      <NotFound />
    );
  }
  if (job?.state === "failed" || job?.state === "cancelled") {
    return (
      <div role="alert" className="space-y-2">
        <h1 className="text-lg font-semibold">
          {uiText(job.state === "failed" ? "Ingest failed" : "Ingest cancelled")}
        </h1>
        {job.error && <p>{getErrorMessage(job.error)}</p>}
      </div>
    );
  }
  if (timedOut) return <p role="alert">{getErrorMessage("ingest_timeout")}</p>;
  if (!job && error) {
    return <ErrorState message={userMessage(error)} retryLabel={uiText("Retry")} onRetry={retry} />;
  }
  return (
    <div role="status" className="space-y-3">
      <div className="flex items-center gap-2">
        <Spinner />
        <span>
          {uiText(
            job?.state === "interrupted"
              ? "Ingest interrupted. Retrying…"
              : job?.state === "running"
                ? "Adding the file to your library…"
                : "Waiting for the ingest to start…",
          )}
        </span>
      </div>
      {job?.progress != null && (
        <progress
          className="w-full max-w-md"
          max={100}
          value={job.progress}
          aria-label={uiText("Ingest progress")}
        />
      )}
    </div>
  );
}

function IngestResult({
  modelId,
  fileId,
  then,
}: {
  modelId: number;
  fileId: number;
  then: "print" | "save";
}) {
  const { user } = useAuth();
  const detail = useQuery(modelDetailOptions(modelId));
  const model = detail.data;
  const revisions = model?.files.filter((file) => file.file_type === "gcode") ?? [];
  const file = model?.files.find((candidate) => candidate.id === fileId);
  const printable = revisions.some((revision) => revision.id === fileId);
  const canPrint =
    !!user?.is_superuser && (model?.effective_role === "edit" || model?.effective_role === "admin");
  const [printOpen, setPrintOpen] = useState(then === "print");
  const printerFiles = useQuery({
    ...modelPrinterFilesOptions(modelId),
    enabled: printOpen && canPrint && printable,
  });

  if (detail.error)
    return (
      <ErrorState
        message={userMessage(detail.error)}
        retryLabel={uiText("Retry")}
        onRetry={() => void detail.refetch()}
      />
    );
  if (!model) return <Spinner />;

  return (
    <div className="space-y-3">
      <h1 className="text-lg font-semibold">{uiText("Saved to your library")}</h1>
      <p>
        {model.name}
        {file && ` · ${file.original_filename}`}
        {file?.gcode_revision_number != null &&
          ` · ${uiText("Rev {value1}", { value1: String(file.gcode_revision_number) })}`}
      </p>
      <div className="flex flex-wrap items-center gap-3">
        <Link href={`/models/${modelId}`} className="underline">
          {uiText("Open model")}
        </Link>
        {printable && canPrint && (
          <Button type="button" onClick={() => setPrintOpen(true)}>
            {uiText("Print")}
          </Button>
        )}
      </div>
      {then === "print" && printable && !canPrint && (
        <p className="text-sm text-muted-foreground">{uiText("Access restricted")}</p>
      )}
      {printOpen && canPrint && printable && (
        <div className="hidden">
          <Suspense fallback={null}>
            <SendToButtons
              modelName={model.name}
              gcodeFiles={revisions}
              printerFiles={printerFiles.data ?? []}
              open
              onOpenChange={setPrintOpen}
              preselectFileId={fileId}
              compact
            />
          </Suspense>
        </div>
      )}
    </div>
  );
}
