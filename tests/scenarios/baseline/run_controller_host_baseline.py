"""Recorded Controller two-host baseline: platform dispatch vs runner host.

Run manually with ``python -m tests.scenarios.baseline.run_controller_host_baseline``
(hermetic deterministic injection: ``--hermetic``). Both hosts run the same
dataset, tool contract, prompt pair, output schema, sampling parameters and
scoring rubric. Real collection requires ``HECATE_RUN_CONTROLLER_HOST_BASELINE=1``
plus the provider credential; anything less produces an explicit skipped
record, never a quality or production certificate. Deterministic fault
injection (cancel, budget, unknown outcome) is reported separately from any
real-model quality result.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from tests.scenarios.baseline import controller_host_platform, controller_host_runner, cost_accounting
from tests.scenarios.baseline import controller_host_spec as spec
from tests.scenarios.baseline import evidence_taxonomy as taxonomy

BASELINE_DIR = Path(__file__).resolve().parent.parent / "baselines"
REAL_MODE_GATE_ENV = "HECATE_RUN_CONTROLLER_HOST_BASELINE"
# Opt-in cross-process request budget: set to a JSON file path holding
# {"remaining": N}; every real provider API call consumes one unit.
REQUEST_BUDGET_ENV = "HECATE_COLLECTOR_REQUEST_BUDGET"
# Pre-registered real-mode sampling; identical for both hosts.
SAMPLING = dict(spec.SAMPLING)


class RequestBudgetExhaustedError(RuntimeError):
    """The shared pool cannot reserve another provider request."""


class RequestBudgetPool:
    """Optional cross-process budget for real provider API calls.

    Armed by pointing ``HECATE_COLLECTOR_REQUEST_BUDGET`` at a JSON file
    (``{"remaining": N}``). Every ``LiteLLMProvider.complete`` call
    consumes one unit and an exhausted pool refuses further calls, so a
    pilot's reruns stay inside its declared request budget across
    processes. Concurrent consumers fail closed while another consumer
    holds the sidecar lock. A crash can leave that lock behind; an
    operator must establish that no consumer is active before removing
    it. Unarmed (no variable) the pool is inert and nothing is read or
    written.
    """

    @staticmethod
    def _path() -> Path | None:
        value = os.environ.get(REQUEST_BUDGET_ENV)
        # Resolving the mutable file can hold a Windows handle that blocks
        # another consumer's atomic replacement before it acquires the lock.
        return Path(value).absolute() if value else None

    @classmethod
    def armed(cls) -> bool:
        """Return whether a shared request budget has been configured."""

        return cls._path() is not None

    @classmethod
    def remaining(cls) -> int | None:
        """Read the nonnegative integer balance, refusing malformed state."""

        path = cls._path()
        if path is None:
            return None
        return cls._read_remaining(path)

    @staticmethod
    def _read_remaining(path: Path) -> int:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(document, dict):
                raise ValueError("pool must be a JSON object")
            remaining = document["remaining"]
            if type(remaining) is not int or remaining < 0:
                raise ValueError("remaining must be a nonnegative integer")
            return remaining
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise RuntimeError(f"collector request budget pool unreadable: {exc}") from exc

    @classmethod
    def consume(cls) -> None:
        """Take one unit; refuse (raise) when the pool is exhausted."""

        path = cls._path()
        if path is None:
            return
        lock = path.with_name(f".{path.name}.lock")
        try:
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise RuntimeError("collector request budget pool locked; verify the active consumer") from exc
        except OSError as exc:
            raise RuntimeError(f"collector request budget pool unavailable: {exc}") from exc
        temp: Path | None = None
        try:
            os.close(descriptor)
            remaining = cls._read_remaining(path)
            if remaining == 0:
                raise RequestBudgetExhaustedError("collector request budget exhausted")
            descriptor, filename = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
            temp = Path(filename)
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                json.dump({"remaining": remaining - 1}, output)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp, path)
        finally:
            try:
                if temp is not None:
                    temp.unlink(missing_ok=True)
            finally:
                lock.unlink()


def _provider_bill_from_response(response: Any) -> dict[str, Any] | None:
    """The supplier's authoritative bill fields, when fully declared.

    Only a finite, nonnegative amount AND an explicit currency count as a
    provider bill; anything partial stays ``None`` so the cost resolves
    through the versioned price table or degrades to explicit unknown —
    a currency is never guessed and a bill is never fabricated.
    """

    hidden = getattr(response, "_hidden_params", None)
    if not isinstance(hidden, dict):
        return None
    amount = hidden.get("response_cost")
    currency = hidden.get("response_cost_currency")
    if type(amount) not in (int, float) or not 0 <= amount <= sys.float_info.max:
        return None
    if not isinstance(currency, str) or not currency.strip():
        return None
    return {"cost_amount": float(amount), "currency": currency.strip(), "price_version": None}


class LiteLLMProvider:
    """Real provider adapter: litellm acCompletion → the shared reply shape.

    The adapter converts the provider response only; it never selects or
    edits tool calls. Usage and the provider-reported model version are
    recorded verbatim; a missing version stays ``unverified``. Each call
    consumes one unit from the optional request budget pool. An optional
    ``api_base_env`` names the environment variable holding the gateway
    endpoint URL: the URL is read at call time, passed straight through
    and never recorded, and a missing variable is an explicit error.
    """

    def __init__(self, model: str, *, credential_env: str | None = None, api_base_env: str | None = None) -> None:
        self.model = model
        self.name = model
        self.credential_env = credential_env
        self.api_base_env = api_base_env

    async def complete(self, *, messages: list[dict], tools: list[dict]) -> dict[str, Any]:
        from litellm import acompletion

        provider_kwargs: dict[str, Any] = {}
        if self.credential_env is not None:
            provider_kwargs["api_key"] = os.environ[self.credential_env]
        elif not self.model.startswith(("zai/", "zhipu/", "anthropic/")):
            provider_kwargs["api_key"] = os.environ["OPENAI_API_KEY"]
        if self.api_base_env is not None:
            base = os.environ.get(self.api_base_env)
            if not base:
                raise RuntimeError(f"gateway endpoint reference {self.api_base_env} is not provisioned")
            provider_kwargs["api_base"] = base
        RequestBudgetPool.consume()
        response = await acompletion(
            model=self.model,
            messages=messages,
            tools=tools or None,
            temperature=SAMPLING["temperature"],
            max_tokens=SAMPLING["max_tokens"],
            timeout=SAMPLING["timeout_seconds"],
            num_retries=SAMPLING["num_retries"],
            **provider_kwargs,
        )
        message = response.choices[0].message
        calls = [call.model_dump() if hasattr(call, "model_dump") else call for call in (message.tool_calls or [])]
        usage = getattr(response, "usage", None)
        usage_dict = usage.model_dump() if hasattr(usage, "model_dump") else (dict(usage) if usage else None)
        return {
            "content": message.content,
            "tool_calls": calls,
            "usage": usage_dict,
            "provider_model": getattr(response, "model", None) or "unverified",
            "provider_bill": _provider_bill_from_response(response),
        }


class _BoundedProvider:
    """Bound fresh provider requests independently of replayed Controller turns."""

    def __init__(self, provider: Any) -> None:
        self.provider = provider
        self.calls = 0
        self.tokens = 0

    async def complete(self, *, messages: list[dict], tools: list[dict]) -> dict[str, Any]:
        if self.calls >= spec.REQUEST_LIMIT or self.tokens >= spec.TOKEN_BUDGET:
            raise RuntimeError("baseline provider request/token limit reached")
        self.calls += 1
        reply = await self.provider.complete(messages=messages, tools=tools)
        tokens = (reply.get("usage") or {}).get("total_tokens")
        if type(tokens) is int and tokens >= 0:
            self.tokens += tokens
        return reply


async def _run_case(host: str, case: str, provider: Any, root: Path) -> dict[str, Any]:
    started = time.monotonic()
    source = "real_model" if isinstance(provider, LiteLLMProvider) else "deterministic_injection"
    model_id = provider.model if source == "real_model" else None
    provider = _BoundedProvider(provider)
    try:
        if host == "platform":
            observation = await controller_host_platform.run_platform_case(case, provider, root)
        else:
            observation = await controller_host_runner.run_runner_case(case, provider, root)
    except Exception as exc:  # noqa: BLE001 — the collection failure is the record
        # A case-budget cancellation arrives as TimeoutError with the
        # driver's evidence attached; keep it instead of an empty record.
        attached = getattr(exc, "observation", None)
        if isinstance(attached, dict):
            observation = attached
        else:
            observation = {
                "task_status": None,
                "final_content": None,
                "error_category": None,
                "error": None,
                "reconciliation_reason": None,
                "model_calls": None,
                "rounds": [],
                "tool_calls": [],
                "tool_receipts": [],
                "ledger_actions": [],
                "write_attempts": None,
                "side_effect_count": None,
                "approval": None,
                "rebuild": {"performed": False},
                "post_resume_model_input_has_receipt": None,
                "latency_ms_total": (time.monotonic() - started) * 1000,
                "collection_error": controller_host_platform.collection_error(exc),
                "usage": {
                    "source": "unverified",
                    "token_total": None,
                    "cost_amount": None,
                    "currency": "USD",
                    "price_version": "unverified",
                },
            }
    summary = spec.score_run(case, host, observation)
    usage = _run_usage(observation, model_id=model_id)
    summary.update(
        {
            "within_latency_threshold": (
                observation.get("latency_ms_total") is not None
                and observation["latency_ms_total"] <= spec.LATENCY_BUDGET_MS
            ),
            "within_token_threshold": (
                usage["token_total"] <= spec.TOKEN_BUDGET if usage["token_total"] is not None else None
            ),
            "within_cost_threshold": (
                usage["cost_amount"] <= spec.COST_BUDGET_USD
                if usage["cost_amount"] is not None and usage["currency"] == "USD"
                else None
            ),
        }
    )
    return {
        "host": host,
        "case": case,
        "task_id": observation.get("task_id"),
        "run_id": observation.get("run_id"),
        "source": source,
        # Every recorded run names its evidence source explicitly; a real
        # provider over the synthetic fixture is a controlled simulation of
        # the business task and never certifies a scenario pass.
        "evidence_source": taxonomy.classify(
            model_call="real_model" if source == "real_model" else "deterministic_injection",
            sample_authorization="synthetic",
        ),
        "sample_authorization": "synthetic",
        "mechanisms": _mechanisms(host, case),
        "rounds": observation.get("rounds") or [],
        "final_content": observation.get("final_content"),
        "tool_receipts": observation.get("tool_receipts") or [],
        "tool_calls": observation.get("tool_calls") or [],
        "ledger_actions": observation.get("ledger_actions") or [],
        "approval": observation.get("approval"),
        "rebuild": observation.get("rebuild") or {"performed": False},
        "post_resume_model_input_has_receipt": observation.get("post_resume_model_input_has_receipt"),
        "post_resume_model_input_has_read_receipt": observation.get("post_resume_model_input_has_read_receipt"),
        "collection_error": observation.get("collection_error"),
        "stop": {
            "task_status": observation.get("task_status"),
            "error_category": observation.get("error_category"),
            "error": observation.get("error"),
            "reconciliation_reason": observation.get("reconciliation_reason"),
        },
        "summary": summary,
        "latency_ms_total": observation.get("latency_ms_total"),
        "model_calls": observation.get("model_calls"),
        "write_attempts": observation.get("write_attempts"),
        "side_effect_count": observation.get("side_effect_count"),
        "usage": usage,
        "diagnostics": observation.get("diagnostics"),
    }


PRICE_TABLE_ENV = "HECATE_SCENARIO_PRICE_TABLE"
MODEL_CONFIG_ENV = "HECATE_SCENARIO_MODEL_CONFIG"


def load_price_table() -> cost_accounting.PriceTable | None:
    """The externally referenced versioned price table, when provisioned."""

    value = os.environ.get(PRICE_TABLE_ENV)
    return cost_accounting.PriceTable.from_json_file(Path(value)) if value else None


def load_model_config(model: str) -> cost_accounting.ModelConfig:
    """The versioned strong-model configuration; credentials stay by reference.

    ``HECATE_SCENARIO_MODEL_CONFIG`` points at a JSON document carrying
    ``model_id``/``model_version``/``credential_env``; without one the model
    is pinned as ``unverified``. Credential values are read from the named
    environment variable at call time only and are never recorded.
    """

    value = os.environ.get(MODEL_CONFIG_ENV)
    if value:
        return cost_accounting.ModelConfig.from_mapping(json.loads(Path(value).read_text(encoding="utf-8")))
    config = cost_accounting.ModelConfig(
        model_id=model,
        model_version="unverified",
        credential_env=spec.credential_env_name(model),
    )
    config.validate()
    return config


def _run_usage(
    observation: dict[str, Any], *, model_id: str | None, expected_price_version: str | None = None
) -> dict[str, Any]:
    """One run's usage block: reported split plus the G4 cost accounting."""

    usage = dict(observation.get("usage") or {})
    split = cost_accounting.usage_from_rounds(observation.get("rounds") or [])
    if usage.get("token_total") is None:
        usage["token_total"] = split["token_total"]
    price_table = load_price_table() if model_id else None
    if (
        expected_price_version is not None
        and price_table is not None
        and price_table.price_version != expected_price_version
    ):
        price_table = None
    cost = cost_accounting.resolve_cost(
        prompt_tokens=split["prompt_tokens"],
        completion_tokens=split["completion_tokens"],
        model_id=model_id,
        price_table=price_table,
        provider_bill=observation.get("provider_bill") if model_id else None,
    )
    usage.update(
        {
            "prompt_tokens": cost["prompt_tokens"],
            "completion_tokens": cost["completion_tokens"],
            "cost_status": cost["cost_status"],
            "cost_amount": cost["cost_amount"],
            "currency": cost["currency"],
            "price_version": cost["price_version"],
            "cost_source": cost["cost_source"],
        }
    )
    return usage


