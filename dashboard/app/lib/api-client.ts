const API_BASE_URL =
  typeof window !== "undefined"
    ? (window as any).__PARSIFY_API_URL || import.meta.env.VITE_PARSIFY_API_URL
    : import.meta.env.VITE_PARSIFY_API_URL;

interface ApiResponse<T> {
  data: T;
  error?: never;
}

interface ApiError {
  data?: never;
  error: {
    code: string;
    message: string;
  };
}

type ApiResult<T> = ApiResponse<T> | ApiError;

interface PaginatedResponse<T> {
  data: T[];
  meta: {
    page: number;
    per_page: number;
    total: number;
    total_pages: number;
  };
}

interface DownloadedFile {
  blob: Blob;
  filename: string;
}

interface DownloadResponse {
  data: DownloadedFile;
  error?: never;
}

type DownloadResult = DownloadResponse | ApiError;

export type { ApiResult, PaginatedResponse, DownloadedFile, DownloadResult };

async function fetchApi<T>(
  path: string,
  options: {
    method?: string;
    body?: unknown;
    token?: string | null;
    params?: Record<string, string | number | undefined>;
  } = {}
): Promise<ApiResult<T>> {
  const { method = "GET", body, token, params } = options;

  let url = `${API_BASE_URL}/api/v1${path}`;

  if (params) {
    const searchParams = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) {
      if (value !== undefined) {
        searchParams.set(key, String(value));
      }
    }
    const qs = searchParams.toString();
    if (qs) {
      url += `?${qs}`;
    }
  }

  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };

  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }

  try {
    const response = await fetch(url, {
      method,
      headers,
      body: body ? JSON.stringify(body) : undefined,
    });

    if (!response.ok) {
      const errorData = await response.json().catch(() => null);
      return {
        error: {
          code: errorData?.detail?.code || `HTTP_${response.status}`,
          message:
            errorData?.detail?.message ||
            errorData?.detail ||
            `Request failed with status ${response.status}`,
        },
      };
    }

    const data = await response.json();
    return { data: data.data ?? data };
  } catch (err) {
    return {
      error: {
        code: "NETWORK_ERROR",
        message:
          err instanceof Error ? err.message : "Network request failed",
      },
    };
  }
}

/**
 * Extracts a filename from a `Content-Disposition` response header, trying
 * the RFC 5987 `filename*=UTF-8''...` form first (correctly encodes non-ASCII
 * names) and falling back to a plain quoted or bare `filename=...` token.
 * Returns *fallback* when the header is absent or unparseable — this is a
 * legitimate system-boundary default (the download itself already
 * succeeded; only the suggested save-name is uncertain), not a masked
 * failure.
 */
function extractFilename(response: Response, fallback: string): string {
  const disposition = response.headers.get("content-disposition");
  if (!disposition) return fallback;

  const utf8Match = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1]);
    } catch {
      // Malformed percent-encoding — fall through to the simpler patterns.
    }
  }

  const quotedMatch = /filename="([^"]*)"/i.exec(disposition);
  if (quotedMatch?.[1]) return quotedMatch[1];

  const bareMatch = /filename=([^;]+)/i.exec(disposition);
  if (bareMatch?.[1]) return bareMatch[1].trim();

  return fallback;
}

/**
 * Downloads a binary response (job result files) as a `Blob` rather than
 * JSON. Deliberately a separate code path from `fetchApi` rather than a
 * generic-body refactor of it: sharing one function across
 * `response.json()`/`response.blob()` would either weaken `fetchApi`'s
 * already-tested behavior or force a body-type switch through its call
 * sites. The URL-building and non-2xx error normalization are intentionally
 * duplicated in small form here to keep `fetchApi` (and its existing test
 * coverage) untouched.
 */
async function downloadApi(
  path: string,
  options: {
    token?: string | null;
    params?: Record<string, string | number | undefined>;
    fallbackFilename?: string;
  } = {}
): Promise<DownloadResult> {
  const { token, params, fallbackFilename = "download" } = options;

  let url = `${API_BASE_URL}/api/v1${path}`;

  if (params) {
    const searchParams = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) {
      if (value !== undefined) {
        searchParams.set(key, String(value));
      }
    }
    const qs = searchParams.toString();
    if (qs) {
      url += `?${qs}`;
    }
  }

  const headers: Record<string, string> = {};
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }

  try {
    const response = await fetch(url, { method: "GET", headers });

    if (!response.ok) {
      const errorData = await response.json().catch(() => null);
      return {
        error: {
          code: errorData?.detail?.code || `HTTP_${response.status}`,
          message:
            errorData?.detail?.message ||
            errorData?.detail ||
            `Request failed with status ${response.status}`,
        },
      };
    }

    const blob = await response.blob();
    return { data: { blob, filename: extractFilename(response, fallbackFilename) } };
  } catch (err) {
    return {
      error: {
        code: "NETWORK_ERROR",
        message:
          err instanceof Error ? err.message : "Network request failed",
      },
    };
  }
}

export const apiClient = {
  get<T>(
    path: string,
    token?: string | null,
    params?: Record<string, string | number | undefined>
  ) {
    return fetchApi<T>(path, { token, params });
  },

  post<T>(path: string, body: unknown, token?: string | null) {
    return fetchApi<T>(path, { method: "POST", body, token });
  },

  delete<T>(path: string, token?: string | null) {
    return fetchApi<T>(path, { method: "DELETE", token });
  },

  /**
   * Downloads a file (e.g. a job result file) as a `Blob` + suggested
   * filename rather than parsing the response as JSON. *fallbackFilename*
   * is used when the server response has no (or an unparseable)
   * `Content-Disposition` header.
   */
  download(
    path: string,
    token?: string | null,
    params?: Record<string, string | number | undefined>,
    fallbackFilename?: string
  ) {
    return downloadApi(path, { token, params, fallbackFilename });
  },
};
