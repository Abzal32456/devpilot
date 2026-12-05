import type { User } from "@devpilot/shared-types";

import { auth } from "@/auth";
import { mintApiToken } from "@/lib/api-token";

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
    public readonly code?: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

const apiUrl = () => process.env.API_URL ?? "http://localhost:8000";

/**
 * Server-side only: calls FastAPI on behalf of the signed-in user and returns the raw Response
 * (non-2xx included). Throws ApiError(401) when there is no session.
 */
export async function apiRequest(path: string, init: RequestInit = {}): Promise<Response> {
  const session = await auth();
  if (!session?.user?.githubId) {
    throw new ApiError(401, "Not authenticated", "unauthenticated");
  }

  const token = await mintApiToken({
    githubId: session.user.githubId,
    login: session.user.login,
    name: session.user.name,
    email: session.user.email,
    image: session.user.image,
  });

  return fetch(`${apiUrl()}${path}`, {
    ...init,
    headers: { ...(init.headers as Record<string, string> | undefined), Authorization: `Bearer ${token}` },
    cache: "no-store",
  });
}

/** The API's unified error body is {"error": {"code", "message"}}; fall back to a generic message. */
async function toApiError(res: Response, path: string): Promise<ApiError> {
  try {
    const body = (await res.json()) as { error?: { code?: string; message?: string } };
    if (body.error?.message) return new ApiError(res.status, body.error.message, body.error.code);
  } catch {
    // not JSON: use the generic message below
  }
  return new ApiError(res.status, `API ${res.status} on ${path}`);
}

/** Server-side only: JSON in, JSON out; 204 gives undefined. Non-2xx throws ApiError. */
export async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await apiRequest(path, init);
  if (!res.ok) throw await toApiError(res, path);
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export const getMe = () => apiFetch<User>("/api/me");
