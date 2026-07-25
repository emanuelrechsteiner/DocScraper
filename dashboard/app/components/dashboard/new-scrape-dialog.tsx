"use client";

import { Loader2, Plus } from "lucide-react";
import { useId, useState, type FormEvent, type ReactNode } from "react";
import { toast } from "sonner";
import { Button } from "~/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "~/components/ui/dialog";
import { Input } from "~/components/ui/input";
import { Label } from "~/components/ui/label";
import { useCreateScrapeJob } from "~/hooks/use-parsify";

const DEFAULT_MAX_PAGES = 100;
const MIN_MAX_PAGES = 1;
const MAX_MAX_PAGES = 10000;

/** Matches `ScrapeRequest.url`'s server-side contract: must be an absolute
 * http(s) URL (`api/models/schemas.py`'s `HttpUrl` field). Client validation
 * mirrors, but never replaces, the server's own check — an SSRF-guard
 * rejection still surfaces as a server error message (see `serverError`). */
function validateUrl(value: string): string | null {
  const trimmed = value.trim();
  if (!trimmed) return "Enter the documentation URL to scrape.";
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return "Enter a valid URL, e.g. https://docs.example.com";
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return "URL must start with http:// or https://";
  }
  return null;
}

/** Mirrors `ScrapeRequest.max_pages`'s `ge=1, le=10000` server-side bound. */
function validateMaxPages(value: string): string | null {
  const trimmed = value.trim();
  if (!trimmed) return "Enter a page limit.";
  if (!/^\d+$/.test(trimmed)) return "Must be a whole number.";
  const n = Number(trimmed);
  if (n < MIN_MAX_PAGES || n > MAX_MAX_PAGES) {
    return `Must be between ${MIN_MAX_PAGES} and ${MAX_MAX_PAGES.toLocaleString()}.`;
  }
  return null;
}

/** `webhook_url` is optional — an empty value is valid (omitted from the
 * request entirely so the server's `Optional[HttpUrl] = None` default
 * applies rather than failing Pydantic validation on an empty string). */
function validateWebhookUrl(value: string): string | null {
  const trimmed = value.trim();
  if (!trimmed) return null;
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return "Enter a valid webhook URL, or leave this blank.";
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return "Webhook URL must start with http:// or https://";
  }
  return null;
}

interface TouchedFields {
  url: boolean;
  maxPages: boolean;
  webhookUrl: boolean;
}

/**
 * The dashboard's entry point for starting a scrape job — previously only
 * reachable via the Tkinter GUI or a raw API call. Client-side validation is
 * advisory: the server (SSRF guard, Pydantic bounds) remains authoritative,
 * and its rejection message is surfaced verbatim via `serverError` rather
 * than swallowed.
 */
