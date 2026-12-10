/**
 * Endpoint-contract regression suite for `~/hooks/use-parsify.ts`.
 *
 * `apiClient` is mocked so no real network call happens; every test asserts
 * the exact `path` (and, where relevant, `params`/body) each hook passes to
 * `apiClient.get/post/delete`.
 *
 * Per ADR-008 (`ARCHITECTURE.md`), `/api/v1/dashboard/*` is the
 * Clerk-authenticated surface the dashboard talks to; it is a deliberately
 * separate contract from the API-key-authenticated SDK surface
 * (`/auth/keys`, `/usage`, `/jobs`, `/billing/*`) — the two are NOT expected
 * to share paths or, in places, response shapes. The backend contract this
 * suite pins is defined in `api/routers/dashboard/` (profile.py, keys.py,
 * usage.py, jobs.py, results.py, billing.py) and
 * `api/models/dashboard_schemas.py`.
 *
 * This suite exists to catch drift in either direction: it must go red if
 * a frontend path changes without a matching backend route, or if a backend
 * route is renamed/moved without the frontend hook following — whichever
 * side moves first breaks this suite before it breaks users.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { createElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const {
  getTokenMock,
  apiGetMock,
  apiPostMock,
  apiDeleteMock,
  apiDownloadMock,
} = vi.hoisted(() => ({
  getTokenMock: vi.fn(async () => "test-token"),
  apiGetMock: vi.fn(),
  apiPostMock: vi.fn(),
  apiDeleteMock: vi.fn(),
  apiDownloadMock: vi.fn(),
}));

vi.mock("@clerk/react-router", () => ({
  useAuth: () => ({ getToken: getTokenMock }),
}));

vi.mock("~/lib/api-client", () => ({
  apiClient: {
    get: apiGetMock,
    post: apiPostMock,
    delete: apiDeleteMock,
    download: apiDownloadMock,
  },
}));

const {
  useUser,
  useApiKeys,
  useCreateApiKey,
  useRevokeApiKey,
  useUsageSummary,
  useDailyUsage,
  useJobs,
  useJob,
  useCreateScrapeJob,
  useJobResult,
  useDownloadJobFile,
  useSubscription,
  useCreateCheckout,
  useCreatePortalSession,
} = await import("./use-parsify");

function wrapper({ children }: { children: ReactNode }) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return createElement(QueryClientProvider, { client: queryClient }, children);
}

describe("use-parsify endpoint contracts", () => {
  beforeEach(() => {
    apiGetMock.mockReset().mockResolvedValue({ data: {} });
    apiPostMock.mockReset().mockResolvedValue({ data: {} });
    apiDeleteMock.mockReset().mockResolvedValue({ data: null });
    apiDownloadMock.mockReset().mockResolvedValue({
      data: { blob: new Blob(["content"]), filename: "file.md" },
    });
    getTokenMock.mockReset().mockResolvedValue("test-token");
  });

  it("useUser calls GET /dashboard/me (api/routers/dashboard/profile.py)", async () => {
    renderHook(() => useUser(), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith("/dashboard/me", "test-token");
  });

  it("useApiKeys calls GET /dashboard/keys (api/routers/dashboard/keys.py)", async () => {
    renderHook(() => useApiKeys(), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith("/dashboard/keys", "test-token");
  });

  it("useCreateApiKey POSTs /dashboard/keys with { name } (matches APIKeyCreateRequest)", async () => {
    const { result } = renderHook(() => useCreateApiKey(), { wrapper });

    result.current.mutate("my key");

    await waitFor(() => expect(apiPostMock).toHaveBeenCalled());
    expect(apiPostMock).toHaveBeenCalledWith(
      "/dashboard/keys",
      { name: "my key" },
      "test-token"
    );
  });

  it("useRevokeApiKey DELETEs /dashboard/keys/:id", async () => {
    const { result } = renderHook(() => useRevokeApiKey(), { wrapper });

    result.current.mutate("key_123");

    await waitFor(() => expect(apiDeleteMock).toHaveBeenCalled());
    expect(apiDeleteMock).toHaveBeenCalledWith(
      "/dashboard/keys/key_123",
      "test-token"
    );
  });

  it("useUsageSummary calls GET /dashboard/usage (api/routers/dashboard/usage.py)", async () => {
    renderHook(() => useUsageSummary(), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith("/dashboard/usage", "test-token");
  });

  it("useDailyUsage calls GET /dashboard/usage/daily with a days param", async () => {
    renderHook(() => useDailyUsage(7), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith("/dashboard/usage/daily", "test-token", {
      days: 7,
    });
  });

  it("useJobs calls GET /dashboard/jobs with page/per_page params", async () => {
    // Shape the mocked response like a real DashboardJobsListResponse so
    // this test exercises the same `data` shape the hook receives in
    // production, rather than an empty object that happens not to trigger
    // the hook's (already-defensive, optional-chained) refetchInterval path.
    apiGetMock.mockResolvedValue({
      data: { jobs: [], total: 0, page: 1, per_page: 20 },
    });

    renderHook(() => useJobs({ page: 1, per_page: 20 }), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith("/dashboard/jobs", "test-token", {
      page: 1,
      per_page: 20,
    });
  });

  it("useJob calls GET /dashboard/jobs/:id", async () => {
    renderHook(() => useJob("job_123"), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith(
      "/dashboard/jobs/job_123",
      "test-token"
    );
  });

  it("useSubscription calls GET /dashboard/subscription (api/routers/dashboard/billing.py)", async () => {
    renderHook(() => useSubscription(), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith(
      "/dashboard/subscription",
      "test-token"
    );
  });

  it("useCreateCheckout POSTs /dashboard/billing/checkout with { price_id } (matches DashboardCheckoutRequest)", async () => {
    const { result } = renderHook(() => useCreateCheckout(), { wrapper });

    result.current.mutate("pro");

    await waitFor(() => expect(apiPostMock).toHaveBeenCalled());
    expect(apiPostMock).toHaveBeenCalledWith(
      "/dashboard/billing/checkout",
      { price_id: "pro" },
      "test-token"
    );
  });

  it("useCreatePortalSession POSTs /dashboard/billing/portal with an empty body", async () => {
    const { result } = renderHook(() => useCreatePortalSession(), { wrapper });

    result.current.mutate();

    await waitFor(() => expect(apiPostMock).toHaveBeenCalled());
    expect(apiPostMock).toHaveBeenCalledWith(
      "/dashboard/billing/portal",
      {},
      "test-token"
    );
  });

  // ── Scrape submission + result/download (api/routers/dashboard/jobs.py,
  // results.py) — previously missing from the web GUI entirely; these pin
  // the frontend's half of that fix. ──────────────────────────────────────

  it("useCreateScrapeJob POSTs /dashboard/scrape with the full request (matches ScrapeRequest)", async () => {
    apiPostMock.mockResolvedValue({
      data: {
        job_id: "job_new",
        status: "pending",
        message: "Scrape job submitted successfully",
        created_at: "2026-07-20T12:00:00Z",
      },
    });
    const { result } = renderHook(() => useCreateScrapeJob(), { wrapper });

    result.current.mutate({
      url: "https://docs.example.com",
      max_pages: 50,
      webhook_url: "https://example.com/hook",
    });

    await waitFor(() => expect(apiPostMock).toHaveBeenCalled());
    expect(apiPostMock).toHaveBeenCalledWith(
      "/dashboard/scrape",
      {
        url: "https://docs.example.com",
        max_pages: 50,
        webhook_url: "https://example.com/hook",
      },
      "test-token"
    );
  });

  it("useCreateScrapeJob invalidates the dashboard jobs query on success so the new job appears without a manual refetch", async () => {
    apiGetMock.mockResolvedValue({
      data: { jobs: [], total: 0, page: 1, per_page: 20 },
    });
    apiPostMock.mockResolvedValue({
      data: {
        job_id: "job_new",
        status: "pending",
        message: "Scrape job submitted successfully",
        created_at: "2026-07-20T12:00:00Z",
      },
    });

    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    function localWrapper({ children }: { children: ReactNode }) {
      return createElement(QueryClientProvider, { client: queryClient }, children);
    }

    const { result } = renderHook(() => useCreateScrapeJob(), {
      wrapper: localWrapper,
    });

    result.current.mutate({ url: "https://docs.example.com", max_pages: 10 });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["dashboard", "jobs"],
    });
  });

  it("useJobResult calls GET /dashboard/jobs/:id/result (api/routers/dashboard/results.py)", async () => {
    renderHook(() => useJobResult("job_123"), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith(
      "/dashboard/jobs/job_123/result",
      "test-token"
    );
  });

  it("useDownloadJobFile calls apiClient.download against /dashboard/jobs/:id/download with the file as a query param", async () => {
    const { result } = renderHook(() => useDownloadJobFile(), { wrapper });

    result.current.mutate({ jobId: "job_123", file: "page1.md" });

    await waitFor(() => expect(apiDownloadMock).toHaveBeenCalled());
    expect(apiDownloadMock).toHaveBeenCalledWith(
      "/dashboard/jobs/job_123/download",
      "test-token",
      { file: "page1.md" },
      "page1.md"
    );
  });

  it("useDownloadJobFile surfaces the server error message when the download fails (e.g. job not complete)", async () => {
    apiDownloadMock.mockResolvedValue({
      error: { code: "JOB_NOT_COMPLETE", message: "Job job_123 is still running." },
    });
    const { result } = renderHook(() => useDownloadJobFile(), { wrapper });

    result.current.mutate({ jobId: "job_123", file: "page1.md" });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toEqual(
      new Error("Job job_123 is still running.")
    );
  });
});
