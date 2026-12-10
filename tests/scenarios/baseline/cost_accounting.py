"""G4 monetary cost accounting for the scenario collectors (M1-T5b).

Cost semantics mirror ``src/hecate/ops/cost.py`` exactly: per model a
versioned price entry carries ``input_price_per_1k`` / ``output_price_per_1k``
and a currency, selected by time-ranged validity (``effective_from`` /
``effective_until``), and

    cost = prompt_tokens / 1000 * input_price_per_1k
         + completion_tokens / 1000 * output_price_per_1k

rounded to six decimals. Two cost sources are accepted: a supplier billing
field (``provider_bill``) or a versioned price table aligned with the
platform's pricing semantics (``versioned_price_table``). When either the
usage split or a trusted unit price is missing, the block is explicitly
``cost_status: "unknown"`` with ``cost_amount: null`` — never zero-filled,
never an estimate presented as a final cost.

Strong-model configuration is versioned and references credentials by
environment-variable NAME only; no credential value is ever stored in a
definition, record or price table (``assert_no_plaintext_credentials``).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tests.scenarios.baseline.evidence_taxonomy import assert_no_plaintext_credentials

PRICE_TABLE_KIND = "model-price-table"
COST_SOURCE_PROVIDER_BILL = "provider_bill"
COST_SOURCE_PRICE_TABLE = "versioned_price_table"
COST_SOURCE_UNAVAILABLE = "unavailable"

_CREDENTIAL_ENV_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,}$")


@dataclass(frozen=True)
class PriceEntry:
    """One time-ranged unit price, mirroring ``ModelPricingModel``."""

    model_id: str
    input_price_per_1k: float
    output_price_per_1k: float
    currency: str
    effective_from: str
    effective_until: str | None = None

    def covers(self, at_time: datetime) -> bool:
        """Return whether this entry is effective at the given instant."""

        start = datetime.fromisoformat(self.effective_from)
        if self.effective_until is None:
            return at_time >= start
        return start <= at_time < datetime.fromisoformat(self.effective_until)


@dataclass(frozen=True)
class ModelConfig:
    """Versioned strong-model configuration; credentials by env reference.

    ``api_base_env`` optionally names the environment variable holding the
    gateway endpoint URL. Like ``credential_env`` it stores the variable
    NAME only — never the URL itself and never anything carrying
    credentials; the value is read at call time and never recorded.
    """

    model_id: str
    model_version: str
    credential_env: str
    price_version: str | None = None
    api_base_env: str | None = None

    def validate(self) -> None:
        """Reject unpinned models and anything but a bare env-var reference."""

        if not self.model_id.strip():
            raise ValueError("model_id must name the model actually called")
        if not self.model_version.strip():
            raise ValueError("model_version must pin the provider-reported or declared version")
        if not _CREDENTIAL_ENV_PATTERN.match(self.credential_env):
            raise ValueError("credential_env must be an environment variable NAME, never a value")
        if self.api_base_env is not None and (
            not isinstance(self.api_base_env, str) or not _CREDENTIAL_ENV_PATTERN.fullmatch(self.api_base_env)
        ):
            raise ValueError("api_base_env must be an environment variable NAME, never a URL or a value")
        assert_no_plaintext_credentials(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        config: dict[str, Any] = {
            "model_id": self.model_id,
            "model_version": self.model_version,
            "credential_env": self.credential_env,
            "price_version": self.price_version,
        }
        # Only an explicitly configured gateway reference appears here, so
        # existing configuration dicts keep their exact key set.
        if self.api_base_env is not None:
            config["api_base_env"] = self.api_base_env
        return config

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> ModelConfig:
        api_base_env = data.get("api_base_env")
        config = cls(
            model_id=str(data.get("model_id", "")),
            model_version=str(data.get("model_version", "")),
            credential_env=str(data.get("credential_env", "")),
            price_version=data.get("price_version"),
            api_base_env=api_base_env,
        )
        config.validate()
        # The raw mapping is scanned too: extra keys must not smuggle
        # credential material past the field-level checks.
        assert_no_plaintext_credentials(data)
        return config


class PriceTable:
    """A versioned price table with the platform's pricing semantics.

    ``price_version`` is the table's declared version plus a digest of its
    entries, so a recorded cost always names the exact price basis it used.
    """

    def __init__(self, version: str, entries: list[PriceEntry], *, source: str = "versioned_price_table") -> None:
        if not version.strip():
            raise ValueError("a price table must carry a version label")
        self.version = version
        self.entries = list(entries)
        self.source = source

    @property
    def price_version(self) -> str:
        digest = hashlib.sha256(
            json.dumps(
                [
                    {
                        "model_id": entry.model_id,
                        "input_price_per_1k": entry.input_price_per_1k,
                        "output_price_per_1k": entry.output_price_per_1k,
                        "currency": entry.currency,
                        "effective_from": entry.effective_from,
                        "effective_until": entry.effective_until,
                    }
                    for entry in self.entries
                ],
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        return f"{self.version}+{digest[:16]}"

    def effective_price(self, model_id: str, at_time: datetime) -> PriceEntry | None:
        """Select the price effective at one instant (``get_effective_pricing``)."""

        candidates = [entry for entry in self.entries if entry.model_id == model_id and entry.covers(at_time)]
        if not candidates:
            return None
        return max(candidates, key=lambda entry: entry.effective_from)

    @classmethod
    def from_document(cls, document: dict[str, Any]) -> PriceTable:
        """Build a table from its machine-readable document form."""

        assert_no_plaintext_credentials(document)
        if document.get("kind") != PRICE_TABLE_KIND:
            raise ValueError(f"price table document must declare kind {PRICE_TABLE_KIND!r}")
        entries = [
            PriceEntry(
                model_id=str(entry["model_id"]),
                input_price_per_1k=float(entry["input_price_per_1k"]),
                output_price_per_1k=float(entry["output_price_per_1k"]),
                currency=str(entry.get("currency", "USD")),
                effective_from=str(entry["effective_from"]),
                effective_until=entry.get("effective_until"),
            )
            for entry in document.get("entries", [])
        ]
        if not entries:
            raise ValueError("a price table needs at least one entry")
        return cls(str(document["version"]), entries)

    @classmethod
    def from_json_file(cls, path: Path) -> PriceTable:
        return cls.from_document(json.loads(Path(path).read_text(encoding="utf-8")))


def unknown_cost(
    reason: str, *, prompt_tokens: int | None = None, completion_tokens: int | None = None
) -> dict[str, Any]:
    """The explicit unknown-cost block; amounts stay null, never zero."""

    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cost_status": "unknown",
        "cost_amount": None,
        "currency": None,
        "price_version": None,
        "cost_source": COST_SOURCE_UNAVAILABLE,
        "reason": reason,
    }


def resolve_cost(
    *,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    model_id: str | None,
    price_table: PriceTable | None = None,
    provider_bill: dict[str, Any] | None = None,
    at_time: datetime | None = None,
) -> dict[str, Any]:
    """Resolve one run's monetary cost from billing fields or a price table.

    Supplier billing fields win when they carry an authoritative amount and
    currency. Otherwise a versioned price table prices the reported usage
    split. Missing usage or missing trusted price is recorded as explicit
    unknown — never zero, never an estimate.
    """

    if type(prompt_tokens) is not int or prompt_tokens < 0:
        prompt_tokens = None
    if type(completion_tokens) is not int or completion_tokens < 0:
        completion_tokens = None

    if provider_bill is not None:
        amount = provider_bill.get("cost_amount")
        currency = provider_bill.get("currency")
        if type(amount) in (int, float) and amount >= 0 and isinstance(currency, str) and currency:
            return {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "cost_status": "known",
                "cost_amount": round(float(amount), 6),
                "currency": currency,
                "price_version": provider_bill.get("price_version") or COST_SOURCE_PROVIDER_BILL,
                "cost_source": COST_SOURCE_PROVIDER_BILL,
                "reason": "supplier billing fields",
            }

    if prompt_tokens is None or completion_tokens is None:
        return unknown_cost(
            "provider did not report a complete usage split",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    if not (model_id and model_id.strip()) or price_table is None:
        return unknown_cost(
            "no trusted unit price for the recorded model",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    entry = price_table.effective_price(model_id, at_time or datetime.now(UTC))
    if entry is None:
        return unknown_cost(
            "no effective price entry for the recorded model",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    cost_amount = prompt_tokens / 1000 * entry.input_price_per_1k + completion_tokens / 1000 * entry.output_price_per_1k
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cost_status": "known",
        "cost_amount": round(cost_amount, 6),
        "currency": entry.currency,
        "price_version": price_table.price_version,
        "cost_source": COST_SOURCE_PRICE_TABLE,
        "reason": "versioned price table aligned with src/hecate/ops/cost.py semantics",
    }


def usage_from_rounds(rounds: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate the provider-reported usage split over recorded rounds."""

    prompt = 0
    completion = 0
    total = 0
    totals_measured = 0
    splits_measured = 0
    for round_record in rounds:
        usage = round_record.get("usage") if isinstance(round_record, dict) else None
        if not isinstance(usage, dict):
            continue
        prompt_value = usage.get("prompt_tokens")
        completion_value = usage.get("completion_tokens")
        total_value = usage.get("total_tokens")
        if type(total_value) is int and total_value >= 0:
            total += total_value
            totals_measured += 1
        if type(prompt_value) is int and prompt_value >= 0 and type(completion_value) is int and completion_value >= 0:
            prompt += prompt_value
            completion += completion_value
            splits_measured += 1
    complete_split = bool(rounds) and splits_measured == len(rounds)
    complete_total = bool(rounds) and totals_measured == len(rounds)
    return {
        "source": "reported" if complete_split or complete_total else "unverified",
        "prompt_tokens": prompt if complete_split else None,
        "completion_tokens": completion if complete_split else None,
        "token_total": total if complete_total else None,
    }


