from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable
from uuid import uuid4

from src.system.tool_adapter import call_with_cancel_event
from src.agent.contracts import (
    AgentContext,
    AgentErrorCode,
    AgentExecutionError,
    AgentResult,
    ObservationStatus,
    RunOutcome,
    ToolResult,
)
from src.agent.contracts.generation_request import preserve_target_quality
from src.agent.contracts.result import is_dependency_blocked
from src.agent.evidence import EvidenceLedger
from src.agent.persistence.redaction import redact_sensitive
from src.agent.persistence.base import RunOwnershipConflict
from src.agent.planning.bindings import BindingResolutionError, MissingBoundOutputError
from src.agent.runtime.allocation import (
    allocation_cancelled, allocation_timed_out, begin_tool_dispatch,
)
from src.agent.runtime.task_state import TaskEventType
from src.agent.validators import align_candidate_results
from src.agent.validators.partial_observations import (
    has_usable_observation, validate_molecular_batch_coverage, verified_mixed_admet,
)
from src.task_runtime.cancellation import current_task_cancellation

if TYPE_CHECKING:
    from src.agent.orchestrators.base import WorkflowStep
    from src.agent.orchestrators.workflow import WorkflowOrchestrator


def copy_checkpoint_warnings(value: Any) -> list[dict[str, str]]:
    """Validate and detach execution-audit warnings crossing a resume boundary."""
    if type(value) is not list or len(value) > 128:
        raise ValueError("invalid checkpoint warnings")
    copied = []
    for entry in value:
        if (type(entry) is not dict or set(entry) != {"step", "reason"}
                or any(type(entry[key]) is not str or not entry[key].strip() or len(entry[key]) > 256
                       for key in ("step", "reason"))):
            raise ValueError("invalid checkpoint warnings")
        copied.append({"step": entry["step"], "reason": entry["reason"]})
    return copied


@dataclass(frozen=True)
class StepAdvance:
    step_id: str
    outcome: str
    terminal: bool
    reason: str | None = None


class SessionLifecycleError(RuntimeError):
    """Raised when a workflow session lifecycle operation is invalid."""


class RunClaimConflict(SessionLifecycleError):
    """A delegated trace is terminal or another worker has claimed it."""

    def __init__(self, status: str | None):
        super().__init__("Existing run cannot be safely restarted")
        self.status = status

    def to_result(self, context: AgentContext) -> AgentResult:
        outcome = (
            RunOutcome(self.status)
            if self.status in {
                "cancelled", "rejected", "timeout", "unavailable", "not_calculated",
            }
            else RunOutcome.FAILED
        )
        return AgentResult(
            trace_id=context.trace_id, skill_name=context.active_skill,
            success=False, outcome=outcome,
            message="Existing run cannot be safely restarted; use an explicit new request",
            error=AgentExecutionError(code=AgentErrorCode.INVALID_INPUT,
                                      message="Existing run is terminal or execution is uncertain"),
            metadata={"run_claim_conflict": True},
        )


_UNSET = object()


@dataclass
class _StepJournal:
    attempt_id: str = field(default_factory=lambda: uuid4().hex)
    input_data: Any = _UNSET
    input_hash: str = ""
    tool_version: str = ""
    adapter_version: str = ""
    model_version: str = ""
    semantic_checked: bool = False
    semantic_evidence_entry: dict[str, str] | None = None
    checkpoint_checked: bool = False
    checkpoint_reused: bool = False
    reused_result_changed: bool = False
    checkpoint_warning: str | None = None
    checkpoint_warning_entry: dict[str, str] | None = None
    running_checkpoint_saved: bool = False
    tool_attempted: bool = False
    completed_after_cancel: bool = False
    dependency_blocked: bool = False
    result: ToolResult | None = None
    prepared: bool = False
    binding_proof: dict[str, Any] | None = None
    normalized: bool = False
    observation_captured: bool = False
    execution_recorded: bool = False
    checkpoint_saved: bool = False
    reused_recorded: bool = False
    checkpoint_warning_recorded: bool = False
    semantic_evidence_recorded: bool = False
    output_applied: bool = False
    warnings_applied: bool = False
    artifacts_applied: bool = False
    error_applied: bool = False
    result_recorded: bool = False
    advance: StepAdvance | None = None


@dataclass
class _PublicationInvalidation:
    request_json: str
    store: Any
    bus: Any
    attempts: dict[str, int] = field(default_factory=lambda: dict(marker=0, status=0, event=0))
    confirmed: dict[str, bool] = field(default_factory=lambda: dict(marker=False, status=False, event=False))
    writing: bool = False
    event_bus: Any = _UNSET
    event_store: Any = _UNSET


