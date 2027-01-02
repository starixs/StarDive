"""Single-owner conversation, artifact reference, 6-state evidence, observation lease, and write lock."""

from __future__ import annotations

import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from freefall.stardive.agent_os.memory_scope import MemoryScopeManager
from freefall.stardive.agent_os.models import (
    ArtifactRecord,
    EvidenceState,
    MatterBindingResult,
    ObservationToken,
    ReferenceResolution,
    TaskRecord,
)
from freefall.stardive.agent_os.store import AgentOSStore

_PAGE_CONSTRAINT_RE = re.compile(
    r"(?:第\s*[0-9一二三四五六七八九十百]+\s*页|幻灯片|ppt|pptx|slides?|页眉|页脚|封面页|目录页)",
    re.I,
)
_SUMMARY_CONSTRAINT_RE = re.compile(r"(?:摘要|总结|概要|文字版|文本版|纪要)", re.I)
_AMBIGUOUS_PRONOUN_RE = re.compile(r"(?:刚才那个|刚刚那个|那个文件|这个|那个|发过去|发给|发送给|把它|把这)", re.I)
_FACT_UPDATE_RE = re.compile(
    r"(?:改成|改为|调整为|更新为|换成|定为|报价.{0,8}?\d+|预算.{0,8}?\d+|截止.{0,8}?\d+|别再用之前)",
    re.I,
)


@dataclass(frozen=True)
class IngestResult:
    """Result returned whenever any user input (text/voice/gesture) enters StarDive."""

    event_seq: int
    event_id: str
    conversation_id: str
    matter_binding: MatterBindingResult
    active_matter_id: str | None
    privacy_epoch: int
    recorded_fact: str = ""


