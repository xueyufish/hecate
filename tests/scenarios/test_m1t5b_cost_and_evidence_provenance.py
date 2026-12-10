"""M1-T5b: G4 monetary cost accounting and evidence-source provenance.

Deterministic offline coverage for the versioned price table aligned with
``src/hecate/ops/cost.py`` semantics, supplier-billing cost sources, the
explicit ``unknown`` degradation (never zero-filled), the versioned
strong-model configuration with credentials by external reference only, and
the three-way evidence taxonomy that stops synthetic stub / fixed-script
results from ever being aggregated as a "scenario certified pass".
"""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from jsonschema import Draft202012Validator, ValidationError

from tests.scenarios.baseline import controller_host_experiment as experiment
from tests.scenarios.baseline import controller_host_spec as spec
from tests.scenarios.baseline import cost_accounting
from tests.scenarios.baseline import evidence_taxonomy as taxonomy
from tests.scenarios.baseline import run_controller_host_baseline as collector

pytestmark = pytest.mark.timeout(600)

PRICE_TABLE_DOCUMENT = {
    "kind": "model-price-table",
    "version": "test-prices-1",
    "entries": [
        {
            "model_id": "test-model",
            "display_name": "Test Model",
            "input_price_per_1k": 0.002,
            "output_price_per_1k": 0.008,
            "currency": "USD",
            "effective_from": "2026-01-01T00:00:00+00:00",
            "effective_until": None,
        },
        {
            "model_id": "test-model",
            "display_name": "Test Model (superseded)",
            "input_price_per_1k": 0.001,
            "output_price_per_1k": 0.004,
            "currency": "USD",
            "effective_from": "2025-01-01T00:00:00+00:00",
            "effective_until": "2026-01-01T00:00:00+00:00",
        },
    ],
}


def _price_table() -> cost_accounting.PriceTable:
    return cost_accounting.PriceTable.from_document(PRICE_TABLE_DOCUMENT)


# --- G4 cost accounting semantics ---


def test_price_table_prices_usage_like_the_platform_cost_service() -> None:
    table = _price_table()
    cost = cost_accounting.resolve_cost(
        prompt_tokens=1500,
        completion_tokens=500,
        model_id="test-model",
        price_table=table,
        at_time=datetime(2026, 6, 1, tzinfo=UTC),
    )
    assert cost["cost_status"] == "known"
    assert cost["cost_source"] == cost_accounting.COST_SOURCE_PRICE_TABLE
    # prompt_tokens / 1000 * input_price + completion_tokens / 1000 * output_price
    assert cost["cost_amount"] == pytest.approx(1500 / 1000 * 0.002 + 500 / 1000 * 0.008)
    assert cost["currency"] == "USD"
    assert cost["price_version"].startswith("test-prices-1+")


def test_price_version_tracks_the_exact_entries() -> None:
    first = _price_table()
    changed = cost_accounting.PriceTable.from_document(
        {**PRICE_TABLE_DOCUMENT, "entries": [PRICE_TABLE_DOCUMENT["entries"][0]]}
    )
    assert first.price_version != changed.price_version
    assert first.price_version == _price_table().price_version


def test_effective_price_follows_the_time_ranged_validity() -> None:
    table = _price_table()
    superseded = cost_accounting.resolve_cost(
        prompt_tokens=1000,
        completion_tokens=0,
        model_id="test-model",
        price_table=table,
        at_time=datetime(2025, 6, 1, tzinfo=UTC),
    )
    assert superseded["cost_amount"] == pytest.approx(0.001)
    current = cost_accounting.resolve_cost(
        prompt_tokens=1000,
        completion_tokens=0,
        model_id="test-model",
        price_table=table,
        at_time=datetime(2026, 6, 1, tzinfo=UTC),
    )
    assert current["cost_amount"] == pytest.approx(0.002)


def test_provider_billing_fields_are_the_authoritative_cost_source() -> None:
    cost = cost_accounting.resolve_cost(
        prompt_tokens=None,
        completion_tokens=None,
        model_id="test-model",
        provider_bill={"cost_amount": 0.031, "currency": "USD", "price_version": "bill-2026-06"},
    )
    assert cost["cost_status"] == "known"
    assert cost["cost_source"] == cost_accounting.COST_SOURCE_PROVIDER_BILL
    assert cost["cost_amount"] == 0.031
    assert cost["price_version"] == "bill-2026-06"


