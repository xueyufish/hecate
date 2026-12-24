// Task/Run observation types and API helpers (step14 read-only slice).
// Built on the exported `api` singleton so auth refresh is reused; this file
// deliberately does not modify lib/api-client.ts.

import { api } from "@/lib/api-client";

export interface TaskSummary {
  task_id: string;
  goal: string;
  lifecycle_state: string;
  created_at: string | null;
}

export interface TaskListResponse {
  items: TaskSummary[];
  total: number;
}

export interface RunSummary {
  run_id: string;
  attempt_no: number;
  deployment_id: string;
  backend_ref: Record<string, unknown>;
  projection: Record<string, unknown>;
  /**
   * Whitelisted delivery-acceptance view recorded with this run's terminal
   * state. Absent means the run has no acceptance record at all (an
   * execution that predates the surface or never evaluated a delivery) —
   * that is NOT the recorded `not_declared` verdict.
   */
  delivery_acceptance?: DeliveryAcceptanceView;
  event_cursor: number | null;
}

export interface AcceptanceCheckItem {
  kind: string | null;
  status: string | null;
  detail?: string;
}

export interface DeliveryAcceptanceView {
  status:
    | "passed"
    | "acceptance_failed"
    | "acceptance_unverified"
    | "not_declared"
    | "uninterpretable";
  /** Acceptance-standard version; null on `not_declared`. */
  version?: number | null;
  declaration_sha256?: string | null;
  checker_version?: string | null;
  content_sha256?: string | null;
  record_sha256?: string | null;
  checks?: AcceptanceCheckItem[];
  final_decision?: { decision_step_id?: string; content_digest?: string };
  evaluated_by?: Record<string, unknown>;
  /** Present on `uninterpretable`: why the stored record cannot be read. */
  reason?: string;
  /** The raw recorded status, when a view was downgraded to uninterpretable. */
  recorded_status?: string;
}

export interface ContinuationFailedCheck {
  kind: string | null;
  status: string | null;
  detail?: string;
}

export interface ContinuationAttemptSummary {
  /** 1-based trigger index recorded with the trigger fact. */
  attempt?: number | null;
  candidate_decision_step_id?: string | null;
  candidate_digest?: string | null;
  /** The acceptance verdict that triggered the correction. */
  status?: string | null;
  standard_version?: number | null;
  effective_turn?: number | null;
  failed_checks?: ContinuationFailedCheck[] | null;
}

/**
 * Task-level controlled-continuation trail projected by the read-only task
 * detail GET. Absence of the whole summary means "no recorded continuation
 * information" — never that the policy is off — and a recorded trigger says
 * nothing about whether the follow-up model call completed.
 */
export interface TaskContinuationSummary {
  max_continuations?: number | null;
  attempts?: ContinuationAttemptSummary[];
}

/**
 * A recorded task reference carried inside the parent-child delegation
 * facts. The API echoes it verbatim from the delegation stamp / wait
 * contract; every field must re-validate locally before a navigation link
 * is built — a relationship reference never grants access by itself.
 */
export interface AgentTaskRef {
  kind?: string | null;
  issuer_domain?: string | null;
  id?: string | null;
}

/**
 * Child side of a delegation: the durable stamp this task was accepted
 * under. Absent from the detail = this task is not a recorded delegation
 * child (which is not the same as "delegation is impossible").
 */
export interface AgentChildParentStamp {
  alias?: string | null;
  call_id?: string | null;
  parent_task_ref?: AgentTaskRef | null;
}

/**
 * The parent's currently recorded agent-child wait facts. Only the CURRENT
 * wait is summarized — the API promises no full call history. `consumed`
 * is a callback-consumption fact: it never means the child succeeded and
 * never means the parent's goal passed.
 */
export interface AgentChildPendingCall {
  alias?: string | null;
  call_id?: string | null;
  child_task_ref?: AgentTaskRef | null;
  consumed?: boolean | null;
}

/**
 * Parent side: accepted-call count plus, when a child wait is currently
 * bound, its live consumption summary. Absent = no recorded delegation
 * surface on this task (a `accepted_calls` of 0 IS recorded and shown).
 */
export interface AgentChildrenSummary {
  accepted_calls?: number | null;
  pending?: AgentChildPendingCall | null;
}

