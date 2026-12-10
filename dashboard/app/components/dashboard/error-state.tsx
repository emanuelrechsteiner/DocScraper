"use client";

import { AlertCircle, Loader2 } from "lucide-react";
import { Alert, AlertDescription, AlertTitle } from "~/components/ui/alert";
import { Button } from "~/components/ui/button";

/**
 * Shared error affordance for dashboard data queries.
 *
 * Distinguishes "the request failed" from a genuine empty/zero state — per
 * fail-loud discipline, a failed fetch must never silently render as if it
 * were a fresh account with no data. Always pairs the message with a retry
 * action so the user isn't stuck.
 */
export function ErrorState({
  title = "Something went wrong",
  message,
  onRetry,
  isRetrying = false,
}: {
  title?: string;
  message: string;
  onRetry: () => void;
  isRetrying?: boolean;
}) {
  return (
    <Alert variant="destructive">
      <AlertCircle className="h-4 w-4" />
      <AlertTitle>{title}</AlertTitle>
      <AlertDescription className="flex flex-wrap items-center justify-between gap-3">
        <span>{message}</span>
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={onRetry}
          disabled={isRetrying}
        >
          {isRetrying ? (
            <>
              <Loader2 className="h-4 w-4 animate-spin" />
              Retrying…
            </>
          ) : (
            "Retry"
          )}
        </Button>
      </AlertDescription>
    </Alert>
  );
}