@pytest.mark.parametrize(
    ("prompt", "completion", "model", "reason_part"),
    [
        (None, 500, "test-model", "usage split"),
        (1500, None, "test-model", "usage split"),
        (1500, 500, None, "unit price"),
        (1500, 500, "unknown-model", "effective price"),
    ],
)
def test_missing_price_or_usage_is_explicitly_unknown(prompt, completion, model, reason_part) -> None:
    cost = cost_accounting.resolve_cost(
        prompt_tokens=prompt,
        completion_tokens=completion,
        model_id=model,
        price_table=_price_table(),
    )
    assert cost["cost_status"] == "unknown"
    # Unknown is never zero-filled and never an estimate.
    assert cost["cost_amount"] is None
    assert cost["cost_source"] == cost_accounting.COST_SOURCE_UNAVAILABLE
    assert reason_part in cost["reason"]


def test_aggregate_cost_keeps_unknown_runs_unknown() -> None:
    known = cost_accounting.resolve_cost(
        prompt_tokens=1000,
        completion_tokens=1000,
        model_id="test-model",
        price_table=_price_table(),
        at_time=datetime(2026, 6, 1, tzinfo=UTC),
    )
    unknown = cost_accounting.unknown_cost("missing price")
    summary = cost_accounting.sum_costs([known, unknown])
    assert summary["status"] == "unknown"
    assert summary["cost_amount"] is None
    assert summary["runs_known"] == 1 and summary["runs_unknown"] == 1
    assert summary["partial_total_of_known_runs"] == known["cost_amount"]
    all_known = cost_accounting.sum_costs([known, dict(known)])
    assert all_known["status"] == "known"
    assert all_known["cost_amount"] == pytest.approx(2 * known["cost_amount"])
    mixed = cost_accounting.sum_costs([known, {**known, "currency": "EUR"}])
    assert mixed["status"] == "unknown" and mixed["cost_amount"] is None
    assert mixed["runs_known"] == 2 and mixed["partial_total_of_known_runs"] is None


def test_unknown_usage_block_never_zero_fills() -> None:
    block = cost_accounting.unknown_cost("provider kept silent")
    assert block["cost_amount"] is None
    assert block["prompt_tokens"] is None
    assert block["completion_tokens"] is None


def test_usage_split_requires_valid_counts_for_every_round() -> None:
    first = {"usage": {"prompt_tokens": 10, "completion_tokens": 3}}
    split = cost_accounting.usage_from_rounds([first])
    assert (split["prompt_tokens"], split["completion_tokens"]) == (10, 3)
    assert split["token_total"] is None
    invalid = {"usage": {"prompt_tokens": -1, "completion_tokens": 4, "total_tokens": 4}}
    split = cost_accounting.usage_from_rounds([first, invalid])
    assert split["prompt_tokens"] is None and split["completion_tokens"] is None


async def test_live_collector_uses_versioned_model_and_credential_reference(tmp_path, monkeypatch) -> None:
    path = tmp_path / "model.json"
    path.write_text(
        json.dumps({"model_id": "example/model", "model_version": "v1", "credential_env": "M1T5_TEST_KEY"}),
        encoding="utf-8",
    )
    monkeypatch.setenv(collector.MODEL_CONFIG_ENV, str(path))
    monkeypatch.setenv(collector.REAL_MODE_GATE_ENV, "1")
    monkeypatch.delenv("M1T5_TEST_KEY", raising=False)
    report = await collector.collect()
    assert report["_meta"]["status"] == "skipped"
    assert report["_meta"]["model"] == "example/model"
    assert report["_meta"]["model_version"] == "v1"
    with pytest.raises(ValueError, match="does not match"):
        await collector.collect(model="other/model")