/**
 * One recorded workflow step observation: the declaration fields the page
 * needs plus the parent's persisted step facts. Every optional field absent
 * means "never recorded" — never false; recorded markers are shown
 * verbatim.
 */
export interface WorkflowStepObservation {
  /** 0-based position in the declared step list. */
  index: number;
  goal: string;
  /** Recorded execution mode (`chat` default / `controller`). */
  mode: string;
  /** Verified submitted child task id. Absent = none could be verified
   * here, which is NOT the same as "no submission happened" — the flag
   * fields below carry that distinction. */
  child_task_id?: string;
  /** The step's verified callback was consumed (consumption fact only). */
  callback_applied?: boolean;
  /** Verbatim persisted marker (`closed_unexecuted` /
   * `held_for_reconciliation`); absent = no marker recorded. */
  step_state?: string;
  /** The parent's CURRENT wait binds this step. */
  waiting?: { consumed?: boolean | null };
  /** A submission reference exists but could not be verified in this
   * workspace (missing, soft-deleted, foreign child) or cannot be read. */
  child_unverified?: boolean;
  /** The submission lookup failed; absence of a submission is unknown. */
  submission_read_failed?: boolean;
  /** Recorded facts contradict each other (stamp/callback mismatch). */
  binding_inconsistent?: boolean;
  /** No committed submission and no consumed callback recorded. */
  no_submission?: boolean;
}

/**
 * Task-level workflow step observation projected by the read-only detail
 * GET. Absent = the task declares no workflow; present always carries the
 * declared steps with whatever facts exist.
 */
export interface WorkflowStepsSummary {
  steps: WorkflowStepObservation[];
  /** The durable store cannot read step submissions here. */
  submissions_unsupported?: boolean;
  /** The recorded workflow declaration no longer parses. */
  declaration_unreadable?: boolean;
}

/**
 * Child side of a workflow step: the durable parent stamp the step was
 * submitted under. Absent = this task is not a recorded workflow step.
 */
export interface WorkflowParentStamp {
  parent_task_ref?: AgentTaskRef | null;
  step_index?: number | null;
  /** The parent could not be verified within the current workspace. */
  parent_unverified?: boolean;
  /** The stamp contradicts the parent's declaration or submission. */
  binding_inconsistent?: boolean;
}

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// Matches the task issuer in execution.task_control, independently of any
// imported task's provenance. Equal foreign issuers do not map remote IDs.
const PLATFORM_TASK_ISSUER = "hecate";

/**
 * Build the local task-detail link for a recorded reference, or null when
 * the reference cannot be safely navigated: wrong kind, an issuer domain
 * that is not the platform this page is running on, or a non-UUID id. A
 * null result must render as recorded text, never as a guessed link.
 */
export function localTaskLinkFromRef(
  ref: AgentTaskRef | null | undefined,
  currentIssuerDomain: string | null | undefined,
): string | null {
  if (!ref || typeof ref !== "object") return null;
  if (ref.kind !== "task") return null;
  if (currentIssuerDomain !== PLATFORM_TASK_ISSUER || ref.issuer_domain !== PLATFORM_TASK_ISSUER) return null;
  if (typeof ref.id !== "string" || !UUID_PATTERN.test(ref.id)) return null;
  return `/ops-center/tasks/${ref.id}`;
}

export interface TaskDetail {
  task_id: string;
  goal: string;
  issuer_domain: string;
  workspace_id: string;
  lifecycle_state: string;
  /** Durable-record revision read with this response; null = no record. */
  revision: number | null;
  created_at: string | null;
  runs: RunSummary[];
  wait?: Record<string, unknown>;
  /** Task-level continuation trail; absent = no recorded continuation info. */
  continuation?: TaskContinuationSummary;
  /** Child side of a delegation; absent = this task is not a recorded child. */
  agent_child_parent?: AgentChildParentStamp;
  /** Parent side of delegation; absent = no recorded delegation surface. */
  agent_children?: AgentChildrenSummary;
  /**
   * Cumulative Agent-child usage already recorded against this parent task,
   * folded in by consumed child callbacks. Present only when the counter was
   * recorded — a recorded `0` is real; absence means 未记录. It is a
   * persisted accounting figure, never a real-time balance or verified bill.
   */
  agent_child_budget_used?: number;
  /**
   * Cumulative workflow-controller-step usage recorded against this parent
   * task through verified step callbacks; only steps with a declared budget
   * slice meter. Present only when recorded — absence means 未记录.
   */
  workflow_budget_used?: number;
  /** Task-level workflow step list; absent = this task declares no workflow. */
  workflow_steps?: WorkflowStepsSummary;
  /** Child side of a workflow step; absent = not a recorded workflow child. */
  workflow_parent?: WorkflowParentStamp;
  /** Server-owned live-supplement composer capability; absent = the task
   * carries no live-input surface at all (non-controller or legacy). */
  live_input?: TaskLiveInputCapability;
  /** M2-T4: the effective kill switch state of this task's workspace, agent
   * and deployment; absent = the server did not report it. */
  kill_switch?: KillSwitchState;
}

