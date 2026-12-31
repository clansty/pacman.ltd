export interface PublisherPolicy {
  github_repo: string;
  allowed_refs: string[];
  allowed_workflows: string[];
  allowed_pkgs: string[];
  allowed_arches: string[];
  allowed_provides?: string[];
  allowed_replaces?: string[];
  artifact_patterns?: string[];
}

export interface PublishersConfig {
  publishers: Record<string, PublisherPolicy>;
}

export interface GithubOidcClaims {
  iss?: string;
  aud?: string | string[];
  exp?: number;
  nbf?: number;
  repository?: string;
  ref?: string;
  event_name?: string;
  run_id?: string;
  job_workflow_ref?: string;
}

const ALLOWED_EVENTS = new Set(["push", "workflow_dispatch", "release"]);

export function globMatch(value: string, pattern: string): boolean {
  const escaped = pattern.replace(/[.+^${}()|[\]\\]/g, "\\$&");
  const regexStr = `^${escaped.replace(/\*/g, ".*").replace(/\?/g, ".")}$`;
  return new RegExp(regexStr).test(value);
}

export function authorizeOidcClaims(
  claims: GithubOidcClaims,
  config: PublishersConfig,
  requestedIssuer?: string,
): { ok: true; issuer: string; runId: string } | { ok: false; status: number; error: string } {
  const eventName = typeof claims.event_name === "string" ? claims.event_name : "";
  if (!ALLOWED_EVENTS.has(eventName)) {
    return { ok: false, status: 403, error: `Disallowed event_name: ${eventName || "missing"}` };
  }

  const runId = typeof claims.run_id === "string" ? claims.run_id : "";
  if (!/^\d+$/.test(runId)) {
    return { ok: false, status: 400, error: "Invalid or missing run_id claim" };
  }

  const repo = typeof claims.repository === "string" ? claims.repository : "";
  if (!repo) {
    return { ok: false, status: 403, error: "Missing repository claim" };
  }

  const publishers = config.publishers ?? {};
  let issuer = requestedIssuer?.trim() ?? "";
  let policy: PublisherPolicy | undefined;

  if (issuer) {
    policy = Object.prototype.hasOwnProperty.call(publishers, issuer) ? publishers[issuer] : undefined;
    if (!policy) {
      return { ok: false, status: 403, error: `Unknown publisher issuer: ${issuer}` };
    }
  } else {
    const matches = Object.entries(publishers).filter(
      ([, p]) => p.github_repo.toLowerCase() === repo.toLowerCase(),
    );
    if (matches.length !== 1) {
      return { ok: false, status: 403, error: "Unable to uniquely resolve publisher issuer" };
    }
    [issuer, policy] = matches[0];
  }

  if (policy.github_repo.toLowerCase() !== repo.toLowerCase()) {
    return { ok: false, status: 403, error: "Repository does not match publisher policy" };
  }

  const ref = typeof claims.ref === "string" ? claims.ref : "";
  if (!ref || !policy.allowed_refs.some((pat) => globMatch(ref, pat))) {
    return { ok: false, status: 403, error: `Disallowed ref: ${ref || "missing"}` };
  }

  if (policy.allowed_workflows.length > 0) {
    const jobWfRef = typeof claims.job_workflow_ref === "string" ? claims.job_workflow_ref : "";
    const repoLower = policy.github_repo.toLowerCase();
    const jobWfRefLower = jobWfRef.toLowerCase();
    const matched = policy.allowed_workflows.some((wf) =>
      globMatch(jobWfRefLower, `${repoLower}/${wf.toLowerCase()}@*`),
    );
    if (!matched) {
      return {
        ok: false,
        status: 403,
        error: `Disallowed job_workflow_ref: ${jobWfRef || "missing"}`,
      };
    }
  }

  return { ok: true, issuer, runId };
}
