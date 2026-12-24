"use client";

// Kill switch management and state (M2-T4). The task's own freeze state comes
// from the task detail the page already loaded; the workspace status and the
// management audit are read through the ADMIN-only API. Authorization is the
// server's: a 403 on the status read hides every control and renders the
// panel read-only — the page never derives write permission locally. One
// confirmed operation owns one stable operation_id so retries and duplicate
// clicks replay one receipt instead of minting several; receipts render as
// recorded facts (a no-op outcome is shown as such, never as a new freeze).

import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  KILL_SWITCH_OUTCOME_LABELS,
  KILL_SWITCH_SCOPE_LABELS,
  killSwitchBlockNote,
  killSwitchReasonLabel,
  taskApi,
  taskErrorCode,
  taskErrorMessage,
  type KillSwitchAuditItem,
  type KillSwitchOperateRequest,
  type KillSwitchReceipt,
  type KillSwitchScope,
  type KillSwitchState,
  type KillSwitchStatus,
  type TaskDetail,
} from "@/lib/task-types";

type ManagementState =
  | { kind: "loading" }
  | { kind: "forbidden" }
  | { kind: "error"; code: string | null; message: string }
  | { kind: "ready"; status: KillSwitchStatus; audit: KillSwitchAuditItem[] };

type Attempt =
  | { phase: "idle" }
  | { phase: "confirming"; body: KillSwitchOperateRequest; operation: "activate" | "release" }
  | { phase: "submitting"; body: KillSwitchOperateRequest; operation: "activate" | "release" }
  | {
      phase: "settled";
      body: KillSwitchOperateRequest;
      operation: "activate" | "release";
      receipt: KillSwitchReceipt | null;
      failure: { code: string | null; message: string } | null;
    };

function newOperationId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `ks-${Date.now()}-${Math.random().toString(36).slice(2, 12)}`;
}

