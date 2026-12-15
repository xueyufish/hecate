# Install the Runner from a locked workspace

Use Python 3.12+, uv, and a checkout at the intended revision, including
its lockfile. Synchronize the Runner into a dedicated environment.

```bash
UV_PROJECT_ENVIRONMENT=/path/runner-venv uv sync --locked --package hecate-runner --no-dev --no-editable
```

For an offline target, provision Python and uv in advance. Prepare a uv
cache on a connected machine with the same Python version, operating
system, and architecture. Use the same checkout revision and sync command,
with `UV_CACHE_DIR` pointing at the cache you will transfer. On the
target, use the checkout and prepared cache with a fresh environment.

```bash
UV_CACHE_DIR=/path/runner-cache UV_PROJECT_ENVIRONMENT=/path/runner-venv uv sync --locked --package hecate-runner --no-dev --no-editable --offline
/path/runner-venv/bin/hecate-runner --help
```

uv fails if a requirement is missing from the cache. Provision any model
and business service separately. See [Install and start signed Runner
artifacts](install-runner-releases.md) for artifact selection.

## Verify the standalone closure

The Runner must run without the full `hecate` application package. From
outside the repository, confirm the closure with an isolated interpreter:

```bash
/path/runner-venv/bin/python -I - <<'PY'
from importlib.util import find_spec

assert find_spec("hecate") is None
assert find_spec("hecate_runner") is not None
assert find_spec("hecate_runtime") is not None
assert find_spec("hecate_durable") is not None
assert find_spec("hecate_governance") is not None
assert find_spec("hecate_deepagents") is not None
assert find_spec("deepagents") is not None

print("Standalone Runner dependencies verified")
PY
```

The Deep Agents harness (`harness: "deepagents"` in the profile) requires
`hecate-deepagents` and the Deep Agents SDK in the closure; model traffic
stays on the profile's declared endpoint, so a private deployment keeps
data inside the approved services. See the Runner README's "Deep Agents
harness" section and
`docs/research/m2-t1d-deep-agents-runner-migration.md` for the deployment
semantics and remaining production gates.
