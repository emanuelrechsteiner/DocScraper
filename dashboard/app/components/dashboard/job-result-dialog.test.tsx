/**
 * `JobResultDialog` is the per-row result/error/download affordance added to
 * the jobs table (`api/routers/dashboard/results.py`). `useJobResult` and
 * `useDownloadJobFile` are mocked — no real network calls happen here. Per
 * the task's status-gating requirement: the action must not be triggerable
 * for a job whose status doesn't allow it (pending/running/cancelled), and
 * must call the download hook when a completed job's file is downloaded.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import type { Job } from "~/hooks/use-parsify";

const { useJobResultMock, useDownloadJobFileMock, toastErrorMock } =
  vi.hoisted(() => ({
    useJobResultMock: vi.fn(),
    useDownloadJobFileMock: vi.fn(),
    toastErrorMock: vi.fn(),
  }));

vi.mock("~/hooks/use-parsify", async (importOriginal) => {
  const actual = await importOriginal<typeof import("~/hooks/use-parsify")>();
  return {
    ...actual,
    useJobResult: useJobResultMock,
    useDownloadJobFile: useDownloadJobFileMock,
  };
});

vi.mock("sonner", () => ({
  toast: { success: vi.fn(), error: toastErrorMock },
}));

const { JobResultDialog } = await import("./job-result-dialog");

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

describe("JobResultDialog", () => {
  beforeEach(() => {
    useJobResultMock.mockReset().mockReturnValue({
      data: undefined,
      isLoading: false,
      error: null,
    });
    useDownloadJobFileMock.mockReset().mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    });
    toastErrorMock.mockReset();
  });

  it.each([
    ["pending", "Job hasn't started yet."],
    ["running", "Job is still running — check back once it completes."],
    ["cancelled", "Job was cancelled — no result available."],
  ])(
    "disables the action for a %s job and never opens the dialog",
    (status, _reason) => {
      render(<JobResultDialog job={makeJob({ status })} />);

      const trigger = screen.getByRole("button", {
        name: new RegExp(`view result for job`, "i"),
      });
      expect(trigger).toBeDisabled();

      fireEvent.click(trigger);
      expect(screen.queryByText("Scrape Result")).not.toBeInTheDocument();
      // A disabled action must never provoke the backend's 409
      // JOB_NOT_COMPLETE — no result/download hook should ever fire.
      expect(useDownloadJobFileMock().mutateAsync).not.toHaveBeenCalled();
    }
  );

  it("shows the backend error message for a failed job without any extra network call", () => {
    render(
      <JobResultDialog
        job={makeJob({
          status: "failed",
          error_message: "Refused to scrape 10.0.0.5: private network address",
        })}
      />
    );

    const trigger = screen.getByRole("button", {
      name: /view error for job/i,
    });
    expect(trigger).not.toBeDisabled();

    fireEvent.click(trigger);

    expect(screen.getByText("Job Failed")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Refused to scrape 10.0.0.5: private network address"
      )
    ).toBeInTheDocument();
    // Failed jobs render their already-known `error_message` — no reason to
    // hit GET /result for it.
    expect(useJobResultMock).not.toHaveBeenCalled();
  });

  it("fetches and renders the result for a completed job, and calls the download hook when a file is downloaded", async () => {
    const downloadMutateAsync = vi.fn().mockResolvedValue({
      blob: new Blob(["content"]),
      filename: "page1.md",
    });
    useDownloadJobFileMock.mockReturnValue({
      mutateAsync: downloadMutateAsync,
      isPending: false,
    });
    useJobResultMock.mockReturnValue({
      data: {
        job_id: "job_abc123",
        status: "completed",
        total_pages: 8,
        failed_pages: 0,
        output_files: ["page1.md", "page2.md"],
        summary: null,
        completed_at: "2026-07-20T12:05:00Z",
      },
      isLoading: false,
      error: null,
    });

    render(<JobResultDialog job={makeJob({ status: "completed" })} />);

    const trigger = screen.getByRole("button", {
      name: /view result for job/i,
    });
    expect(trigger).not.toBeDisabled();
    fireEvent.click(trigger);

    expect(screen.getByText("Scrape Result")).toBeInTheDocument();
    expect(screen.getByText("page1.md")).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: (name) => name.includes("page1.md") })
    );

    expect(downloadMutateAsync).toHaveBeenCalledWith({
      jobId: "job_abc123",
      file: "page1.md",
    });
  });

  it("shows a toast and does not crash when a download fails", async () => {
    const downloadMutateAsync = vi
      .fn()
      .mockRejectedValue(new Error("Job job_abc123 is still running."));
    useDownloadJobFileMock.mockReturnValue({
      mutateAsync: downloadMutateAsync,
      isPending: false,
    });
    useJobResultMock.mockReturnValue({
      data: {
        job_id: "job_abc123",
        status: "completed",
        total_pages: 1,
        failed_pages: 0,
        output_files: ["page1.md"],
        summary: null,
        completed_at: null,
      },
      isLoading: false,
      error: null,
    });

    render(<JobResultDialog job={makeJob({ status: "completed" })} />);
    fireEvent.click(
      screen.getByRole("button", { name: /view result for job/i })
    );
    fireEvent.click(
      screen.getByRole("button", { name: (name) => name.includes("page1.md") })
    );

    await vi.waitFor(() => expect(toastErrorMock).toHaveBeenCalled());
  });
});
