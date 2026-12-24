"""ORM model aggregator.

Importing this package registers **every** platform model on
``hecate.core.database.Base.metadata`` (plus the two studio engine-layer
tables). The migration baseline and the schema drift gate depend on the
metadata being complete even when nothing else has imported the models —
plain ``alembic upgrade head`` loads only ``alembic/env.py``, which imports
this package for exactly that reason.

Keep this list in sync when adding a model module: an unregistered model
exists for the ORM but not for migrations, and the drift gate will flag the
table as missing.
"""

from hecate.models import (  # noqa: F401
    a2a_task,
    agent,
    agent_card_key,
    agent_deployment,
    agent_principal,
    agent_version,
    alert,
    api_key,
    approval,
    audit,
    backup,
    budget,
    channels,
    conversation,
    conversation_cluster,
    conversation_link,
    conversation_turn_score,
    dataset,
    dlp,
    document,
    evaluation,
    evidence,
    feature_flag,
    gateway_target,
    hook_config,
    im_binding_token,
    im_identity_binding,
    inference_endpoint,
    intent_package,
    kill_switch,
    knowledge,
    managed_delivery,
    memory,
    message,
    metric,
    model_cost_budget,
    model_deployment,
    model_pricing,
    model_provider,
    organization,
    pii_mapping,
    platform_event,
    plugin,
    prompt,
    quota,
    run,
    scheduled_task,
    security_finding,
    session,
    skill,
    skill_usage,
    skill_version,
    slack_events,
    standalone_enrollment,
    task,
    task_memory,
    tool,
    tool_decision,
    tool_policy,
    trace,
    trust_root,
    user,
    workspace,
    workspace_member,
)
from hecate.models import session as models_session  # noqa: F401  (aliased: tests shadow `session`)

# Studio engine-layer tables share the platform declarative base.
from hecate.studio.event_state import models as event_state_models  # noqa: F401
from hecate.studio.session_state import models as session_state_models  # noqa: F401
