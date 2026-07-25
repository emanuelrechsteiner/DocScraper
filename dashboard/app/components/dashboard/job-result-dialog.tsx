"use client";

import { AlertTriangle, Download, Eye, Loader2 } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { Alert, AlertDescription, AlertTitle } from "~/components/ui/alert";
import { Button } from "~/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "~/components/ui/dialog";
import { Skeleton } from "~/components/ui/skeleton";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "~/components/ui/tooltip";
import { useDownloadJobFile, useJobResult, type Job } from "~/hooks/use-parsify";

/** Why the result action is disabled, keyed by job status. `completed` and
 * `failed` are intentionally absent — both get an enabled action (a
 * completed job has a result to view/download; a failed job's error message
 * must stay visible per the "no silent status-only failures" requirement). */
const DISABLED_REASON: Record<string, string> = {
  pending: "Job hasn't started yet.",
  running: "Job is still running — check back once it completes.",
  cancelled: "Job was cancelled — no result available.",
};

function DownloadFileButton({ jobId, file }: { jobId: string; file: string }) {
  const download = useDownloadJobFile();

  async function handleDownload() {
    try {
      await download.mutateAsync({ jobId, file });
    } catch (err) {
      toast.error("Download failed", {
        description:
          err instanceof Error ? err.message : "Failed to download the file.",
      });
    }
  }

  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      onClick={handleDownload}
      disabled={download.isPending}
      className="justify-start"
    >
      {download.isPending ? (
        <Loader2 className="h-4 w-4 animate-spin" />
      ) : (
        <Download className="h-4 w-4" />
      )}
      <span className="max-w-[240px] truncate">{file}</span>
    </Button>
  );
}

function ResultContent({ job }: { job: Job }) {
  const { data, isLoading, error } = useJobResult(job.job_id);

  if (isLoading) {
    return (
      <div className="space-y-2">
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-3/4" />
        <Skeleton className="h-4 w-1/2" />
      </div>
    );
  }

  if (error) {
    return (
      <Alert variant="destructive">
        <AlertTriangle className="h-4 w-4" />
        <AlertTitle>Couldn&apos;t load the result</AlertTitle>
        <AlertDescription>
          {error instanceof Error ? error.message : "Please try again."}
        </AlertDescription>
      </Alert>
    );
  }

  if (!data) return null;

  return (
    <div className="space-y-4">
      <dl className="grid grid-cols-2 gap-3 text-sm">
        <div>
          <dt className="text-muted-foreground">Pages scraped</dt>
          <dd className="font-medium tabular-nums">{data.total_pages}</dd>
        </div>
        <div>
          <dt className="text-muted-foreground">Pages failed</dt>
          <dd className="font-medium tabular-nums">{data.failed_pages}</dd>
        </div>
        {data.completed_at && (
          <div className="col-span-2">
            <dt className="text-muted-foreground">Completed</dt>
            <dd className="font-medium">
              {new Date(data.completed_at).toLocaleString()}
            </dd>
          </div>
        )}
      </dl>

      <div className="space-y-2">
        <p className="text-sm font-medium">Result files</p>
        {data.output_files.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            No downloadable files were recorded for this job.
          </p>
        ) : (
          <div className="flex flex-col gap-2">
            {data.output_files.map((file) => (
              <DownloadFileButton key={file} jobId={job.job_id} file={file} />
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

/**
 * Per-row result/error/download affordance for the jobs table. Encapsulates
 * all status-gating in one place: `completed` opens a dialog that fetches
 * `GET /dashboard/jobs/{id}/result` and offers per-file downloads; `failed`
 * opens a dialog showing the job's own `error_message` (already present on
 * the row — no extra request); every other status renders a disabled
 * trigger with a tooltip explaining why, so the user never has to provoke a
 * 409 to find out a job isn't ready.
 */
export function JobResultDialog({ job }: { job: Job }) {
  const [open, setOpen] = useState(false);
  const isCompleted = job.status === "completed";
  const isFailed = job.status === "failed";
  const disabledReason =
    !isCompleted && !isFailed
      ? (DISABLED_REASON[job.status] ?? "Result not available yet.")
      : null;

  const trigger = (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      disabled={!!disabledReason}
      onClick={() => setOpen(true)}
      aria-label={
        isFailed
          ? `View error for job ${job.job_id}`
          : `View result for job ${job.job_id}`
      }
    >
      {isFailed ? (
        <AlertTriangle className="h-4 w-4 text-destructive" />
      ) : (
        <Eye className="h-4 w-4" />
      )}
    </Button>
  );

  return (
    <>
      {disabledReason ? (
        <Tooltip>
          {/* A disabled <button> has `pointer-events: none` (buttonVariants
              base class), so it never fires the hover/focus events a
              Tooltip needs — wrap it in a focusable, event-receiving span. */}
          <TooltipTrigger asChild>
            <span tabIndex={0} className="inline-flex">
              {trigger}
            </span>
          </TooltipTrigger>
          <TooltipContent>{disabledReason}</TooltipContent>
        </Tooltip>
      ) : (
        trigger
      )}

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{isFailed ? "Job Failed" : "Scrape Result"}</DialogTitle>
            <DialogDescription className="font-mono text-xs">
              {job.job_id}
            </DialogDescription>
          </DialogHeader>

          {isFailed ? (
            <Alert variant="destructive">
              <AlertTriangle className="h-4 w-4" />
              <AlertTitle>Error</AlertTitle>
              <AlertDescription>
                {job.error_message ?? "The job failed for an unknown reason."}
              </AlertDescription>
            </Alert>
          ) : open ? (
            <ResultContent job={job} />
          ) : null}
        </DialogContent>
      </Dialog>
    </>
  );
}
