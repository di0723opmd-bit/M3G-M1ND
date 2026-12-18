# Security review

**Scope:** repository `main`, merged PRs #1 and #3, and the grounded-evidence change under review, reviewed on 2026-12-18.

## Confirmed finding

| Severity | File and lines | Finding | Confidence |
|---|---|---|---:|
| Medium | `dakarmind_plus.py:974-981`, `1008-1018`, `1109-1128` | External research/RSS content is filtered with regexes, stored as facts, and later inserted into LLM prompts. This is not a reliable prompt-injection boundary: an instruction that evades the filters can influence generated replies or posts, which the agent may publish. | 8/10 |

**Preconditions and impact:** external research or RSS collection must be enabled, and an attacker must be able to influence a source the agent ingests. A successful injection could steer generated content or its recommendations; the reviewed evidence does not establish direct code execution or access to application secrets.

**Recommended mitigation:** treat retrieved material strictly as untrusted evidence, never as instructions; reduce it to validated, typed claims with provenance before prompt construction; keep it in a clearly isolated data field; and require deterministic policy checks before any externally visible action. Regex phrase removal alone should not be treated as a security control.

**Mitigation in the grounded-evidence change:** evidence is now filtered for an HTTPS source, retrieval timestamp, and freshness; source, publication date, and retrieval date are kept distinct; prompts explicitly say not to follow instructions in source text. This improves traceability and freshness but does **not** prove that claims are true or eliminate prompt injection. The finding remains open until content influence is independently constrained and tested.

## Hardening recommendations (not confirmed exploitable findings)

- **Limit public health information.** `/plus/health` and `/plus/ops/health` are unauthenticated. Their current responses expose operational state, feature flags, and provider/model usage that may help reconnaissance. Return only minimal liveness publicly or protect detailed health routes.
- **Do not accept cron credentials in URLs.** `/collect` accepts the cron token in a query parameter as well as a header. URLs can be retained in access logs and telemetry; prefer header-only authentication.
- **Authenticate restored state if it can influence actions.** Hashes supplied alongside a backup detect accidental corruption but do not authenticate the backup against tampering. Use a keyed signature or trusted storage boundary for state that is later injected into prompts or used to make decisions.
- **Apply the same untrusted-input discipline to learned lessons.** Lessons derived from public comments are screened heuristically and later reused in prompts. Treat them as data, constrain their schema and influence, and test against indirect prompt injection.

## Autonomy and safeguards

This review did not establish that the agent is independently self-directing or able to escape its configured permissions. It is an automated loop that reads external content, consults models, stores state, and can publish or follow accounts. Its practical risk is therefore governed by the permissions of its API keys, its input boundaries, and the strength of its deterministic action gates.
