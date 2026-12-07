# Guardrails and Hooks

The runtime supplies hook points before and after model calls and tool execution. Each hook point can run an ordered middleware chain. BLOCK stops the chain at the originating stage. SANITIZE passes modified data to later stages. See [Middleware chain](#middleware-chain-and-tool-policy) for decision handling.

> **Outbound detection** — the policy-driven PII/secrets/content scanning engine that powers PII masking and tool-result sanitization today is the [DLP engine](dlp.md). It plugs into these same hooks (plus the MCP egress filter) with configurable per-entity actions (`ALLOW`/`MASK`/`BLOCK`/`AUDIT`). Read [DLP](dlp.md) for the detection-and-policy layer; this page covers the hook interception points themselves.

---

## The four hook points

Each model and tool operation has a pre-call hook and a post-call hook.

| Hook | Fires | Typical use |
|------|-------|-------------|
| **PreLLMHook** | Before messages are sent to the LLM | PII masking on the prompt, prompt-injection detection, token-budget enforcement |
| **PostLLMHook** | After the LLM returns a response | Content filtering, response redaction, toxic-output blocking |
| **PreToolHook** | Before a tool is invoked | Permission check, risk-level gating, argument validation |
| **PostToolHook** | After a tool returns | Result auditing, sensitive-output redaction, side-effect logging |

```
           ┌─ PreLLMHook ─┐   ┌─ PostLLMHook ─┐
LLM call → │              │ → │                │ → response used
           └──────────────┘   └────────────────┘

           ┌─ PreToolHook ┐   ┌─ PostToolHook ─┐
Tool call →│              │ → │                │ → result used
           └──────────────┘   └────────────────┘
```

Each hook receives the inputs defined by its interface and returns a decision that the runtime applies at that interception point.

---

## What hooks can do

A hook is a Python class implementing a single method. The four abstract base classes are `PreLLMHook`, `PostLLMHook`, `PreToolHook`, and `PostToolHook`. Default no-op implementations (`NoOpPreLLMHook`, etc.) pass everything through unchanged.

A hook implementation can:

- **Inspect** the request or response (messages, tool name, arguments, result).
- **Transform** the data before it continues (mask a credit card number, redact a secret).
- **Block** the operation by returning a BLOCK decision.
- **Log** the event to the audit trail with the full context.

This is how Hecate builds higher-level security features from the same four primitives:

| Feature | How it uses hooks |
|---------|-------------------|
| **PII masking** | `PreLLMHook` scans the prompt and replaces sensitive patterns before the LLM sees them; `PostLLMHook` re-applies masking to the response |
| **Audit logging** | All four hooks write structured events to the audit trail with agent, session, and user context |
| **Content filtering (LLM Guard)** | `PreLLMHook` rejects prompt-injection attempts; `PostLLMHook` blocks toxic or policy-violating outputs |
| **Tool permission enforcement** | `PreToolHook` checks the tool's risk level against the agent's permissions and the user's role |
| **Human-in-the-loop approval** | `PreToolHook` participates in tool policy evaluation. Durable platform approvals use a recorded decision and a qualifying wake |

---

## Built-in hook implementations

Hecate ships concrete hook implementations that cover the most common security needs. The four hooks are bundled together in a `SecurityHookSet` namedtuple constructed via `create_security_hooks(guardrail_config)`, which assembles the set from per-agent configuration:

| Hook position | Built-in implementation | What it does |
|---------------|------------------------|-------------|
| `PreLLMHook` | `InputSecurityHook` | PII detection, prompt-injection screening, input sanitization |
| `PostLLMHook` | `OutputSecurityHook` | Output content filtering, response sanitization |
| `PreToolHook` | (configured per-tool) | Permission check against agent permissions and tool risk level |
| `PostToolHook` | `ToolResultSecurityHook` | Tool-result sanitization, sensitive-output redaction |

When no per-agent `guardrail_config` is provided, the factory returns NoOp hooks for all four positions — the default for development. In production, an agent's `guardrail_config` JSON drives which built-in or custom implementations are wired into each position. The same hook interface can also be extended with custom implementations for organization-specific needs.

---

## From hook events to the SIEM pipeline

Every hook execution produces structured security events that flow through a **SIEM pipeline** for compliance, alerting, and downstream integration:

```
Hook fires → SecurityEvent → SIEM Collector → Multiple exporters
                                              ├── Webhook (Slack, PagerDuty)
                                              ├── Syslog (RFC 5424)
                                              └── OCSF (Open Cybersecurity Schema)
```

- **`SecurityEvent`** — the normalized event written by hooks (action, agent, session, decision, severity, timestamp)
- **`ToolDecision`** — the structured outcome of a tool access check (allow / deny / require_approval), replacing the older `SecurityAudit` naming; persisted to PostgreSQL via `ToolDecisionModel`
- **`SecurityFinding`** — long-lived findings produced by the FindingEngine when a hook detects a policy violation; queryable via `GET /api/security/findings`
- **`AuditSink`** — pluggable destination for audit events with batched async writes and retention cleanup

The SIEM pipeline runs separately from hook execution so that hook latency is not coupled to downstream export latency. Hooks fire synchronously to enforce policy; the SIEM collector batches and exports asynchronously. This separation is what allows Hecate to enforce strict security at every LLM and tool boundary while still integrating with enterprise SIEM stacks.

---

## Risk levels and approval scopes

Hooks do not operate on raw strings alone — they have structured security metadata to work with. Every **Tool** and every **Agent** carries two security attributes:

- **Risk level** — `LOW`, `MEDIUM`, `HIGH`, or `CRITICAL`. Classifies the potential blast radius of the operation.
- **Approval scope** — `once`, `session`, `project`, or `global`. Defines how long an approval remains valid.

A `PreToolHook` can use these to make decisions: a `LOW`-risk tool with `session` approval runs automatically; a `CRITICAL`-risk tool with `once` approval pauses for human sign-off every single time. The combination gives operators fine-grained control over the autonomy/safety tradeoff per tool and per agent.

---

## Configuring hooks

Built-in hooks are selected from the agent's `guardrail_config` JSON field, which is consumed by `create_security_hooks(...)` to assemble the four hook positions. The default configuration uses no-op hooks (everything passes through), which is appropriate for development. Production deployments register concrete implementations — PII maskers, audit loggers, content filters — either from Hecate's built-in implementations (`InputSecurityHook`, `OutputSecurityHook`, `ToolResultSecurityHook`) or custom code.

The same hook interface powers both built-in features and custom extensions. You do not need a separate "plugin system" for security — the four hook types are the extension point.

---

## Middleware chain and tool policy

The hook points above each host an **ordered middleware chain**. Every interceptor that needs to act at the same position (PII detection, prompt-injection screening, DLP, content moderation, HITL clarification, custom checks) registers as a stage. Stages run in declared order; `BLOCK` short-circuits the chain and returns the originating stage's identity and reason; `SANITIZE` propagates `modified_data` to the next stage. SANITIZE without `modified_data` is treated as a contract violation and surfaced as BLOCK with the stage's identity — silent fall-through to ALLOW is forbidden.

Tool policy evaluation runs **inside** the `TOOL_PRE_EXECUTE` chain as the first stage, alongside other stages. The policy uses five-layer evaluation: built-in dangerous-pattern detection (shell-aware after the guardrail-upgrade-trio change, T3), user rules with `arg_conditions`, workspace boundary, risk-level fallback, and sandbox routing. A `REQUIRE_APPROVAL` decision consults the wired `ApprovalCallback`. If no callback is configured, the call is denied with a `Tool requires approval but no callback configured` error — **fail-closed**, not fail-open.

---

## Platform execution paths

The [direct chat API](../../src/hecate/channel/api/v1/chat.py) and the [platform task dispatcher](../../src/hecate/execution/task_dispatcher.py) use platform guardrail assembly to resolve the agent configuration and workspace policy. See [Decide human approval waits](../how-to/decide-task-approvals.md) for the durable approval path.

---

## Further reading

- [Extension Points](../reference/extension-points.md) — the four guardrail hook ABCs (`PreLLMHook`, `PostLLMHook`, `PreToolHook`, `PostToolHook`) and their method signatures, plus the `ApprovalCallback` interface
- [Security Architecture](../design/security-architecture.md) — full L2 breakdown: guardrail hooks, PII anonymization, LLM Guard, JWT/API Key auth, audit trail
- [ADR-008: Security via Hooks](../design/adr/008-security-via-hooks.md) — the decision record explaining why hooks live in the engine
- [ADR-029 / ADR-030](../design/adr/) — chain semantics and event-log seam registry for the audit invariants
- [Configure SSO and SCIM](../how-to/configure-sso-scim.md) — wiring identity providers for production
