/**
 * `NewScrapeDialog` is the dashboard's entry point for `POST
 * /dashboard/scrape` (api/routers/dashboard/jobs.py) — previously reachable
 * only via the Tkinter GUI or a raw API call. `useCreateScrapeJob` is
 * mocked; these tests cover client-side validation, the exact payload
 * passed to the hook on a valid submit, and that a server-side rejection
 * (e.g. the SSRF guard's `UNSAFE_URL`) is surfaced to the user rather than
 * swallowed.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

const { useCreateScrapeJobMock, toastSuccessMock, toastErrorMock } =
  vi.hoisted(() => ({
    useCreateScrapeJobMock: vi.fn(),
    toastSuccessMock: vi.fn(),
    toastErrorMock: vi.fn(),
  }));

vi.mock("~/hooks/use-parsify", () => ({
  useCreateScrapeJob: useCreateScrapeJobMock,
}));

vi.mock("sonner", () => ({
  toast: { success: toastSuccessMock, error: toastErrorMock },
}));

const { NewScrapeDialog } = await import("./new-scrape-dialog");

function openDialog() {
  render(<NewScrapeDialog />);
  fireEvent.click(screen.getByRole("button", { name: /new scrape/i }));
}

describe("NewScrapeDialog", () => {
  beforeEach(() => {
    useCreateScrapeJobMock.mockReset().mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    });
    toastSuccessMock.mockReset();
    toastErrorMock.mockReset();
  });

  it("flags an invalid URL and does not call the hook", () => {
    openDialog();

    fireEvent.change(screen.getByLabelText(/documentation url/i), {
      target: { value: "not-a-url" },
    });
    fireEvent.click(screen.getByRole("button", { name: /start scrape/i }));

    expect(
      screen.getByText("Enter a valid URL, e.g. https://docs.example.com")
    ).toBeInTheDocument();
    expect(useCreateScrapeJobMock().mutateAsync).not.toHaveBeenCalled();
  });

  it("requires the URL field and reports it as missing on an empty submit", () => {
    openDialog();

    fireEvent.click(screen.getByRole("button", { name: /start scrape/i }));

    expect(
      screen.getByText("Enter the documentation URL to scrape.")
    ).toBeInTheDocument();
  });

  it("flags a max-pages value outside the server's 1-10000 bound", () => {
    openDialog();

    fireEvent.change(screen.getByLabelText(/documentation url/i), {
      target: { value: "https://docs.example.com" },
    });
    fireEvent.change(screen.getByLabelText(/max pages/i), {
      target: { value: "999999" },
    });
    fireEvent.click(screen.getByRole("button", { name: /start scrape/i }));

    expect(
      screen.getByText("Must be between 1 and 10,000.")
    ).toBeInTheDocument();
  });

  it("submits the hook with the trimmed, typed values on a valid submission", async () => {
    const mutateAsync = vi.fn().mockResolvedValue({
      job_id: "job_new",
      status: "pending",
      message: "Scrape job submitted successfully",
      created_at: "2026-07-20T12:00:00Z",
    });
    useCreateScrapeJobMock.mockReturnValue({ mutateAsync, isPending: false });

    openDialog();

    fireEvent.change(screen.getByLabelText(/documentation url/i), {
      target: { value: "  https://docs.example.com  " },
    });
    fireEvent.change(screen.getByLabelText(/max pages/i), {
      target: { value: "25" },
    });
    fireEvent.click(screen.getByRole("button", { name: /start scrape/i }));

    await screen.findByRole("button", { name: /new scrape/i }); // dialog closes on success

    expect(mutateAsync).toHaveBeenCalledWith({
      url: "https://docs.example.com",
      max_pages: 25,
    });
  });

  it("omits webhook_url from the payload when left blank, and includes it (trimmed) when provided", async () => {
    const mutateAsync = vi.fn().mockResolvedValue({
      job_id: "job_new",
      status: "pending",
      message: "Scrape job submitted successfully",
      created_at: "2026-07-20T12:00:00Z",
    });
    useCreateScrapeJobMock.mockReturnValue({ mutateAsync, isPending: false });

    openDialog();

    fireEvent.change(screen.getByLabelText(/documentation url/i), {
      target: { value: "https://docs.example.com" },
    });
    fireEvent.change(screen.getByLabelText(/webhook url/i), {
      target: { value: "  https://example.com/hook  " },
    });
    fireEvent.click(screen.getByRole("button", { name: /start scrape/i }));

    await screen.findByRole("button", { name: /new scrape/i });

    expect(mutateAsync).toHaveBeenCalledWith({
      url: "https://docs.example.com",
      max_pages: 100,
      webhook_url: "https://example.com/hook",
    });
  });

  it("shows the server error message when the mutation rejects, instead of swallowing it", async () => {
    const mutateAsync = vi
      .fn()
      .mockRejectedValue(
        new Error(
          "Refused to scrape 10.0.0.5: resolves to a private network address"
        )
      );
    useCreateScrapeJobMock.mockReturnValue({ mutateAsync, isPending: false });

    openDialog();

    fireEvent.change(screen.getByLabelText(/documentation url/i), {
      target: { value: "https://internal.example.com" },
    });
    fireEvent.click(screen.getByRole("button", { name: /start scrape/i }));

    expect(
      await screen.findByText(
        "Refused to scrape 10.0.0.5: resolves to a private network address"
      )
    ).toBeInTheDocument();
    // The dialog must stay open so the user can see and act on the error.
    expect(
      screen.getByRole("button", { name: /start scrape/i })
    ).toBeInTheDocument();
  });

  it("disables the submit button while a submission is in flight (double-click protection)", () => {
    useCreateScrapeJobMock.mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: true,
    });

    openDialog();

    expect(screen.getByRole("button", { name: /start scrape/i })).toBeDisabled();
  });
});
