/**
 * Regression test for the defensive-access fix in `useJobs`' `refetchInterval`
 * callback (`app/hooks/use-parsify.ts`).
 *
 * Deliberately kept in its own file, separate from `use-parsify.test.ts`
 * (which asserts the intentional, currently-failing endpoint-path
 * contracts) — this file only exercises the crash-safety of the
 * `refetchInterval` callback and must stay green regardless of those
 * endpoint-path fixes landing.
 *
 * Before the fix, `refetchInterval` read `query.state.data.jobs.some(...)`
 * unconditionally once `data` was truthy. Any response shape lacking a
 * `jobs` array (e.g. `{}`) threw `TypeError: Cannot read properties of
 * undefined (reading 'some')` from inside a TanStack Query-internal
 * callback — outside any React error boundary.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { createElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const { getTokenMock, apiGetMock } = vi.hoisted(() => ({
  getTokenMock: vi.fn(async () => "test-token"),
  apiGetMock: vi.fn(),
}));

vi.mock("@clerk/react-router", () => ({
  useAuth: () => ({ getToken: getTokenMock }),
}));

vi.mock("~/lib/api-client", () => ({
  apiClient: {
    get: apiGetMock,
    post: vi.fn(),
    delete: vi.fn(),
  },
}));

const { useJobs } = await import("./use-parsify");

function wrapper({ children }: { children: ReactNode }) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return createElement(QueryClientProvider, { client: queryClient }, children);
}

describe("useJobs refetchInterval defensive access", () => {
  beforeEach(() => {
    apiGetMock.mockReset();
    getTokenMock.mockReset().mockResolvedValue("test-token");
  });

  it("does not throw when the resolved data has no `jobs` array", async () => {
    apiGetMock.mockResolvedValue({ data: {} });

    const { result } = renderHook(() => useJobs(), { wrapper });

    await waitFor(() => expect(result.current.isPending).toBe(false));

    // If `refetchInterval` had thrown, the query would never settle into a
    // clean "success" status the way TanStack Query surfaces it here.
    expect(result.current.status).toBe("success");
    expect(result.current.isError).toBe(false);
  });

  it("does not throw when the resolved data is null", async () => {
    // `undefined` query-fn results are rejected by TanStack Query itself
    // (unrelated guard) — `null` is the realistic "falsy but valid" shape
    // that must still be handled defensively by `refetchInterval`.
    apiGetMock.mockResolvedValue({ data: null });

    const { result } = renderHook(() => useJobs(), { wrapper });

    await waitFor(() => expect(result.current.isPending).toBe(false));

    expect(result.current.status).toBe("success");
    expect(result.current.isError).toBe(false);
  });
});
