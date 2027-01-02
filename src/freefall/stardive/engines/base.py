"""Unified 7-action slow-brain engine interface and observation-bound desktop tool gate."""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from freefall.commands import MUTATING, Command, parse_line
from freefall.safety.gate import SafetyGate, Verdict
from freefall.stardive.agent_os.context_view import SlowBrainContextView
from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import ArtifactRecord, EvidenceState, TaskRecord, evidence_from_receipt


@dataclass(frozen=True)
class EngineProbeResult:
    """Separates 'installed on disk' from 'callable by StarDive'."""

    engine_kind: str
    installed: bool
    callable: bool
    version: str = ""
    detail: str = ""


@dataclass(frozen=True)
class EngineApprovalRequest:
    """Structured approval request forwarded from an external engine back to StarDive."""

    method: str
    command: str = ""
    reason: str = ""
    artifact_ref: str = ""
    recipient: str = ""
    raw_params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EngineApprovalDecision:
    """Authoritative StarDive approval verdict bound to exact scope/epoch."""

    approved: bool
    reason: str = ""
    response_payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EngineTaskResult:
    """Structured outcome returned by a slow-brain engine turn."""

    task_id: str
    run_id: str
    thread_id: str
    status: str
    final_text: str = ""
    artifacts: tuple[ArtifactRecord, ...] = ()
    evidence_state: EvidenceState = EvidenceState.UNKNOWN
    error: str = ""
    changed_files: int = 0
    desktop_verified: bool = False

    def message(self) -> str:
        if (
            self.status == "completed"
            and self.evidence_state == EvidenceState.VERIFIED
            and self.desktop_verified
            and not self.artifacts
        ):
            return self.final_text or "已核实本次桌面操作。"
        if self.status == "completed" and self.evidence_state == EvidenceState.VERIFIED and self.artifacts:
            lines = [f"- `{a.ref}` {a.title} ({a.location})" for a in self.artifacts]
            return "\n\n".join(filter(None, (self.final_text, "已核实产出物：\n" + "\n".join(lines))))
        reason = {
            "denied": "文件任务中的操作已被拒绝，已停止。",
            "failed": "文件任务失败，未能核实交付。",
            "timeout": "文件任务已超时，结果尚未核实。",
            "interrupted": "文件任务已中断。",
        }.get(self.status, "未能核实全部文件是否已交付，已停止自动执行。")
        if self.changed_files:
            return f"{reason}工作区有 {self.changed_files} 个文件发生变化，请先核对这些文件。"
        return reason + "请先核对工作区中的文件。"

    def as_task(self, task: TaskRecord) -> TaskRecord:
        return replace(
            task,
            run_id=self.run_id,
            status=self.status,
            evidence_state=self.evidence_state,
            engine_thread_id=self.thread_id or task.engine_thread_id,
            milestone=(
                self.final_text[:200] or ("本次桌面操作已核实" if self.desktop_verified else "文件交付已核实")
                if self.status == "completed"
                else self.message()
            ),
        )


ApprovalCallback = Callable[[EngineApprovalRequest], Awaitable[EngineApprovalDecision]]
ProgressCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def same_task_run(saved: TaskRecord, task: TaskRecord) -> bool:
    return (
        saved.task_id == task.task_id
        and saved.run_id == task.run_id
        and saved.matter_id == task.matter_id
        and saved.target_id == task.target_id
        and saved.target_generation == task.target_generation
        and saved.privacy_epoch == task.privacy_epoch
    )


