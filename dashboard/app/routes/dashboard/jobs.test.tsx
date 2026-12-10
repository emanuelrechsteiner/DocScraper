/**
 * `JobsPage` renders loading, error, empty, and populated states driven
 * entirely by `useJobs()`'s TanStack Query result shape, and drives
 * pagination by re-calling `useJobs()` with an updated `page`. `useJobs` is
 * mocked — no real network calls happen here (the hook itself, including its
 * endpoint-path contract, is covered in `app/hooks/use-parsify.test.ts`).
 *
 * `JobsPage` also renders `NewScrapeDialog` (header) and `JobResultDialog`
 * (per row) unconditionally — both pull `useCreateScrapeJob`/
 * `useJobResult`/`useDownloadJobFile` from this same mocked module, so the
 * mock factory below stubs them too (harmless no-op defaults) purely so the
 * page renders; their own behavior is covered in
 * `new-scrape-dialog.test.tsx` / `job-result-dialog.test.tsx`.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import type { Job, JobsResponse } from "~/hooks/use-parsify";

const { useJobsMock } = vi.hoisted(() => ({ useJobsMock: vi.fn() }));

vi.mock("~/hooks/use-parsify", () => ({
  useJobs: useJobsMock,
  useCreateScrapeJob: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useJobResult: () => ({ data: undefined, isLoading: false, error: null }),
  useDownloadJobFile: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

const { default: JobsPage } = await import("./jobs");

function makeJob(overrides: Partial<Job> = {}): Job {
  return {
    job_id: "job_abc123",
    status: "completed",
    url: "https://example.com/docs",
    job_type: "scrape",
    max_pages: 10,
    created_at: "2026-07-20T12:00:00Z",
    started_at: "2026-07-20T12:00:01Z",
    completed_at: "2026-07-20T12:05:00Z",
    pages_scraped: 8,
    pages_failed: 0,
    progress: 100,
    error_message: null,
    output_files: null,
    summary: null,
    ...overrides,
  };
}

function jobsResponse(overrides: Partial<JobsResponse> = {}): JobsResponse {
  return { jobs: [], total: 0, page: 1, per_page: 20, ...overrides };
}

describe("JobsPage", () => {
  beforeEach(() => {
    useJobsMock.mockReset();
  });

  it("shows skeleton placeholders while the jobs query is loading", () => {
    useJobsMock.mockReturnValue({ data: undefined, isLoading: true, error: null });

    const { container } = render(<JobsPage />);

    expect(container.querySelectorAll(".animate-pulse")).toHaveLength(5);
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("shows a failure message when the jobs query errors", () => {
    useJobsMock.mockReturnValue({
      data: undefined,
      isLoading: false,
      error: new Error("network down"),
    });

    render(<JobsPage />);

    expect(
      screen.getByText("Failed to load jobs. Please try again.")
    ).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("shows an empty state when there are no jobs yet", () => {
    useJobsMock.mockReturnValue({
      data: jobsResponse({ jobs: [], total: 0 }),
      isLoading: false,
      error: null,
    });

    render(<JobsPage />);

    expect(screen.getByText("No jobs yet")).toBeInTheDocument();
  });

  it("renders a table row per job with its id, status, and progress", () => {
    useJobsMock.mockReturnValue({
      data: jobsResponse({
        jobs: [makeJob({ job_id: "job_1", status: "running", progress: 42 })],
        total: 1,
      }),
      isLoading: false,
      error: null,
    });

    render(<JobsPage />);

    expect(screen.getByText("job_1")).toBeInTheDocument();
    expect(screen.getByText("running")).toBeInTheDocument();
    expect(screen.getByText("42%")).toBeInTheDocument();
  });

  it("renders an em dash for jobs with no URL instead of an empty cell", () => {
    useJobsMock.mockReturnValue({
      data: jobsResponse({
        jobs: [makeJob({ job_id: "job_2", url: null })],
        total: 1,
      }),
      isLoading: false,
      error: null,
    });

    render(<JobsPage />);

    expect(screen.getByText("—")).toBeInTheDocument();
  });

  it("hides pagination controls when everything fits on one page", () => {
    useJobsMock.mockReturnValue({
      data: jobsResponse({ jobs: [makeJob()], total: 1 }),
      isLoading: false,
      error: null,
    });

    render(<JobsPage />);

    expect(
      screen.queryByRole("button", { name: /next/i })
    ).not.toBeInTheDocument();
  });

  it("disables Previous on page 1 and requests page 2 from useJobs when Next is clicked", () => {
    useJobsMock.mockReturnValue({
      data: jobsResponse({ jobs: [makeJob()], total: 45, page: 1 }),
      isLoading: false,
      error: null,
    });

    render(<JobsPage />);

    expect(screen.getByRole("button", { name: /previous/i })).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: /next/i }));

    const lastCallArgs = useJobsMock.mock.calls.at(-1)?.[0];
    expect(lastCallArgs).toEqual({
      status: undefined,
      page: 2,
      per_page: 20,
    });
  });

  // ── New Scrape entry point + per-row Result action ─────────────────────

  it("surfaces the New Scrape entry point prominently, even while jobs are loading", () => {
    useJobsMock.mockReturnValue({ data: undefined, isLoading: true, error: null });

    render(<JobsPage />);

    expect(
      screen.getByRole("button", { name: /new scrape/i })
    ).toBeInTheDocument();
  });

  it("enables the Result action for a completed job and disables it for a running one", () => {
    useJobsMock.mockReturnValue({
      data: jobsResponse({
        jobs: [
          makeJob({ job_id: "job_done", status: "completed" }),
          makeJob({ job_id: "job_running", status: "running" }),
        ],
        total: 2,
      }),
      isLoading: false,
      error: null,
    });

    render(<JobsPage />);

    expect(
      screen.getByRole("button", { name: /view result for job job_done/i })
    ).not.toBeDisabled();
    expect(
      screen.getByRole("button", { name: /view result for job job_running/i })
    ).toBeDisabled();
  });

  it("enables the Result action for a failed job so its error stays reachable, rather than only showing a status", () => {
    useJobsMock.mockReturnValue({
      data: jobsResponse({
        jobs: [
          makeJob({
            job_id: "job_failed",
            status: "failed",
            error_message: "Refused to scrape 10.0.0.5",
          }),
        ],
        total: 1,
      }),
      isLoading: false,
      error: null,
    });

    render(<JobsPage />);

    expect(
      screen.getByRole("button", { name: /view error for job job_failed/i })
    ).not.toBeDisabled();
  });
});