def _mechanisms(host: str, case: str) -> dict[str, str]:
    """Honest per-case mechanism labels (what was real, what was injected)."""

    mechanisms: dict[str, str] = {
        "approval": (
            "real guardrail policy row (ASK) + ApprovalWaitSignal park + "
            + (
                "ApprovalDecisionService resume after host reassembly"
                if host == "platform"
                else "apply_wake grant + engine.resume after host rebuild"
            )
            if case == "approval_resume"
            else "real policy path; no approval needed"
        ),
        "tools": "local synthetic business data behind the host's real governance path",
        "storage": (
            "sqlite (WAL) durable store; in-process host reassembly — not a "
            "PostgreSQL or cross-process recovery certification"
            if host == "platform"
            else "sqlite durable store; engine/store reassembly over the same "
            "persisted state — not a PostgreSQL or cross-process recovery certification"
        ),
    }
    if case == "cancelled":
        mechanisms["cancel"] = (
            "real CANCEL command applied at the approval park (the platform "
            "has no cooperative abort for a running loop)"
            if host == "platform"
            else "real cooperative request_cancel mid-loop"
        )
    elif case == "budget_exhausted":
        mechanisms["budget"] = (
            "declared harness context exceeds the pinned token budget (context-chain stop before any model call)"
            if host == "platform"
            else "durable model-call budget ledger refuses the reservation before any model call"
        )
    elif case == "unknown_outcome":
        mechanisms["unknown"] = "synthetic lost tool receipt surfaces the host's real outcome-unknown path"
    return mechanisms