function timeLabel(value: string | null | undefined): string {
  if (!value) return "未记录";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

export function KillSwitchPanel({
  detail,
  onChanged,
  refreshSignal,
}: {
  detail: TaskDetail;
  refreshSignal?: number;
  /** Called after a management operation so the page re-queries facts. */
  onChanged?: () => void;
}) {
  return <KillSwitchContent key={detail.task_id} detail={detail} onChanged={onChanged} refreshSignal={refreshSignal} />;
}

function KillSwitchContent({
  detail,
  onChanged,
  refreshSignal,
}: {
  detail: TaskDetail;
  refreshSignal?: number;
  onChanged?: () => void;
}) {
  const taskState = detail.kill_switch ?? null;
  const agentId = taskState?.agent_id ?? null;
  const deploymentId = taskState?.deployment_id ?? null;
  const [management, setManagement] = useState<ManagementState>({ kind: "loading" });
  const [attempt, setAttempt] = useState<Attempt>({ phase: "idle" });
  const [scope, setScope] = useState<KillSwitchScope>(agentId ? "agent" : "workspace");
  const [reason, setReason] = useState("");
  const [reloadTick, setReloadTick] = useState(0);
  const requestSeq = useRef(0);
  const inFlight = useRef(false);

  useEffect(() => () => { requestSeq.current += 1; }, [detail.task_id]);

  useEffect(() => {
    let active = true;
    setManagement({ kind: "loading" });
    async function load() {
      try {
        // The read is scoped to the task's agent and deployment when known, so
        // `frozen` is the effective verdict for this task, not just the workspace.
        const [status, audit] = await Promise.all([
          taskApi.getKillSwitch(agentId, deploymentId),
          taskApi.getKillSwitchAudit(20, 0),
        ]);
        if (!active) return;
        setManagement({ kind: "ready", status, audit: audit.items });
      } catch (err) {
        if (!active) return;
        if (taskErrorCode(err) === "FORBIDDEN" || taskErrorCode(err) === "NO_WORKSPACE") {
          setManagement({ kind: "forbidden" });
          return;
        }
        setManagement({ kind: "error", code: taskErrorCode(err), message: taskErrorMessage(err) });
      }
    }
    void load();
    return () => { active = false; };
  }, [detail.task_id, agentId, deploymentId, reloadTick, refreshSignal]);

  const status = management.kind === "ready" ? management.status : null;
  const effective: KillSwitchState | null = management.kind === "error" ? null : status ?? taskState;
  const blockNote = killSwitchBlockNote(effective);
  const hasTarget = scope === "workspace" || Boolean(scope === "agent" ? agentId : deploymentId);
  const editingLocked = attempt.phase === "submitting" || attempt.phase === "confirming";
  const settled = attempt.phase === "settled" ? attempt : null;

  function confirm(operation: "activate" | "release") {
    const trimmed = reason.trim();
    if (!trimmed || !hasTarget || management.kind !== "ready") return;
    const body: KillSwitchOperateRequest = {
      scope,
      reason: trimmed,
      operation_id: newOperationId(),
      ...(scope === "agent" ? { agent_id: agentId } : {}),
      ...(scope === "deployment" ? { deployment_id: deploymentId } : {}),
    };
    setAttempt({ phase: "confirming", body, operation });
  }

  async function submit() {
    if (inFlight.current || attempt.phase !== "confirming" || management.kind !== "ready") return;
    const { body, operation } = attempt;
    const seq = requestSeq.current;
    inFlight.current = true;
    setAttempt({ phase: "submitting", body, operation });
    try {
      const receipt = operation === "activate"
        ? await taskApi.activateKillSwitch(body)
        : await taskApi.releaseKillSwitch(body);
      if (seq !== requestSeq.current) return;
      setAttempt({ phase: "settled", body, operation, receipt, failure: null });
      setReason("");
      setReloadTick((t) => t + 1);
      onChanged?.();
    } catch (err) {
      if (seq !== requestSeq.current) return;
      const code = taskErrorCode(err);
      setAttempt({
        phase: "settled",
        body,
        operation,
        receipt: null,
        failure: { code, message: taskErrorMessage(err) },
      });
      // A structured refusal may have changed the state elsewhere (another
      // operator froze the scope first); re-read the facts.
      setReloadTick((t) => t + 1);
    } finally {
      inFlight.current = false;
    }
  }

  function retry() {
    if (!settled) return;
    // Retrying reuses the SAME operation_id and body: the server replays the
    // recorded receipt or reports the conflict, never a second operation.
    setAttempt({ phase: "confirming", body: settled.body, operation: settled.operation });
  }

  return (
    <div className="space-y-3" data-testid="kill-switch-panel">
      <div className="space-y-1">
        <h2 className="font-medium">紧急停止（Kill Switch）</h2>
      </div>

      {effective?.unverified && (
        <p role="alert" className="rounded border p-2 text-sm font-medium text-destructive" data-testid="kill-switch-unverified">
          {killSwitchBlockNote(effective)}
        </p>
      )}
      {effective?.frozen === true && !effective.unverified && (
        <div role="alert" className="rounded border border-destructive p-3 text-sm" data-testid="kill-switch-frozen">
          <p className="font-medium text-destructive" data-testid="kill-switch-frozen-reason">
            {killSwitchReasonLabel(effective.reason)}
          </p>
          <p data-testid="kill-switch-block-note">{blockNote}</p>
        </div>
      )}
      {effective?.frozen === false && !effective.unverified && (
        <p className="text-sm text-muted-foreground" data-testid="kill-switch-clear">
          当前任务关联的工作区、Agent 与部署均未冻结。
        </p>
      )}
      {effective && (
        <dl className="grid gap-2 text-sm sm:grid-cols-3" data-testid="kill-switch-scopes">
          {([
            ["workspace", effective.workspace_id],
            ["agent", effective.agent_id],
            ["deployment", effective.deployment_id],
          ] as const).map(([level, id]) => (
            <div key={level}>
              <dt className="font-medium">{KILL_SWITCH_SCOPE_LABELS[level]}</dt>
              <dd className="text-muted-foreground">
                {effective.unverified ? "待核实" : !id ? "未绑定" :
                  effective.active_scopes.includes(`kill_switch_${level}`) ? "已冻结" : "未冻结"}
              </dd>
            </div>
          ))}
        </dl>
      )}
      {!effective && management.kind !== "loading" && management.kind !== "error" && (
        <p className="text-sm text-muted-foreground" data-testid="kill-switch-unreported">服务端未报告冻结状态。</p>
      )}

      {management.kind === "loading" && <p className="text-sm" data-testid="kill-switch-loading">冻结状态加载中…</p>}
      {management.kind === "error" && (
        <p role="alert" className="text-sm" data-testid="kill-switch-error">
          冻结状态查询失败：{management.code && `[${management.code}] `}{management.message}
        </p>
      )}
      {management.kind === "forbidden" && (
        <p className="text-sm text-muted-foreground" data-testid="kill-switch-readonly">
          仅工作区管理员可冻结或解除冻结；当前以只读方式展示。
        </p>
      )}

      {status && (
        <div className="space-y-1 text-xs" data-testid="kill-switch-freezes">
          <p className="font-medium">当前生效的冻结（工作区）</p>
          {status.unverified ? (
            <p className="text-muted-foreground">待核实</p>
          ) : status.freezes.length === 0 ? (
            <p className="text-muted-foreground">无</p>
          ) : (
            <ul className="list-disc space-y-1 pl-5">
              {status.freezes.map((row) => (
                <li key={`${row.scope}:${row.agent_id ?? ""}:${row.deployment_id ?? ""}`} data-testid="kill-switch-freeze-row">
                  {KILL_SWITCH_SCOPE_LABELS[row.scope]}
                  {row.scope === "agent" && row.agent_id ? ` ${row.agent_id}` : ""}
                  {row.scope === "deployment" && row.deployment_id ? ` ${row.deployment_id}` : ""}：{row.reason}（{timeLabel(row.activated_at)}）
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      {management.kind === "ready" && (
        <div className="space-y-2 rounded border p-3" data-testid="kill-switch-manage">
          <p className="text-sm font-medium">冻结 / 解除冻结</p>
          <div className="flex flex-wrap items-center gap-2">
            <label className="flex items-center gap-1 text-sm">
              粒度
              <select
                data-testid="kill-switch-scope"
                value={scope}
                disabled={editingLocked}
                onChange={(e) => setScope(e.target.value as KillSwitchScope)}
              >
                <option value="agent" disabled={!agentId}>Agent</option>
                <option value="deployment" disabled={!deploymentId}>部署</option>
                <option value="workspace">工作区</option>
              </select>
            </label>
            <span className="text-xs text-muted-foreground" data-testid="kill-switch-target">
              {scope === "workspace" ? "整个工作区" : scope === "agent" ? `Agent ${agentId ?? "未记录"}` : `部署 ${deploymentId ?? "未记录"}`}
            </span>
          </div>
          <input
            data-testid="kill-switch-reason"
            aria-label="操作原因"
            placeholder="操作原因（必填，写入审计回执）"
            value={reason}
            maxLength={1024}
            disabled={editingLocked}
            onChange={(e) => setReason(e.target.value)}
          />
          <div className="flex flex-wrap gap-2">
            <Button
              variant="destructive"
              size="sm"
              data-testid="kill-switch-activate"
              disabled={!hasTarget || !reason.trim() || editingLocked}
              onClick={() => confirm("activate")}
            >
              冻结
            </Button>
            <Button
              variant="outline"
              size="sm"
              data-testid="kill-switch-release"
              disabled={!hasTarget || !reason.trim() || editingLocked}
              onClick={() => confirm("release")}
            >
              解除冻结
            </Button>
          </div>
          {attempt.phase === "confirming" && (
            <div className="space-y-2 rounded border p-2 text-sm" data-testid="kill-switch-confirm">
              <p>
                将对「{KILL_SWITCH_SCOPE_LABELS[attempt.body.scope]}」执行
                <strong>{attempt.operation === "activate" ? "冻结" : "解除冻结"}</strong>
                ：{attempt.body.reason}
              </p>
              <div className="flex gap-2">
                <Button variant="outline" size="sm" data-testid="kill-switch-confirm-cancel" onClick={() => setAttempt({ phase: "idle" })}>
                  取消
                </Button>
                <Button variant={attempt.operation === "activate" ? "destructive" : "default"} size="sm" data-testid="kill-switch-confirm-accept" onClick={() => { void submit(); }}>
                  确认
                </Button>
              </div>
            </div>
          )}
          {attempt.phase === "submitting" && <p className="text-sm" data-testid="kill-switch-submitting">提交中…</p>}
          {settled?.receipt && (
            <div className="space-y-1 rounded border p-2 text-sm" data-testid="kill-switch-receipt">
              <p data-testid="kill-switch-receipt-outcome">
                {KILL_SWITCH_OUTCOME_LABELS[settled.receipt.outcome] ?? settled.receipt.outcome}
                {settled.receipt.replayed ? "（幂等重放）" : ""}
              </p>
              <p className="text-muted-foreground" data-testid="kill-switch-receipt-detail">
                操作 {settled.receipt.operation_id} · {timeLabel(settled.receipt.performed_at)} · 操作人 {settled.receipt.actor_id}
              </p>
            </div>
          )}
          {settled?.failure && (
            <div role="alert" className="space-y-1 rounded border p-2 text-sm" data-testid="kill-switch-failure">
              <p data-testid="kill-switch-failure-message">
                {settled.failure.code && `[${settled.failure.code}] `}{settled.failure.message}
              </p>
              <Button variant="outline" size="sm" data-testid="kill-switch-retry" onClick={retry}>
                以同一操作号重试
              </Button>
            </div>
          )}
        </div>
      )}

      {management.kind === "ready" && (
        <div className="space-y-1 text-xs" data-testid="kill-switch-audit">
          <p className="font-medium">管理操作审计回执</p>
          {management.audit.length === 0 ? (
            <p className="text-muted-foreground">暂无记录</p>
          ) : (
            <ul className="list-disc space-y-1 pl-5">
              {management.audit.map((item) => (
                <li key={item.operation_id} data-testid="kill-switch-audit-row">
                  {timeLabel(item.performed_at)} · {item.operation === "activate" ? "冻结" : "解除冻结"} · {KILL_SWITCH_SCOPE_LABELS[item.scope]} ·{" "}
                  {KILL_SWITCH_OUTCOME_LABELS[item.outcome] ?? item.outcome} · {item.deployment_id ?? item.agent_id ?? item.target} · {item.reason} · 操作人 {item.actor_id}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}