class DesktopWriteLease:
    """Single-writer lock for physical desktop execution (multiple tasks may think concurrently)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._owner_task_id: str | None = None
        self._owner_run_id: str | None = None
        self._acquired_at: float = 0.0

    @property
    def owner(self) -> tuple[str | None, str | None]:
        with self._lock:
            return self._owner_task_id, self._owner_run_id

    def acquire(self, task_id: str, run_id: str) -> bool:
        with self._lock:
            if self._owner_task_id is None or (self._owner_task_id == task_id and self._owner_run_id == run_id):
                self._owner_task_id = task_id
                self._owner_run_id = run_id
                self._acquired_at = time.time()
                return True
            return False

    def release(self, task_id: str, run_id: str | None = None) -> bool:
        with self._lock:
            if self._owner_task_id != task_id:
                return False
            if run_id is not None and self._owner_run_id != run_id:
                return False
            self._owner_task_id = None
            self._owner_run_id = None
            self._acquired_at = 0.0
            return True

    def force_release(self) -> None:
        with self._lock:
            self._owner_task_id = None
            self._owner_run_id = None
            self._acquired_at = 0.0


class ConversationCoordinator:
    """Authoritative runtime coordinator shared across Fast Brain, Longform, and Slow Brain (Codex)."""

    def __init__(
        self,
        store: AgentOSStore,
        *,
        conversation_id: str | None = None,
    ) -> None:
        self.store = store
        self.scope = MemoryScopeManager(store)
        self.conversation_id = conversation_id or f"C-{uuid.uuid4().hex[:10]}"
        self.write_lease = DesktopWriteLease()
        self._lock = threading.RLock()
        self._current_matter_id: str | None = None
        self._focus_artifact_ref: str | None = None
        self._execution_epoch: int = 1
        self._target_generations: dict[str, int] = {"screen:main": 1}
        self._observations: dict[str, ObservationToken] = {}
        self._blocked_action_keys: dict[str, EvidenceState] = {}

    @property
    def current_matter_id(self) -> str | None:
        with self._lock:
            return self._current_matter_id

    @property
    def execution_epoch(self) -> int:
        with self._lock:
            return self._execution_epoch

    @property
    def focus_artifact_ref(self) -> str | None:
        with self._lock:
            return self._focus_artifact_ref

    def set_current_matter(self, matter_id: str | None) -> None:
        with self._lock:
            self._current_matter_id = matter_id
            self._focus_artifact_ref = None

    def target_generation(self, target_id: str = "screen:main") -> int:
        with self._lock:
            return self._target_generations.get(target_id, 1)

    def ingest_user_input(
        self,
        text: str,
        *,
        source: str = "text",
        modality: str = "text",
        explicit_matter_id: str | None = None,
        document_identity: str | None = None,
        reply_task_id: str | None = None,
        reply_artifact_ref: str | None = None,
    ) -> IngestResult:
        """Register every user turn before routing to fast-lane, longform, fast-brain, or Codex."""
        reply_matter_id: str | None = None
        if reply_task_id:
            t = self.store.get_task(reply_task_id)
            if t is not None:
                reply_matter_id = t.matter_id
        if reply_matter_id is None and reply_artifact_ref:
            art = self.store.get_artifact_by_ref(reply_artifact_ref)
            if art is not None:
                reply_matter_id = art.matter_id

        running_tasks = self.store.list_tasks(statuses=("running", "awaiting_approval"), limit=20)
        active_task_matters = [t.matter_id for t in running_tasks if t.matter_id]

        binding = self.scope.resolve_matter_binding(
            text,
            explicit_matter_id=explicit_matter_id,
            document_identity=document_identity,
            reply_matter_id=reply_matter_id,
            current_matter_id=self.current_matter_id,
            active_task_matter_ids=active_task_matters,
        )
        with self._lock:
            if binding.matter_id is not None:
                self._current_matter_id = binding.matter_id
            elif binding.confidence in ("ambiguous", "unbound") and explicit_matter_id is None:
                # Explicitly clear active matter on switch/ambiguity to prevent cross-client bleed.
                self._current_matter_id = None

        epoch = self.store.privacy_epoch()
        ev = self.store.append_event(
            conversation_id=self.conversation_id,
            matter_id=binding.matter_id,
            task_id=reply_task_id,
            kind="user_input",
            source=source,
            payload={
                "raw_text": text,
                "modality": modality,
                "binding_confidence": binding.confidence,
            },
            expected_privacy_epoch=epoch,
        )
        assert ev is not None

        recorded_fact = ""
        if _FACT_UPDATE_RE.search(text or ""):
            fact_ev = self.store.append_event(
                conversation_id=self.conversation_id,
                matter_id=binding.matter_id,
                task_id=reply_task_id,
                kind="fact_update",
                source="user_immediate",
                payload={"fact": text.strip(), "source_event_id": ev.event_id},
                expected_privacy_epoch=epoch,
            )
            if fact_ev is not None:
                recorded_fact = text.strip()

        return IngestResult(
            event_seq=ev.seq,
            event_id=ev.event_id,
            conversation_id=self.conversation_id,
            matter_binding=binding,
            active_matter_id=binding.matter_id,
            privacy_epoch=epoch,
            recorded_fact=recorded_fact,
        )

    def record_assistant_reply(
        self,
        *,
        text: str,
        path_kind: str,
        matter_id: str | None = None,
        task_id: str | None = None,
        referenced_artifact_ref: str = "",
        expected_privacy_epoch: int | None = None,
    ) -> int | None:
        eff_matter = matter_id if matter_id is not None else self.current_matter_id
        ev = self.store.append_event(
            conversation_id=self.conversation_id,
            matter_id=eff_matter,
            task_id=task_id,
            kind="assistant_reply",
            source=path_kind,
            payload={
                "text": text,
                "artifact_ref": referenced_artifact_ref,
            },
            expected_privacy_epoch=expected_privacy_epoch,
        )
        return ev.seq if ev is not None else None

    @contextmanager
    def delivery_batch(self, task: TaskRecord) -> Iterator[tuple[int, list[ArtifactRecord]]]:
        """Hold focus steady until the versioned batch has committed successfully."""
        artifacts: list[ArtifactRecord] = []
        with self._lock:
            with self.store.delivery_transaction() as after_seq:
                yield after_seq, artifacts
                if not artifacts:
                    raise ValueError("empty artifact batch")
            self._focus_artifact_ref = artifacts[-1].ref
        if task.matter_id:
            try:
                self.store.sync_matter_markdown(task.matter_id)
            except (OSError, sqlite3.Error) as exc:
                import logging

                # A derived view cannot undo a committed delivery.
                logging.getLogger(__name__).warning("artifact_view_sync_failed err=%s", type(exc).__name__)

    def register_artifact(
        self,
        *,
        artifact_id: str | None = None,
        run_id: str = "",
        matter_id: str | None = None,
        task_id: str | None = None,
        artifact_type: str,
        title: str,
        location: str = "",
        content_hash: str = "",
        derived_from: str = "",
        verification_status: str = "verified",
        summary: str = "",
        capabilities: tuple[str, ...] = (),
        expected_privacy_epoch: int | None = None,
    ) -> ArtifactRecord | None:
        eff_matter = matter_id if matter_id is not None else self.current_matter_id
        art = self.store.register_artifact(
            artifact_id=artifact_id,
            matter_id=eff_matter,
            task_id=task_id,
            artifact_type=artifact_type,
            title=title,
            location=location,
            content_hash=content_hash,
            derived_from=derived_from,
            verification_status=verification_status,
            summary=summary,
            capabilities=capabilities,
            expected_privacy_epoch=expected_privacy_epoch,
        )
        if art is None:
            return None
        event = self.store.append_event(
            conversation_id=self.conversation_id,
            matter_id=eff_matter,
            task_id=task_id,
            kind="artifact_registered",
            source="coordinator",
            payload={
                "ref": art.ref,
                **({"run_id": run_id} if run_id else {}),
                "artifact_id": art.artifact_id,
                "version": art.version,
                "artifact_type": art.artifact_type,
                "title": art.title,
                "derived_from": art.derived_from,
                "verification_status": art.verification_status,
            },
            expected_privacy_epoch=expected_privacy_epoch,
        )
        if event is None:
            return None
        if not run_id:
            with self._lock:
                self._focus_artifact_ref = art.ref
        return art

    def resolve_artifact_reference(
        self,
        utterance: str,
        *,
        matter_id: str | None = None,
    ) -> ReferenceResolution:
        """Resolve an utterance to a single versioned artifact or ask when ambiguous."""
        eff_matter = matter_id if matter_id is not None else self.current_matter_id
        if eff_matter is None:
            return ReferenceResolution(resolved=None, ambiguous=False)

        artifacts = self.store.list_artifacts(matter_id=eff_matter, latest_only=True, limit=12)
        if not artifacts:
            return ReferenceResolution(resolved=None, ambiguous=False)

        text = (utterance or "").strip()
        # 1. Explicit artifact ref (e.g. A1@1) or exact title match
        for art in artifacts:
            if art.ref.lower() in text.lower() or (art.title and art.title.lower() in text.lower()):
                return ReferenceResolution(resolved=art)

        # 2. Type/capability constraint: e.g. "把第三页改简洁点" -> only artifacts supporting `pages`
        if _PAGE_CONSTRAINT_RE.search(text):
            paged = [a for a in artifacts if "pages" in a.capabilities or a.artifact_type in ("pptx", "ppt", "pdf", "docx")]
            if len(paged) == 1:
                return ReferenceResolution(resolved=paged[0])
            if len(paged) > 1:
                names = "、".join(f"「{a.title}」({a.ref})" for a in paged[:4])
                return ReferenceResolution(
                    resolved=None,
                    ambiguous=True,
                    candidates=tuple(paged),
                    clarification_prompt=f"当前有多个可按页修改的文档（{names}），请问要改哪一份？",
                )

        if _SUMMARY_CONSTRAINT_RE.search(text):
            texts = [a for a in artifacts if a.artifact_type in ("text", "summary", "markdown")]
            if len(texts) == 1:
                return ReferenceResolution(resolved=texts[0])

        # 3. Ambiguous demonstrative pronoun ("把刚才那个发给洪波") with >= 2 recent artifacts
        if len(artifacts) == 1:
            return ReferenceResolution(resolved=artifacts[0])

        if _AMBIGUOUS_PRONOUN_RE.search(text):
            top = artifacts[:2]
            labels = [
                f"「{a.title}」({a.artifact_type} {a.ref})" for a in top
            ]
            return ReferenceResolution(
                resolved=None,
                ambiguous=True,
                candidates=tuple(top),
                clarification_prompt=f"请问你要操作哪一个：{labels[0]} 还是 {labels[1]}？",
            )

        return ReferenceResolution(resolved=artifacts[0])

    # ------------------------------------------------------------------
    # Unified 6-state execution evidence & replay protection
    # ------------------------------------------------------------------

    def record_action_evidence(
        self,
        *,
        task_id: str,
        action_key: str,
        action_summary: str,
        evidence_state: EvidenceState,
        matter_id: str | None = None,
        artifact_ref: str = "",
        recipient: str = "",
        detail: str = "",
        expected_privacy_epoch: int | None = None,
    ) -> bool:
        eff_matter = matter_id if matter_id is not None else self.current_matter_id
        ev = self.store.append_event(
            conversation_id=self.conversation_id,
            matter_id=eff_matter,
            task_id=task_id,
            kind="action_evidence",
            source="executor",
            payload={
                "action_key": action_key,
                "action_summary": action_summary,
                "evidence_state": evidence_state.value,
                "evidence_label": evidence_state.label_zh(),
                "artifact_ref": artifact_ref,
                "recipient": recipient,
                "detail": detail,
            },
            expected_privacy_epoch=expected_privacy_epoch,
        )
        if ev is None:
            return False
        with self._lock:
            if evidence_state in (EvidenceState.UNKNOWN, EvidenceState.DENIED, EvidenceState.DISPATCHED):
                self._blocked_action_keys[action_key] = evidence_state
            elif evidence_state == EvidenceState.VERIFIED:
                self._blocked_action_keys[action_key] = EvidenceState.VERIFIED
        existing = self.store.get_task(task_id)
        if existing is not None:
            next_status = existing.status
            needs_input = existing.needs_input
            question = existing.question
            if evidence_state == EvidenceState.UNKNOWN:
                next_status = "pending_verification"
                needs_input = True
                question = f"动作「{action_summary}」结果不明，已停止自动重试，请核实是否已生效。"
            elif evidence_state == EvidenceState.DENIED:
                next_status = "denied"
            self.store.upsert_task(
                TaskRecord(
                    task_id=existing.task_id,
                    matter_id=existing.matter_id,
                    goal=existing.goal,
                    status=next_status,
                    evidence_state=evidence_state,
                    run_id=existing.run_id,
                    revision=existing.revision,
                    engine_kind=existing.engine_kind,
                    engine_thread_id=existing.engine_thread_id,
                    target_id=existing.target_id,
                    target_generation=existing.target_generation,
                    milestone=f"{action_summary} [{evidence_state.label_zh()}]",
                    needs_input=needs_input,
                    question=question,
                    privacy_epoch=existing.privacy_epoch,
                ),
                expected_privacy_epoch=expected_privacy_epoch,
            )
        return True

    def can_replay_or_escalate(self, action_key: str, *, idempotent: bool = False) -> tuple[bool, str]:
        """Prevent duplicate sending/submission when previous state is unknown, dispatched, or denied."""
        with self._lock:
            state = self._blocked_action_keys.get(action_key)
        if state is None:
            return True, "ok"
        if state == EvidenceState.UNKNOWN:
            return False, "unknown_effect_must_verify"
        if state == EvidenceState.DENIED:
            return False, "denied_forbids_bypass"
        if state == EvidenceState.VERIFIED and not idempotent:
            return False, "already_verified"
        if state == EvidenceState.DISPATCHED and not idempotent:
            return False, "dispatched_awaiting_verification"
        return True, "ok"

    # ------------------------------------------------------------------
    # Observation leases (prevent stale coordinates on drift / preemption)
    # ------------------------------------------------------------------

    def issue_observation(
        self,
        *,
        task_id: str,
        run_id: str,
        target_id: str = "screen:main",
        window_identity: str = "",
        frame_seq: int = 0,
    ) -> ObservationToken:
        with self._lock:
            obs_id = f"obs-{uuid.uuid4().hex[:12]}"
            token = ObservationToken(
                observation_id=obs_id,
                task_id=task_id,
                run_id=run_id,
                target_id=target_id,
                target_generation=self._target_generations.get(target_id, 1),
                window_identity=window_identity,
                frame_seq=int(frame_seq),
                captured_at=time.time(),
                privacy_epoch=self.store.privacy_epoch(),
                execution_epoch=self._execution_epoch,
                active=True,
            )
            self._observations[obs_id] = token
            if len(self._observations) > 256:
                oldest = next(iter(self._observations))
                self._observations.pop(oldest, None)
            return token

    def invalidate_observations(
        self,
        reason: str,
        *,
        target_id: str | None = None,
        bump_execution_epoch: bool = True,
    ) -> int:
        """Invalidate in-flight observation tokens upon window switch, takeover, preemption, or screen move."""
        with self._lock:
            if bump_execution_epoch:
                self._execution_epoch += 1
            if target_id is not None:
                self._target_generations[target_id] = self._target_generations.get(target_id, 1) + 1
            else:
                for tid in list(self._target_generations):
                    self._target_generations[tid] += 1
            invalidated = 0
            for oid, tok in list(self._observations.items()):
                if not tok.active:
                    continue
                if target_id is None or tok.target_id == target_id:
                    self._observations[oid] = ObservationToken(
                        observation_id=tok.observation_id,
                        task_id=tok.task_id,
                        run_id=tok.run_id,
                        target_id=tok.target_id,
                        target_generation=tok.target_generation,
                        window_identity=tok.window_identity,
                        frame_seq=tok.frame_seq,
                        captured_at=tok.captured_at,
                        privacy_epoch=tok.privacy_epoch,
                        execution_epoch=tok.execution_epoch,
                        active=False,
                    )
                    invalidated += 1
            return invalidated

    def consume_observation(self, observation_id: str) -> bool:
        """Consume one specific observation token after a mutating action so it cannot be reused."""
        with self._lock:
            tok = self._observations.get(observation_id)
            if tok is None or not tok.active:
                return False
            self._observations[observation_id] = ObservationToken(
                observation_id=tok.observation_id,
                task_id=tok.task_id,
                run_id=tok.run_id,
                target_id=tok.target_id,
                target_generation=tok.target_generation,
                window_identity=tok.window_identity,
                frame_seq=tok.frame_seq,
                captured_at=tok.captured_at,
                privacy_epoch=tok.privacy_epoch,
                execution_epoch=tok.execution_epoch,
                active=False,
            )
            return True

    def validate_observation(
        self,
        observation_id: str,
        *,
        task_id: str,
        run_id: str,
        target_id: str = "screen:main",
        current_window_identity: str | None = None,
        max_age_s: float = 15.0,
    ) -> tuple[bool, str]:
        """Validate a non-reusable observation token before any desktop mutation is allowed."""
        with self._lock:
            tok = self._observations.get(observation_id)
            if tok is None:
                return False, "unknown_observation"
            if not tok.active:
                return False, "observation_invalidated"
            if tok.task_id != task_id or tok.run_id != run_id:
                return False, "observation_task_mismatch"
            if tok.target_id != target_id:
                return False, "observation_target_mismatch"
            if tok.target_generation != self._target_generations.get(target_id, 1):
                return False, "observation_target_generation_stale"
            if tok.execution_epoch != self._execution_epoch:
                return False, "observation_execution_epoch_stale"
            if tok.privacy_epoch != self.store.privacy_epoch():
                return False, "observation_privacy_epoch_stale"
            if current_window_identity is not None and tok.window_identity and current_window_identity != tok.window_identity:
                return False, "observation_window_changed"
            if max_age_s > 0 and (time.time() - tok.captured_at) > max_age_s:
                return False, "observation_expired"
            return True, "ok"

    # ------------------------------------------------------------------
    # Privacy lifecycle hooks
    # ------------------------------------------------------------------

    def forget_matter(self, matter_id: str) -> int:
        epoch = self.store.forget_matter(matter_id)
        self.invalidate_observations("forget_matter")
        with self._lock:
            if self._current_matter_id == matter_id:
                self._current_matter_id = None
                self._focus_artifact_ref = None
        return epoch

    def purge_all_memory(self, *, purge_cold_store: bool = True) -> int:
        epoch = self.store.purge_all(purge_cold_store=purge_cold_store)
        self.invalidate_observations("purge_all_memory")
        self.write_lease.force_release()
        with self._lock:
            self._current_matter_id = None
            self._focus_artifact_ref = None
            self._blocked_action_keys.clear()
        return epoch