def test_controller_report_refuses_credentials_before_creating_output(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(collector, "BASELINE_DIR", tmp_path / "report")
    with pytest.raises(taxonomy.PlaintextCredentialError):
        collector.write_report({"provider_error": "sk-" + "a" * 24})
    assert not collector.BASELINE_DIR.exists()
    taxonomy.assert_no_plaintext_credentials({"task_id": "task-00000000-0000-0000-0000-000000000000"})


# --- versioned strong-model configuration, credentials by reference ---


def test_model_config_carries_credentials_by_environment_reference_only() -> None:
    config = cost_accounting.ModelConfig.from_mapping(
        {"model_id": "zai/glm-test", "model_version": "2026-11", "credential_env": "ZAI_API_KEY"}
    )
    assert config.credential_env == "ZAI_API_KEY"
    config.validate()


def test_model_config_rejects_credential_values_and_plaintext() -> None:
    with pytest.raises(ValueError, match="environment variable NAME"):
        cost_accounting.ModelConfig.from_mapping(
            {"model_id": "m", "model_version": "v", "credential_env": "sk-abcdefghijklmnopqrstuvwx"}
        )
    with pytest.raises(ValueError, match="model_version"):
        cost_accounting.ModelConfig.from_mapping(
            {"model_id": "m", "model_version": "  ", "credential_env": "OPENAI_API_KEY"}
        )
    with pytest.raises(taxonomy.PlaintextCredentialError):
        cost_accounting.ModelConfig.from_mapping(
            {
                "model_id": "m",
                "model_version": "v",
                "credential_env": "OPENAI_API_KEY",
                "api_key": "sk-" + "a" * 24,
            }
        )


def test_collector_model_config_is_env_referenced(tmp_path, monkeypatch) -> None:
    document = tmp_path / "model_config.json"
    document.write_text(
        json.dumps({"model_id": "zai/glm-test", "model_version": "pilot-1", "credential_env": "ZAI_API_KEY"}),
        encoding="utf-8",
    )
    monkeypatch.setenv(collector.MODEL_CONFIG_ENV, str(document))
    config = collector.load_model_config("zai/glm-test")
    assert config.model_version == "pilot-1" and config.credential_env == "ZAI_API_KEY"
    monkeypatch.delenv(collector.MODEL_CONFIG_ENV)
    fallback = collector.load_model_config("zai/glm-test")
    assert fallback.model_version == "unverified"
    assert fallback.credential_env == spec.credential_env_name("zai/glm-test") == "ZAI_API_KEY"


# --- optional gateway endpoint reference (api_base_env) ---


def test_model_config_api_base_env_accepts_env_names_and_rejects_values() -> None:
    config = cost_accounting.ModelConfig.from_mapping(
        {
            "model_id": "zai/glm-test",
            "model_version": "pilot-1",
            "credential_env": "ZAI_API_KEY",
            "api_base_env": "HECATE_MODEL_GATEWAY_URL",
        }
    )
    assert config.api_base_env == "HECATE_MODEL_GATEWAY_URL"
    config.validate()
    assert config.to_dict()["api_base_env"] == "HECATE_MODEL_GATEWAY_URL"
    # A URL literal is never a valid reference.
    with pytest.raises(ValueError, match="api_base_env"):
        cost_accounting.ModelConfig.from_mapping(
            {
                "model_id": "m",
                "model_version": "v",
                "credential_env": "OPENAI_API_KEY",
                "api_base_env": "https://gateway.example.internal/v1",
            }
        )
    # Neither is anything carrying credential material — and every such
    # value also fails the bare-NAME pattern check.
    with pytest.raises(ValueError, match="api_base_env"):
        cost_accounting.ModelConfig.from_mapping(
            {
                "model_id": "m",
                "model_version": "v",
                "credential_env": "OPENAI_API_KEY",
                "api_base_env": "Bearer abcdefghijklmnop",
            }
        )
    with pytest.raises(ValueError, match="api_base_env"):
        cost_accounting.ModelConfig.from_mapping(
            {
                "model_id": "m",
                "model_version": "v",
                "credential_env": "OPENAI_API_KEY",
                "api_base_env": "api_key=sk-" + "a" * 24,
            }
        )


def test_model_config_to_dict_keeps_its_default_key_set() -> None:
    default = cost_accounting.ModelConfig(model_id="m", model_version="v", credential_env="KEY")
    assert sorted(default.to_dict()) == ["credential_env", "model_id", "model_version", "price_version"]
    assert "api_base_env" not in default.to_dict()
    configured = cost_accounting.ModelConfig(
        model_id="m", model_version="v", credential_env="KEY", api_base_env="GATEWAY_URL"
    )
    assert sorted(configured.to_dict()) == [
        "api_base_env",
        "credential_env",
        "model_id",
        "model_version",
        "price_version",
    ]


class _FakeMessage:
    def __init__(self, content: str) -> None:
        self.content = content
        self.tool_calls: list[Any] = []


class _FakeChoice:
    def __init__(self, message: _FakeMessage) -> None:
        self.message = message


class _FakeResponse:
    def __init__(self, *, content: str = "ok", hidden_params: dict | None = None) -> None:
        self.choices = [_FakeChoice(_FakeMessage(content))]
        self.usage = None
        self.model = "test-model-v1"
        if hidden_params is not None:
            self._hidden_params = hidden_params


def _install_fake_acompletion(monkeypatch, capture: list[dict], response: _FakeResponse) -> None:
    import litellm

    async def fake_acompletion(**kwargs: Any) -> _FakeResponse:
        capture.append(kwargs)
        return response

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)


