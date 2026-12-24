import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { StrictMode } from "react";

import { KillSwitchPanel } from "@/components/tasks/kill-switch-panel";
import { RunActionsPanel } from "@/components/tasks/run-actions-panel";
import type {
  ActionEvidenceReceipt,
  KillSwitchState,
  TaskDetail,
  RunActionEvidenceResponse,
  RunActionsResponse,
} from "@/lib/task-types";

const taskApiMock = vi.hoisted(() => ({
  list: vi.fn(),
  get: vi.fn(),
  getActions: vi.fn(),
  getActionEvidence: vi.fn(),
  getKillSwitch: vi.fn(),
  getKillSwitchAudit: vi.fn(),
  activateKillSwitch: vi.fn(),
  releaseKillSwitch: vi.fn(),
}));

vi.mock("@/lib/task-types", async () => {
  const actual = await vi.importActual<typeof import("@/lib/task-types")>("@/lib/task-types");
  return { ...actual, taskApi: taskApiMock };
});

function actionsResponse(actions: string[]): RunActionsResponse {
  return {
    run_id: "run-1",
    task_id: "task-1",
    actions: actions.map((action_key) => ({
      action_key,
      execution_id: `exec-${action_key}`,
      tool_call_id: `tc-${action_key}`,
      tool_name: "biz_tool",
      arguments_digest: "arg-digest",
      side_effect_class: "non_idempotent_write",
      state: "claimed",
      outcome: "succeeded",
      result_digest: "res-digest",
      pending_reconciliation: false,
    })),
    ledger_source: "core",
    supported: true,
  };
}

function receipt(overrides: Partial<ActionEvidenceReceipt> = {}): ActionEvidenceReceipt {
  return {
    task_id: "task-1",
    run_id: "run-1",
    action_key: "a-1",
    execution_id: "exec-a-1",
    tool_call_id: "tc-a-1",
    tool_name: "biz_tool",
    side_effect_class: "non_idempotent_write",
    arguments_digest: "arg-digest",
    recovery_state: "claimed",
    outcome: "succeeded",
    result_digest: "res-digest",
    pending_reconciliation: false,
    outcome_recorded_at: "2026-10-30T00:00:00+00:00",
    result_state: "recorded",
    arguments_verification: {
      status: "unverifiable",
      algorithm: "sha256:canonical-json",
      subject: "accepted_decision_action_arguments",
      recorded_digest: "arg-digest",
      computed_digest: null,
    },
    result_verification: {
      status: "verified",
      algorithm: "sha256:canonical-json",
      subject: "recorded_result_payload",
      recorded_digest: "res-digest",
      computed_digest: "res-digest",
    },
    decision_ref: { status: "not_recorded", decision_step_id: null, content_digest: null },
    read_at: "2026-10-30T00:01:00+00:00",
    ledger_source: "core",
    ...overrides,
  };
}

function evidenceResponse(overrides: Partial<RunActionEvidenceResponse> = {}): RunActionEvidenceResponse {
  return {
    run_id: "run-1",
    task_id: "task-1",
    supported: true,
    ledger_source: "core",
    receipt: receipt(),
    ...overrides,
  };
}

async function openEvidence(actionIndex = 0) {
  const buttons = await screen.findAllByTestId("action-evidence-open");
  await userEvent.click(buttons[actionIndex]);
}

beforeEach(() => {
  window.history.replaceState({}, "", "/");
  taskApiMock.list.mockReset();
  taskApiMock.get.mockReset();
  taskApiMock.getActions.mockReset();
  taskApiMock.getActionEvidence.mockReset();
  taskApiMock.getKillSwitch.mockReset();
  taskApiMock.getKillSwitchAudit.mockReset();
  taskApiMock.activateKillSwitch.mockReset();
  taskApiMock.releaseKillSwitch.mockReset();
  taskApiMock.getActions.mockResolvedValue(actionsResponse(["a-1", "a-2"]));
});

