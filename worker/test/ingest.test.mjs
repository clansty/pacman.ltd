import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { test } from "node:test";

import { verifyOidcJwt } from "../src/oidc.ts";
import { authorizeOidcClaims } from "../src/policy.ts";

const subtle = webcrypto.subtle;

function toBase64Url(bytes) {
  return Buffer.from(bytes)
    .toString("base64")
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

async function signJwt(privateKey, header, payload) {
  const headerSeg = toBase64Url(JSON.stringify(header));
  const payloadSeg = toBase64Url(JSON.stringify(payload));
  const data = new TextEncoder().encode(`${headerSeg}.${payloadSeg}`);
  const sig = await subtle.sign({ name: "RSASSA-PKCS1-v1_5" }, privateKey, data);
  return `${headerSeg}.${payloadSeg}.${toBase64Url(new Uint8Array(sig))}`;
}

test("verifyOidcJwt accepts valid RS256 token and rejects tampered/invalid ones", async () => {
  const pair = await subtle.generateKey(
    {
      name: "RSASSA-PKCS1-v1_5",
      modulusLength: 2048,
      publicExponent: new Uint8Array([1, 0, 1]),
      hash: "SHA-256",
    },
    true,
    ["sign", "verify"],
  );
  const pubJwk = await subtle.exportKey("jwk", pair.publicKey);
  pubJwk.kid = "test-kid-1";
  const jwks = { keys: [pubJwk] };
  const now = 1_700_000_000;

  const validToken = await signJwt(
    pair.privateKey,
    { alg: "RS256", kid: "test-kid-1", typ: "JWT" },
    {
      iss: "https://token.actions.githubusercontent.com",
      aud: "https://ingest.pacman.ltd",
      exp: now + 300,
      nbf: now - 10,
      repository: "Icalingua-plus-plus/Icalingua-plus-plus",
      ref: "refs/heads/develop",
      event_name: "push",
      run_id: "123456",
      job_workflow_ref:
        "Icalingua-plus-plus/Icalingua-plus-plus/.github/workflows/main.yml@refs/heads/develop",
    },
  );

  const claims = await verifyOidcJwt(validToken, {
    expectedIssuer: "https://token.actions.githubusercontent.com",
    expectedAudience: "https://ingest.pacman.ltd",
    getJwks: async () => jwks,
    nowSeconds: now,
  });
  assert.equal(claims.run_id, "123456");

  // 错 audience
  await assert.rejects(
    verifyOidcJwt(validToken, {
      expectedIssuer: "https://token.actions.githubusercontent.com",
      expectedAudience: "https://other.example.com",
      getJwks: async () => jwks,
      nowSeconds: now,
    }),
    /audience/i,
  );

  // 已过期
  await assert.rejects(
    verifyOidcJwt(validToken, {
      expectedIssuer: "https://token.actions.githubusercontent.com",
      expectedAudience: "https://ingest.pacman.ltd",
      getJwks: async () => jwks,
      nowSeconds: now + 400,
    }),
    /expired/i,
  );

  // 篡改 payload
  const [h, , s] = validToken.split(".");
  const tamperedPayload = toBase64Url(
    JSON.stringify({
      iss: "https://token.actions.githubusercontent.com",
      aud: "https://ingest.pacman.ltd",
      exp: now + 300,
      repository: "evil/repo",
      run_id: "999",
    }),
  );
  await assert.rejects(
    verifyOidcJwt(`${h}.${tamperedPayload}.${s}`, {
      expectedIssuer: "https://token.actions.githubusercontent.com",
      expectedAudience: "https://ingest.pacman.ltd",
      getJwks: async () => jwks,
      nowSeconds: now,
    }),
    /signature/i,
  );

  // 非 RS256 算法
  const hsToken = `${toBase64Url(JSON.stringify({ alg: "HS256", kid: "test-kid-1" }))}.${tamperedPayload}.${s}`;
  await assert.rejects(
    verifyOidcJwt(hsToken, {
      expectedIssuer: "https://token.actions.githubusercontent.com",
      expectedAudience: "https://ingest.pacman.ltd",
      getJwks: async () => jwks,
      nowSeconds: now,
    }),
    /algorithm/i,
  );
});

test("authorizeOidcClaims enforces repo, ref, event and workflow allowlists", () => {
  const config = {
    publishers: {
      "icalingua-plus-plus": {
        github_repo: "Icalingua-plus-plus/Icalingua-plus-plus",
        allowed_refs: ["refs/tags/v*", "refs/heads/develop", "refs/heads/main"],
        allowed_workflows: [".github/workflows/main.yml"],
        allowed_pkgs: ["icalingua++", "icalingua++-beta"],
        allowed_arches: ["x86_64", "aarch64"],
      },
    },
  };

  const ok = authorizeOidcClaims(
    {
      repository: "Icalingua-plus-plus/Icalingua-plus-plus",
      ref: "refs/tags/v2.26.10",
      event_name: "push",
      run_id: "52926534744",
      job_workflow_ref:
        "Icalingua-plus-plus/Icalingua-plus-plus/.github/workflows/main.yml@refs/tags/v2.26.10",
    },
    config,
    "icalingua-plus-plus",
  );
  assert.deepEqual(ok, { ok: true, issuer: "icalingua-plus-plus", runId: "52926534744" });

  // 不传 issuer 也能唯一解析
  const okAuto = authorizeOidcClaims(
    {
      repository: "icalingua-plus-plus/icalingua-plus-plus",
      ref: "refs/heads/develop",
      event_name: "workflow_dispatch",
      run_id: "42",
      job_workflow_ref:
        "Icalingua-plus-plus/Icalingua-plus-plus/.github/workflows/main.yml@refs/heads/develop",
    },
    config,
  );
  assert.deepEqual(okAuto, { ok: true, issuer: "icalingua-plus-plus", runId: "42" });

  // pull_request 拒绝
  const badEvent = authorizeOidcClaims(
    {
      repository: "Icalingua-plus-plus/Icalingua-plus-plus",
      ref: "refs/heads/develop",
      event_name: "pull_request",
      run_id: "42",
      job_workflow_ref:
        "Icalingua-plus-plus/Icalingua-plus-plus/.github/workflows/main.yml@refs/heads/develop",
    },
    config,
    "icalingua-plus-plus",
  );
  assert.equal(badEvent.ok, false);
  assert.equal(badEvent.status, 403);

  // 非白名单分支拒绝
  const badRef = authorizeOidcClaims(
    {
      repository: "Icalingua-plus-plus/Icalingua-plus-plus",
      ref: "refs/heads/feature/evil",
      event_name: "push",
      run_id: "42",
      job_workflow_ref:
        "Icalingua-plus-plus/Icalingua-plus-plus/.github/workflows/main.yml@refs/heads/feature/evil",
    },
    config,
    "icalingua-plus-plus",
  );
  assert.equal(badRef.ok, false);
  assert.equal(badRef.status, 403);

  // 非白名单 workflow 拒绝
  const badWf = authorizeOidcClaims(
    {
      repository: "Icalingua-plus-plus/Icalingua-plus-plus",
      ref: "refs/heads/develop",
      event_name: "push",
      run_id: "42",
      job_workflow_ref:
        "Icalingua-plus-plus/Icalingua-plus-plus/.github/workflows/other.yml@refs/heads/develop",
    },
    config,
    "icalingua-plus-plus",
  );
  assert.equal(badWf.ok, false);
  assert.equal(badWf.status, 403);

  // 跨仓库冒用拒绝
  const badRepo = authorizeOidcClaims(
    {
      repository: "attacker/fork",
      ref: "refs/heads/develop",
      event_name: "push",
      run_id: "42",
      job_workflow_ref: "attacker/fork/.github/workflows/main.yml@refs/heads/develop",
    },
    config,
    "icalingua-plus-plus",
  );
  assert.equal(badRepo.ok, false);
  assert.equal(badRepo.status, 403);
});