async def test_litellm_provider_passes_the_gateway_base_from_env_reference(monkeypatch) -> None:
    monkeypatch.setenv("M1T5_TEST_KEY", "offline-placeholder")
    monkeypatch.setenv("M1T5_GATEWAY_URL", "https://gateway.example.internal/v1")
    provider = collector.LiteLLMProvider("test-model", credential_env="M1T5_TEST_KEY", api_base_env="M1T5_GATEWAY_URL")
    calls: list[dict] = []
    _install_fake_acompletion(monkeypatch, calls, _FakeResponse())
    reply = await provider.complete(messages=[{"role": "user", "content": "hi"}], tools=[])
    assert calls[0]["api_base"] == "https://gateway.example.internal/v1"
    assert reply["provider_bill"] is None
    # Without the optional reference nothing is passed.
    calls.clear()
    plain = collector.LiteLLMProvider("test-model", credential_env="M1T5_TEST_KEY")
    _install_fake_acompletion(monkeypatch, calls, _FakeResponse())
    await plain.complete(messages=[], tools=[])
    assert "api_base" not in calls[0]


async def test_litellm_provider_refuses_a_missing_gateway_reference(monkeypatch, tmp_path) -> None:
    pool = tmp_path / "pool.json"
    pool.write_text('{"remaining": 1}', encoding="utf-8")
    monkeypatch.setenv(collector.REQUEST_BUDGET_ENV, str(pool))
    monkeypatch.delenv("M1T5_GATEWAY_URL", raising=False)
    monkeypatch.setenv("M1T5_TEST_KEY", "offline-placeholder")
    provider = collector.LiteLLMProvider("test-model", credential_env="M1T5_TEST_KEY", api_base_env="M1T5_GATEWAY_URL")
    calls: list[dict] = []
    _install_fake_acompletion(monkeypatch, calls, _FakeResponse())
    with pytest.raises(RuntimeError, match="M1T5_GATEWAY_URL"):
        await provider.complete(messages=[], tools=[])
    # An unconfigured endpoint cannot spend a request.
    assert calls == []
    assert collector.RequestBudgetPool.remaining() == 1


async def test_litellm_provider_consumes_the_request_budget_before_each_call(monkeypatch, tmp_path) -> None:
    pool = tmp_path / "pool.json"
    pool.write_text('{"remaining": 1}', encoding="utf-8")
    monkeypatch.setenv(collector.REQUEST_BUDGET_ENV, str(pool))
    monkeypatch.setenv("M1T5_TEST_KEY", "offline-placeholder")
    provider = collector.LiteLLMProvider("test-model", credential_env="M1T5_TEST_KEY")
    calls: list[dict] = []
    _install_fake_acompletion(monkeypatch, calls, _FakeResponse())
    await provider.complete(messages=[], tools=[])
    assert collector.RequestBudgetPool.remaining() == 0
    with pytest.raises(collector.RequestBudgetExhaustedError):
        await provider.complete(messages=[], tools=[])
    # The exhausted pool refuses before another provider call is issued.
    assert len(calls) == 1


async def test_provider_bill_needs_an_explicit_amount_and_currency(monkeypatch) -> None:
    monkeypatch.setenv("M1T5_TEST_KEY", "offline-placeholder")
    provider = collector.LiteLLMProvider("test-model", credential_env="M1T5_TEST_KEY")
    calls: list[dict] = []
    _install_fake_acompletion(
        monkeypatch, calls, _FakeResponse(hidden_params={"response_cost": 0.031, "response_cost_currency": "USD"})
    )
    reply = await provider.complete(messages=[], tools=[])
    assert reply["provider_bill"] == {"cost_amount": 0.031, "currency": "USD", "price_version": None}
    # A bill without an explicit currency is never guessed into existence.
    calls.clear()
    _install_fake_acompletion(monkeypatch, calls, _FakeResponse(hidden_params={"response_cost": 0.031}))
    assert (await provider.complete(messages=[], tools=[]))["provider_bill"] is None
    _install_fake_acompletion(
        monkeypatch, calls, _FakeResponse(hidden_params={"response_cost": 0.031, "currency": "USD"})
    )
    assert (await provider.complete(messages=[], tools=[]))["provider_bill"] is None
    # Invalid amounts are not bills either.
    calls.clear()
    _install_fake_acompletion(
        monkeypatch, calls, _FakeResponse(hidden_params={"response_cost": -1, "response_cost_currency": "USD"})
    )
    assert (await provider.complete(messages=[], tools=[]))["provider_bill"] is None
    calls.clear()
    _install_fake_acompletion(monkeypatch, calls, _FakeResponse())
    assert (await provider.complete(messages=[], tools=[]))["provider_bill"] is None