def _source_identity() -> dict[str, Any]:
    repo = Path(__file__).resolve().parents[3]

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    try:
        return {
            "head": git("rev-parse", "HEAD"),
            "dirty": bool(git("status", "--porcelain")),
            "collector_files": {
                str(path.relative_to(repo)): spec.digest(path.read_text(encoding="utf-8"))
                for path in sorted({Path(__file__), *Path(__file__).parent.glob("controller_host_*.py")})
            },
        }
    except (OSError, subprocess.CalledProcessError):
        return {"head": "unverified", "dirty": None}


def _collection_block(runs: list[dict[str, Any]], source: str, model: str) -> dict[str, Any]:
    """Separate collector completion, real-collection status and quality."""

    real_runs = [run for run in runs if run["source"] == "real_model"]
    deterministic_runs = [run for run in runs if run["source"] == "deterministic_injection"]
    quality = {"real_model_cases": 0, "delivery_compliance": None, "approval_resume_compliance": None}
    if real_runs:
        quality = {
            "real_model_cases": len(real_runs),
            "delivery_compliance": [
                run["summary"].get("delivery_compliance") for run in real_runs if run["case"] == "normal"
            ],
            "approval_resume_compliance": [
                run["summary"].get("approval_resume_compliance")
                for run in real_runs
                if run["case"] == "approval_resume"
            ],
        }
    return {
        "collector": {
            "cases_attempted": len(runs),
            "cases_recorded": len([run for run in runs if run["collection_error"] is None]),
            "cases_with_collection_error": len([run for run in runs if run["collection_error"] is not None]),
        },
        "real_model": {
            "enabled": source == "real_model",
            "quality_conclusion": "recorded_below" if source == "real_model" else "not_available",
            **({"quality": quality} if real_runs else {}),
        },
        "deterministic_injection": {
            "cases": len(deterministic_runs),
            # Synthetic stub and deterministic-injection outcomes are
            # harness evidence only. They are counted, never folded into a
            # "scenario certified pass" verdict.
            "certification": "not_certified",
            "note": (
                "harness and stop-classification evidence only; a synthetic pass is never a scenario certification"
            ),
        },
        "certification": {
            "status": "not_certified",
            "basis": None,
            "note": ("certification requires real_model_authorized_sample evidence; this record carries none"),
        },
        "model": model,
    }


