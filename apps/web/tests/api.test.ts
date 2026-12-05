import { jwtVerify } from "jose";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const SECRET = "test-secret-that-is-definitely-32-chars-long";

const authMock = vi.fn();
vi.mock("@/auth", () => ({ auth: () => authMock() }));

import { ApiError, apiFetch } from "@/lib/api";

const session = {
  user: { githubId: "42", login: "octocat", name: "Octo", email: "o@x.dev", image: null },
};

describe("apiFetch", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    process.env.AUTH_JWT_SECRET = SECRET;
    process.env.API_URL = "http://api.test";
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  it("rejects when there is no session, without calling the API", async () => {
    authMock.mockResolvedValue(null);
    await expect(apiFetch("/api/me")).rejects.toMatchObject({ status: 401 });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("calls the API with a verifiable bearer token", async () => {
    authMock.mockResolvedValue(session);
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ id: "u1" }), { status: 200 }));

    const result = await apiFetch<{ id: string }>("/api/me");

    expect(result).toEqual({ id: "u1" });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://api.test/api/me");
    const bearer = (init.headers as Record<string, string>).Authorization;
    expect(bearer).toMatch(/^Bearer /);
    const { payload } = await jwtVerify(
      bearer.replace("Bearer ", ""),
      new TextEncoder().encode(SECRET),
    );
    expect(payload.sub).toBe("42");
    expect(payload.login).toBe("octocat");
  });

  it("turns non-2xx responses into ApiError", async () => {
    authMock.mockResolvedValue(session);
    fetchMock.mockResolvedValue(new Response("nope", { status: 503 }));
    const err: unknown = await apiFetch("/api/me").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(503);
  });

  it("uses the API's unified error message and code", async () => {
    authMock.mockResolvedValue(session);
    fetchMock.mockResolvedValue(
      Response.json({ error: { code: "not_found", message: "Repository not found." } }, { status: 404 }),
    );
    const err = await apiFetch("/api/repos/x").catch((e: unknown) => e);
    expect(err).toMatchObject({ status: 404, code: "not_found", message: "Repository not found." });
  });

  it("returns undefined for 204", async () => {
    authMock.mockResolvedValue(session);
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
    await expect(apiFetch("/api/repos/x", { method: "DELETE" })).resolves.toBeUndefined();
  });
});