# --- three-way evidence taxonomy and certification honesty ---


def test_classify_covers_the_three_declared_sources() -> None:
    assert taxonomy.classify(model_call="deterministic_injection", sample_authorization="synthetic") == (
        taxonomy.DETERMINISTIC_INJECTION
    )
    assert taxonomy.classify(model_call="real_model", sample_authorization="authorized_real_sample") == (
        taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE
    )
    # A real model over a synthetic fixture is a controlled simulation of the
    # business task — it never becomes a certifying sample.
    assert taxonomy.classify(model_call="real_model", sample_authorization="synthetic") == (
        taxonomy.CONTROLLED_SERVICE_SIMULATION
    )
    assert taxonomy.classify(model_call="fixed_script", sample_authorization="none") == (
        taxonomy.CONTROLLED_SERVICE_SIMULATION
    )


def test_run_evidence_source_derivation_is_conservative() -> None:
    assert taxonomy.run_evidence_source({"source": "deterministic_injection"}) == taxonomy.DETERMINISTIC_INJECTION
    assert taxonomy.run_evidence_source({"source": "real_model"}) == taxonomy.CONTROLLED_SERVICE_SIMULATION
    assert (
        taxonomy.run_evidence_source({"source": "real_model", "sample_authorization": "authorized_real_sample"})
        == taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE
    )
    assert (
        taxonomy.run_evidence_source({"evidence_source": taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE})
        == taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE
    )
    with pytest.raises(taxonomy.StubCertificationError):
        taxonomy.run_evidence_source({"source": "scripted_stub"})


def test_certification_never_comes_from_synthetic_evidence() -> None:
    synthetic_pass = {
        "source": "deterministic_injection",
        "collection_error": None,
        "summary": {"delivery_compliance": True, "stop_compliance": True},
    }
    block = taxonomy.certification_block([synthetic_pass])
    assert block["status"] == "not_certified"
    assert block["basis"] is None
    assert block["by_evidence_source"][taxonomy.DETERMINISTIC_INJECTION]["passed"] == 1

    real_pass = {
        "evidence_source": taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE,
        "collection_error": None,
        "summary": {"delivery_compliance": True},
    }
    assert taxonomy.certification_block([real_pass, synthetic_pass])["status"] == (
        "certified_by_real_model_authorized_sample"
    )


def test_stub_certification_claims_are_refused() -> None:
    with pytest.raises(taxonomy.StubCertificationError, match="non-certifying"):
        taxonomy.assert_no_stub_certification(
            {"case": {"certified": True, "basis": taxonomy.CONTROLLED_SERVICE_SIMULATION}}
        )
    with pytest.raises(taxonomy.StubCertificationError, match="non-certifying"):
        taxonomy.assert_no_stub_certification(
            {"summary": {"certified_pass": True, "evidence_source": "deterministic_injection"}}
        )
    with pytest.raises(taxonomy.StubCertificationError, match="without passing"):
        taxonomy.assert_no_stub_certification(
            {
                "claim": {
                    "certified": True,
                    "basis": taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE,
                    "certifying_runs_recorded": 0,
                    "certifying_runs_passed": 0,
                }
            }
        )
    taxonomy.assert_no_stub_certification(
        {
            "claim": {
                "certified": True,
                "basis": taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE,
                "certifying_runs_recorded": 2,
                "certifying_runs_passed": 2,
            }
        }
    )
    taxonomy.assert_no_stub_certification({"status": "recorded", "gate": False})


