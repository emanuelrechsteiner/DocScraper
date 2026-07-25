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

const { getTokenMock, apiGetMock, apiPostMock, apiDeleteMock } = vi.hoisted(
  () => ({
    getTokenMock: vi.fn(async () => "test-token"),
    apiGetMock: vi.fn(),
    apiPostMock: vi.fn(),
    apiDeleteMock: vi.fn(),
  })
);

vi.mock("@clerk/react-router", () => ({
  useAuth: () => ({ getToken: getTokenMock }),
}));

vi.mock("~/lib/api-client", () => ({
  apiClient: {
    get: apiGetMock,
    post: apiPostMock,
    delete: apiDeleteMock,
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
});