def sum_costs(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate per-run cost blocks without converting unknowns to zero.

    The aggregate is ``known`` only when every counted run priced; any
    unknown run keeps the aggregate explicitly ``unknown`` and the partial
    totals are reported as such.
    """

    counted = [block for block in blocks if isinstance(block, dict)]
    known = [block for block in counted if block.get("cost_status") == "known"]
    unknown = [block for block in counted if block.get("cost_status") != "known"]
    currencies = {block.get("currency") for block in known}
    mixed_currencies = len(currencies) > 1
    total = round(sum(float(block["cost_amount"]) for block in known), 6) if known and not mixed_currencies else None
    fully_known = bool(counted) and not unknown and not mixed_currencies
    reason = "runs without a trusted unit price or complete usage stay unknown; unknown is never zero-filled"
    if mixed_currencies:
        reason = "recorded costs use multiple currencies and have no comparable total"
    elif fully_known:
        reason = "every counted run priced from a recorded cost source"
    return {
        "status": "known" if fully_known else "unknown",
        "reason": reason,
        "cost_amount": total if fully_known else None,
        "currency": (known[0].get("currency") if known else None) if fully_known else None,
        "runs_known": len(known),
        "runs_unknown": len(unknown),
        "partial_total_of_known_runs": total,
    }