describe("action evidence receipt", () => {
  it("renders the recorded facts, the digest and its verification", async () => {
    taskApiMock.getActionEvidence.mockResolvedValue(evidenceResponse());
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence();

    expect(await screen.findByTestId("evidence-ready")).toBeInTheDocument();
    expect(screen.getByTestId("evidence-task-id")).toHaveTextContent("task-1");
    expect(screen.getByTestId("evidence-run-id")).toHaveTextContent("run-1");
    expect(screen.getByTestId("evidence-action-key")).toHaveTextContent("a-1");
    expect(screen.getByTestId("evidence-tool")).toHaveTextContent("biz_tool");
    expect(screen.getByTestId("evidence-side-effect")).toHaveTextContent("non_idempotent_write");
    expect(screen.getByTestId("evidence-outcome")).toHaveTextContent("succeeded");
    expect(screen.getByTestId("evidence-result-digest")).toHaveTextContent("res-digest");
    expect(screen.getByTestId("evidence-result-verification")).toHaveTextContent("本次核验一致");
    expect(screen.getByTestId("evidence-result-verification")).toHaveTextContent("sha256:canonical-json");
    expect(screen.getByTestId("evidence-result-verification")).toHaveTextContent("recorded_result_payload");
  });

  it("never presents a matching digest as a passed goal", async () => {
    taskApiMock.getActionEvidence.mockResolvedValue(evidenceResponse());
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    expect(await screen.findByTestId("evidence-ready")).toHaveTextContent("不代表业务目标已通过");
  });

  it("presents a digest mismatch distinctly", async () => {
    taskApiMock.getActionEvidence.mockResolvedValue(
      evidenceResponse({
        receipt: receipt({
          result_verification: {
            status: "mismatch",
            algorithm: "sha256:canonical-json",
            subject: "recorded_result_payload",
            recorded_digest: "res-digest",
            computed_digest: "other-digest",
          },
        }),
      }),
    );
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    expect(await screen.findByTestId("evidence-result-verification")).toHaveTextContent("摘要不匹配");
  });

  it("presents a missing result distinctly from an unknown one", async () => {
    taskApiMock.getActionEvidence.mockResolvedValue(
      evidenceResponse({ receipt: receipt({ result_state: "missing", outcome: null }) }),
    );
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    expect(await screen.findByTestId("evidence-result-state")).toHaveTextContent("未记录结果");
    expect(screen.queryByTestId("evidence-result-state")).not.toHaveTextContent("结果未知");
  });

  it("presents an unknown result distinctly", async () => {
    taskApiMock.getActionEvidence.mockResolvedValue(
      evidenceResponse({ receipt: receipt({ result_state: "unknown", outcome: "unknown" }) }),
    );
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    expect(await screen.findByTestId("evidence-result-state")).toHaveTextContent("结果未知");
  });

  it("presents an unsupported evidence query distinctly", async () => {
    taskApiMock.getActionEvidence.mockResolvedValue(
      evidenceResponse({ supported: false, ledger_source: "stub", receipt: undefined }),
    );
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    expect(await screen.findByTestId("evidence-unsupported")).toBeInTheDocument();
    expect(screen.queryByTestId("evidence-ready")).not.toBeInTheDocument();
  });

  it("presents a query failure distinctly and keeps the error code", async () => {
    taskApiMock.getActionEvidence.mockRejectedValue({
      detail: { error: { code: "TASK_CONTROL_ERROR", message: "action evidence query failed" } },
    });
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    expect(await screen.findByTestId("evidence-error")).toHaveTextContent("TASK_CONTROL_ERROR");
    expect(screen.getByTestId("evidence-error")).toHaveTextContent("action evidence query failed");
  });

  it("shows a linked decision reference and 未记录 when there is none", async () => {
    taskApiMock.getActionEvidence.mockResolvedValue(
      evidenceResponse({
        receipt: receipt({
          decision_ref: { status: "linked", decision_step_id: "agent-turn-000001", content_digest: "c-digest" },
        }),
      }),
    );
    const { unmount } = render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    expect(await screen.findByTestId("evidence-decision-ref")).toHaveTextContent("agent-turn-000001");
    unmount();

    taskApiMock.getActionEvidence.mockResolvedValue(evidenceResponse());
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    expect(await screen.findByTestId("evidence-decision-ref")).toHaveTextContent("未记录");
  });

  it("copies the stable reference", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    taskApiMock.getActionEvidence.mockResolvedValue(evidenceResponse());
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    await userEvent.click(screen.getByTestId("evidence-copy-ref"));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(
      `${window.location.origin}/ops-center/tasks/task-1?run_id=run-1&action_key=a-1`,
    ));
    expect(await screen.findByTestId("evidence-copied")).toBeInTheDocument();
  });

  it("re-locates the receipt by its stable identity", async () => {
    taskApiMock.getActionEvidence.mockResolvedValue(evidenceResponse());
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    await screen.findByTestId("evidence-ready");
    await userEvent.click(screen.getByTestId("evidence-relocate"));
    await waitFor(() => expect(taskApiMock.getActionEvidence).toHaveBeenCalledTimes(2));
    expect(taskApiMock.getActionEvidence).toHaveBeenLastCalledWith("run-1", "a-1");
    expect(screen.getByTestId("evidence-ready")).toBeInTheDocument();
  });

  it("drops a late receipt from a previously selected action", async () => {
    let resolveFirst!: (body: RunActionEvidenceResponse) => void;
    const firstResponse = new Promise<RunActionEvidenceResponse>((resolve) => { resolveFirst = resolve; });
    taskApiMock.getActionEvidence
      .mockReturnValueOnce(firstResponse)
      .mockResolvedValueOnce(evidenceResponse({ receipt: receipt({ action_key: "a-2", tool_name: "other_tool" }) }));
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence(0);
    await openEvidence(1);
    expect(await screen.findByTestId("evidence-action-key")).toHaveTextContent("a-2");

    await act(async () => {
      resolveFirst(evidenceResponse({ receipt: receipt({ action_key: "a-1", tool_name: "stale_tool" }) }));
      await firstResponse;
    });
    expect(screen.getByTestId("evidence-action-key")).toHaveTextContent("a-2");
    expect(screen.queryByText("stale_tool")).not.toBeInTheDocument();
  });

  it("drops the receipt when the Run changes", async () => {
    taskApiMock.getActionEvidence.mockResolvedValue(evidenceResponse());
    const { rerender } = render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    expect(await screen.findByTestId("evidence-ready")).toBeInTheDocument();

    rerender(<RunActionsPanel runId="run-2" />);
    await waitFor(() => expect(screen.queryByTestId("evidence-panel")).not.toBeInTheDocument());
    expect(screen.queryByTestId("evidence-ready")).not.toBeInTheDocument();
  });

  it("opens a saved reference without relying on the action list order", async () => {
    const key = "act/键 with space & ?#%";
    window.history.replaceState({}, "", `/ops-center/tasks/task-1?${
      new URLSearchParams({ run_id: "run-1", action_key: key })
    }`);
    taskApiMock.getActionEvidence.mockResolvedValue(evidenceResponse({ receipt: receipt({ action_key: key }) }));
    render(<StrictMode><RunActionsPanel runId="run-1" /></StrictMode>);
    expect(await screen.findByTestId("evidence-action-key")).toHaveTextContent(key);
    expect(taskApiMock.getActionEvidence).toHaveBeenCalledWith("run-1", key);
    const link = screen.getByTestId("evidence-ref").querySelector("a")!;
    expect(new URL(link.href).searchParams.get("action_key")).toBe(key);
  });

  it("distinguishes an absent receipt from a query failure", async () => {
    taskApiMock.getActionEvidence.mockRejectedValue({ detail: { error: { code: "NOT_FOUND", message: "missing" } } });
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    expect(await screen.findByTestId("evidence-not-found")).toBeInTheDocument();
    expect(screen.queryByTestId("evidence-error")).not.toBeInTheDocument();
  });

  it("rejects a receipt for a different identity", async () => {
    taskApiMock.getActionEvidence.mockResolvedValue(evidenceResponse({ receipt: receipt({ action_key: "a-2" }) }));
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    expect(await screen.findByTestId("evidence-error")).toHaveTextContent("证据响应与所选动作不一致");
    expect(screen.queryByTestId("evidence-ready")).not.toBeInTheDocument();
  });

  it("drops late evidence during an A to B to A selection", async () => {
    let resolveOld!: (body: RunActionEvidenceResponse) => void;
    const old = new Promise<RunActionEvidenceResponse>((resolve) => { resolveOld = resolve; });
    taskApiMock.getActionEvidence.mockReturnValueOnce(old)
      .mockResolvedValueOnce(evidenceResponse({ receipt: receipt({ action_key: "a-2" }) }))
      .mockResolvedValueOnce(evidenceResponse({ receipt: receipt({ tool_name: "fresh" }) }));
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence(0);
    await openEvidence(1);
    await screen.findByTestId("evidence-ready");
    await openEvidence(0);
    await waitFor(() => expect(screen.getByTestId("evidence-tool")).toHaveTextContent("fresh"));
    await act(async () => { resolveOld(evidenceResponse({ receipt: receipt({ tool_name: "stale" }) })); await old; });
    expect(screen.getByTestId("evidence-tool")).toHaveTextContent("fresh");
  });

  it("refreshes selected evidence and removes old content after revocation", async () => {
    taskApiMock.getActionEvidence.mockResolvedValueOnce(evidenceResponse()).mockRejectedValueOnce({
      detail: { error: { code: "FORBIDDEN", message: "revoked" } },
    });
    render(<RunActionsPanel runId="run-1" />);
    await openEvidence();
    await screen.findByTestId("evidence-ready");
    await userEvent.click(screen.getByRole("button", { name: "刷新" }));
    expect(await screen.findByTestId("evidence-error")).toHaveTextContent("FORBIDDEN");
    expect(screen.queryByTestId("evidence-ready")).not.toBeInTheDocument();
  });
});