/** Server-owned capability for the running-task supplement composer. The
 * page never derives write permission locally: unsupported shapes state
 * their own explicit reason. */
export interface TaskLiveInputCapability {
  supported: boolean;
  reason: string | null;
}

export interface RunActionItem {
  action_key: string;
  execution_id: string | null;
  tool_call_id: string | null;
  tool_name: string | null;
  arguments_digest: string | null;
  side_effect_class: string | null;
  state: string | null;
  outcome: string | null;
  result_digest: string | null;
  pending_reconciliation: boolean;
}

export interface RunActionsResponse {
  run_id: string;
  task_id: string;
  actions: RunActionItem[];
  ledger_source: string;
  supported: boolean;
  /** M2-T4: the freeze state of the run's scope; absent = not reported. */
  kill_switch?: KillSwitchState;
}

/**
 * Verdict of re-checking one recorded digest. `verified` means only that
 * the stored content still hashes to the recorded value — never that the
 * business goal passed.
 */
export type DigestVerificationStatus = "verified" | "mismatch" | "unverifiable" | "unsupported";

export interface DigestVerification {
  status: DigestVerificationStatus;
  algorithm: string;
  subject: string;
  recorded_digest: string | null;
  computed_digest: string | null;
}

export interface DecisionReference {
  status: "linked" | "not_recorded";
  decision_step_id: string | null;
  content_digest: string | null;
}

export interface ActionEvidenceReceipt {
  task_id: string;
  run_id: string;
  action_key: string;
  execution_id: string | null;
  tool_call_id: string | null;
  tool_name: string | null;
  side_effect_class: string | null;
  arguments_digest: string | null;
  recovery_state: string | null;
  outcome: string | null;
  result_digest: string | null;
  pending_reconciliation: boolean;
  outcome_recorded_at: string | null;
  result_state: "recorded" | "missing" | "unknown";
  arguments_verification: DigestVerification;
  result_verification: DigestVerification;
  decision_ref: DecisionReference;
  read_at: string;
  ledger_source: string;
  /**
   * M2-T4: the server-recorded identity the run's actions were performed
   * under — the principal entitled to query the downstream about this
   * action (frozen on the run at creation). `not_recorded` is a real
   * answer for a run whose identity chain no longer parses.
   */
  principal?: PrincipalReference;
}

export interface PrincipalReference {
  status: "recorded" | "not_recorded";
  initiator: string | null;
  principal_id: string | null;
  deployment_ref: Record<string, unknown> | null;
  workload_id: string | null;
}

export type KillSwitchScope = "workspace" | "agent" | "deployment";
export type KillSwitchReason =
  | "kill_switch_workspace"
  | "kill_switch_agent"
  | "kill_switch_deployment"
  | "revocation_unverified";

/**
 * M2-T4: the effective kill switch state of one scope triple, as the server
 * computed it. `frozen` means new tasks, Child Runs and wakes of this scope
 * are refused and its queued work is held; reads and receipts stay
 * available. `unverified` marks a state the server could not read — never
 * render it as "not frozen".
 */
export interface KillSwitchState {
  workspace_id: string | null;
  agent_id: string | null;
  deployment_id: string | null;
  frozen: boolean | null;
  reason: KillSwitchReason | null;
  active_scopes: string[];
  new_tasks_blocked: boolean | null;
  /** Null when the current state could not be verified. */
  new_actions_blocked: boolean | null;
  unverified: boolean;
}

/** One active freeze row of the workspace (management status view). */
export interface KillSwitchFreeze {
  scope: KillSwitchScope;
  agent_id: string | null;
  deployment_id: string | null;
  reason: string;
  activated_by: string;
  activated_at: string | null;
  activation_id: string;
  released_at: string | null;
  released_by: string | null;
  release_reason: string | null;
  release_id: string | null;
  activation_count: number;
}