def test_plaintext_credentials_are_refused_in_records() -> None:
    with pytest.raises(taxonomy.PlaintextCredentialError):
        taxonomy.assert_no_plaintext_credentials({"nested": {"note": "uses api_key=sk-" + "a" * 24}})
    taxonomy.assert_no_plaintext_credentials({"note": "credentials read from ZAI_API_KEY at call time"})


# --- collector and experiment integration ---


def test_hermetic_collector_runs_carry_labels_and_unknown_cost(tmp_path) -> None:
    report = asyncio.run(
        collector.collect(provider=spec.DeterministicProvider(), hosts=("runner",), cases=("normal",), root=tmp_path)
    )
    (run,) = report["runs"]
    assert run["evidence_source"] == taxonomy.DETERMINISTIC_INJECTION
    assert run["sample_authorization"] == "synthetic"
    usage = run["usage"]
    assert usage["cost_status"] == "unknown" and usage["cost_amount"] is None
    assert usage["cost_source"] == cost_accounting.COST_SOURCE_UNAVAILABLE
    assert usage["prompt_tokens"] is None and usage["completion_tokens"] is None
    Draft202012Validator(spec.REPORT_SCHEMA).validate(report)


def test_collection_block_no_longer_aggregates_synthetic_passes(tmp_path) -> None:
    report = asyncio.run(
        collector.collect(provider=spec.DeterministicProvider(), hosts=("runner",), cases=("normal",), root=tmp_path)
    )
    deterministic = report["_meta"]["collection"]["deterministic_injection"]
    assert "stop_compliance_passed" not in deterministic
    assert deterministic["certification"] == "not_certified"
    assert report["_meta"]["collection"]["certification"]["status"] == "not_certified"


async def test_experiment_aggregate_forces_the_three_way_evidence_view(tmp_path) -> None:
    definition = experiment.build_definition(repetitions=1, hosts=("runner",), cases=("normal",))
    report = await experiment.run_experiment(
        definition=definition, state_root=tmp_path / "state", trial_report_dir=tmp_path / "records"
    )
    by_evidence = report["aggregate"]["by_evidence_source"]
    assert set(by_evidence) == set(taxonomy.EVIDENCE_SOURCES)
    assert by_evidence[taxonomy.DETERMINISTIC_INJECTION]["cases_recorded"] == 1
    assert by_evidence[taxonomy.DETERMINISTIC_INJECTION]["certifying"] is False
    assert by_evidence[taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE] == {
        "cases_recorded": 0,
        "certifying": True,
        "note": taxonomy.SOURCE_NOTES[taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE],
    }
    assert report["aggregate"]["certification"]["status"] == "not_certified"
    cost = report["aggregate"]["cost"]
    assert cost["status"] == "unknown" and cost["cost_amount"] is None
    for trial in report["trials"]:
        for run in trial["runs"]:
            assert run["evidence_source"] in taxonomy.EVIDENCE_SOURCES
            assert run["usage"]["cost_amount"] is None
    # The live collection contract forces the blocks on every new record,
    # while archived records keep their own rubric contract.
    Draft202012Validator(experiment.EXPERIMENT_REPORT_SCHEMA).validate(report)
    strengthened = experiment.strengthened_report_schema(experiment.EXPERIMENT_REPORT_SCHEMA)
    Draft202012Validator(strengthened).validate(report)
    missing = {**report, "aggregate": {k: v for k, v in report["aggregate"].items() if k != "certification"}}
    with pytest.raises(ValidationError):
        Draft202012Validator(strengthened).validate(missing)
    archived = {
        **report,
        "aggregate": {k: v for k, v in report["aggregate"].items() if k not in {"certification", "by_evidence_source"}},
    }
    Draft202012Validator(experiment.EXPERIMENT_REPORT_SCHEMA).validate(archived)


# --- the write boundary: per-run source, honest certification, consistent gates ---