const frozen: KillSwitchState = {
  workspace_id: "workspace-1",
  agent_id: "agent-1",
  deployment_id: "deployment-1",
  frozen: true,
  reason: "kill_switch_agent",
  active_scopes: ["kill_switch_agent", "kill_switch_deployment"],
  new_tasks_blocked: true,
  new_actions_blocked: true,
  unverified: false,
};

const frozenDetail: TaskDetail = {
  task_id: "task-1",
  workspace_id: "workspace-1",
  goal: "reconcile",
  issuer_domain: "hecate",
  lifecycle_state: "running",
  revision: 1,
  created_at: null,
  runs: [],
  kill_switch: frozen,
};

describe("kill switch and reconciliation", () => {
  it("keeps the ledger and downstream principal visible during a freeze", async () => {
    const list = actionsResponse(["a-1", "a-2"]);
    list.actions[0].pending_reconciliation = true;
    list.actions[0].outcome = "unknown";
    taskApiMock.getActions.mockResolvedValue({ ...list, kill_switch: frozen });
    taskApiMock.getActionEvidence.mockResolvedValue(evidenceResponse({
      kill_switch: frozen,
      receipt: receipt({
        outcome: "unknown",
        result_state: "unknown",
        result_digest: null,
        pending_reconciliation: true,
        principal: {
          status: "recorded",
          initiator: "user-1",
          principal_id: "agent-principal-1",
          deployment_ref: { id: "deployment-1" },
          workload_id: "workload-1",
        },
      }),
    }));
    render(<RunActionsPanel runId="run-1" />);
    expect(await screen.findByTestId("actions-kill-switch")).toHaveTextContent("新的受控动作");
    expect(screen.getByTestId("pending-flag")).toHaveTextContent("待对账");
    expect(screen.getAllByTestId("action-row")[1]).toHaveTextContent("a-2");
    await openEvidence();
    expect(await screen.findByTestId("evidence-principal-id")).toHaveTextContent("agent-principal-1");
    expect(screen.getByTestId("evidence-arguments-digest")).toHaveTextContent("arg-digest");
    expect(screen.getByTestId("evidence-result-state")).toHaveTextContent("结果未知");
    expect(screen.getByTestId("evidence-reconciliation")).toHaveTextContent("是");
  });

  it("shows scope status without management controls for a non-admin", async () => {
    taskApiMock.getKillSwitch.mockRejectedValue({ detail: { error: { code: "FORBIDDEN" } } });
    taskApiMock.getKillSwitchAudit.mockResolvedValue({ items: [], total: 0 });
    render(<KillSwitchPanel detail={{ ...frozenDetail, kill_switch: { ...frozen, new_actions_blocked: null } }} />);
    expect(await screen.findByTestId("kill-switch-readonly")).toBeInTheDocument();
    expect(screen.getByTestId("kill-switch-scopes")).toHaveTextContent("工作区未冻结Agent已冻结部署已冻结");
    expect(screen.getByTestId("kill-switch-block-note")).toHaveTextContent("受控动作的阻断状态待核实");
    expect(screen.queryByTestId("kill-switch-manage")).toBeNull();
  });

  it("does not present an old all-clear after a failed status refresh", async () => {
    taskApiMock.getKillSwitch.mockRejectedValue(new Error("status unavailable"));
    taskApiMock.getKillSwitchAudit.mockResolvedValue({ items: [], total: 0 });
    const clear = { ...frozen, frozen: false, reason: null, active_scopes: [], new_actions_blocked: false,
      new_tasks_blocked: false };
    render(<KillSwitchPanel detail={{ ...frozenDetail, kill_switch: clear }} />);
    expect(await screen.findByTestId("kill-switch-error")).toBeInTheDocument();
    expect(screen.queryByTestId("kill-switch-clear")).toBeNull();
  });

  it("does not report an empty freeze list when the status cannot be verified", async () => {
    taskApiMock.getKillSwitch.mockResolvedValue({
      ...frozen, frozen: null, reason: "revocation_unverified", active_scopes: [],
      new_actions_blocked: null, new_tasks_blocked: null, freezes: [], unverified: true,
    });
    taskApiMock.getKillSwitchAudit.mockResolvedValue({ items: [], total: 0 });
    render(<KillSwitchPanel detail={frozenDetail} />);
    expect(await screen.findByTestId("kill-switch-unverified")).toBeInTheDocument();
    expect(screen.getByTestId("kill-switch-freezes")).toHaveTextContent("待核实");
    expect(screen.queryByTestId("kill-switch-clear")).toBeNull();
  });

  it("retries a release with its original operation id and shows the recorded audit", async () => {
    const deploymentOnly: KillSwitchState = {
      ...frozen, reason: "kill_switch_deployment", active_scopes: ["kill_switch_deployment"],
    };
    taskApiMock.getKillSwitch
      .mockResolvedValueOnce({ ...frozen, freezes: [] })
      .mockResolvedValueOnce({ ...frozen, freezes: [] })
      .mockResolvedValue({ ...deploymentOnly, freezes: [] });
    taskApiMock.getKillSwitchAudit.mockResolvedValue({
      items: [{
        operation_id: "audit-release",
        operation: "release",
        scope: "agent",
        target: "agent-1",
        agent_id: "agent-1",
        deployment_id: null,
        outcome: "released",
        actor_id: "admin-1",
        reason: "已复核",
        performed_at: null,
      }],
      total: 1,
    });
    taskApiMock.releaseKillSwitch.mockRejectedValueOnce(new Error("connection interrupted"))
      .mockImplementation(async (body) => ({ ...body, operation: "release", outcome: "released", replayed: true }));
    const onChanged = vi.fn();
    render(<KillSwitchPanel detail={frozenDetail} onChanged={onChanged} />);
    expect(await screen.findByTestId("kill-switch-audit-row")).toHaveTextContent("admin-1");
    await userEvent.type(screen.getByTestId("kill-switch-reason"), "已复核");
    await userEvent.click(screen.getByTestId("kill-switch-release"));
    await userEvent.click(screen.getByTestId("kill-switch-confirm-accept"));
    await userEvent.click(await screen.findByTestId("kill-switch-retry"));
    await userEvent.click(screen.getByTestId("kill-switch-confirm-accept"));
    expect(await screen.findByTestId("kill-switch-receipt-outcome")).toHaveTextContent("幂等重放");
    expect(screen.getByTestId("kill-switch-frozen-reason")).toHaveTextContent("部署紧急停止");
    expect(taskApiMock.releaseKillSwitch).toHaveBeenCalledTimes(2);
    expect(taskApiMock.releaseKillSwitch.mock.calls[1]).toEqual(taskApiMock.releaseKillSwitch.mock.calls[0]);
    expect(taskApiMock.activateKillSwitch).not.toHaveBeenCalled();
    expect(onChanged).toHaveBeenCalledTimes(1);
  });
});
