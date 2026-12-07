# Hardware (Architecture Diagrams)

The subsystem diagrams below have editable sources and PNG exports. Each `.drawio` file has a PNG export in [`docs/design/images/`](../images/) that is embedded in the docs. These diagrams use a status legend so the reader can see, at a glance, what is implemented today versus planned.

## Legend

| Marker | Meaning |
|--------|---------|
| `✅ Implemented` | Shipped and running in the codebase |
| `📋 Planned` | Design intent, not yet implemented |
| `⚠️` / red fill | Gap, caveat, or partial implementation |

Green fill = implemented; yellow dashed = planned; red = gap/caveat.

## Diagram index

Start with the [architecture overview](../architecture.md) for execution paths and module boundaries.

### Subsystem details

| File | PNG | Covers |
|------|-----|--------|
| [`access-channel-l2.drawio`](access-channel-l2.drawio) | [`access-channel-l2.png`](../images/access-channel-l2.png) | Access surfaces: OpenAI-compatible API, management API, dashboard, IM channels (Feishu/Slack), embeddable web widget. |
| [`tool-platform-l2.drawio`](tool-platform-l2.drawio) | [`tool-platform-l2.png`](../images/tool-platform-l2.png) | Tool platform: MCP integration, plugin system, tool operations, security, observability. |
| [`model-hub-l2.drawio`](model-hub-l2.drawio) | [`model-hub-l2.png`](../images/model-hub-l2.png) | Model hub: LLM integration (LiteLLM), model catalog, routing, lifecycle, governance, monitoring. |
| [`rag-pipeline-l3.drawio`](rag-pipeline-l3.drawio) | [`rag-pipeline-l3.png`](../images/rag-pipeline-l3.png) | RAG pipeline detail (L3): ingestion, chunking, embedding, retrieval, citation. |
| [`security-l2.drawio`](security-l2.drawio) | [`security-l2.png`](../images/security-l2.png) | Security architecture: guardrail hooks, auth, audit, sandboxing, OWASP coverage. |
| [`security-l3.drawio`](security-l3.drawio) | [`security-l3.png`](../images/security-l3.png) | Security L3 internal flow: LLM execution path with guardrail hook interception. |
| [`ops-center-l2.drawio`](ops-center-l2.drawio) | [`ops-center-l2.png`](../images/ops-center-l2.png) | Ops center: observability, monitoring, conversation analytics, testing, budget governance. |
| [`enterprise-foundation-l2.drawio`](enterprise-foundation-l2.drawio) | [`enterprise-foundation-l2.png`](../images/enterprise-foundation-l2.png) | Enterprise foundation: multi-tenancy, SSO, SCIM, compliance, deployment, secrets. |
| [`ecosystem-l2.drawio`](ecosystem-l2.drawio) | [`ecosystem-l2.png`](../images/ecosystem-l2.png) | Ecosystem: MCP/A2A protocols, plugin marketplace, agent discovery, partner integration. |

## Editing and re-exporting

Edit the `.drawio` files in the draw.io desktop app or the VSCode draw.io extension, then re-export the PNG with the draw.io CLI (installed at `/usr/local/bin/drawio`):

```bash
drawio -x -f png -o docs/design/images/<name>.png docs/design/hardware/<name>.drawio
```

Keep the legend and status markers accurate when you edit — they are the primary signal readers use to distinguish shipped features from planned ones.