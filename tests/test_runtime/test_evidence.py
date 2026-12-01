from __future__ import annotations

from hecate_runtime.evidence import EvidenceTracker


class TestEvidenceCapture:
    def test_capture_success_record(self) -> None:
        tracker = EvidenceTracker(session_id="sess-1")
        record = tracker.capture(
            tool_name="web_search",
            arguments={"query": "hecate"},
            raw_content="results page",
            node_id="tool",
            superstep=2,
        )
        assert record.tool_name == "web_search"
        assert record.tool_arguments == {"query": "hecate"}
        assert record.raw_content == "results page"
        assert record.is_error is False
        assert record.importance == 0.5
        assert record.provenance == {"node_id": "tool", "superstep": 2}
        assert record.session_id == "sess-1"
        assert len(tracker) == 1

    def test_capture_error_boosts_importance(self) -> None:
        tracker = EvidenceTracker()
        record = tracker.capture(tool_name="t", raw_content="boom", is_error=True)
        assert record.is_error is True
        assert record.importance == 0.6

    def test_capture_dict_payload_stores_normalized(self) -> None:
        tracker = EvidenceTracker()
        payload = {"rows": [1, 2, 3]}
        record = tracker.capture(tool_name="sql", raw_content=payload)
        assert record.normalized_content == payload
        assert "rows" in record.raw_content

    def test_capture_trims_oversized_content(self) -> None:
        tracker = EvidenceTracker()
        record = tracker.capture(tool_name="read_file", raw_content="x" * 50_000)
        assert len(record.raw_content) <= 8_000

    def test_capture_never_raises(self) -> None:
        tracker = EvidenceTracker()
        record = tracker.capture(tool_name="t", arguments={"bad": {1, 2}}, raw_content=object())
        assert record is not None


class TestReReferenceBoost:
    def test_match_existing_boosts_importance(self) -> None:
        tracker = EvidenceTracker()
        first = tracker.capture(tool_name="search", arguments={"q": "x"})
        assert first.importance == 0.5

        matched = tracker.match_existing("search", {"q": "x"})
        assert matched is first
        assert matched.references == 2
        assert matched.importance == 0.7

        second = tracker.capture(tool_name="search", arguments={"q": "x"}, reused=True)
        # The prior record keeps its match boost; the repeated call itself
        # is captured with the explicit-reuse bonus.
        assert first.importance == 0.7
        assert second.importance == 0.6
        assert len(tracker) == 2

    def test_match_existing_no_match_returns_none(self) -> None:
        tracker = EvidenceTracker()
        assert tracker.match_existing("nope", {}) is None

    def test_argument_order_insensitive_signature(self) -> None:
        tracker = EvidenceTracker()
        tracker.capture(tool_name="t", arguments={"a": 1, "b": 2})
        assert tracker.match_existing("t", {"b": 2, "a": 1}) is not None


class TestSnapshot:
    def test_snapshot_returns_all(self) -> None:
        tracker = EvidenceTracker()
        tracker.capture(tool_name="a")
        tracker.capture(tool_name="b")
        assert len(tracker.snapshot()) == 2

    def test_snapshot_filters_by_importance(self) -> None:
        tracker = EvidenceTracker()
        tracker.capture(tool_name="low")
        tracker.capture(tool_name="high", is_error=True, reused=True)  # 0.7
        assert [r.tool_name for r in tracker.snapshot(min_importance=0.7)] == ["high"]

    def test_session_id_property(self) -> None:
        assert EvidenceTracker(session_id="abc").session_id == "abc"
