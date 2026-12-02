import { SignJWT } from "jose";

export const API_TOKEN_ISSUER = "devpilot-web";
export const API_TOKEN_AUDIENCE = "devpilot-api";
const DEFAULT_TTL_SECONDS = 300;

export interface ApiTokenClaims {
  githubId: string;
  login: string;
  name?: string | null;
  email?: string | null;
  image?: string | null;
}

/**
 * Mint the short-lived HS256 token the FastAPI backend verifies (AUTH_JWT_SECRET is shared).
 * Auth.js's own session cookie is encrypted and opaque to the API, so we sign a separate token.
 */
export async function mintApiToken(
  claims: ApiTokenClaims,
  options: { secret?: string; ttlSeconds?: number } = {},
): Promise<string> {
  const secret = options.secret ?? process.env.AUTH_JWT_SECRET;
  if (!secret || secret.length < 32) {
    throw new Error("AUTH_JWT_SECRET must be set and at least 32 characters long");
  }

  const payload: Record<string, string> = { login: claims.login };
  if (claims.name) payload.name = claims.name;
  if (claims.email) payload.email = claims.email;
  if (claims.image) payload.picture = claims.image;

  return new SignJWT(payload)
    .setProtectedHeader({ alg: "HS256" })
    .setSubject(claims.githubId)
    .setIssuer(API_TOKEN_ISSUER)
    .setAudience(API_TOKEN_AUDIENCE)
    .setIssuedAt()
    .setExpirationTime(`${options.ttlSeconds ?? DEFAULT_TTL_SECONDS}s`)
    .sign(new TextEncoder().encode(secret));
}
