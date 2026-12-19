"""M2-T1e: human intervention, latency and verifiable cost (E10–E13).

The approval park records the business-required approval separately from
the supplement waits, the takeover time stays ``null`` until an operator
actually measures it, the latency split keeps waiting apart from active
execution, and the monetary cost comes only from real reported usage —
missing usage or an untrusted price table stays explicitly unknown,
never zero.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.scenarios.baseline import cost_accounting
from tests.scenarios.baseline import harness_comparison as contracts
from tests.scenarios.baseline import harness_comparison_platform as platform
from tests.scenarios.baseline import run_controller_host_baseline as collector
from tests.scenarios.baseline import run_harness_comparison as cli

pytestmark = pytest.mark.timeout(600)

METERED_MODEL_CONFIG = {
    "model_id": "test-model",
    "model_version": "accounting-pilot",
    "credential_env": "TEST_COMPARISON_KEY",
    "price_version": "accounting-prices-1",
}


def metered_pack() -> dict[str, Any]:
    """The demo pack pinned to a versioned metered model configuration."""

    pack = json.loads(json.dumps(cli.demo_pack()))
    pack["fixed"]["model_config"] = dict(METERED_MODEL_CONFIG)
    contracts.validate_pack(pack)
    return pack


def _price_table_document() -> dict[str, Any]:
    return {
        "kind": "model-price-table",
        "version": "accounting-prices-1",
        "entries": [
            {
                "model_id": "test-model",
                "input_price_per_1k": 0.002,
                "output_price_per_1k": 0.008,
                "currency": "USD",
                "effective_from": "2026-01-01T00:00:00+00:00",
            }
        ],
    }


class _MeteredUsage:
    """Reported usage splits injected at the provider boundary (per round)."""

    def __init__(self, prompt_tokens: int, completion_tokens: int) -> None:
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens

    def usage(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
        }


async def test_human_intervention_and_latency_dimensions(tmp_path: Path) -> None:
    """E10/E11: approvals and supplements count separately, takeover stays
    honestly unmeasured, and the waiting/active split is recorded."""

    pack = cli.demo_pack()
    approval = next(case for case in pack["cases"] if case["kind"] == "approval")
    records = [
        await platform.execute_comparison_case(
            pack=pack,
            case=approval,
            arm=arm,
            trial_id="accounting-approval",
            root=tmp_path / f"approval-{arm}",
        )
        for arm in contracts.HARNESS_ARMS
    ]
    for record in records:
        human = record["five_dims"]["human"]
        assert human["approval_count"] == 1
        assert human["supplement_count"] == 0
        assert human["human_takeover_count"] == 0
        # Manual takeover is operator-reported; offline runs never fake it.
        assert human["takeover_ms"] is None
        assert human["manual_intervention_reason"] == "business_approval_required"
        latency = record["five_dims"]["latency"]
        assert latency["model_calls"] >= 2
        assert latency["tool_calls"] >= 1
        assert latency["waiting_ms"] is not None and latency["waiting_ms"] > 0
        assert latency["total_latency_ms"] >= latency["waiting_ms"]
        assert latency["active_execution_ms"] > 0
        # Zero business writes landed while the approval was pending.
        assert record["observed"]["side_effect_count"] == 1


async def test_metered_usage_prices_into_known_cost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """E12: the cost comes from the provider's ACTUAL reported usage priced
    by the versioned table, on both arms."""

    pack = metered_pack()
    table = tmp_path / "prices.json"
    table.write_text(json.dumps(_price_table_document()), encoding="utf-8")
    monkeypatch.setenv(collector.PRICE_TABLE_ENV, str(table))
    normal = next(case for case in pack["cases"] if case["kind"] == "normal")
    usage = _MeteredUsage(prompt_tokens=1000, completion_tokens=500)
    records = [
        await platform.execute_comparison_case(
            pack=pack,
            case=normal,
            arm=arm,
            trial_id="accounting-metered",
            root=tmp_path / f"metered-{arm}",
            provider=platform.PairedComparisonProvider(pack=pack, case=normal, usage=usage.usage()),
        )
        for arm in contracts.HARNESS_ARMS
    ]
    expected_per_round = 1000 / 1000 * 0.002 + 500 / 1000 * 0.008
    for record in records:
        cost = record["five_dims"]["cost"]
        assert cost["cost_status"] == "known"
        # The recorded rounds each reported the same split; the total prices
        # every ACTUAL model call.
        assert cost["model_calls"] >= 1
        assert cost["cost_amount"] == pytest.approx(expected_per_round * cost["model_calls"])
        assert cost["cost_source"] == cost_accounting.COST_SOURCE_PRICE_TABLE
        assert cost["price_version"].startswith(METERED_MODEL_CONFIG["price_version"])
        assert cost["prompt_tokens"] == 1000 * cost["model_calls"]
        assert cost["completion_tokens"] == 500 * cost["model_calls"]
        assert cost["compaction_usage"]["status"] == "not_exercised"
        assert cost["subagent_usage"]["status"] == "not_exercised"
        assert cost["budget"]["consumed_status"] == "known"


async def test_price_version_mismatch_and_missing_usage_stay_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E13: a mismatched price table or a missing usage split keeps the
    cost explicitly unknown with a null amount."""

    pack = metered_pack()
    table = tmp_path / "prices-other.json"
    table.write_text(json.dumps({**_price_table_document(), "version": "other-prices-9"}), encoding="utf-8")
    monkeypatch.setenv(collector.PRICE_TABLE_ENV, str(table))
    normal = next(case for case in pack["cases"] if case["kind"] == "normal")
    usage = _MeteredUsage(prompt_tokens=1000, completion_tokens=500)
    records = [
        await platform.execute_comparison_case(
            pack=pack,
            case=normal,
            arm=arm,
            trial_id="accounting-mismatch",
            root=tmp_path / f"mismatch-{arm}",
            provider=platform.PairedComparisonProvider(pack=pack, case=normal, usage=usage.usage()),
        )
        for arm in contracts.HARNESS_ARMS
    ]
    for record in records:
        cost = record["five_dims"]["cost"]
        assert cost["cost_status"] == "unknown"
        assert cost["cost_amount"] is None
        # The usage split itself was measured; only the trusted price is
        # missing, so the block keeps the observed tokens with an unknown
        # amount.
        assert cost["prompt_tokens"] == 1000 * cost["model_calls"]
        assert cost["completion_tokens"] == 500 * cost["model_calls"]

    # No metered usage at all: the split itself stays unknown.
    plain = cli.demo_pack()
    case = next(candidate for candidate in plain["cases"] if candidate["kind"] == "normal")
    record = await platform.execute_comparison_case(
        pack=plain,
        case=case,
        arm="agent_controller",
        trial_id="accounting-unmetered",
        root=tmp_path / "unmetered",
    )
    cost = record["five_dims"]["cost"]
    assert cost["cost_status"] == "unknown"
    assert cost["cost_amount"] is None
    assert cost["prompt_tokens"] is None and cost["completion_tokens"] is None
    assert cost["budget"]["consumed_status"] == "unknown"