class ObservedDesktopToolGate:
    """Enforces observation_id freshness, single-writer desktop lease, replay fence, and payment_only gate."""

    def __init__(
        self,
        coordinator: ConversationCoordinator,
        *,
        safety_gate: SafetyGate | None = None,
    ) -> None:
        self.coord = coordinator
        self.safety_gate = safety_gate or SafetyGate(risk_profile="payment_only")
        self._revoked_runs: set[str] = set()

    def revoke_run(self, run_id: str) -> None:
        self._revoked_runs.add(run_id)

    def is_run_revoked(self, run_id: str) -> bool:
        return run_id in self._revoked_runs

    async def execute_desktop_action(
        self,
        *,
        task_id: str,
        run_id: str,
        observation_id: str,
        action_key: str,
        dsl_line: str,
        target_id: str = "screen:main",
        current_window_identity: str | None = None,
        under: str = "",
        idempotent: bool = False,
        executor: Callable[[str], Awaitable[tuple[bool, str]]],
        confirm_override: Callable[[Command, Verdict], Awaitable[bool]] | None = None,
        consume_on_mutation: bool = False,
    ) -> tuple[EvidenceState, str]:
        """Validate observation lease, write lock, replay fence, and payment_only safety before acting."""
        if self.is_run_revoked(run_id):
            return EvidenceState.NOT_EXECUTED, "run_revoked"

        can_run, replay_reason = self.coord.can_replay_or_escalate(action_key, idempotent=idempotent)
        if not can_run:
            return EvidenceState.UNKNOWN if "unknown" in replay_reason else EvidenceState.DENIED, replay_reason

        obs_ok, obs_reason = self.coord.validate_observation(
            observation_id,
            task_id=task_id,
            run_id=run_id,
            target_id=target_id,
            current_window_identity=current_window_identity,
        )
        if not obs_ok:
            return EvidenceState.NOT_EXECUTED, obs_reason

        owner = self.coord.store.get_task(task_id)
        epoch = self.coord.store.privacy_epoch()

        def current() -> bool:
            if self.is_run_revoked(run_id) or self.coord.store.privacy_epoch() != epoch:
                return False
            saved = self.coord.store.get_task(task_id)
            if owner is None:
                return saved is None
            return (
                owner.run_id == run_id
                and owner.target_id == target_id
                and owner.privacy_epoch == epoch
                and saved is not None
                and same_task_run(saved, owner)
            )

        if not current():
            return EvidenceState.NOT_EXECUTED, "run_revoked"
        if not self.coord.write_lease.acquire(task_id, run_id):
            return EvidenceState.NOT_EXECUTED, "desktop_write_lease_busy"

        try:
            try:
                cmd = parse_line(dsl_line)
            except Exception:
                return EvidenceState.NOT_EXECUTED, "bad_command"
            verdict = await self.safety_gate.assess(cmd, under=under)
            if not current():
                return EvidenceState.NOT_EXECUTED, "run_revoked"
            if verdict.action == "deny":
                self.coord.record_action_evidence(
                    task_id=task_id,
                    expected_privacy_epoch=epoch,
                    action_key=action_key,
                    action_summary=dsl_line,
                    evidence_state=EvidenceState.DENIED,
                    detail=verdict.reason,
                )
                return EvidenceState.DENIED, verdict.reason
            if verdict.action == "confirm":
                confirm_fn = confirm_override if confirm_override is not None else self.safety_gate.confirm
                if confirm_fn is None:
                    self.coord.record_action_evidence(
                        task_id=task_id,
                        expected_privacy_epoch=epoch,
                        action_key=action_key,
                        action_summary=dsl_line,
                        evidence_state=EvidenceState.DENIED,
                        detail=verdict.reason,
                    )
                    return EvidenceState.DENIED, f"confirm_required:{verdict.reason}"
                approved = await confirm_fn(cmd, verdict)
                if not current():
                    return EvidenceState.NOT_EXECUTED, "run_revoked"
                if not approved:
                    self.coord.record_action_evidence(
                        task_id=task_id,
                        expected_privacy_epoch=epoch,
                        action_key=action_key,
                        action_summary=dsl_line,
                        evidence_state=EvidenceState.DENIED,
                        detail="denied_by_user",
                    )
                    return EvidenceState.DENIED, "denied_by_user"
                recheck_ok, recheck_reason = self.coord.validate_observation(
                    observation_id,
                    task_id=task_id,
                    run_id=run_id,
                    target_id=target_id,
                    current_window_identity=current_window_identity,
                    max_age_s=75.0,
                )
                if not recheck_ok:
                    return EvidenceState.NOT_EXECUTED, recheck_reason

            if not current():
                return EvidenceState.NOT_EXECUTED, "run_revoked"

            ok, receipt = await executor(dsl_line)
            if consume_on_mutation and cmd.verb in MUTATING:
                self.coord.consume_observation(observation_id)
            if not current():
                # Dispatch already happened. Never claim it was not executed
                # or attach the old receipt to a replacement with the same ID.
                return EvidenceState.UNKNOWN, "run_revoked"

            state = evidence_from_receipt(ok=ok, receipt=receipt, error=("" if ok else receipt))
            self.coord.record_action_evidence(
                task_id=task_id,
                expected_privacy_epoch=epoch,
                action_key=action_key,
                action_summary=dsl_line,
                evidence_state=state,
                detail=receipt,
            )
            return state, receipt
        finally:
            self.coord.write_lease.release(task_id, run_id)


class SlowBrainEngine(ABC):
    """Unified 7-action engine host protocol: probe, start, steer, interrupt, resume, progress, approval."""

    engine_kind: str = "base"

    @abstractmethod
    async def probe(self) -> EngineProbeResult:
        """Detect installation and callability separately."""

    @abstractmethod
    async def start_task(
        self,
        task: TaskRecord,
        view: SlowBrainContextView,
        *,
        workdir: Path,
        approval_callback: ApprovalCallback | None = None,
        progress_callback: ProgressCallback | None = None,
    ) -> EngineTaskResult:
        """Launch a new engine session/turn within `workdir`."""

    @abstractmethod
    async def steer_task(self, task: TaskRecord, instruction: str) -> bool:
        """Append mid-task correction without dropping the engine's prefix cache."""

    @abstractmethod
    async def interrupt_task(self, task: TaskRecord) -> bool:
        """Two-phase hard stop: revoke local tool authority, interrupt turn, and clean child processes."""

    @abstractmethod
    async def resume_task(
        self,
        task: TaskRecord,
        view: SlowBrainContextView,
        *,
        workdir: Path,
        followup_prompt: str,
        approval_callback: ApprovalCallback | None = None,
        progress_callback: ProgressCallback | None = None,
    ) -> EngineTaskResult:
        """Resume an authorized StarDive-created thread, or cleanly rebuild from task facts."""
