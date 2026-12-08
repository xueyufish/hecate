"""Server-known credential registration for the persistence guards (M1-T5a).

Credentials the SERVER itself holds (settings-declared API keys, JWT
secrets, webhook tokens, storage passwords ...) are registered into the
plaintext-credential guards at composition time. From then on, every
persistence write boundary — the runtime event store and checkpoints, the
durable ledger / event log / checkpoint rows, and the trace span processor —
reference-izes those VALUES wherever they appear inside serialized or
free-text payloads, even when no secret-shaped field name carries them.

Each self-contained kernel keeps its own registry (pure stdlib, no
cross-package imports); this composition module registers the same
settings-derived values into all of them.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

#: Settings field names the server materializes as plaintext credentials.
_CREDENTIAL_SETTING_FIELDS: tuple[str, ...] = (
    "HECATE_API_KEYS",
    "PLATFORM_ADMIN_API_KEYS",
    "JWT_SECRET",
    "SLACK_EVENT_OBSERVATION_SIGNING_SECRET",
    "EMBEDDING_API_KEY",
    "QDRANT_API_KEY",
    "MILVUS_TOKEN",
    "WEAVIATE_API_KEY",
    "MINIO_SECRET_KEY",
    "SEARCH_API_KEY",
    "ALERT_SMTP_PASSWORD",
    "SSO_OIDC_CLIENT_SECRET",
    "SSO_LDAP_BIND_PASSWORD",
    "SCIM_BEARER_TOKEN",
    "VAULT_TOKEN",
    "VAULT_SECRET_ID",
    "AWS_SECRETS_SECRET_ACCESS_KEY",
    "BACKUP_S3_SECRET_KEY",
    "SIEM_WEBHOOK_TOKEN",
)


def collect_server_known_credentials(settings: Any) -> list[str]:
    """Collect plaintext credential values from the declared settings fields.

    Comma-separated lists contribute each element; SecretStr fields
    contribute their materialized value. Values shorter than 8 characters
    are dropped by the guards themselves (too generic to redact safely).
    """
    values: list[str] = []
    for field in _CREDENTIAL_SETTING_FIELDS:
        raw = getattr(settings, field, None)
        if raw is None:
            continue
        materialized = raw.get_secret_value() if hasattr(raw, "get_secret_value") else raw
        if not isinstance(materialized, str) or not materialized:
            continue
        if field in {"HECATE_API_KEYS", "PLATFORM_ADMIN_API_KEYS"}:
            values.extend(part.strip() for part in materialized.split(",") if part.strip())
        else:
            values.append(materialized)
    return values


def register_server_known_credentials() -> int:
    """Register the settings-held credential values into every guard registry.

    Returns the total number of newly registered values across the
    platform (governance), runtime, and durable registries.
    """
    from hecate.core.config import settings

    values = collect_server_known_credentials(settings)
    if not values:
        return 0
    registered = 0
    from hecate_governance.secrets import register_known_credentials as _register_governance

    registered += _register_governance(values)
    try:
        from hecate_durable.credential_guard import register_known_credentials as _register_durable

        registered += _register_durable(values)
    except ImportError:
        pass
    try:
        from hecate_runtime.credential_guard import register_known_credentials as _register_runtime

        registered += _register_runtime(values)
    except ImportError:
        pass
    if registered:
        logger.info("Registered %d server-known credential values for persistence guards", registered)
    return registered
