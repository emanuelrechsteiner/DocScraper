/**
 * `apiClient` builds URLs from `VITE_PARSIFY_API_URL` (or a runtime
 * `window.__PARSIFY_API_URL` override) + a fixed `/api/v1` prefix, injects an
 * optional Bearer token, and normalizes both transport failures and non-2xx
 * responses into a discriminated `ApiResult`. `API_BASE_URL` is computed once
 * at module-evaluation time, so every test resets the module registry and
 * re-imports it after setting `window.__PARSIFY_API_URL`.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { apiClient as ApiClientType } from "./api-client";

const TEST_BASE_URL = "https://api.test.example";

async function loadApiClient(): Promise<typeof ApiClientType> {
  vi.resetModules();
  (window as unknown as { __PARSIFY_API_URL?: string }).__PARSIFY_API_URL =
    TEST_BASE_URL;
  const mod = await import("./api-client");
  return mod.apiClient;
}

describe("apiClient", () => {
  const originalFetch = global.fetch;

  beforeEach(() => {
    vi.resetModules();
  });

  afterEach(() => {
    global.fetch = originalFetch;
    delete (window as unknown as { __PARSIFY_API_URL?: string })
      .__PARSIFY_API_URL;
    vi.restoreAllMocks();
  });

  describe("URL assembly", () => {
    it("prefixes the path with the base URL and /api/v1", async () => {
      const fetchMock = vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ data: { ok: true } }), {
            status: 200,
          })
        );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      await apiClient.get("/jobs");

      expect(fetchMock).toHaveBeenCalledTimes(1);
      const [url] = fetchMock.mock.calls[0];
      expect(url).toBe(`${TEST_BASE_URL}/api/v1/jobs`);
    });

    it("serializes defined query params and silently omits undefined ones", async () => {
      const fetchMock = vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ data: [] }), { status: 200 })
        );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      await apiClient.get("/jobs", null, {
        page: 2,
        per_page: 20,
        status: undefined,
      });

      const [url] = fetchMock.mock.calls[0];
      expect(url).toBe(`${TEST_BASE_URL}/api/v1/jobs?page=2&per_page=20`);
    });

    it("appends no query string when every param is undefined", async () => {
      const fetchMock = vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ data: [] }), { status: 200 })
        );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      await apiClient.get("/jobs", null, { status: undefined });

      const [url] = fetchMock.mock.calls[0];
      expect(url).toBe(`${TEST_BASE_URL}/api/v1/jobs`);
    });
  });

  describe("Authorization header injection", () => {
    it("attaches a Bearer Authorization header when a token is provided", async () => {
      const fetchMock = vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ data: {} }), { status: 200 })
        );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      await apiClient.get("/dashboard/me", "test-jwt-token");

      const [, init] = fetchMock.mock.calls[0];
      expect((init.headers as Record<string, string>).Authorization).toBe(
        "Bearer test-jwt-token"
      );
    });

    it("omits the Authorization header entirely when no token is provided", async () => {
      const fetchMock = vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ data: {} }), { status: 200 })
        );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      await apiClient.get("/jobs");

      const [, init] = fetchMock.mock.calls[0];
      expect(
        (init.headers as Record<string, string>).Authorization
      ).toBeUndefined();
    });

    it("sends a JSON-encoded body with a Content-Type header on POST", async () => {
      const fetchMock = vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ data: { key_id: "abc" } }), {
            status: 201,
          })
        );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      await apiClient.post("/dashboard/keys", { name: "prod" }, "tok");

      const [, init] = fetchMock.mock.calls[0];
      expect(init.method).toBe("POST");
      expect((init.headers as Record<string, string>)["Content-Type"]).toBe(
        "application/json"
      );
      expect(init.body).toBe(JSON.stringify({ name: "prod" }));
    });

    it("sends DELETE requests without a body", async () => {
      const fetchMock = vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ data: null }), { status: 200 })
        );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      await apiClient.delete("/dashboard/keys/key_123", "tok");

      const [url, init] = fetchMock.mock.calls[0];
      expect(url).toBe(`${TEST_BASE_URL}/api/v1/dashboard/keys/key_123`);
      expect(init.method).toBe("DELETE");
      expect(init.body).toBeUndefined();
    });
  });

  describe("error handling for non-2xx responses", () => {
    it("surfaces the server-provided code and message from a structured error body", async () => {
      const fetchMock = vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            detail: { code: "NOT_FOUND", message: "Job not found" },
          }),
          { status: 404 }
        )
      );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      const result = await apiClient.get("/jobs/missing");

      expect(result.error).toEqual({
        code: "NOT_FOUND",
        message: "Job not found",
      });
      expect(result.data).toBeUndefined();
    });

    it("falls back to a plain string detail as the message when detail is not an object", async () => {
      const fetchMock = vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ detail: "Unauthorized" }), {
          status: 401,
        })
      );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      const result = await apiClient.get("/dashboard/me");

      expect(result.error).toEqual({
        code: "HTTP_401",
        message: "Unauthorized",
      });
    });

    it("falls back to an HTTP_<status> code and generic message when the error body is not JSON", async () => {
      const fetchMock = vi
        .fn()
        .mockResolvedValue(
          new Response("<html>Internal Server Error</html>", { status: 500 })
        );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      const result = await apiClient.get("/jobs");

      expect(result.error).toEqual({
        code: "HTTP_500",
        message: "Request failed with status 500",
      });
    });

    it("returns a NETWORK_ERROR result when fetch itself rejects", async () => {
      const fetchMock = vi
        .fn()
        .mockRejectedValue(new TypeError("Failed to fetch"));
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      const result = await apiClient.get("/jobs");

      expect(result.error).toEqual({
        code: "NETWORK_ERROR",
        message: "Failed to fetch",
      });
    });

    it("unwraps a { data: ... } envelope but returns the raw payload verbatim when absent", async () => {
      const fetchMock = vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ status: "ok" }), { status: 200 })
        );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      const result = await apiClient.get<{ status: string }>("/health");

      expect(result.data).toEqual({ status: "ok" });
    });
  });

  describe("runtime API URL override", () => {
    it("prefers window.__PARSIFY_API_URL over the build-time VITE_PARSIFY_API_URL", async () => {
      // Distinct from loadApiClient() so this test controls the override
      // value explicitly rather than relying on the shared TEST_BASE_URL.
      vi.resetModules();
      (
        window as unknown as { __PARSIFY_API_URL?: string }
      ).__PARSIFY_API_URL = "https://runtime-override.example";

      const fetchMock = vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ data: {} }), { status: 200 })
        );
      global.fetch = fetchMock;

      const { apiClient } = await import("./api-client");
      await apiClient.get("/jobs");

      const [url] = fetchMock.mock.calls[0];
      expect(url).toBe("https://runtime-override.example/api/v1/jobs");
    });
  });

  describe("download", () => {
    it("builds the URL with the query params, injects the Bearer token, and returns a Blob + filename parsed from Content-Disposition", async () => {
      // A string response body (not `new Blob([...])`) — jsdom's `Response`
      // constructor stringifies a `Blob` body instead of preserving its
      // bytes ("[object Blob]"), so a string body is the reliable way to
      // get real content back out of `response.blob()` in this test
      // environment. Real servers stream actual file bytes; this only
      // affects how the *test double* constructs its fake response.
      const fetchMock = vi.fn().mockResolvedValue(
        new Response("# hello", {
          status: 200,
          headers: { "Content-Disposition": 'attachment; filename="page1.md"' },
        })
      );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      const result = await apiClient.download(
        "/dashboard/jobs/job_123/download",
        "test-jwt-token",
        { file: "page1.md" },
        "fallback.md"
      );

      const [url, init] = fetchMock.mock.calls[0];
      expect(url).toBe(
        `${TEST_BASE_URL}/api/v1/dashboard/jobs/job_123/download?file=page1.md`
      );
      expect(init.method).toBe("GET");
      expect((init.headers as Record<string, string>).Authorization).toBe(
        "Bearer test-jwt-token"
      );
      expect(result.error).toBeUndefined();
      expect(result.data?.filename).toBe("page1.md");
      // Duck-typed rather than `toBeInstanceOf(Blob)`: Node's native
      // `Response.blob()` (undici) and the jsdom test environment's global
      // `Blob` are distinct classes, so a strict `instanceof` check against
      // the test file's `Blob` reference fails despite the value being a
      // perfectly valid Blob at runtime.
      expect(typeof result.data?.blob.size).toBe("number");
      expect(await result.data?.blob.text()).toBe("# hello");
    });

    it("falls back to the provided filename when Content-Disposition is absent", async () => {
      const fetchMock = vi
        .fn()
        .mockResolvedValue(new Response("content", { status: 200 }));
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      const result = await apiClient.download(
        "/dashboard/jobs/job_123/download",
        "test-jwt-token",
        { file: "page1.md" },
        "page1.md"
      );

      expect(result.data?.filename).toBe("page1.md");
    });

    it("decodes an RFC 5987 filename*=UTF-8'' form when present", async () => {
      const fetchMock = vi.fn().mockResolvedValue(
        new Response("content", {
          status: 200,
          headers: {
            "Content-Disposition":
              "attachment; filename*=UTF-8''r%C3%A9sultat.md",
          },
        })
      );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      const result = await apiClient.download(
        "/dashboard/jobs/job_123/download",
        "test-jwt-token",
        { file: "resultat.md" },
        "resultat.md"
      );

      expect(result.data?.filename).toBe("résultat.md");
    });

    it("surfaces the server-provided code and message on a non-2xx response (e.g. JOB_NOT_COMPLETE)", async () => {
      const fetchMock = vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            detail: { code: "JOB_NOT_COMPLETE", message: "Job job_123 is still running." },
          }),
          { status: 409 }
        )
      );
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      const result = await apiClient.download(
        "/dashboard/jobs/job_123/download",
        "test-jwt-token",
        { file: "page1.md" }
      );

      expect(result.error).toEqual({
        code: "JOB_NOT_COMPLETE",
        message: "Job job_123 is still running.",
      });
      expect(result.data).toBeUndefined();
    });

    it("returns a NETWORK_ERROR result when fetch itself rejects", async () => {
      const fetchMock = vi
        .fn()
        .mockRejectedValue(new TypeError("Failed to fetch"));
      global.fetch = fetchMock;

      const apiClient = await loadApiClient();
      const result = await apiClient.download(
        "/dashboard/jobs/job_123/download",
        "test-jwt-token",
        { file: "page1.md" }
      );

      expect(result.error).toEqual({
        code: "NETWORK_ERROR",
        message: "Failed to fetch",
      });
    });
  });
});