async def collect(
    *,
    provider: Any | None = None,
    model: str | None = None,
    hosts: tuple[str, ...] = spec.HOSTS,
    cases: tuple[str, ...] = spec.CASES,
    root: Path | None = None,
    case_pacing_seconds: float = 0.0,
) -> dict[str, Any]:
    """Collect the two-host matrix and return the validated report."""

    hermetic = provider is not None
    if not hosts or len(set(hosts)) != len(hosts) or any(host not in spec.HOSTS for host in hosts):
        raise ValueError("hosts must be a nonempty unique subset of platform,runner")
    if not cases or len(set(cases)) != len(cases) or any(case not in spec.CASES for case in cases):
        raise ValueError("cases must be a nonempty unique subset of the registered cases")
    resolved_model = model or (provider.name if provider is not None else os.environ.get("BASELINE_MODEL", "gpt-4o"))
    config = load_model_config(resolved_model) if not hermetic else None
    if config is not None:
        if model is not None and config.model_id != model:
            raise ValueError("the requested model does not match the versioned model configuration")
        resolved_model = config.model_id
    report: dict[str, Any] = {
        "_meta": {
            "kind": "controller_host_baseline",
            "status": "recorded",
            "gate": False,
            "business_value": "unverified",
            "recorded_at": datetime.now(UTC).isoformat(),
            "rubric_version": spec.RUBRIC_VERSION,
            "source_revision": _source_identity(),
            "output_schema_digest": spec.digest(spec.OUTPUT_SCHEMA),
            "cases": list(cases),
            "source": "deterministic_injection" if hermetic else "real_model",
            "evidence_taxonomy": taxonomy.TAXONOMY_VERSION,
            "sample_authorization": "synthetic",
            "sampling": dict(SAMPLING),
            "limits": {"requests_per_case": spec.REQUEST_LIMIT, "seconds_per_case": 120},
            "model": resolved_model,
            "model_version": config.model_version if config is not None else "unverified",
            "tool_versions": {spec.READ_TOOL: "synthetic-1", spec.WRITE_TOOL: "synthetic-1"},
            "dataset_digest": spec.digest(spec.MATERIAL),
            "prompt_digest": spec.digest([spec.SYSTEM_PROMPT, spec.USER_PROMPT]),
            "tool_digest": spec.digest(spec.tool_definitions()),
            "thresholds": {
                "latency_ms": spec.LATENCY_BUDGET_MS,
                "tokens": spec.TOKEN_BUDGET,
                "cost_usd": spec.COST_BUDGET_USD,
            },
            "cost_threshold_conclusion": "unverified",
            "hosts": list(hosts),
            "unverified": [
                "provider price and final billing",
                "model quality below (deterministic-injection runs measure the harness, not the model)",
                "cross-process and PostgreSQL recovery (this record rebuilds hosts in-process over sqlite)",
                "managed deployment certification",
                "business value",
            ],
        },
        "runs": [],
    }
    if config is not None:
        gate_open = os.environ.get(REAL_MODE_GATE_ENV) == "1"
        credentials = bool(os.environ.get(config.credential_env))
        if not gate_open or not credentials:
            report["_meta"]["status"] = "skipped"
            report["_meta"]["reason"] = (
                f"{REAL_MODE_GATE_ENV} must be 1 to enable real provider calls"
                if not gate_open
                else "credentials for the selected model provider are unavailable"
            )
            report["_meta"]["collection"] = _collection_block([], "skipped", resolved_model)
            Draft202012Validator(spec.REPORT_SCHEMA).validate(report)
            return report
        provider = LiteLLMProvider(
            resolved_model, credential_env=config.credential_env, api_base_env=config.api_base_env
        )
    work_root = root or Path(tempfile.mkdtemp(prefix="controller-host-baseline-"))
    work_root.mkdir(parents=True, exist_ok=True)
    for host in hosts:
        for case in cases:
            # Free-tier rate limits need real pacing between real cases; the
            # pause is harness robustness, not part of any measurement, and
            # hermetic runs skip it entirely.
            if not hermetic and case_pacing_seconds > 0:
                await asyncio.sleep(case_pacing_seconds)
            case_provider = provider if hermetic or case in spec.QUALITY_CASES else spec.DeterministicProvider()
            report["runs"].append(await _run_case(host, case, case_provider, work_root))
    report["_meta"]["collection"] = _collection_block(report["runs"], report["_meta"]["source"], resolved_model)
    Draft202012Validator(spec.REPORT_SCHEMA).validate(report)
    return report