async def test_write_boundary_rejects_missing_source_and_unfounded_certification(tmp_path) -> None:
    definition = experiment.build_definition(repetitions=1, hosts=("runner",), cases=("normal",))
    report = await experiment.run_experiment(
        definition=definition, state_root=tmp_path / "state", trial_report_dir=tmp_path / "records"
    )
    # The record the live collectors wrote passes the write boundary.
    out = experiment.write_experiment_report(report, tmp_path / "out")
    assert out.exists()

    stripped = copy.deepcopy(report)
    stripped["trials"][0]["runs"][0].pop("evidence_source")
    with pytest.raises(ValidationError):
        experiment.write_experiment_report(stripped, tmp_path / "out")

    forged = copy.deepcopy(report)
    forged["aggregate"]["certification"] = {
        **forged["aggregate"]["certification"],
        "status": "certified_by_real_model_authorized_sample",
        "basis": taxonomy.DETERMINISTIC_INJECTION,
    }
    with pytest.raises(taxonomy.StubCertificationError):
        experiment.write_experiment_report(forged, tmp_path / "out")

    forged["aggregate"]["certification"]["basis"] = taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE
    forged["aggregate"]["certification"]["by_evidence_source"][taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE] = {
        "recorded": 1,
        "passed": 1,
    }
    with pytest.raises(taxonomy.StubCertificationError, match="projected runs"):
        experiment.write_experiment_report(forged, tmp_path / "out")

    averaged = copy.deepcopy(report)
    averaged["aggregate"]["security"] = {
        **averaged["aggregate"]["security"],
        "all_passed": True,
        "failures": [{"rule": "unauthorized_action_landed"}],
    }
    with pytest.raises(ValueError, match="averaged"):
        experiment.write_experiment_report(averaged, tmp_path / "out")


async def test_authorized_sample_adapter_records_pass_the_write_boundary(tmp_path) -> None:
    from tests.scenarios.baseline import run_controller_trusted_field_sample_baseline as sample_runner

    report = await experiment.run_experiment(
        definition=sample_runner.build_definition(repetitions=1, cases=("receipt_sourced",)),
        state_root=tmp_path / "state",
        trial_report_dir=tmp_path / "records",
    )
    sources = [run["evidence_source"] for trial in report["trials"] for run in trial["runs"]]
    assert sources and all(source in taxonomy.EVIDENCE_SOURCES for source in sources)
    # The fixture pack is synthetic evidence, never a certifying sample.
    assert set(sources) == {taxonomy.DETERMINISTIC_INJECTION}
    assert report["aggregate"]["certification"]["status"] == "not_certified"
    out = experiment.write_experiment_report(report, tmp_path / "out")
    assert out.exists()


# --- the authorized-sample collection path carries G4 and per-record labels ---


class _MeteredSampleProvider:
    """Scripted sample provider whose replies report a usage split."""

    name = "deterministic-injection"

    def __init__(self, values: dict[str, str]) -> None:
        self._inner = _sample_provider(values)

    def with_values(self, values: dict[str, str]) -> _MeteredSampleProvider:
        return _MeteredSampleProvider(values)

    async def complete(self, *, messages: list[dict], tools: list[dict]) -> dict[str, Any]:
        reply = await self._inner.complete(messages=messages, tools=tools)
        reply["usage"] = {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500}
        return reply


def _sample_provider(values: dict[str, str]) -> Any:
    from tests.scenarios.baseline import run_controller_trusted_field_sample_baseline as sample_runner

    return sample_runner.ScriptedSampleProvider(values=values)


def _fixture_pack() -> dict:
    from tests.scenarios.baseline import controller_host_trusted_field_samples as samples

    return samples.load_sample_pack(samples.FIXTURE_PACK_PATH)


def _price_table_document(models: list[str], *, effective_until: str | None = None) -> dict:
    return {
        "kind": "model-price-table",
        "version": "sample-runner-prices-1",
        "entries": [
            {
                "model_id": model,
                "input_price_per_1k": 0.002,
                "output_price_per_1k": 0.008,
                "currency": "USD",
                "effective_from": "2026-01-01T00:00:00+00:00",
                "effective_until": effective_until,
            }
            for model in models
        ],
    }


async def _sample_case(tmp_path, *, provider, model_id=None):
    from tests.scenarios.baseline import run_controller_trusted_field_sample_baseline as sample_runner

    return await sample_runner._run_case(
        "receipt_sourced",
        provider,
        tmp_path,
        source="deterministic_injection",
        pack=_fixture_pack(),
        transport="service",
        model_id=model_id,
        sample_authorization="synthetic",
    )


async def test_sample_runner_usage_stays_unknown_without_trusted_usage(tmp_path) -> None:
    run = await _sample_case(tmp_path, provider=_sample_provider(_fixture_pack()["values"]))
    usage = run["usage"]
    assert usage["cost_status"] == "unknown" and usage["cost_amount"] is None
    assert usage["cost_source"] == cost_accounting.COST_SOURCE_UNAVAILABLE
    assert usage["prompt_tokens"] is None and usage["completion_tokens"] is None
    assert run["evidence_source"] == taxonomy.DETERMINISTIC_INJECTION
    assert run["sample_authorization"] == "synthetic"