export interface KillSwitchStatus extends KillSwitchState {
  /** Every active freeze row of the workspace, newest first. */
  freezes: KillSwitchFreeze[];
}

export type KillSwitchOutcome = "activated" | "already_active" | "released" | "not_frozen";

/** One management operation's receipt: what was asked, what changed, by whom. */
export interface KillSwitchReceipt {
  operation: "activate" | "release";
  operation_id: string;
  scope: KillSwitchScope;
  agent_id: string | null;
  deployment_id: string | null;
  outcome: KillSwitchOutcome;
  actor_id: string;
  reason: string;
  performed_at: string;
  /** The same operation id replays the recorded receipt. */
  replayed: boolean;
  freeze: KillSwitchFreeze | null;
}

export interface KillSwitchAuditItem {
  operation_id: string;
  operation: "activate" | "release";
  scope: KillSwitchScope;
  target: string;
  agent_id: string | null;
  deployment_id: string | null;
  outcome: KillSwitchOutcome;
  actor_id: string;
  reason: string;
  performed_at: string | null;
}

export interface KillSwitchAuditResponse {
  items: KillSwitchAuditItem[];
  total: number;
}

export interface KillSwitchOperateRequest {
  scope: KillSwitchScope;
  reason: string;
  /** The caller's idempotency identity; one operation, one id. */
  operation_id: string;
  agent_id?: string | null;
  deployment_id?: string | null;
}

export interface RunActionEvidenceResponse {
  run_id: string;
  task_id: string;
  supported: boolean;
  ledger_source: string;
  receipt?: ActionEvidenceReceipt;
  /** M2-T4: the freeze state of the action's own scope at read time. */
  kill_switch?: KillSwitchState;
}

export const TASK_LIST_PAGE_SIZE = 20;

export const taskApi = {
  list(page = 1, pageSize = TASK_LIST_PAGE_SIZE, state?: string) {
    const params = new URLSearchParams({ page: String(page), page_size: String(pageSize) });
    if (state) params.set("lifecycle_state", state);
    return api.get<TaskListResponse>(`/api/tasks?${params.toString()}`);
  },
  get(taskId: string) {
    return api.get<TaskDetail>(`/api/tasks/${taskId}`);
  },
  getActions(runId: string) {
    return api.get<RunActionsResponse>(`/api/runs/${runId}/actions`);
  },
  /**
   * One action's evidence receipt. The action key is a caller-defined
   * ledger key, so it travels as an encoded query parameter rather than
   * a path segment.
   */
  getActionEvidence(runId: string, actionKey: string) {
    const params = new URLSearchParams({ action_key: actionKey });
    return api.get<RunActionEvidenceResponse>(`/api/runs/${runId}/action-evidence?${params.toString()}`);
  },
  /** M2-T4: the workspace's freeze state (workspace ADMIN only; 403 otherwise). */
  getKillSwitch(agentId?: string | null, deploymentId?: string | null) {
    const params = new URLSearchParams();
    if (agentId) params.set("agent_id", agentId);
    if (deploymentId) params.set("deployment_id", deploymentId);
    const query = params.toString();
    return api.get<KillSwitchStatus>(`/api/kill-switch${query ? `?${query}` : ""}`);
  },
  getKillSwitchAudit(limit = 20, offset = 0) {
    const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
    return api.get<KillSwitchAuditResponse>(`/api/kill-switch/audit?${params.toString()}`);
  },
  activateKillSwitch(body: KillSwitchOperateRequest) {
    return api.post<KillSwitchReceipt>("/api/kill-switch/activate", body);
  },
  releaseKillSwitch(body: KillSwitchOperateRequest) {
    return api.post<KillSwitchReceipt>("/api/kill-switch/release", body);
  },
};

/** Error body thrown by the API client on non-2xx (FastAPI detail envelope). */
export interface TaskErrorBody {
  detail?: { error?: { code?: string; message?: string } };
}

export function taskErrorMessage(err: unknown): string {
  const body = err as TaskErrorBody;
  const message = body?.detail?.error?.message;
  if (message) return message;
  return err instanceof Error ? err.message : "请求失败";
}

