import { type JwksDocument, verifyOidcJwt } from "./oidc.ts";
import { type PublishersConfig, authorizeOidcClaims } from "./policy.ts";

type WorkerEnv = Env & {
  GITHUB_DISPATCH_TOKEN: string;
};

const MAX_BODY_BYTES = 8192;
const JWKS_CACHE_TTL_SECONDS = 3600;
const POLICY_CACHE_TTL_SECONDS = 60;

function jsonResponse(status: number, body: Record<string, unknown>): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

async function fetchCachedJson<T>(
  url: string,
  ttlSeconds: number,
  forceRefresh: boolean,
  ctx: ExecutionContext,
): Promise<T> {
  const cache = caches.default;
  const cacheKey = new Request(url, { method: "GET" });

  if (!forceRefresh) {
    const cached = await cache.match(cacheKey);
    if (cached) {
      return (await cached.json()) as T;
    }
  }

  const upstream = await fetch(url, {
    headers: {
      Accept: "application/json",
      "User-Agent": "pacman-ltd-ingest",
    },
  });
  if (!upstream.ok) {
    throw new Error(`Upstream fetch failed (${upstream.status}) for ${url}`);
  }

  const data = (await upstream.json()) as T;
  const toCache = new Response(JSON.stringify(data), {
    headers: {
      "Content-Type": "application/json",
      "Cache-Control": `public, max-age=${ttlSeconds}`,
    },
  });
  ctx.waitUntil(cache.put(cacheKey, toCache));
  return data;
}

async function readOptionalIssuer(request: Request): Promise<string | undefined> {
  const contentLength = Number(request.headers.get("Content-Length") ?? "0");
  if (contentLength > MAX_BODY_BYTES) {
    throw new Error("BODY_TOO_LARGE");
  }
  const raw = await request.text();
  if (!raw.trim()) {
    return undefined;
  }
  if (raw.length > MAX_BODY_BYTES) {
    throw new Error("BODY_TOO_LARGE");
  }
  const parsed = JSON.parse(raw) as unknown;
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    throw new Error("INVALID_BODY");
  }
  const issuer = (parsed as Record<string, unknown>).issuer;
  if (issuer === undefined || issuer === null || issuer === "") {
    return undefined;
  }
  if (typeof issuer !== "string") {
    throw new Error("INVALID_BODY");
  }
  return issuer;
}

async function handleGithubIngest(
  request: Request,
  env: WorkerEnv,
  ctx: ExecutionContext,
): Promise<Response> {
  const authHeader = request.headers.get("Authorization") ?? "";
  const match = /^Bearer\s+(.+)$/i.exec(authHeader);
  if (!match) {
    return jsonResponse(401, { ok: false, error: "Missing Bearer OIDC token" });
  }
  const oidcToken = match[1].trim();

  let requestedIssuer: string | undefined;
  try {
    requestedIssuer = await readOptionalIssuer(request);
  } catch (err) {
    const code = err instanceof Error ? err.message : "";
    if (code === "BODY_TOO_LARGE") {
      return jsonResponse(413, { ok: false, error: "Request body too large" });
    }
    return jsonResponse(400, { ok: false, error: "Invalid JSON body" });
  }

  const jwksUrl = `${env.OIDC_ISSUER.replace(/\/$/, "")}/.well-known/jwks`;
  let claims;
  try {
    claims = await verifyOidcJwt(oidcToken, {
      expectedIssuer: env.OIDC_ISSUER,
      expectedAudience: env.OIDC_AUDIENCE,
      getJwks: (forceRefresh) =>
        fetchCachedJson<JwksDocument>(jwksUrl, JWKS_CACHE_TTL_SECONDS, forceRefresh, ctx),
    });
  } catch (err) {
    const message = err instanceof Error ? err.message : "Token verification failed";
    console.error(JSON.stringify({ event: "oidc_verify_failed", message }));
    return jsonResponse(401, { ok: false, error: message });
  }

  let config: PublishersConfig;
  try {
    config = await fetchCachedJson<PublishersConfig>(
      env.PUBLISHERS_CONFIG_URL,
      POLICY_CACHE_TTL_SECONDS,
      false,
      ctx,
    );
  } catch (err) {
    const message = err instanceof Error ? err.message : "Policy fetch failed";
    console.error(JSON.stringify({ event: "policy_fetch_failed", message }));
    return jsonResponse(502, { ok: false, error: "Failed to load publisher policy" });
  }

  const authz = authorizeOidcClaims(claims, config, requestedIssuer);
  if (!authz.ok) {
    console.log(
      JSON.stringify({
        event: "ingest_denied",
        repository: claims.repository,
        ref: claims.ref,
        reason: authz.error,
      }),
    );
    return jsonResponse(authz.status, { ok: false, error: authz.error });
  }

  if (!env.GITHUB_DISPATCH_TOKEN) {
    console.error(JSON.stringify({ event: "missing_dispatch_token" }));
    return jsonResponse(500, { ok: false, error: "Server dispatch token not configured" });
  }

  const dispatchUrl = `https://api.github.com/repos/${env.TARGET_REPO}/actions/workflows/${env.TARGET_WORKFLOW}/dispatches`;
  const dispatchResp = await fetch(dispatchUrl, {
    method: "POST",
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${env.GITHUB_DISPATCH_TOKEN}`,
      "User-Agent": "pacman-ltd-ingest",
      "X-GitHub-Api-Version": "2022-11-28",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      ref: env.TARGET_REF,
      inputs: {
        external_issuer: authz.issuer,
        external_run_id: authz.runId,
      },
    }),
  });

  if (!dispatchResp.ok) {
    console.error(
      JSON.stringify({
        event: "dispatch_failed",
        status: dispatchResp.status,
        issuer: authz.issuer,
        run_id: authz.runId,
      }),
    );
    return jsonResponse(502, { ok: false, error: "Failed to dispatch publish workflow" });
  }

  console.log(
    JSON.stringify({
      event: "ingest_dispatched",
      issuer: authz.issuer,
      repository: claims.repository,
      ref: claims.ref,
      run_id: authz.runId,
    }),
  );

  return jsonResponse(202, {
    ok: true,
    issuer: authz.issuer,
    run_id: authz.runId,
    dispatched: true,
  });
}

export default {
  async fetch(request: Request, env: WorkerEnv, ctx: ExecutionContext): Promise<Response> {
    try {
      const url = new URL(request.url);
      if (request.method === "GET" && url.pathname === "/health") {
        return jsonResponse(200, { ok: true });
      }
      if (request.method === "POST" && url.pathname === "/ingest/github") {
        return await handleGithubIngest(request, env, ctx);
      }
      return jsonResponse(404, { ok: false, error: "Not found" });
    } catch (err) {
      const message = err instanceof Error ? err.message : "Internal error";
      console.error(JSON.stringify({ event: "unhandled_error", message }));
      return jsonResponse(500, { ok: false, error: "Internal server error" });
    }
  },
};