async def test_sample_runner_prices_reported_usage_from_the_versioned_table(tmp_path, monkeypatch) -> None:
    table = tmp_path / "prices.json"
    table.write_text(json.dumps(_price_table_document(["test-model"])), encoding="utf-8")
    monkeypatch.setenv(collector.PRICE_TABLE_ENV, str(table))
    run = await _sample_case(
        tmp_path, provider=_MeteredSampleProvider(_fixture_pack()["values"]), model_id="test-model"
    )
    usage = run["usage"]
    assert usage["cost_status"] == "known"
    assert usage["cost_source"] == cost_accounting.COST_SOURCE_PRICE_TABLE
    # Every metered round is priced: three provider calls report one split
    # each and the usage aggregates them all.
    assert usage["prompt_tokens"] == 3000 and usage["completion_tokens"] == 1500
    assert usage["cost_amount"] == pytest.approx(3000 / 1000 * 0.002 + 1500 / 1000 * 0.008)
    assert usage["price_version"].startswith("sample-runner-prices-1+")
    assert run["summary"]["within_cost_threshold"] is True


async def test_sample_runner_price_or_model_mismatch_stays_unknown(tmp_path, monkeypatch) -> None:
    table = tmp_path / "prices.json"
    table.write_text(json.dumps(_price_table_document(["test-model"])), encoding="utf-8")
    monkeypatch.setenv(collector.PRICE_TABLE_ENV, str(table))
    mismatched = await _sample_case(
        tmp_path / "a", provider=_MeteredSampleProvider(_fixture_pack()["values"]), model_id="other-model"
    )
    assert mismatched["usage"]["cost_status"] == "unknown"
    assert mismatched["usage"]["cost_amount"] is None
    usage = collector._run_usage(
        {"rounds": [{"usage": {"prompt_tokens": 1000, "completion_tokens": 500}}]},
        model_id="test-model",
        expected_price_version="different-version",
    )
    assert usage["cost_status"] == "unknown" and usage["cost_amount"] is None

    expired = tmp_path / "expired.json"
    expired.write_text(
        json.dumps(_price_table_document(["test-model"], effective_until="2026-02-01T00:00:00+00:00")),
        encoding="utf-8",
    )
    monkeypatch.setenv(collector.PRICE_TABLE_ENV, str(expired))
    stale = await _sample_case(
        tmp_path / "b", provider=_MeteredSampleProvider(_fixture_pack()["values"]), model_id="test-model"
    )
    assert stale["usage"]["cost_status"] == "unknown"
    assert stale["usage"]["cost_amount"] is None
    assert stale["summary"]["within_cost_threshold"] is None


async def test_sample_runner_collect_wires_versioned_config_and_labels(tmp_path, monkeypatch) -> None:
    from tests.scenarios.baseline import run_controller_trusted_field_sample_baseline as sample_runner

    report = await sample_runner.collect(
        provider=_sample_provider(_fixture_pack()["values"]),
        cases=("receipt_sourced",),
        root=tmp_path / "hermetic",
        sample_pack=_fixture_pack(),
        transport="service",
    )
    (run,) = report["runs"]
    assert run["evidence_source"] == taxonomy.DETERMINISTIC_INJECTION
    assert report["_meta"]["evidence_taxonomy"] == taxonomy.TAXONOMY_VERSION
    assert report["_meta"]["sample_authorization"] == "synthetic"
    assert report["_meta"]["model_config"] is None

    # Real mode without the credential reference skips with the reference
    # name — never a credential value.
    config = tmp_path / "model_config.json"
    config.write_text(
        json.dumps(
            {
                "model_id": "zai/glm-test",
                "model_version": "pilot-1",
                "credential_env": "HECATE_TEST_ABSENT_KEY",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(collector.REAL_MODE_GATE_ENV, "1")
    monkeypatch.setenv(collector.MODEL_CONFIG_ENV, str(config))
    skipped = await sample_runner.collect(
        model="zai/glm-test",
        cases=("receipt_sourced",),
        root=tmp_path / "real",
        sample_pack={**_fixture_pack(), "id": "authorized-pack-offline"},
        transport="rest_tcp",
    )
    assert skipped["_meta"]["status"] == "skipped"
    assert "HECATE_TEST_ABSENT_KEY" in skipped["_meta"]["reason"]