export function taskErrorCode(err: unknown): string | null {
  const body = err as TaskErrorBody;
  return body?.detail?.error?.code ?? null;
}

// ---------------------------------------------------------------------------
// Status label maps: the single home for presentation wording. Unknown values
// fall back to the raw string (a new backend state is shown, never swallowed).
// ---------------------------------------------------------------------------

export const LIFECYCLE_LABELS: Record<string, string> = {
  queued: "已排队",
  running: "执行中",
  waiting_input: "等待输入",
  waiting_approval: "等待审批",
  succeeded: "已成功",
  failed: "失败",
  cancelled: "已取消",
  reconciliation_required: "待对账",
  unrecorded: "未记录",
};

export function lifecycleLabel(state: string | null | undefined): string {
  if (!state) return "未记录";
  return LIFECYCLE_LABELS[state] ?? state;
}

export const RECOVERY_STATE_LABELS: Record<string, string> = {
  never_started: "未开始",
  claimed: "已领取",
  outcome_unknown: "结果未知",
  store_unavailable: "存储不可用",
};

export function recoveryStateLabel(state: string | null | undefined): string {
  if (!state) return "未记录";
  return RECOVERY_STATE_LABELS[state] ?? state;
}

export const OUTCOME_LABELS: Record<string, string> = {
  succeeded: "已成功",
  failed: "失败",
  unknown: "结果未知",
};

/** Outcome is a RECORDED fact; absence means "not recorded", never success. */
export function outcomeLabel(outcome: string | null | undefined): string {
  if (!outcome) return "未记录";
  return OUTCOME_LABELS[outcome] ?? outcome;
}

export const ACCEPTANCE_LABELS: Record<string, string> = {
  passed: "验收通过",
  acceptance_failed: "验收未通过",
  acceptance_unverified: "验收未能核实",
  not_declared: "未声明验收",
  uninterpretable: "记录无法解释",
};

export function acceptanceLabel(status: string | null | undefined): string {
  if (!status) return "未记录";
  return ACCEPTANCE_LABELS[status] ?? status;
}

export const CHECK_STATUS_LABELS: Record<string, string> = {
  passed: "通过",
  failed: "未通过",
  unverified: "未能核实",
};

export function checkStatusLabel(status: string | null | undefined): string {
  if (!status) return "未记录";
  return CHECK_STATUS_LABELS[status] ?? status;
}

/** Short display form for a digest; the full value stays in the title. */
export function digestPreview(digest: string | null | undefined): string {
  if (!digest) return "未记录";
  return digest.length > 16 ? `${digest.slice(0, 16)}…` : digest;
}

// ---------------------------------------------------------------------------
// Kill switch wording (M2-T4). A freeze is a server fact; the page never
// derives "not frozen" from an absent or unverified answer.
// ---------------------------------------------------------------------------

export const KILL_SWITCH_SCOPE_LABELS: Record<KillSwitchScope, string> = {
  workspace: "工作区",
  agent: "Agent",
  deployment: "部署",
};

export const KILL_SWITCH_OUTCOME_LABELS: Record<KillSwitchOutcome, string> = {
  activated: "已冻结",
  already_active: "此前已冻结（未变更）",
  released: "已解除",
  not_frozen: "此前未冻结（未变更）",
};

const KILL_SWITCH_REASON_LABELS: Record<string, string> = {
  kill_switch_workspace: "工作区紧急停止已生效",
  kill_switch_agent: "Agent 紧急停止已生效",
  kill_switch_deployment: "部署紧急停止已生效",
  revocation_unverified: "紧急停止状态无法核实（按冻结处理）",
};

export function killSwitchReasonLabel(reason: string | null | undefined): string {
  if (!reason) return "未冻结";
  return KILL_SWITCH_REASON_LABELS[reason] ?? reason;
}

/** Summarize verified stops and the status of action enforcement. */
export function killSwitchBlockNote(state: KillSwitchState | null | undefined): string | null {
  if (!state) return null;
  if (state.unverified) return "紧急停止状态无法核实。";
  if (state.frozen !== true) return null;
  if (state.new_actions_blocked !== true) {
    return `新任务与新的子任务已被阻断（${killSwitchReasonLabel(state.reason)}）。受控动作的阻断状态待核实。`;
  }
  return `后续新的受控动作与新的子任务已被阻断（${killSwitchReasonLabel(state.reason)}）。已记录的回执保持不变。`;
}
