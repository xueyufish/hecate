# Develop runtime extensions

The runtime kernel exposes Python interfaces for external services and for model
and tool hooks. Start with the [extension points reference](../reference/extension-points.md)
to find the interface and its default implementation. For platform plugins with
manifests and lifecycle management, see [Plugins](../concepts/plugins.md).

## Adapt a runtime service

Use [RuntimePort](../../packages/hecate-runtime/src/hecate_runtime/ports.py) when
embedding the kernel with your own model, tool, or knowledge services. The
[platform adapter](../../src/hecate/core/composition/runtime_port_adapter.py)
shows how the server maps those operations to its services. A host supplies its
adapter as part of execution assembly.

## Add a guardrail hook

Implement the matching abstract class from the
[guardrail module](../../packages/hecate-runtime/src/hecate_runtime/guardrail.py).
A hook returns a GuardrailResult with ALLOW, BLOCK, or SANITIZE. A SANITIZE result
carries the transformed data. Custom hosts can pass hook instances in a
SecurityHookSet to
the build_middleware_chains function in the [guardrail assembly module](../../packages/hecate-runtime/src/hecate_runtime/security/guardrail_assembly.py).
See [Guardrails and Hooks](../concepts/guardrails.md) for chain behavior and
[Configure tool permissions](configure-tool-permissions.md) for policy rules.

Test the hook's decision and returned data directly, then exercise it through the
host's assembled chain so the test covers stage order and propagation.
