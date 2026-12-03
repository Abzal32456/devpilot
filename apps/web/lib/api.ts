import type { User } from "@devpilot/shared-types";

import { auth } from "@/auth";
import { mintApiToken } from "@/lib/api-token";

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

const apiUrl = () => process.env.API_URL ?? "http://localhost:8000";

/** Server-side only: calls FastAPI on behalf of the signed-in user. */
export async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const session = await auth();
  if (!session?.user?.githubId) {
    throw new ApiError(401, "Not authenticated");
  }

  const token = await mintApiToken({
    githubId: session.user.githubId,
    login: session.user.login,
    name: session.user.name,
    email: session.user.email,
    image: session.user.image,
  });

  const res = await fetch(`${apiUrl()}${path}`, {
    ...init,
    headers: { ...init.headers, Authorization: `Bearer ${token}` },
    cache: "no-store",
  });
  if (!res.ok) {
    throw new ApiError(res.status, `API ${res.status} on ${path}`);
  }
  return (await res.json()) as T;
}

export const getMe = () => apiFetch<User>("/api/me");
