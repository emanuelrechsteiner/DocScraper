/**
 * Endpoint-contract regression suite for `~/hooks/use-parsify.ts`.
 *
 * `apiClient` is mocked so no real network call happens; every test asserts
 * the exact `path` (and, where relevant, `params`) each hook passes to
 * `apiClient.get/post/delete`.
 *
 * IMPORTANT — this file intentionally contains FAILING tests. Every hook
 * except `useUser` calls a path prefixed with `/dashboard/...` that does not
 * exist on the backend (see `api/app.py`'s `include_router` calls and each
 * router's own path/prefix). The backend actually exposes:
 *   - `/api/v1/auth/keys[...]`      (api/routers/auth.py,   prefix "/auth")
 *   - `/api/v1/usage[...]`         (api/routers/usage.py,  prefix "/usage")
 *   - `/api/v1/jobs[...]`          (api/routers/jobs.py,   no prefix)
 *   - `/api/v1/billing/...`        (api/routers/billing.py, prefix "/billing")
 *   - `/api/v1/dashboard/me`       (api/routers/dashboard.py — the ONE hook
 *                                    that is actually correct)
 * `useCreatePortalSession` is worse than a prefix mismatch: there is no
 * `/portal` route anywhere in `billing.py` — the feature does not exist
 * server-side at all.
 *
 * Per this task's explicit instruction, these tests assert the CORRECT
 * (backend-matching) path rather than being softened to match the current
 * buggy path — they are expected to fail until `use-parsify.ts` (or the
 * backend's route prefixes) are fixed to agree with each other. Do not
 * "fix" these tests to pass without also fixing the underlying mismatch;
 * see the test report's "GEFUNDENE PROBLEME IM ANWENDUNGSCODE" section.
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

  it("useUser calls GET /dashboard/me (this one is correct — control case)", async () => {
    renderHook(() => useUser(), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith("/dashboard/me", "test-token");
  });

  it("useApiKeys should call GET /auth/keys (backend: api/routers/auth.py, prefix '/auth') but actually calls /dashboard/keys", async () => {
    renderHook(() => useApiKeys(), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith("/auth/keys", "test-token");
  });

  it("useCreateApiKey should POST /auth/keys but actually posts to /dashboard/keys", async () => {
    const { result } = renderHook(() => useCreateApiKey(), { wrapper });

    result.current.mutate("my key");

    await waitFor(() => expect(apiPostMock).toHaveBeenCalled());
    expect(apiPostMock).toHaveBeenCalledWith(
      "/auth/keys",
      { name: "my key" },
      "test-token"
    );
  });

  it("useRevokeApiKey should DELETE /auth/keys/:id but actually deletes /dashboard/keys/:id", async () => {
    const { result } = renderHook(() => useRevokeApiKey(), { wrapper });

    result.current.mutate("key_123");

    await waitFor(() => expect(apiDeleteMock).toHaveBeenCalled());
    expect(apiDeleteMock).toHaveBeenCalledWith(
      "/auth/keys/key_123",
      "test-token"
    );
  });

  it("useUsageSummary should call GET /usage (backend: api/routers/usage.py, prefix '/usage') but actually calls /dashboard/usage", async () => {
    renderHook(() => useUsageSummary(), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith("/usage", "test-token");
  });

  it("useDailyUsage should call GET /usage/daily but actually calls /dashboard/usage/daily", async () => {
    renderHook(() => useDailyUsage(7), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith("/usage/daily", "test-token", {
      days: 7,
    });
  });

  it("useJobs should call GET /jobs (backend: api/routers/jobs.py, no prefix) but actually calls /dashboard/jobs", async () => {
    // `useJobs`'s `refetchInterval` callback reads `query.state.data.jobs`
    // unconditionally once `data` is truthy (app/hooks/use-parsify.ts:210) —
    // the generic `{ data: {} }` default from beforeEach makes it throw
    // `Cannot read properties of undefined (reading 'some')`, unrelated to
    // the endpoint-path assertion this test exists to make. Shaping the
    // mocked response like a real JobsResponse avoids that unrelated crash;
    // see the test report for the defensive-coding gap this exposed.
    apiGetMock.mockResolvedValue({
      data: { jobs: [], total: 0, page: 1, per_page: 20 },
    });

    renderHook(() => useJobs({ page: 1, per_page: 20 }), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith("/jobs", "test-token", {
      page: 1,
      per_page: 20,
    });
  });

  it("useJob should call GET /jobs/:id but actually calls /dashboard/jobs/:id", async () => {
    renderHook(() => useJob("job_123"), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith("/jobs/job_123", "test-token");
  });

  it("useSubscription should call GET /billing/subscription (backend: api/routers/billing.py, prefix '/billing') but actually calls /dashboard/subscription", async () => {
    renderHook(() => useSubscription(), { wrapper });

    await waitFor(() => expect(apiGetMock).toHaveBeenCalled());
    expect(apiGetMock).toHaveBeenCalledWith(
      "/billing/subscription",
      "test-token"
    );
  });

  it("useCreateCheckout should POST /billing/checkout but actually posts to /dashboard/billing/checkout", async () => {
    const { result } = renderHook(() => useCreateCheckout(), { wrapper });

    result.current.mutate("pro");

    await waitFor(() => expect(apiPostMock).toHaveBeenCalled());
    expect(apiPostMock).toHaveBeenCalledWith(
      "/billing/checkout",
      { price_id: "pro" },
      "test-token"
    );
  });

  it("useCreatePortalSession has no matching backend route at all — /billing/portal does not exist in api/routers/billing.py, and the hook calls /dashboard/billing/portal", async () => {
    const { result } = renderHook(() => useCreatePortalSession(), { wrapper });

    result.current.mutate();

    // There is no correct path to assert here: this is not a prefix
    // mismatch like the others, it is a missing feature. The assertion
    // documents the current (wrong) call so this test fails loudly — for a
    // different reason than the others — until either the backend grows a
    // portal-session endpoint or the frontend feature is removed/disabled.
    await waitFor(() => expect(apiPostMock).toHaveBeenCalled());
    expect(apiPostMock).toHaveBeenCalledWith(
      "/billing/portal",
      {},
      "test-token"
    );
  });
});
