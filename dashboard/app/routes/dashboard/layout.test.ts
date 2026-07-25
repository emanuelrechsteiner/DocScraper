/**
 * Auth guard for `dashboard/app/routes/dashboard/layout.tsx`. This is a
 * React Router v7 (framework mode) layout `loader` — it runs server-side
 * before any component renders, so it is tested by invoking `loader()`
 * directly rather than rendering the route (which would additionally
 * require a full Router + Clerk provider tree for no added signal: the
 * guard logic lives entirely in the loader).
 *
 * `redirect()` from `react-router` is used un-mocked: it is a pure helper
 * that throws a `Response` with a `Location` header, so asserting against
 * the real thrown `Response` gives higher-fidelity coverage than mocking it.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

const { getAuthMock, getUserMock, createClerkClientMock } = vi.hoisted(
  () => ({
    getAuthMock: vi.fn(),
    getUserMock: vi.fn(),
    createClerkClientMock: vi.fn(),
  })
);

vi.mock("@clerk/react-router/ssr.server", () => ({
  getAuth: getAuthMock,
}));

vi.mock("@clerk/react-router/api.server", () => ({
  createClerkClient: createClerkClientMock,
}));

const { loader } = await import("./layout");

describe("dashboard layout loader (auth guard)", () => {
  beforeEach(() => {
    getAuthMock.mockReset();
    getUserMock.mockReset();
    createClerkClientMock.mockReset();
    createClerkClientMock.mockReturnValue({ users: { getUser: getUserMock } });
  });

  it("redirects to /sign-in when there is no authenticated userId, without calling the Clerk Users API", async () => {
    getAuthMock.mockResolvedValue({ userId: null });

    // `Route.LoaderArgs` is a react-router-typegen-generated type tied to
    // this exact route file; a hand-built object satisfies what the loader
    // actually reads (nothing — `args` is passed through verbatim to the
    // mocked `getAuth`), so a narrow cast is the pragmatic choice for a
    // loader-level unit test.
    const args = {
      request: new Request("https://app.test/dashboard"),
      params: {},
      context: {},
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
    } as any;

    let caught: unknown;
    try {
      await loader(args);
    } catch (err) {
      caught = err;
    }

    expect(caught).toBeInstanceOf(Response);
    const response = caught as Response;
    expect(response.status).toBe(302);
    expect(response.headers.get("Location")).toBe("/sign-in");
    expect(getUserMock).not.toHaveBeenCalled();
  });

  it("loads and returns the Clerk user profile for an authenticated visitor", async () => {
    getAuthMock.mockResolvedValue({ userId: "user_123" });
    getUserMock.mockResolvedValue({ id: "user_123", firstName: "Ada" });

    const args = {
      request: new Request("https://app.test/dashboard"),
      params: {},
      context: {},
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
    } as any;

    const result = await loader(args);

    expect(getUserMock).toHaveBeenCalledWith("user_123");
    expect(result).toEqual({ user: { id: "user_123", firstName: "Ada" } });
  });
});
