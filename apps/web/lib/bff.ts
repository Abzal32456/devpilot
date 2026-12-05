import { ApiError, apiRequest } from "@/lib/api";

/**
 * Backend-for-frontend: the browser talks to these Next.js routes, they talk to FastAPI with a
 * short-lived token minted server-side. The browser never sees the API token or the API's address.
 */

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const FILE_QUERY = ["limit", "offset", "after_path"] as const;

const errorResponse = (status: number, code: string, message: string) =>
  Response.json({ error: { code, message } }, { status });

/** Path segment for a repo id; null when it is not a UUID (so it can never rewrite the API path). */
export function repoPath(id: string, suffix = ""): string | null {
  return UUID.test(id) ? `/api/repos/${id.toLowerCase()}${suffix}` : null;
}

/** State-changing requests must come from this site itself (cookie auth + CSRF defence in depth). */
export function isSameOrigin(request: Request): boolean {
  const origin = request.headers.get("origin");
  if (!origin) return false;
  const host = request.headers.get("x-forwarded-host") ?? request.headers.get("host");
  try {
    return new URL(origin).host === host;
  } catch {
    return false;
  }
}

export async function proxyToApi(
  request: Request,
  apiPath: string | null,
  options: { forwardQuery?: readonly string[] } = {},
): Promise<Response> {
  if (apiPath === null) return errorResponse(404, "not_found", "Repository not found.");

  const mutating = !["GET", "HEAD"].includes(request.method);
  if (mutating && !isSameOrigin(request)) {
    return errorResponse(403, "forbidden_origin", "Cross-site requests are not allowed.");
  }

  const query = new URLSearchParams();
  const incoming = new URL(request.url).searchParams;
  for (const key of options.forwardQuery ?? []) {
    const value = incoming.get(key);
    if (value !== null) query.set(key, value);
  }
  const qs = query.toString();

  const init: RequestInit = { method: request.method };
  if (request.method === "POST") {
    init.headers = { "Content-Type": "application/json" };
    const body = await request.text();
    if (body) init.body = body;
  }

  try {
    const upstream = await apiRequest(qs ? `${apiPath}?${qs}` : apiPath, init);
    return new Response(upstream.status === 204 ? null : await upstream.text(), {
      status: upstream.status,
      headers: { "Content-Type": upstream.headers.get("content-type") ?? "application/json" },
    });
  } catch (e) {
    if (e instanceof ApiError && e.status === 401) {
      return errorResponse(401, "unauthenticated", "Please sign in again.");
    }
    return errorResponse(502, "api_unreachable", "The API is unreachable. Try again later.");
  }
}

export { FILE_QUERY };