export function NewScrapeDialog({ trigger }: { trigger?: ReactNode } = {}) {
  const [open, setOpen] = useState(false);
  const [url, setUrl] = useState("");
  const [maxPages, setMaxPages] = useState(String(DEFAULT_MAX_PAGES));
  const [webhookUrl, setWebhookUrl] = useState("");
  const [touched, setTouched] = useState<TouchedFields>({
    url: false,
    maxPages: false,
    webhookUrl: false,
  });
  const [serverError, setServerError] = useState<string | null>(null);

  const urlFieldId = useId();
  const maxPagesFieldId = useId();
  const webhookFieldId = useId();
  const urlErrorId = useId();
  const maxPagesErrorId = useId();
  const webhookErrorId = useId();

  const createScrapeJob = useCreateScrapeJob();

  const urlError = touched.url ? validateUrl(url) : null;
  const maxPagesError = touched.maxPages ? validateMaxPages(maxPages) : null;
  const webhookError = touched.webhookUrl
    ? validateWebhookUrl(webhookUrl)
    : null;

  const isFormValid =
    validateUrl(url) === null &&
    validateMaxPages(maxPages) === null &&
    validateWebhookUrl(webhookUrl) === null;

  function resetForm() {
    setUrl("");
    setMaxPages(String(DEFAULT_MAX_PAGES));
    setWebhookUrl("");
    setTouched({ url: false, maxPages: false, webhookUrl: false });
    setServerError(null);
  }

  function handleOpenChange(isOpen: boolean) {
    setOpen(isOpen);
    if (!isOpen) resetForm();
  }

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setTouched({ url: true, maxPages: true, webhookUrl: true });
    setServerError(null);

    // Doppelklick-Schutz: bail out if the form isn't valid, or a submission
    // is already in flight.
    if (!isFormValid || createScrapeJob.isPending) return;

    try {
      const result = await createScrapeJob.mutateAsync({
        url: url.trim(),
        max_pages: Number(maxPages.trim()),
        ...(webhookUrl.trim() ? { webhook_url: webhookUrl.trim() } : {}),
      });
      toast.success("Scrape job submitted", {
        description: `Job ${result.job_id} was queued — track its progress in the jobs list.`,
      });
      handleOpenChange(false);
    } catch (err) {
      setServerError(
        err instanceof Error ? err.message : "Failed to submit the scrape job."
      );
    }
  }

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogTrigger asChild>
        {trigger ?? (
          <Button size="sm">
            <Plus className="mr-2 h-4 w-4" />
            New Scrape
          </Button>
        )}
      </DialogTrigger>
      <DialogContent>
        <form onSubmit={handleSubmit} noValidate>
          <DialogHeader>
            <DialogTitle>Start a New Scrape</DialogTitle>
            <DialogDescription>
              Point Parsify at a documentation site — we&apos;ll crawl it and
              let you download the results once it&apos;s done.
            </DialogDescription>
          </DialogHeader>

          <div className="space-y-4 py-4">
            <div className="space-y-2">
              <Label htmlFor={urlFieldId}>Documentation URL</Label>
              <Input
                id={urlFieldId}
                type="url"
                inputMode="url"
                placeholder="https://docs.example.com"
                value={url}
                onChange={(e) => setUrl(e.target.value)}
                onBlur={() => setTouched((t) => ({ ...t, url: true }))}
                aria-invalid={urlError ? true : undefined}
                aria-describedby={urlError ? urlErrorId : undefined}
                disabled={createScrapeJob.isPending}
                autoFocus
                required
              />
              {urlError && (
                <p
                  id={urlErrorId}
                  role="alert"
                  className="text-sm text-destructive"
                >
                  {urlError}
                </p>
              )}
            </div>

            <div className="space-y-2">
              <Label htmlFor={maxPagesFieldId}>Max Pages</Label>
              <Input
                id={maxPagesFieldId}
                type="number"
                inputMode="numeric"
                min={MIN_MAX_PAGES}
                max={MAX_MAX_PAGES}
                value={maxPages}
                onChange={(e) => setMaxPages(e.target.value)}
                onBlur={() => setTouched((t) => ({ ...t, maxPages: true }))}
                aria-invalid={maxPagesError ? true : undefined}
                aria-describedby={
                  maxPagesError ? maxPagesErrorId : undefined
                }
                disabled={createScrapeJob.isPending}
              />
              {maxPagesError ? (
                <p
                  id={maxPagesErrorId}
                  role="alert"
                  className="text-sm text-destructive"
                >
                  {maxPagesError}
                </p>
              ) : (
                <p className="text-sm text-muted-foreground">
                  Between {MIN_MAX_PAGES} and {MAX_MAX_PAGES.toLocaleString()}{" "}
                  pages.
                </p>
              )}
            </div>

            <div className="space-y-2">
              <Label htmlFor={webhookFieldId}>Webhook URL (optional)</Label>
              <Input
                id={webhookFieldId}
                type="url"
                inputMode="url"
                placeholder="https://example.com/webhooks/parsify"
                value={webhookUrl}
                onChange={(e) => setWebhookUrl(e.target.value)}
                onBlur={() =>
                  setTouched((t) => ({ ...t, webhookUrl: true }))
                }
                aria-invalid={webhookError ? true : undefined}
                aria-describedby={
                  webhookError ? webhookErrorId : undefined
                }
                disabled={createScrapeJob.isPending}
              />
              {webhookError && (
                <p
                  id={webhookErrorId}
                  role="alert"
                  className="text-sm text-destructive"
                >
                  {webhookError}
                </p>
              )}
            </div>

            {serverError && (
              <p role="alert" className="text-sm text-destructive">
                {serverError}
              </p>
            )}
          </div>

          <DialogFooter>
            <Button type="submit" disabled={createScrapeJob.isPending}>
              {createScrapeJob.isPending && (
                <Loader2 className="mr-2 h-4 w-4 animate-spin" />
              )}
              Start Scrape
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