class WorkflowRunSession:
    """Incrementally execute one workflow while preserving legacy behavior."""

    def __init__(
        self,
        orchestrator: WorkflowOrchestrator,
        context: AgentContext,
        steps: list[WorkflowStep],
        tools: Mapping[str, Any],
        continue_on_error: bool = False,
        idempotency_key: str | None = None,
        *,
        dynamic: bool = False,
        observation_capture: Callable[[ToolResult], None] | None = None,
        observation_prepare: Callable[[ToolResult, WorkflowStep], None] | None = None,
        checkpoint_validate: Callable[[ToolResult | None, WorkflowStep, dict | None], bool] | None = None,
        reference_guard: Callable[[WorkflowStep, Any], None] | None = None,
        dynamic_publication: bool = False,
        cancel_event: Any | None = None,
    ) -> None:
        self.orchestrator = orchestrator
        self.context = context
        self.steps = list(steps)
        self.compiled_molecules = orchestrator.independent_molecule_inputs
        self.tools = tools
        self.continue_on_error = continue_on_error
        self.idempotency_key = idempotency_key
        if dynamic and (self.steps or idempotency_key is not None):
            raise SessionLifecycleError("dynamic sessions require an empty new run")
        self.dynamic = dynamic
        if type(dynamic_publication) is not bool or (dynamic_publication and not dynamic):
            raise SessionLifecycleError("publication correction requires an explicit dynamic session")
        if dynamic_publication and (
                type(context.trace_id) is not str or not 1 <= len(context.trace_id) <= 128
                or (context.active_skill is not None and
                    (type(context.active_skill) is not str or len(context.active_skill) > 128))):
            raise SessionLifecycleError("invalid publication identity")
        self._dynamic_publication = dynamic_publication
        self._publication_identity = (context.trace_id, context.active_skill) if dynamic_publication else None
        self._publication_invalidation: _PublicationInvalidation | None = None
        self._publication_write_depth = 0
        if observation_capture is not None and (not dynamic or not callable(observation_capture)):
            raise SessionLifecycleError("observation capture requires a dynamic session and callable")
        self._observation_capture = observation_capture
        if observation_prepare is not None and (not dynamic or not callable(observation_prepare)):
            raise SessionLifecycleError("observation preparation requires a dynamic session and callable")
        self._observation_prepare = observation_prepare
        if checkpoint_validate is not None and (not dynamic or not callable(checkpoint_validate)):
            raise SessionLifecycleError("checkpoint validation requires a dynamic session and callable")
        self._checkpoint_validate = checkpoint_validate
        if reference_guard is not None and (not dynamic or not callable(reference_guard)):
            raise SessionLifecycleError("reference guard requires a dynamic session and callable")
        self._reference_guard = reference_guard
        self._resume_claimed = False
        self._observations_restored = False
        self._restored_step_ids: set[str] = set()
        self._dynamic_finish_request: Any = None
        self._session_attempt_id = uuid4().hex
        self._started = False
        self._finished = False
        self._tool_attempt_count = 0
        self._next_index = 0
        self._executed_indices: set[int] = set()
        self._step_journals: dict[int, _StepJournal] = {}
        self._terminal_reached = False
        self._runtime_error: AgentExecutionError | None = None
        self._final_result: AgentResult | None = None
        self._final_message: str | None = None
        self._terminal_event_emitted = False
        self._run_status_updated = False
        self._published_events: set[str] = set()
        self._start_context: AgentContext | None = None
        self._start_state: Any = None
        self._start_ledger: EvidenceLedger | None = None
        self._start_run_persisted = False
        # Capture the server-owned task signal before delegated threads run.
        # Never place it in the serializable context/metadata or shared tools.
        self.cancel_event = (cancel_event if cancel_event is not None
                             else current_task_cancellation())

        self.results: list[ToolResult] = []
        self.state: Any = None
        self.ledger: EvidenceLedger | None = None
        self.outputs: dict[str, Any] = {}
        self._reverse_targets: ToolResult | None = None
        self.reused_steps: list[str] = []
        self.checkpoint_warnings: list[dict[str, str]] = []
        self.skipped_steps: list[dict[str, str]] = []
        self.semantic_evidence: list[dict[str, str]] = []
        self.total_steps = max(len(self.steps), 1)

    @property
    def started(self) -> bool:
        return self._started

    @property
    def finished(self) -> bool:
        return self._finished

    @property
    def publication_invalidated(self) -> bool:
        return self._publication_invalidation is not None

    @property
    def tool_attempt_count(self) -> int:
        return self._tool_attempt_count

    @property
    def next_index(self) -> int:
        return self._next_index

    @property
    def step_count(self) -> int:
        return len(self.steps)

    def start(self, *, resume_claimed: bool = False, reference_claim=None) -> None:
        """Start a new run, or trust the caller's successful continuation claim.

        resume_claimed is a caller precondition, not an authorization check.
        The caller must not use it after an uncertain/failed atomic claim.
        """
        if self.started:
            raise SessionLifecycleError("workflow session has already started")
        if resume_claimed and not self.dynamic:
            raise SessionLifecycleError("only dynamic sessions accept claimed continuation")
        if reference_claim is not None:
            if (not self.dynamic or getattr(self, '_decision_binding_profile', None) != 'medchat-web-v1'
                    or type(reference_claim) is not dict
                    or set(reference_claim) != {'receipt', 'admitted', 'verified', 'resuming'}
                    or reference_claim['resuming'] is not resume_claimed
                    or type(reference_claim['receipt']) is not dict):
                raise RunClaimConflict(None)
            store = self.orchestrator.state_store
            receipt = reference_claim['receipt']
            validate = getattr(store, 'validate_reference_request_claim', None)
            authority = {name: receipt.get(name) for name in
                         ('trace_id', 'user_id', 'session_id', 'token', 'generation')}
            current_claim = validate(receipt.get('key'), **authority) if callable(validate) else None
            if (current_claim != receipt
                    or receipt.get('trace_id') != self.context.trace_id
                    or receipt.get('user_id') != self.context.user_id
                    or receipt.get('session_id') != self.context.session_id):
                raise RunClaimConflict(None)
            self.idempotency_key = receipt['key']
        if self._start_context is not None and resume_claimed != self._resume_claimed:
            raise SessionLifecycleError("workflow start mode cannot change on retry")
        self._resume_claimed = resume_claimed
        if resume_claimed:
            self._start_run_persisted = True

        from src.agent.orchestrators.base import WorkflowState

        if self._start_context is None:
            if resume_claimed:
                # The decision-continuation CAS already consumed its nonce
                # and validated the original query/history. The current query
                # is now the clarification, not a fixed-workflow replay. Do
                # not claim again or apply the fixed request-identity check.
                context = self.context
                store = self.orchestrator.state_store
                existing = store.get_run(context.trace_id) if store else None
                if (existing is None or existing.get("status") != "running"
                        or existing.get("session_id") != context.session_id
                        or existing.get("user_id") != context.user_id
                        or existing.get("skill_name") != context.active_skill
                        or existing.get("idempotency_key") != self.idempotency_key):
                    raise RunClaimConflict(None)
            else:
                context = self.orchestrator._resolve_idempotent_context(
                    self.context,
                    self.idempotency_key,
                )
            self._start_context = context
            self._start_state = WorkflowState(
                trace_id=context.trace_id,
                inputs={
                    "query": context.query,
                    **dict(context.metadata or {}),
                },
            )
            self._start_ledger = EvidenceLedger(context.trace_id)
        context = self._start_context
        state = self._start_state
        ledger = self._start_ledger

        if reference_claim is not None:
            if not resume_claimed and not self._start_run_persisted:
                claimed = self.orchestrator.state_store.start_reference_run({
                    'trace_id': context.trace_id, 'status': 'running',
                    'skill_name': context.active_skill, 'query': context.query,
                    'workflow_version': self.orchestrator.workflow_version,
                    'idempotency_key': self.idempotency_key,
                    'user_id': context.user_id, 'session_id': context.session_id,
                    'metadata': context.metadata,
                }, reference_claim['receipt'])
                if claimed is not True:
                    raise RunClaimConflict(None)
                self._start_run_persisted = True
            reference_claim['admitted'] = True

        claim_run = getattr(self.orchestrator, "run_claim", None)
        if self.orchestrator.state_store and not self._start_run_persisted and callable(claim_run):
            self._start_run_persisted = claim_run(context, self.idempotency_key) is True
            if not self._start_run_persisted and (
                    context.session_id is not None or context.user_id is not None):
                raise RunClaimConflict(None)
        if (
            self.orchestrator.state_store
            and not self._start_run_persisted
            and (context.session_id is not None or context.user_id is not None)
        ):
            store = self.orchestrator.state_store
            claim = getattr(store, "claim_workflow_run", None)
            if not callable(claim):
                raise RunClaimConflict(None)
            existing = store.get_run(context.trace_id)
            status = existing["status"] if existing else None
            if self.dynamic and existing is not None:
                # Preserve the original exclusive-start exception contract.
                # Dynamic continuation must use its separate successful CAS.
                raise sqlite3.IntegrityError("Dynamic run already exists")
            if status in {"cancelled", "rejected", "running"}:
                raise RunClaimConflict(status)
            claimed = claim(
                {
                    "trace_id": context.trace_id,
                    "status": "running",
                    "skill_name": context.active_skill,
                    "query": context.query,
                    "workflow_version": self.orchestrator.workflow_version,
                    "idempotency_key": self.idempotency_key,
                    "user_id": context.user_id,
                    "session_id": context.session_id,
                    "metadata": context.metadata,
                },
                expected_status=status,
            )
            if claimed is not True:
                if self.dynamic:
                    raise sqlite3.IntegrityError("Dynamic run claim conflicted")
                raise RunClaimConflict(status)
            self._start_run_persisted = True
        if self.orchestrator.state_store and not self._start_run_persisted:
            store = self.orchestrator.state_store
            guarded_start = getattr(store, "start_unowned_run", None)
            if not callable(guarded_start):
                raise RunClaimConflict(None)
            try:
                guarded_start({
                    "trace_id": context.trace_id,
                    "status": "running",
                    "skill_name": context.active_skill,
                    "query": context.query,
                    "workflow_version": self.orchestrator.workflow_version,
                    "idempotency_key": self.idempotency_key,
                    "user_id": context.user_id,
                    "session_id": context.session_id,
                    "metadata": context.metadata,
                }, **({"exclusive": True} if self.dynamic else {}))
            except RunOwnershipConflict as exc:
                raise RunClaimConflict(None) from exc
            self._start_run_persisted = True
        elif not self.orchestrator.state_store:
            self._start_run_persisted = True

        self._emit_once(
            "start:task_started",
            context,
            TaskEventType.TASK_STARTED,
            "Agent workflow started",
            progress=0.0,
        )
        self._emit_initial_planning(context)

        self.context = context
        self.results = []
        self.state = state
        self.ledger = ledger
        self.outputs = state.outputs
        self.reused_steps = []
        self.checkpoint_warnings = []
        self.skipped_steps = []
        self.semantic_evidence = []
        self._next_index = 0
        self._executed_indices = set()
        self._step_journals = {}
        self._terminal_reached = not self.steps and not self.dynamic
        self._started = True

    def _emit_initial_planning(self, context: AgentContext) -> None:
        if self.dynamic:
            return
        self._emit_once(
            "start:planning_started",
            context,
            TaskEventType.PLANNING_STARTED,
            "Workflow planning started",
            progress=0.0,
            payload={"step_count": len(self.steps)},
        )
        self._emit_once(
            "start:planning_completed",
            context,
            TaskEventType.PLANNING_COMPLETED,
            "Workflow planning completed",
            progress=0.0,
            payload={
                "steps": [
                    {"name": step.name, "tool_name": step.tool_name}
                    for step in self.steps
                ]
            },
        )

    def restore_observations(
        self, results: list[ToolResult], tool_attempt_count: int,
        *, binding_proofs: dict[str, dict[str, Any]] | None = None,
        checkpoint_warnings: list[dict[str, str]] | None = None,
    ) -> None:
        """Atomically install caller-PREVALIDATED settled observations.

        Caller owns checksum/authentication, budgets and revision compatibility.
        This only checks local lifecycle/identity, and is not crash recovery.
        binding_proofs is explicit server authority, never inferred from quality:
        an exact dict of at most 128 evidence IDs (1..128 characters) to native
        B proofs (each <=8192 JSON bytes). Keys must all name restored results.
        None preserves legacy identity. Revision8 decoding is a separate caller.
        """
        self._require_active()
        if (not self.dynamic or not self._resume_claimed or self.steps or self.results
                or self._observations_restored or self._terminal_reached
                or self._final_result is not None):
            raise SessionLifecycleError("restoration requires a fresh claimed dynamic session")
        if type(tool_attempt_count) is not int or tool_attempt_count < 0:
            raise SessionLifecycleError("restored attempt count must be a nonnegative integer")

        proofs = {}
        restored_checkpoint_warnings = copy_checkpoint_warnings(
            [] if checkpoint_warnings is None else checkpoint_warnings
        )
        if binding_proofs is not None:
            if type(binding_proofs) is not dict or len(binding_proofs) > 128:
                raise SessionLifecycleError("invalid restored binding proofs")
            try:
                for eid, proof in binding_proofs.items():
                    if type(eid) is not str or not 1 <= len(eid) <= 128:
                        raise ValueError("invalid evidence identifier")
                    proofs[eid] = EvidenceLedger.validated_binding_proof(proof, proof)
            except (TypeError, ValueError) as exc:
                raise SessionLifecycleError("invalid restored binding proofs") from exc

        # Stage detached copies: even the ledger prepares/mutates provenance.
        ledger = EvidenceLedger(self.context.trace_id)
        state = deepcopy(self.state)
        restored = deepcopy(results)
        step_ids: set[str] = set()
        used_proofs: set[str] = set()
        try:
            for result in restored:
                if not isinstance(result, ToolResult) or not isinstance(result.status, ObservationStatus):
                    raise SessionLifecycleError("restored observations must be settled ToolResults")
                step_id = result.quality["step_id"]
                if not isinstance(step_id, str) or not step_id.strip() or step_id in step_ids:
                    raise SessionLifecycleError("restored action identifiers must be unique")
                if result.provenance is None or not result.provenance.input_digest:
                    raise SessionLifecycleError("restored observation requires input provenance")
                old_id = result.quality["evidence_id"]
                proof_args = {}
                if old_id in proofs:
                    proof_args["binding_proof"] = proofs[old_id]
                    used_proofs.add(old_id)
                evidence_id = ledger.register_tool_result(
                    step_id, result.provenance.input_digest, result, **proof_args)
                if evidence_id != result.quality["evidence_id"]:
                    raise SessionLifecycleError("restored evidence identity changed")
                step_ids.add(step_id)
                output_key = result.quality["output_key"]
                if has_usable_observation(result) and output_key:
                    output = result.data
                    if output_key == "target":
                        output = preserve_target_quality(output, result.quality)
                    state.outputs[output_key] = output
                state.warnings.extend(result.warnings)
                state.artifacts.extend(artifact.to_dict() for artifact in result.artifacts)
                if not has_usable_observation(result):
                    state.errors.append({
                        "step": step_id, "tool": result.tool_name,
                        "error": result.error.to_dict() if result.error else None,
                    })
            if used_proofs != proofs.keys():
                raise SessionLifecycleError("restored binding proofs contain unknown observations")
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise SessionLifecycleError("invalid restored observation") from exc
        self.ledger = ledger
        self.state = state
        self.outputs = state.outputs
        self.results = restored
        self._restored_step_ids = step_ids
        self._tool_attempt_count = tool_attempt_count
        self.checkpoint_warnings = restored_checkpoint_warnings
        self._observations_restored = True

    def append_step(self, step: WorkflowStep) -> None:
        """Append one already-gated action; policy/catalog checks belong to caller."""
        self._require_active()
        if (not self.dynamic or self._terminal_reached
                or self._final_result is not None or self._next_index != len(self.steps)):
            raise SessionLifecycleError("session cannot accept another action")
        if (not isinstance(step.name, str) or not step.name.strip()
                or step.name in self._restored_step_ids
                or any(previous.name == step.name for previous in self.steps)):
            raise SessionLifecycleError("action identifier must be nonempty and unique")
        self.steps.append(deepcopy(step))

    def finish_dynamic(
        self, final_answer: str, *, outcome: RunOutcome | None = None,
        error: AgentExecutionError | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AgentResult:
        """Finish settled actions without promoting known failures to success."""
        self._require_active()
        if (not self.dynamic
                or (self._next_index != len(self.steps) and self._runtime_error is None)):
            raise SessionLifecycleError("dynamic action must settle before finish")
        request = (final_answer, outcome, error, metadata or {})
        if self._final_result is not None:
            if request != self._dynamic_finish_request:
                raise SessionLifecycleError("workflow finalization cannot change on retry")
            return self.finish()
        if outcome is not None and not isinstance(outcome, RunOutcome):
            raise SessionLifecycleError("dynamic outcome must be a RunOutcome")
        result, _ = self._build_final_result()
        selected_outcome = outcome if outcome is not None else result.outcome
        if selected_outcome == RunOutcome.COMPLETED and (
            error is not None or result.error is not None
            or self._runtime_error is not None or self.skipped_steps
            or (self.results and result.outcome != RunOutcome.COMPLETED)
        ):
            raise SessionLifecycleError("completion cannot override known execution failure")
        if self._runtime_error is not None and selected_outcome != RunOutcome.FAILED:
            raise SessionLifecycleError("runtime failure must remain failed")
        if set(metadata or {}) & result.metadata.keys():
            raise SessionLifecycleError("caller metadata cannot replace session facts")
        result.outcome = selected_outcome
        result.success = selected_outcome == RunOutcome.COMPLETED
        result.partial = selected_outcome == RunOutcome.PARTIAL
        result.final_answer = "" if self._runtime_error is not None else final_answer
        result.error = deepcopy(self._runtime_error or error or result.error)
        result.metadata.update(deepcopy(metadata or {}))
        result.message = "Agent decision run " + result.outcome.value
        self._dynamic_finish_request = deepcopy(request)
        self._final_result, self._final_message = result, result.message
        self._terminal_reached = True
        return self.finish()

    def execute_step(self, index: int) -> StepAdvance:
        self._require_active()
        if isinstance(index, bool) or not isinstance(index, int):
            raise SessionLifecycleError("workflow step index must be an integer")
        if index < 0 or index >= len(self.steps):
            raise SessionLifecycleError("workflow step index is out of range")
        if index in self._executed_indices:
            raise SessionLifecycleError("workflow step has already been executed")
        if index != self._next_index:
            raise SessionLifecycleError(
                f"workflow step {self._next_index} must execute next"
            )
        if self._terminal_reached:
            raise SessionLifecycleError(
                "workflow session already reached a terminal step"
            )

        step = self.steps[index]
        journal = self._step_journals.get(index)
        if journal is None:
            journal = _StepJournal()
            self._step_journals[index] = journal
        tool = self.tools.get(step.tool_name)
        if journal.result is None:
            if journal.tool_attempted:
                raise SessionLifecycleError(
                    "workflow tool attempt outcome is unavailable"
                )
            if self._cancel_requested():
                self._prepare_cancelled_step(step, tool, journal)
            else:
                self._prepare_step_result(index, step, tool, journal)
            if journal.advance is not None:
                self._consume_step(index)
                self._terminal_reached = True
                return journal.advance

        result = journal.result
        assert result is not None
        if self._cancel_requested() and result.status is not ObservationStatus.CANCELLED:
            self._replace_with_cancelled(step, journal)
            result = journal.result
            assert result is not None
        if not journal.prepared:
            if journal.tool_attempted:
                # The callable ran. Its own diagnostics cannot certify that the
                # runtime blocked dispatch, or hide the error in public output.
                if result.error is not None and isinstance(result.error.details, dict):
                    if result.error.details.get("reason") == "dependency_blocked":
                        result.error.details = {**result.error.details, "executed": True}
                if result.quality.get("reason") == "dependency_blocked":
                    result.quality = {**result.quality, "executed": True}
            if self.dynamic:
                if result.tool_name != step.tool_name:
                    result = ToolResult.error_result(
                        step.tool_name, AgentErrorCode.INVALID_OUTPUT,
                        "Tool result identity does not match dispatched action",
                    )
                result.quality = {**result.quality, "tool_version": journal.tool_version}
                if result.provenance is not None:
                    result.provenance = replace(result.provenance, tool_version=journal.tool_version)
            if (
                journal.checkpoint_warning
                and journal.checkpoint_warning not in result.warnings
            ):
                result.warnings.append(journal.checkpoint_warning)
            result.quality = {
                **result.quality,
                "step_id": step.name,
                "output_key": step.output_key,
            }
            assert self.ledger is not None
            self.ledger.prepare_provenance(journal.input_hash, result)
            prior_outcome = (result.success, result.status, deepcopy(result.error))
            # This observation was made by the resolver before dispatch, not
            # by a scientific tool. Domain failure scrubbers must not erase its
            # dependency cause (and no provider result can take this branch).
            if not self._is_dependency_blocked(result):
                result = self.orchestrator.validator.validate_tool_result(
                    result,
                    trusted_checkpoint=journal.checkpoint_reused,
                )
                if self.compiled_molecules and "\n" in self.compiled_molecules and result.success:
                    result = validate_molecular_batch_coverage(result, self.compiled_molecules,
                        allow_reordered=len(self.steps) == 1 and step.tool_name == "property_calculator")
            # Validation may replace/scrub the observation. These identifiers
            # belong to the runtime, never to the returned provider payload.
            result.quality = {**result.quality, "step_id": step.name, "output_key": step.output_key}
            # The registry may change between checkpoint preflight and tool
            # execution. Persist the identity observed in the accepted result
            # so a later resume cannot treat a v2 result as a v1 checkpoint.
            observed_model_version = (
                result.provenance.model_version
                if result.provenance is not None else None
            )
            if isinstance(observed_model_version, str) and observed_model_version:
                journal.model_version = observed_model_version
            candidate_source = step.metadata.get("candidate_source")
            if candidate_source and has_usable_observation(result):
                recorded_digest = result.provenance.output_digest if result.provenance else None
                # Static alignment adds identities and may discard rows. Verify
                # the producer's digest BEFORE that transformation; never seal
                # a mismatched provider payload as authoritative evidence.
                if not self.dynamic and recorded_digest is not None:
                    try:
                        verified = recorded_digest == EvidenceLedger.output_digest(result.data)
                    except (ValueError, TypeError):
                        verified = False
                    if not verified:
                        result = ToolResult.error_result(
                            step.tool_name, AgentErrorCode.INVALID_OUTPUT,
                            "Candidate source output digest mismatch before alignment",
                            warnings=list(result.warnings),
                            quality={"step_id": step.name, "output_key": step.output_key,
                                     "validated": False},
                        )
                if has_usable_observation(result):
                    result = align_candidate_results(
                        self.outputs.get(str(candidate_source)),
                        result,
                        required=step.required,
                    )
                    if (not self.dynamic and recorded_digest is not None
                            and has_usable_observation(result)):
                        result.provenance = replace(
                            result.provenance,
                            output_digest=EvidenceLedger.output_digest(result.data),
                        )
            journal.reused_result_changed = journal.checkpoint_reused and prior_outcome != (
                result.success, result.status, result.error)
            if self._observation_prepare is not None:
                from src.agent.scientific_session.decision_bounds import observation_value, validate_json

                # Raw tool extras cannot acquire server authority. The callback
                # receives the accepted result and the actual append_step copy.
                result.quality.pop("binding_proof", None)
                original_metadata = deepcopy(step.metadata)
                accepted_success = result.success
                try:
                    self._observation_prepare(result, step)
                    # A normally returning callback may still leave hostile or
                    # oversized fields. Bound them before proof/binding copies,
                    # dataclass conversion or the final output hash.
                    validate_json(step.metadata, max_bytes=64 * 1024,
                                  reason="invalid_prepared_metadata")
                    observation_value(result)
                    if not accepted_success and result.success:
                        raise ValueError("preparation cannot promote rejected output")
                    if "binding_proof" in result.quality or "binding_proof" in step.metadata:
                        journal.binding_proof = EvidenceLedger.validated_binding_proof(
                            step.metadata.get("binding_proof"), result.quality.get("binding_proof"))
                        result.quality["binding_proof"] = deepcopy(journal.binding_proof)
                        step.metadata["binding_proof"] = deepcopy(journal.binding_proof)
                        if any(step.metadata.get(key) is None for key in (
                                "input_evidence_ids", "operation_key", "request_input_digest")):
                            raise ValueError("binding proof requires base input binding")
                    self._bind_dynamic_observation(result, step, journal)
                    observation_value(result)  # final binding/provenance also consume the bound
                except Exception:
                    # Do not reuse a mutated provisional result or expose callback
                    # text. Roll back provisional source/key metadata as well.
                    original_metadata.pop("binding_proof", None)
                    # Restore the frozen step's saved slot directly: the callback
                    # may have replaced it with None or a hostile container.
                    object.__setattr__(step, "metadata", original_metadata)
                    journal.binding_proof = None
                    result = ToolResult.error_result(
                        step.tool_name, AgentErrorCode.INVALID_OUTPUT,
                        "Observation preparation failed",
                    )
                    self._bind_dynamic_observation(result, step, journal)
            if self._cancel_requested():
                journal.result = result
                self._replace_with_cancelled(step, journal)
                result = journal.result
                assert result is not None
            elif self.dynamic:
                self._bind_dynamic_observation(result, step, journal)
            # Distinct from normalized: registration itself can fail before or
            # after commit. Retain this exact decision, never revalidate/prepare.
            journal.result = result
            journal.prepared = True

        if not journal.normalized:
            if self._cancel_requested():
                journal.result = result
                self._replace_with_cancelled(step, journal)
                result = journal.result
                assert result is not None
            evidence_id = self.ledger.register_tool_result(
                step_id=step.name,
                input_digest=journal.input_hash,
                result=result,
                **({"binding_proof": deepcopy(journal.binding_proof)}
                   if journal.binding_proof is not None else {}),
            )
            result.quality = {
                **result.quality,
                "evidence_id": evidence_id,
            }
            if (not has_usable_observation(result) and not self._is_dependency_blocked(result)
                    and not step.required):
                optional_warning = (
                    f"Optional step {step.name} ({step.tool_name}) failed: "
                    f"{result.message}"
                )
                if optional_warning not in result.warnings:
                    result.warnings.append(optional_warning)
            journal.result = result
            journal.normalized = True

        # Opt-in caller boundary: capture the complete validated observation
        # once, before result persistence or warning/completion callbacks. A
        # settlement retry must never replace the original authoritative seal.
        if not journal.observation_captured:
            if self._observation_capture is not None:
                self._observation_capture(result)
            # Observation capture seals the accepted result for persistence.
            # Cancellation raised by this callback is post-commit and must not
            # relabel the already-captured scientific observation.
            journal.observation_captured = True

        if journal.checkpoint_reused and not journal.reused_recorded:
            self.reused_steps.append(step.name)
            journal.reused_recorded = True
        if (
            journal.checkpoint_warning_entry
            and not journal.checkpoint_warning_recorded
        ):
            self.checkpoint_warnings.append(journal.checkpoint_warning_entry)
            journal.checkpoint_warning_recorded = True
        if (
            journal.semantic_evidence_entry
            and not journal.semantic_evidence_recorded
        ):
            self.semantic_evidence.append(journal.semantic_evidence_entry)
            journal.semantic_evidence_recorded = True
        if not journal.checkpoint_reused or journal.reused_result_changed:
            self._persist_step_result(step, journal, result)
        if not journal.output_applied:
            if has_usable_observation(result) and step.output_key:
                output = result.data
                if step.output_key == "target":
                    output = preserve_target_quality(output, result.quality)
                self.outputs[step.output_key] = output
                if not self.dynamic and step.output_key == "targets":
                    # Only usable results replace an output, including when
                    # a later step publishes identical rows under the same key.
                    self._reverse_targets = result if step.tool_name == "reverse_target_predictor" else None
            journal.output_applied = True
        if not journal.warnings_applied:
            self.state.warnings.extend(result.warnings)
            journal.warnings_applied = True
        if not journal.artifacts_applied:
            self.state.artifacts.extend(
                artifact.to_dict() for artifact in result.artifacts
            )
            journal.artifacts_applied = True
        if not journal.error_applied:
            if not has_usable_observation(result) and not self._is_dependency_blocked(result):
                self.state.errors.append(
                    {
                        "step": step.name,
                        "tool": step.tool_name,
                        "error": (
                            result.error.to_dict() if result.error else None
                        ),
                    }
                )
            journal.error_applied = True
        if result.warnings and not self._cancelled_web_step_publication(journal):
            self._emit_once(
                f"step:{index}:validation_warning",
                self.context,
                TaskEventType.VALIDATION_WARNING,
                "Tool result has validation warnings",
                tool=step.tool_name,
                payload={"warnings": result.warnings},
            )
        if not journal.result_recorded:
            self.results.append(result)
            journal.result_recorded = True
        event_type = (
            TaskEventType.TOOL_COMPLETED
            if has_usable_observation(result) or self._is_dependency_blocked(result)
            else TaskEventType.TOOL_FAILED
        )
        if not self._cancelled_web_step_publication(journal):
            self._emit_once(
                f"step:{index}:terminal",
                self.context,
                event_type,
                result.message or f"{step.name} completed",
                tool=step.tool_name,
                progress=None if self.dynamic else (index + 1) / self.total_steps,
                payload=result.to_legacy_dict(),
            )

        terminal = not self.dynamic and index == len(self.steps) - 1
        reason = "last_step" if terminal else None
        if (not has_usable_observation(result) and not step.continue_after_failure()
                and not (self.compiled_molecules and not self._cancel_requested())):
            terminal = True
            reason = (
                "required_step_failed" if step.required else "step_failed"
            )
        journal.advance = StepAdvance(
            step_id=step.name,
            outcome=result.status.value,
            terminal=terminal,
            reason=reason,
        )
        self._consume_step(index)
        self._terminal_reached = terminal
        return journal.advance

    def _bind_dynamic_observation(
        self, result: ToolResult, step: WorkflowStep, journal: _StepJournal,
    ) -> None:
        # Validators may scrub provenance/quality; alignment changes data.
        # Bind only the accepted representation, never the raw tool payload.
        result.quality.update({
            "step_id": step.name, "output_key": step.output_key,
            "tool_version": journal.tool_version,
            **{key: deepcopy(step.metadata.get(key)) for key in (
                "input_evidence_ids", "operation_key", "request_input_digest")},
        })
        provenance = self.ledger.prepare_provenance(journal.input_hash, result)
        result.provenance = replace(
            provenance, tool_version=journal.tool_version,
            output_digest=EvidenceLedger.output_digest(result.data),
        )

    def _is_dependency_blocked(self, result: ToolResult) -> bool:
        return is_dependency_blocked(result) and any(
            journal.dependency_blocked and not journal.tool_attempted and journal.result is result
            for journal in self._step_journals.values()
        )

    def _failed_binding_sources(self, index: int, output_key: str) -> list[str]:
        """The resolver proves missing input; the runtime identifies its cause."""
        producers = {prior.output_key: prior.name for prior in self.steps[:index] if prior.output_key}
        failed = {result.quality.get("step_id") for result in self.results
                  if not has_usable_observation(result)}
        producer = producers.get(output_key)
        return [producer] if output_key not in self.outputs and producer in failed else []

    def _prepare_step_result(
        self,
        index: int,
        step: WorkflowStep,
        tool: Any,
        journal: _StepJournal,
    ) -> None:
        if journal.input_data is _UNSET:
            try:
                # The full Web resolver already compiled and authenticated this
                # adapter envelope. Generation's static resolver canonicalizes
                # strings/plan templates; applying it again corrupts the bound
                # request (including count, temperature and target evidence).
                if self.dynamic and getattr(self, '_decision_binding_profile', None) == 'medchat-web-v1':
                    if (step.input_from is not None or step.input_binding is not None
                            or step.input_template is not None or step.input_transform != 'identity'):
                        raise SessionLifecycleError('Web actions require prebound identity input')
                    journal.input_data = deepcopy(step.input_data)
                else:
                    journal.input_data = self.orchestrator._resolve_input(
                        self.context,
                        step,
                        self.outputs,
                    )
                    if (self._reverse_targets is not None and step.tool_name == "target_database_search"
                            and step.input_from == "targets" and step.input_binding in (None, "$.outputs.targets")
                            and self.outputs.get("targets") is self._reverse_targets.data):
                        from src.agent.tools.target_database_tool import ranked_target_shortlist
                        journal.input_data = ranked_target_shortlist(self._reverse_targets, journal.input_data)
            except BindingResolutionError as exc:
                journal.input_data = {
                    "binding": step.input_binding,
                    "resolution_error": str(exc),
                }
                journal.input_hash = self.orchestrator._input_hash(
                    journal.input_data
                )
                journal.tool_version = str(
                    getattr(
                        getattr(tool, "spec", tool) if self.dynamic else tool,
                        "version", "1",
                    ) if tool else "missing"
                )
                journal.model_version = str(
                    getattr(
                        getattr(tool, "llm_model", None),
                        "model_name",
                        "",
                    )
                )
                journal.result = ToolResult.error_result(
                    tool_name=step.tool_name,
                    code=AgentErrorCode.INVALID_INPUT,
                    message="Workflow input binding could not be resolved",
                    details={
                        "step": step.name,
                        "selector": step.input_binding,
                        "reason": str(exc),
                    },
                )
                blocked_by = (self._failed_binding_sources(index, exc.output_key)
                              if isinstance(exc, MissingBoundOutputError) else [])
                if blocked_by:
                    journal.dependency_blocked = True
                    details = {"reason": "dependency_blocked", "blocked_by": blocked_by,
                               "executed": False}
                    journal.result = ToolResult.error_result(
                        step.tool_name, AgentErrorCode.VALIDATION_ERROR,
                        "未执行：上游步骤未提供可用输入。",
                        details=details, quality=dict(details),
                        status=ObservationStatus.NOT_CALCULATED,
                    )
                return

        if not journal.semantic_checked:
            semantic_input = self.orchestrator._resolve_semantic_input(
                self.context,
                step,
                self.outputs,
            )
            decision = self.orchestrator.semantic_validator.validate(
                step,
                semantic_input,
            )
            if not decision.allowed:
                self.skipped_steps.append(
                    {
                        "step_id": step.name,
                        "status": "skipped_precondition",
                        "requirement": str(decision.requirement or ""),
                        "reason": str(decision.reason or ""),
                    }
                )
                for remaining in self.steps[index + 1 :]:
                    self.skipped_steps.append(
                        {
                            "step_id": remaining.name,
                            "status": "skipped_precondition",
                            "requirement": str(decision.requirement or ""),
                            "reason": f"blocked_by:{step.name}",
                        }
                    )
                journal.advance = StepAdvance(
                    step_id=step.name,
                    outcome="skipped_precondition",
                    terminal=True,
                    reason=str(decision.reason or ""),
                )
                journal.semantic_checked = True
                return
            if decision.evidence_digest:
                journal.semantic_evidence_entry = {
                    "step_id": step.name,
                    "requirement": str(decision.requirement or ""),
                    "evidence_digest": decision.evidence_digest,
                }
            journal.semantic_checked = True

        if self._cancel_requested():
            self._prepare_cancelled_step(step, tool, journal)
            return
        if not journal.input_hash:
            journal.input_hash = self.orchestrator._input_hash(
                journal.input_data
            )
            journal.tool_version = str(
                step.metadata.get(
                    "tool_version",
                    getattr(getattr(tool, "spec", tool), "version", "1")
                    if tool is not None
                    else "missing",
                )
            )
            journal.model_version = str(
                step.metadata.get(
                    "model_version",
                    getattr(
                        getattr(tool, "llm_model", None),
                        "model_name",
                        "",
                    ),
                )
            )
            if self.dynamic or self.orchestrator.step_dispatch is not None:
                # Delegated checkpoint identity comes from the registered tool,
                # not a plan metadata pin; persistence uses this same journal.
                journal.tool_version = str(
                    getattr(getattr(tool, "spec", tool), "version", "1")
                    if tool is not None else "missing"
                )
        journal.adapter_version = str(getattr(tool, "adapter_version", self.orchestrator.adapter_version))
        if (not self.dynamic and step.tool_name == "target_database_search"
                and step.input_binding == "$.outputs.targets" and journal.input_data == []):
            source = next((item for item in reversed(self.results)
                           if item.quality.get("output_key") == "targets"), None)
            if (source is not None and source.tool_name == "reverse_target_predictor" and source.success
                    and source.quality.get("prediction_status") == "verified_empty"):
                journal.dependency_blocked = True
                details = {"reason": "dependency_blocked", "blocked_by": [source.quality["step_id"]],
                           "executed": False, "prediction_status": "verified_empty"}
                journal.result = ToolResult.error_result(
                    step.tool_name, AgentErrorCode.VALIDATION_ERROR,
                    "反向寻靶在当前阈值下无匹配，已跳过结构检索。",
                    details=details, quality=dict(details), status=ObservationStatus.NOT_CALCULATED,
                )
                return
        if not journal.checkpoint_checked:
            dispatch = self.orchestrator.step_dispatch
            if dispatch is not None:
                denial = dispatch.authorize(tool, step)
                if self._cancel_requested():
                    self._prepare_cancelled_step(step, tool, journal)
                    return
                if denial is not None:
                    journal.result = denial
                    journal.checkpoint_checked = True
                    return
            requires_runtime_identity = getattr(
                tool, "checkpoint_reuse_requires_runtime_identity", False
            )
            runtime_identity = None
            if requires_runtime_identity:
                resolver = getattr(tool, "checkpoint_model_version", None)
                if callable(resolver):
                    try:
                        candidate = resolver(journal.input_data)
                        if isinstance(candidate, str) and candidate:
                            runtime_identity = candidate
                            journal.model_version = candidate
                    except Exception:
                        runtime_identity = None
                if runtime_identity is None:
                    checkpoint = None
                    # This is an execution-audit condition, not a scientific
                    # warning. Keep it in ``metadata.checkpoint_warnings``
                    # below; adding it to the tool observation would make a
                    # valid result look like it carried a provider warning.
                    journal.checkpoint_warning = None
                    journal.checkpoint_warning_entry = {
                        "step": step.name,
                        "reason": "request_bound_model_identity_required",
                    }
                else:
                    checkpoint = None
            if not requires_runtime_identity or runtime_identity is not None:
                try:
                    checkpoint = self.orchestrator._compatible_checkpoint(
                        self.context.trace_id,
                        step,
                        journal.input_hash,
                        journal.tool_version,
                        journal.model_version,
                        adapter_version=journal.adapter_version,
                    )
                except json.JSONDecodeError:
                    if self._checkpoint_validate is not None:
                        # The authority callback must latch the decode failure
                        # too, so a terminal FAILED row cannot become READY.
                        self._checkpoint_validate(None, step, None)
                        raise SessionLifecycleError("scientific checkpoint decoding failed") from None
                    checkpoint = None
                    journal.checkpoint_warning = f"Ignored incompatible checkpoint for {step.name}"
                    journal.checkpoint_warning_entry = {
                        "step": step.name, "reason": "checkpoint_deserialization_failed",
                    }
            if self._cancel_requested():
                self._prepare_cancelled_step(step, tool, journal)
                return
            if checkpoint:
                try:
                    journal.result = self.orchestrator._result_from_checkpoint(
                        step.tool_name,
                        checkpoint,
                    )
                except (AttributeError, KeyError, TypeError, ValueError):
                    if self._checkpoint_validate is not None:
                        self._checkpoint_validate(None, step, checkpoint)
                        raise SessionLifecycleError("scientific checkpoint decoding failed") from None
                    journal.checkpoint_warning = (
                        f"Ignored incompatible checkpoint for {step.name}"
                    )
                    journal.checkpoint_warning_entry = {
                        "step": step.name,
                        "reason": "checkpoint_deserialization_failed",
                    }
                else:
                    # Authenticate the persisted receipt before any generic
                    # provenance preparation can overwrite old commitments.
                    # A bad Web checkpoint is not a cache miss authorizing
                    # another execution of the same action.
                    if self._checkpoint_validate is not None:
                        if self._checkpoint_validate(journal.result, step, checkpoint) is not True:
                            raise SessionLifecycleError("scientific checkpoint validation failed")
                    result_validator = getattr(tool, "validate_checkpoint_result", None)
                    if callable(result_validator):
                        try:
                            accepted = bool(result_validator(journal.input_data, journal.result))
                        except Exception:
                            accepted = False
                        if not accepted:
                            journal.result = None
                            checkpoint = None
                            journal.checkpoint_warning = (
                                f"Ignored incompatible checkpoint for {step.name}"
                            )
                            journal.checkpoint_warning_entry = {
                                "step": step.name,
                                "reason": "checkpoint_result_binding_mismatch",
                            }
                        else:
                            journal.checkpoint_reused = True
                    else:
                        journal.checkpoint_reused = True
            if self._cancel_requested():
                self._prepare_cancelled_step(step, tool, journal)
                return
            if (checkpoint is None and journal.checkpoint_warning_entry is None
                    and getattr(getattr(tool, "spec", None), "idempotent", True) is not True
                    and self.orchestrator.state_store):
                try:
                    prior = self.orchestrator.state_store.latest_checkpoint(
                        self.context.trace_id, step.name)
                except json.JSONDecodeError:
                    prior = {"status": "corrupt"}
                if prior is not None:
                    journal.checkpoint_warning = (
                        f"Prior execution of non-idempotent step {step.name} is uncertain"
                    )
                    journal.checkpoint_warning_entry = {
                        "step": step.name, "reason": "uncertain_prior_execution",
                    }
            if (journal.checkpoint_warning_entry is not None
                    and getattr(getattr(tool, "spec", None), "idempotent", True) is not True):
                journal.result = ToolResult.error_result(
                    step.tool_name,
                    AgentErrorCode.INVALID_OUTPUT,
                    "Prior non-idempotent execution requires manual review",
                    details={"step": step.name, "reason": "uncertain_prior_execution"},
                )
            journal.checkpoint_checked = True
        if self._cancel_requested():
            self._prepare_cancelled_step(step, tool, journal)
            return
        if journal.result is not None:
            self._reject_unavailable_reference(step, journal)
            return
        if tool is None:
            journal.result = ToolResult.error_result(
                tool_name=step.tool_name,
                code=AgentErrorCode.TOOL_UNAVAILABLE if self.compiled_molecules else AgentErrorCode.INTERNAL_ERROR,
                message="工具当前不可用，本项未执行。" if self.compiled_molecules else f"Tool not found: {step.tool_name}",
                details={"step": step.name},
                status=ObservationStatus.UNAVAILABLE if self.compiled_molecules else ObservationStatus.FAILED,
            )
            return
        if not journal.running_checkpoint_saved:
            self._save_session_checkpoint(
                step,
                journal,
                status="running",
                checkpoint_phase="running",
            )
            journal.running_checkpoint_saved = True
        if self._cancel_requested():
            self._prepare_cancelled_step(step, tool, journal)
            return
        # Routing, compilation, event callbacks and persistence can take time.
        # Check again at dispatch (and before checkpoint reuse above), not only
        # at the chat entry. Never hold the source SQLite transaction while a
        # potentially long-running scientific tool executes.
        if self._reject_unavailable_reference(step, journal):
            return
        if self._cancel_requested():
            self._prepare_cancelled_step(step, tool, journal)
            return
        if not begin_tool_dispatch():
            self._prepare_cancelled_step(step, tool, journal)
            return
        # Preparation/checkpoint reuse is not a tool start. Announce only once
        # persistence and validation have completed and dispatch won expiry.
        self._emit_once(
            f"step:{index}:started",
            self.context,
            TaskEventType.TOOL_STARTED,
            f"Running {step.name}",
            tool=step.tool_name,
            progress=None if self.dynamic else index / self.total_steps,
        )
        # Keep the established callback veto: publication may revoke a source
        # or cancel this session, even after dispatch has won the time budget.
        if self._reject_unavailable_reference(step, journal):
            return
        if self._cancel_requested():
            self._prepare_cancelled_step(step, tool, journal)
            return
        self._tool_attempt_count += 1
        journal.tool_attempted = True
        journal.result = call_with_cancel_event(
            self.orchestrator._execute_step, tool, journal.input_data, step, cancel_event=self.cancel_event,
        )

    def _cancel_requested(self) -> bool:
        return allocation_cancelled() or bool(
            self.cancel_event is not None and self.cancel_event.is_set()
        )

    def _cancelled_web_step_publication(self, journal) -> bool:
        # Capture, persistence and warning callbacks can cancel after the last
        # preparation check. Recheck each outward boundary without changing the
        # sealed receipt, including on a commit-then-raise settlement retry.
        if (self.dynamic and getattr(self, '_decision_binding_profile', None) == 'medchat-web-v1'
                and journal.tool_attempted and self._cancel_requested()):
            journal.completed_after_cancel = True
        return journal.completed_after_cancel

    def _replace_with_cancelled(self, step, journal, *, running: bool = False) -> None:
        if (self.dynamic and getattr(self, '_decision_binding_profile', None) == 'medchat-web-v1'
                and journal.tool_attempted and journal.result is not None):
            # The owned callable returned; cancellation is not evidence that
            # its execution never happened. Retain its result through the same
            # scientific validation, current-source/config guards and sealing.
            # The caller still cancels the turn and no later tool event is sent.
            journal.completed_after_cancel = True
            return
        if journal.result is not None and journal.result.status is ObservationStatus.CANCELLED:
            # Repeated cancellation must not discard an already prepared
            # cancellation proof while the ledger journal retains that proof.
            return
        journal.checkpoint_reused = False
        journal.result = self.orchestrator._cancelled_result(
            step, running=running,
        )

    def _prepare_cancelled_step(self, step, tool, journal) -> None:
        """Record cancellation without dispatching a scientific tool."""
        if journal.input_data is _UNSET:
            try:
                journal.input_data = self.orchestrator._resolve_input(
                    self.context, step, self.outputs,
                )
            except BindingResolutionError:
                journal.input_data = step.input_data
        journal.input_hash = self.orchestrator._input_hash(journal.input_data)
        journal.tool_version = str(
            step.metadata.get(
                "tool_version",
                getattr(getattr(tool, "spec", tool), "version", "1")
                if tool is not None else "missing",
            )
        )
        journal.model_version = str(
            step.metadata.get(
                "model_version",
                getattr(getattr(tool, "llm_model", None), "model_name", ""),
            )
        )
        if self.dynamic or self.orchestrator.step_dispatch is not None:
            journal.tool_version = str(
                getattr(getattr(tool, "spec", tool), "version", "1")
                if tool is not None else "missing"
            )
        journal.adapter_version = str(
            getattr(tool, "adapter_version", self.orchestrator.adapter_version)
        )
        journal.checkpoint_checked = True
        journal.result = self.orchestrator._cancelled_result(step, running=False)

    def _reject_unavailable_reference(self, step, journal) -> bool:
        if self._reference_guard is not None:
            from src.agent.scientific_session.decision_policy import DecisionBoundaryError
            try:
                if self._reference_guard(step, journal.input_data) is not None:
                    raise DecisionBoundaryError('invalid_dynamic_binding')
            except Exception as exc:
                # Cache denial BEFORE raising: settle_action may reenter through
                # execute_step's existing-result shortcut, even for a provisional
                # checkpoint success. It must never restore that success.
                reason = str(exc) if isinstance(exc, DecisionBoundaryError) else 'invalid_dynamic_binding'
                journal.result = ToolResult.error_result(
                    step.tool_name, AgentErrorCode.INVALID_INPUT,
                    'Scientific input authority rejected', details={'reason': reason})
                journal.checkpoint_reused = False
                raise DecisionBoundaryError(reason) from None
            return False
        reference = self.context.resolved_molecule
        if reference is None or reference.revalidate(
            self.orchestrator.state_store, self.context.session_id
        ):
            return False
        journal.result = ToolResult.error_result(
            tool_name=step.tool_name, code=AgentErrorCode.INVALID_INPUT,
            message="科研引用已过期或来源不可用，请重新选择候选。",
            details={"step": step.name, "reason": "scientific_reference_unavailable"},
        )
        journal.checkpoint_reused = False
        return True

    def _persist_step_result(
        self,
        step: WorkflowStep,
        journal: _StepJournal,
        result: ToolResult,
    ) -> None:
        state_store = self.orchestrator.state_store
        if not state_store:
            journal.execution_recorded = True
            journal.checkpoint_saved = True
            return
        legacy_result = result.to_legacy_dict()
        persisted_status = self.orchestrator._result_persistence_status(result)
        if not journal.execution_recorded:
            state_store.record_tool_execution(
                {
                    "id": self._stable_id(
                        "execution",
                        self.context.trace_id,
                        step.name,
                        journal.input_hash,
                        journal.attempt_id,
                    ),
                    "trace_id": self.context.trace_id,
                    "step_id": step.name,
                    "tool_name": step.tool_name,
                    "status": persisted_status,
                    "input": journal.input_data,
                    "output": legacy_result,
                    "error": legacy_result.get("error"),
                    "elapsed_ms": result.elapsed_ms,
                }
            )
            journal.execution_recorded = True
        if not journal.checkpoint_saved:
            self._save_session_checkpoint(
                step,
                journal,
                status=persisted_status,
                checkpoint_phase="result",
                output=legacy_result,
                error=legacy_result.get("error"),
            )
            journal.checkpoint_saved = True

    def _save_session_checkpoint(
        self,
        step: WorkflowStep,
        journal: _StepJournal,
        *,
        status: str,
        checkpoint_phase: str,
        output: Any = None,
        error: Any = None,
    ) -> None:
        state_store = self.orchestrator.state_store
        if not state_store:
            return
        state_store.save_checkpoint(
            {
                "id": self._stable_id(
                    f"checkpoint-{checkpoint_phase}",
                    self.context.trace_id,
                    step.name,
                    journal.input_hash,
                    journal.attempt_id,
                ),
                "trace_id": self.context.trace_id,
                "step_id": step.name,
                "workflow_version": self.orchestrator.workflow_version,
                "status": status,
                "input_hash": journal.input_hash,
                "tool_name": step.tool_name,
                "tool_version": journal.tool_version,
                "adapter_version": journal.adapter_version or self.orchestrator.adapter_version,
                "model_version": journal.model_version,
                "output": output,
                "error": error,
                "metadata": step.metadata,
            }
        )

    def fail_runtime(self, error_code: Any) -> None:
        self._require_active()
        if self._runtime_error is not None:
            raise SessionLifecycleError("workflow runtime failure is already set")
        if self._final_result is not None:
            raise SessionLifecycleError("workflow finalization has already started")
        runtime_code = (
            error_code.value
            if isinstance(error_code, AgentErrorCode)
            else str(error_code)
        )
        self._runtime_error = AgentExecutionError(
            code=AgentErrorCode.INTERNAL_ERROR,
            message="Workflow runtime failed",
            details={"runtime_error_code": runtime_code},
        )
        self.state.errors.append(
            {
                "step": "runtime",
                "tool": None,
                "error": self._runtime_error.to_dict(),
            }
        )
        self._terminal_reached = True

    def finish(self) -> AgentResult:
        if self._publication_invalidation is not None:
            # Never resume the ordinary finish journal's positive writes.
            return self._invalidated_publication_result()
        self._require_active()
        if not self._terminal_reached:
            raise SessionLifecycleError(
                "workflow session has not reached a terminal state"
            )
        if self._final_result is None:
            self._final_result, self._final_message = self._build_final_result()
        agent_result = self._final_result
        assert self._final_message is not None

        # Allocation expiry is not user cancellation. Persist the same reason
        # that the transport publishes, including a model cancelled before any
        # action exists. Never relabel a running scientific tool as allocation.
        if (not self._terminal_event_emitted and self.tool_attempt_count == 0
                and allocation_timed_out()):
            message = "任务分配超时，尚未启动科学工具；请稍后重试或拆分请求。"
            agent_result.outcome = RunOutcome.TIMEOUT
            agent_result.success = agent_result.partial = False
            agent_result.message = agent_result.final_answer = message
            agent_result.error = AgentExecutionError(
                AgentErrorCode.TOOL_TIMEOUT, message,
                details={"stage": "allocation", "reason": "allocation_timeout"},
            )
            allocation_metadata = {
                "allocation": {"status": "timeout", "reason": "allocation_timeout"},
                "stop_reason": "allocation_timeout",
            }
            agent_result.metadata.update(allocation_metadata)
            self._final_message = message
            if self.orchestrator.state_store:
                self.orchestrator.state_store.update_run_metadata(
                    self.context.trace_id, allocation_metadata,
                )

        completion_event = {
            RunOutcome.COMPLETED: TaskEventType.TASK_COMPLETED,
            RunOutcome.PARTIAL: TaskEventType.TASK_PARTIAL,
            RunOutcome.REJECTED: TaskEventType.TASK_REJECTED,
            RunOutcome.CANCELLED: TaskEventType.TASK_CANCELLED,
            RunOutcome.FAILED: TaskEventType.TASK_FAILED,
        }.get(agent_result.outcome, TaskEventType.TASK_FAILED)
        if not self._terminal_event_emitted:
            try:
                self._emit_once(
                    "finish:terminal",
                    self.context,
                    completion_event,
                    self._final_message,
                    progress=1.0,
                    payload=agent_result.to_legacy_dict(),
                )
            except Exception:
                self._terminal_event_emitted = (
                    "finish:terminal" in self._published_events
                )
                raise
            else:
                self._terminal_event_emitted = True
        if self._publication_invalidation is not None:
            return self._invalidated_publication_result()
        if self.orchestrator.state_store and not self._run_status_updated:
            status = (
                "succeeded"
                if agent_result.outcome == RunOutcome.COMPLETED
                else agent_result.outcome.value
            )
            # A callback can invalidate BEFORE its positive writer commits.
            # Defer correction until that entire in-flight write has unwound;
            # never spend/reset its bounded status attempts prematurely.
            with self._dynamic_publication_write() if self._dynamic_publication else nullcontext():
                self.orchestrator.state_store.update_run_status(
                    self.context.trace_id,
                    status,
                )
            if self._publication_invalidation is not None:
                return self._invalidated_publication_result()
            self._run_status_updated = True
        elif not self.orchestrator.state_store:
            self._run_status_updated = True
        self._finished = True
        return agent_result

    @contextmanager
    def _dynamic_publication_write(self):
        """B-only synchronous terminal callback scope, not a store protocol.

        Nested scopes cover finish's own status write and the loop's enclosing
        metadata/finish/waiting callback. Invalidation latches immediately, but
        its one frozen correction journal runs only after the outermost writer
        returns or raises. No positive retry or correction budget is reset.
        """
        if not self._dynamic_publication or self.publication_invalidated:
            raise SessionLifecycleError("publication cannot begin another positive write")
        self._publication_write_depth += 1
        try:
            yield
        finally:
            self._publication_write_depth -= 1
            if self._publication_write_depth == 0 and self.publication_invalidated:
                self._settle_publication_invalidation()

    def invalidate_dynamic_publication(
        self, *, reason: str, boundary: str,
        invalidated_evidence_ids: list[str] | None = None,
        counters: dict[str, int] | None = None,
    ) -> AgentResult:
        """Seal B publication with a separate, bounded failure-only journal.

        Legal before or after terminal callbacks, including commit-then-raise.
        The caller establishes source/deadline failure. This method never checks
        sources, reopens actions, rewrites observations, or retries normal finish.
        Each frozen write gets at most two attempts across all invocations.
        """
        if not self._dynamic_publication or not self.dynamic or not self._started:
            raise SessionLifecycleError("publication correction is not enabled")
        if self._next_index != len(self.steps) and self._runtime_error is None:
            raise SessionLifecycleError("publication correction requires settled actions")
        ids = [] if invalidated_evidence_ids is None else invalidated_evidence_ids
        counts = {} if counters is None else counters
        limits = dict(model_requests=16, protocol_repairs=1, tool_budget_reserved=12,
                      reused_decisions=16, tool_attempt_count=12)
        if (any(type(v) is not str or re.fullmatch(r'[a-z][a-z0-9_]{0,95}', v) is None
                for v in (reason, boundary))
                or type(ids) is not list or len(ids) > 12
                or any(type(v) is not str or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', v) is None for v in ids)
                or len(set(ids)) != len(ids) or type(counts) is not dict or len(counts) > len(limits)
                or any(type(k) is not str or k not in limits or type(v) is not int
                       or not 0 <= v <= limits[k] for k, v in counts.items())):
            raise SessionLifecycleError("invalid publication correction")
        trace_id, skill = self._publication_identity
        terminal_id = self._stable_id('event', trace_id, self._session_attempt_id, 'finish:terminal')
        request = dict(terminal_attempt_id=terminal_id, reason=reason, boundary=boundary,
                       invalidated_evidence_ids=ids, counters=counts)
        wire = json.dumps(request, sort_keys=True, ensure_ascii=False, allow_nan=False)
        journal = self._publication_invalidation
        if journal is None:
            journal = self._publication_invalidation = _PublicationInvalidation(
                wire, self.orchestrator.state_store, self.orchestrator.event_bus)
            # Irreversible before the first callback, including reentrant ones.
            self._terminal_reached = True
        elif journal.request_json != wire:
            raise SessionLifecycleError("publication correction cannot change on retry")
        return self._settle_publication_invalidation()

    def _settle_publication_invalidation(self) -> AgentResult:
        journal = self._publication_invalidation
        assert journal is not None
        if journal.writing or self._publication_write_depth:
            return self._invalidated_publication_result()
        trace_id, skill = self._publication_identity
        correction_id = self._stable_id('event', trace_id,
                                        self._session_attempt_id, 'publication:invalidated')
        store, bus = journal.store, journal.bus

        def marker():
            if store is None:
                raise SessionLifecycleError("publication correction has no durable store")
            store.update_run_metadata(trace_id,
                {'decision_publication_invalidation': json.loads(journal.request_json)})

        def status():
            if store is None:
                raise SessionLifecycleError("publication correction has no durable store")
            store.update_run_status(trace_id, 'failed')

        def event():
            if bus is None:
                raise SessionLifecycleError("publication correction has no event bus")
            durable_bus = getattr(bus, 'bus', bus)
            destination = getattr(durable_bus, 'state_store', None)
            if journal.event_bus is _UNSET:
                # AgentEventBus can cache a memory-only delivery as persisted.
                # A retry after its callback restores state_store is NOT proof
                # that this event ever reached SQLite. Bind the first actual
                # emission destination across the entire frozen event journal.
                journal.event_bus, journal.event_store = durable_bus, destination
            durable_before = (store is not None and journal.event_bus is durable_bus
                              and journal.event_store is store and destination is store)
            payload = json.loads(journal.request_json)
            payload['supersedes_terminal_attempt_id'] = payload.pop('terminal_attempt_id')
            payload.update(terminal_attempt_id=correction_id, observed_outcome='failed',
                           publication_stage='invalidated', answer_released=False)
            emit = getattr(bus, 'emit_publication_correction', None)
            options = {}
            if emit is None:
                # A raw bus must provide the same frozen delivery guarantee.
                # Unsupported buses fail this bounded write, never downgrade.
                emit = bus.emit
                options['frozen'] = True
            emit(trace_id=trace_id, event=TaskEventType.TASK_FAILED,
                 message='Decision publication invalidated', skill=skill,
                 payload=payload, event_id=correction_id, **options)
            if (not durable_before or getattr(bus, 'bus', bus) is not durable_bus
                    or getattr(durable_bus, 'state_store', None) is not store):
                raise SessionLifecycleError("correction event durability is unconfirmed")

        journal.writing = True
        try:
            for name, write in (('marker', marker), ('status', status), ('event', event)):
                while not journal.confirmed[name] and journal.attempts[name] < 2:
                    journal.attempts[name] += 1
                    try:
                        write()
                    except (Exception, asyncio.CancelledError):
                        # A raised callback may have committed. Keep history;
                        # unknown durability is not success or a reason to skip
                        # the other independent failure-only writes.
                        continue
                    journal.confirmed[name] = True
        finally:
            journal.writing = False
        self._final_result = self._invalidated_publication_result()
        self._final_message = self._final_result.message
        return deepcopy(self._final_result)

    def _invalidated_publication_result(self) -> AgentResult:
        journal = self._publication_invalidation
        assert journal is not None
        request = json.loads(journal.request_json)
        trace_id, skill = self._publication_identity
        return AgentResult(trace_id, False, 'Decision publication invalidated',
            skill_name=skill, outcome=RunOutcome.FAILED,
            error=AgentExecutionError(AgentErrorCode.INVALID_OUTPUT, 'Decision publication invalidated',
                {'reason': request['reason'], 'boundary': request['boundary']}),
            metadata={**request['counters'], 'publication_invalidated': True,
                'stop_reason': request['reason'], 'failed_boundary': request['boundary'],
                'invalidated_evidence_ids': request['invalidated_evidence_ids'],
                'terminal_attempt_id': request['terminal_attempt_id'],
                'correction_durability': 'confirmed' if all(journal.confirmed.values()) else 'unconfirmed',
                'correction_writes': dict(journal.confirmed)})

    def _build_final_result(self) -> tuple[AgentResult, str]:
        final_answer = "\n\n".join(
            item.formatted
            for item in self.results
            if has_usable_observation(item) and item.formatted
        )
        message = self.orchestrator._build_message(
            [item for item in self.results if not self._is_dependency_blocked(item)] or self.results)
        assert self.ledger is not None
        agent_result = AgentResult.from_tool_results(
            trace_id=self.context.trace_id,
            skill_name=self.context.active_skill,
            tool_results=self.results,
            message=message,
            final_answer=final_answer,
            dependency_blocked_results=tuple(result for result in self.results if self._is_dependency_blocked(result)),
            metadata={
                "step_count": (len(self._restored_step_ids) + len(self.steps)
                               if self.dynamic else len(self.steps)),
                "completed_count": len(self.results),
                "tool_attempt_count": self.tool_attempt_count,
                "reused_steps": self.reused_steps,
                "checkpoint_warnings": self.checkpoint_warnings,
                "skipped_steps": self.skipped_steps,
                "semantic_evidence": self.semantic_evidence,
                "workflow_state": redact_sensitive(self.state.to_dict()),
                "evidence_ledger": self.ledger.to_list(),
                "claims": [
                    claim.to_dict()
                    for claim in self.ledger.claims().values()
                ],
            },
        )
        if (self.orchestrator.workflow_version == 'web-admet-batch-v1' and len(self.steps) == len(self.results) == 1
                and agent_result.outcome == RunOutcome.FAILED
                and verified_mixed_admet(self.results[0], self.steps[0].input_data)):
            agent_result.outcome = RunOutcome.PARTIAL
            agent_result.partial = True
        dispatch = self.orchestrator.step_dispatch
        if dispatch is not None:
            dispatch.decorate_result(agent_result, self.context, self.reused_steps)
        if self.skipped_steps:
            has_success = any(has_usable_observation(item) for item in self.results)
            agent_result.success = False
            agent_result.partial = has_success
            if has_success:
                agent_result.outcome = RunOutcome.PARTIAL
            elif agent_result.outcome is None:
                agent_result.outcome = RunOutcome.FAILED
            agent_result.message = (
                "Workflow returned partial results because a scientific "
                "precondition failed"
                if has_success
                else "Workflow failed because a scientific precondition failed"
            )
            agent_result.error = AgentExecutionError(
                code=AgentErrorCode.VALIDATION_ERROR,
                message="Scientific workflow precondition failed",
                details={"skipped_steps": self.skipped_steps},
            )
        if any(
            item.error is not None
            and (item.error.details or {}).get("reason") == "uncertain_prior_execution"
            for item in self.results
        ):
            agent_result.success = False
            agent_result.partial = any(has_usable_observation(item) for item in self.results)
            agent_result.outcome = RunOutcome.REJECTED
            agent_result.message = "Workflow requires manual review of an uncertain prior execution"
        if self._runtime_error is not None:
            message = "Workflow failed because the runtime stopped unexpectedly"
            agent_result.success = False
            agent_result.partial = False
            agent_result.outcome = RunOutcome.FAILED
            agent_result.message = message
            agent_result.final_answer = ""
            agent_result.error = self._runtime_error
        return agent_result, agent_result.message

    def _consume_step(self, index: int) -> None:
        self._executed_indices.add(index)
        self._next_index = index + 1

    def _emit_once(
        self,
        key: str,
        context: AgentContext,
        event: TaskEventType,
        message: str,
        **kwargs: Any,
    ) -> None:
        if key in self._published_events:
            return
        event_bus = self.orchestrator.event_bus
        if event_bus is not None:
            if self.dynamic and kwargs.get("tool") and self._next_index < len(self.steps):
                step = self.steps[self._next_index]
                kwargs["payload"] = {
                    **(kwargs.get("payload") or {}),
                    "step_id": step.name,
                    **{name: step.metadata.get(name)
                       for name in ("decision_id", "tool_call_id", "round")},
                }
            event_bus.emit(
                trace_id=context.trace_id,
                event=event,
                message=message,
                skill=context.active_skill,
                event_id=self._stable_id(
                    "event",
                    context.trace_id,
                    self._session_attempt_id,
                    key,
                ),
                **kwargs,
            )
        self._published_events.add(key)

    @staticmethod
    def _stable_id(namespace: str, *parts: str) -> str:
        digest = hashlib.sha256(
            "\x1f".join((namespace, *map(str, parts))).encode("utf-8")
        ).hexdigest()
        return f"{namespace}-{digest}"

    def _require_active(self) -> None:
        if self._publication_invalidation is not None:
            raise SessionLifecycleError("workflow publication was invalidated")
        if not self._started:
            raise SessionLifecycleError("workflow session has not started")
        if self._finished:
            raise SessionLifecycleError("workflow session has already finished")
