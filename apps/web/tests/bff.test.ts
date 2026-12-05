import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const SECRET = "test-secret-that-is-definitely-32-chars-long";
const authMock = vi.fn();
vi.mock("@/auth", () => ({ auth: () => authMock() }));

import { FILE_QUERY, isSameOrigin, proxyToApi, repoPath } from "@/lib/bff";

const ID = "3f2b8c1e-9d4a-4b6e-8f10-1a2b3c4d5e6f";
const session = {
  user: { githubId: "42", login: "octocat", name: "Octo", email: "o@x.dev", image: null },
};
const SITE = "http://app.test";

const req = (method: string, path: string, init: { body?: string; origin?: string | null } = {}) =>
  new Request(`${SITE}${path}`, {
    method,
    body: init.body,
    headers: {
      host: "app.test",
      ...(init.origin === null ? {} : { origin: init.origin ?? SITE }),
    },
  });

describe("repoPath", () => {
  it("accepts a UUID and rejects anything that could rewrite the API path", () => {
    expect(repoPath(ID, "/files")).toBe(`/api/repos/${ID}/files`);
    expect(repoPath(ID.toUpperCase())).toBe(`/api/repos/${ID}`);
    for (const bad of ["..", "../me", "a/b", "1", ID + "/x", `${ID}?x=1`, ""]) {
      expect(repoPath(bad)).toBeNull();
    }
  });
});

describe("isSameOrigin", () => {
  it("requires an Origin equal to the host", () => {
    expect(isSameOrigin(req("POST", "/x"))).toBe(true);
    expect(isSameOrigin(req("POST", "/x", { origin: "http://evil.test" }))).toBe(false);
    expect(isSameOrigin(req("POST", "/x", { origin: null }))).toBe(false);
    expect(isSameOrigin(req("POST", "/x", { origin: "not a url" }))).toBe(false);
  });
});

describe("proxyToApi", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    process.env.AUTH_JWT_SECRET = SECRET;
    process.env.API_URL = "http://api.test";
    authMock.mockResolvedValue(session);
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  it("forwards the API's status and body untouched, with a bearer token the browser never sees", async () => {
    fetchMock.mockResolvedValue(
      Response.json({ error: { code: "repo_limit_reached", message: "Too many." } }, { status: 429 }),
    );
    const res = await proxyToApi(req("POST", "/api/repos", { body: '{"url":"u"}' }), "/api/repos");
    expect(res.status).toBe(429);
    expect(await res.json()).toEqual({ error: { code: "repo_limit_reached", message: "Too many." } });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://api.test/api/repos");
    expect(init.method).toBe("POST");
    expect(init.body).toBe('{"url":"u"}');
    expect(init.headers.Authorization).toMatch(/^Bearer /);
    expect(init.headers["Content-Type"]).toBe("application/json");
  });

  it("passes 204 through with no body", async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
    const res = await proxyToApi(req("DELETE", `/api/repos/${ID}`), `/api/repos/${ID}`);
    expect(res.status).toBe(204);
    expect(await res.text()).toBe("");
  });

  it("forwards only the whitelisted query parameters", async () => {
    fetchMock.mockResolvedValue(Response.json({ items: [] }));
    const path = `/api/repos/${ID}/files?limit=5&after_path=a%2Fb&evil=1&offset=2`;
    await proxyToApi(req("GET", path), `/api/repos/${ID}/files`, { forwardQuery: FILE_QUERY });
    const url = new URL(fetchMock.mock.calls[0][0]);
    expect(Object.fromEntries(url.searchParams)).toEqual({ limit: "5", after_path: "a/b", offset: "2" });
  });

  it.each(["POST", "DELETE"])("refuses a cross-site or origin-less %s without calling the API", async (method) => {
    for (const origin of ["http://evil.test", null]) {
      const res = await proxyToApi(req(method, "/api/repos", { origin }), "/api/repos");
      expect(res.status).toBe(403);
      expect((await res.json()).error.code).toBe("forbidden_origin");
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("allows GET without an Origin header", async () => {
    fetchMock.mockResolvedValue(Response.json({ items: [] }));
    const res = await proxyToApi(req("GET", "/api/repos", { origin: null }), "/api/repos");
    expect(res.status).toBe(200);
  });

  it("answers 404 for a bad repo id without calling the API", async () => {
    const res = await proxyToApi(req("GET", "/api/repos/x"), repoPath("../me"));
    expect(res.status).toBe(404);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("answers 401 in the unified format when there is no session", async () => {
    authMock.mockResolvedValue(null);
    const res = await proxyToApi(req("GET", "/api/repos"), "/api/repos");
    expect(res.status).toBe(401);
    expect((await res.json()).error.code).toBe("unauthenticated");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("answers 502 when the API is unreachable, without leaking its address", async () => {
    fetchMock.mockRejectedValue(new Error("connect ECONNREFUSED api.test:8000"));
    const res = await proxyToApi(req("GET", "/api/repos"), "/api/repos");
    expect(res.status).toBe(502);
    const text = JSON.stringify(await res.json());
    expect(text).toContain("api_unreachable");
    expect(text).not.toContain("api.test");
  });
});
