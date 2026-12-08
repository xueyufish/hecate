"""M1-T5a: recursive plaintext-credential detection and reference-izing redaction.

``hecate_governance.secrets`` is the authoritative grammar; the stdlib-only
copies inside the self-contained kernels are pinned by their own suites.
"""

from __future__ import annotations

from hecate_governance.secrets import (
    find_plaintext_secrets,
    is_secret_reference,
    redact_plaintext_secrets,
)


class TestRecursiveDetection:
    def test_shallow_findings_are_unchanged(self):
        findings = find_plaintext_secrets({"api_key": "sk-plain", "name": "cfg"})
        assert findings == ["api_key"]

    def test_deeply_nested_mappings_are_scanned(self):
        config = {"a": {"b": {"c": {"secret_token": "tok-plain"}}}}
        assert find_plaintext_secrets(config) == ["a.b.c.secret_token"]

    def test_lists_are_scanned_with_indexed_paths(self):
        payload = {"endpoints": [{"api_key": "sk-1"}, {"api_key": "sk-2"}]}
        assert find_plaintext_secrets(payload) == ["endpoints[0].api_key", "endpoints[1].api_key"]

    def test_references_and_booleans_are_not_findings(self):
        config = {
            "api_key": "env:API_KEY",
            "rotate_token": True,
            "nested": {"password": "file:secrets/pass", "count_token": False},
        }
        assert find_plaintext_secrets(config) == []

    def test_secret_ref_objects_are_accepted(self):
        config = {"api_key": {"secret_ref": "redacted:abc"}, "nested": {"token": {"secret_ref": "redacted:def"}}}
        assert find_plaintext_secrets(config) == []


class TestRedaction:
    def test_plaintext_values_become_secret_refs(self):
        payload = {
            "api_key": "sk-supersecret",
            "nested": {"auth_token": "tok-plain", "url": "env:NOT_A_SECRET"},
            "items": [{"db_password": "pw"}],
            "plan": "unchanged",
        }
        clean, findings = redact_plaintext_secrets(payload)
        assert findings == ["api_key", "nested.auth_token", "items[0].db_password"]
        assert clean["api_key"]["secret_ref"].startswith("redacted:")
        assert clean["nested"]["auth_token"]["secret_ref"].startswith("redacted:")
        assert clean["nested"]["url"] == "env:NOT_A_SECRET"
        assert clean["items"][0]["db_password"]["secret_ref"].startswith("redacted:")
        assert clean["plan"] == "unchanged"
        # The input is never mutated.
        assert payload["api_key"] == "sk-supersecret"

    def test_same_secret_yields_same_reference(self):
        one, _ = redact_plaintext_secrets({"api_key": "sk-same"})
        two, _ = redact_plaintext_secrets({"api_key": "sk-same"})
        assert one["api_key"] == two["api_key"]

    def test_findings_match_detection(self):
        payload = {"a": {"private_key": "-----BEGIN"}, "b": [{"access_token": "at"}]}
        assert find_plaintext_secrets(payload) == redact_plaintext_secrets(payload)[1]


def test_is_secret_reference_prefixes():
    assert is_secret_reference("env:NAME")
    assert is_secret_reference("file:secrets/x")
    assert is_secret_reference("ref:resolver-path")
    assert is_secret_reference("vault://kv/x")
    assert not is_secret_reference("sk-plain")
