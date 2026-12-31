import type { GithubOidcClaims } from "./policy.ts";

export interface JwkKey extends JsonWebKey {
  kid?: string;
  alg?: string;
  use?: string;
}

export interface JwksDocument {
  keys: JwkKey[];
}

interface JwtHeader {
  alg?: string;
  kid?: string;
  typ?: string;
}

const CLOCK_SKEW_SECONDS = 30;

function base64UrlToBytes(input: string): Uint8Array {
  if (!/^[A-Za-z0-9\-_]+$/.test(input)) {
    throw new Error("Invalid base64url characters");
  }
  const padded = input + "=".repeat((4 - (input.length % 4)) % 4);
  const base64 = padded.replace(/-/g, "+").replace(/_/g, "/");
  const binary = atob(base64);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    out[i] = binary.charCodeAt(i);
  }
  return out;
}

function decodeJsonSegment<T>(segment: string): T {
  const bytes = base64UrlToBytes(segment);
  const text = new TextDecoder().decode(bytes);
  return JSON.parse(text) as T;
}

function audienceMatches(aud: unknown, expected: string): boolean {
  if (typeof aud === "string") {
    return aud === expected;
  }
  if (Array.isArray(aud)) {
    return aud.some((item) => item === expected);
  }
  return false;
}

export async function verifyOidcJwt(
  token: string,
  options: {
    expectedIssuer: string;
    expectedAudience: string;
    getJwks: (forceRefresh: boolean) => Promise<JwksDocument>;
    nowSeconds?: number;
  },
): Promise<GithubOidcClaims> {
  const parts = token.split(".");
  if (parts.length !== 3) {
    throw new Error("Malformed JWT");
  }
  const [headerSeg, payloadSeg, sigSeg] = parts;

  const header = decodeJsonSegment<JwtHeader>(headerSeg);
  if (header.alg !== "RS256" || !header.kid) {
    throw new Error("Unsupported JWT algorithm or missing kid");
  }

  const claims = decodeJsonSegment<GithubOidcClaims>(payloadSeg);
  if (claims.iss !== options.expectedIssuer) {
    throw new Error("Invalid JWT issuer");
  }
  if (!audienceMatches(claims.aud, options.expectedAudience)) {
    throw new Error("Invalid JWT audience");
  }

  const now = options.nowSeconds ?? Math.floor(Date.now() / 1000);
  if (typeof claims.exp !== "number" || claims.exp < now - CLOCK_SKEW_SECONDS) {
    throw new Error("JWT has expired");
  }
  if (typeof claims.nbf === "number" && claims.nbf > now + CLOCK_SKEW_SECONDS) {
    throw new Error("JWT is not yet valid");
  }

  const findKey = async (forceRefresh: boolean): Promise<JwkKey | undefined> => {
    const jwks = await options.getJwks(forceRefresh);
    return jwks.keys?.find((k) => k.kid === header.kid && (!k.kty || k.kty === "RSA"));
  };

  let jwk = await findKey(false);
  if (!jwk) {
    jwk = await findKey(true);
  }
  if (!jwk) {
    throw new Error("Signing key not found in JWKS");
  }

  const cryptoKey = await crypto.subtle.importKey(
    "jwk",
    jwk,
    { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
    false,
    ["verify"],
  );

  const signingInput = new TextEncoder().encode(`${headerSeg}.${payloadSeg}`);
  const signature = base64UrlToBytes(sigSeg);
  const valid = await crypto.subtle.verify(
    { name: "RSASSA-PKCS1-v1_5" },
    cryptoKey,
    signature,
    signingInput,
  );
  if (!valid) {
    throw new Error("Invalid JWT signature");
  }

  return claims;
}