def write_report(report: dict[str, Any]) -> Path:
    """Write a new immutable record; previous records are never overwritten."""

    taxonomy.assert_no_stub_certification(report)
    taxonomy.assert_no_plaintext_credentials(report)
    BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    out = BASELINE_DIR / f"controller_host_baseline_{spec.RUBRIC_VERSION}_{stamp}.json"
    with out.open("x", encoding="utf-8") as output:
        output.write(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    return out


def main(argv: list[str] | None = None) -> Path:
    """CLI entry: hermetic deterministic injection or gated real collection."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermetic", action="store_true", help="run the deterministic-injection matrix (no network)")
    parser.add_argument("--model", default=None, help="provider model for real collection (default gpt-4o)")
    parser.add_argument("--hosts", default="platform,runner", help="comma-separated hosts to collect")
    parser.add_argument(
        "--pacing-seconds", type=float, default=25.0, help="pause between real cases (free-tier rate limits)"
    )
    args = parser.parse_args(argv)
    if args.hermetic:
        report = asyncio.run(
            collect(
                provider=spec.DeterministicProvider(),
                hosts=tuple(host.strip() for host in args.hosts.split(",") if host.strip()),
            )
        )
    else:
        report = asyncio.run(
            collect(
                model=args.model,
                hosts=tuple(host.strip() for host in args.hosts.split(",") if host.strip()),
                case_pacing_seconds=args.pacing_seconds,
            )
        )
    out = write_report(report)
    meta = report["_meta"]
    print(meta["status"] + ": " + meta.get("reason", "controller host comparison recorded"))
    print(f"baseline written to {out}")
    return out


if __name__ == "__main__":
    main()
