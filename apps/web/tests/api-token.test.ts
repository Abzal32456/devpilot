import { jwtVerify } from "jose";
import { describe, expect, it } from "vitest";

import { API_TOKEN_AUDIENCE, API_TOKEN_ISSUER, mintApiToken } from "@/lib/api-token";

const SECRET = "test-secret-that-is-definitely-32-chars-long";
const key = new TextEncoder().encode(SECRET);

describe("mintApiToken", () => {
  it("signs a token the API can verify, with the expected claims", async () => {
    const token = await mintApiToken(
      { githubId: "12345", login: "octocat", name: "The Octocat", image: "https://img/x.png" },
      { secret: SECRET },
    );
    const { payload } = await jwtVerify(token, key, {
      issuer: API_TOKEN_ISSUER,
      audience: API_TOKEN_AUDIENCE,
      algorithms: ["HS256"],
    });
    expect(payload.sub).toBe("12345");
    expect(payload.login).toBe("octocat");
    expect(payload.name).toBe("The Octocat");
    expect(payload.picture).toBe("https://img/x.png");
    expect(payload.email).toBeUndefined();
    expect(payload.exp! - payload.iat!).toBe(300);
  });

  it("honours a custom ttl", async () => {
    const token = await mintApiToken(
      { githubId: "1", login: "a" },
      { secret: SECRET, ttlSeconds: 60 },
    );
    const { payload } = await jwtVerify(token, key);
    expect(payload.exp! - payload.iat!).toBe(60);
  });

  it("refuses a missing or short secret", async () => {
    await expect(
      mintApiToken({ githubId: "1", login: "a" }, { secret: "short" }),
    ).rejects.toThrow(/AUTH_JWT_SECRET/);
  });
});
