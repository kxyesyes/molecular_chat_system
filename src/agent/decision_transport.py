"""One bounded model-decision request, without tool execution or fallback."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
import json
import logging
import re
import time
from typing import Any
from uuid import uuid4

import httpx
from src.agent.contracts.decision import (
    AgentDecision, DecisionProtocolError, decode_protocol_json,
    decision_json_schema, parse_decision_json,
)
from src.agent.contracts.errors import AgentErrorCode, AgentExecutionError
from src.agent.contracts.ordinary_intent import (
    OrdinaryIntent, ordinary_intent_json_schema, parse_ordinary_intent_json,
)
from src.agent.contracts.docking_preparation import (
    DockingPreparationProposal, docking_preparation_json_schema, parse_docking_preparation_json,
)
from src.agent.decision_privacy import private_decision_request
from src.agent.persistence.redaction import redact_sensitive, contains_sensitive_text
from src.system.llm_transport import (
    PinnedAsyncHTTPTransport,
    PinnedClientTransport,
    PinnedNetworkBackend,
    create_pinned_async_client,
    pin_supplied_async_client,
)
_FUNCTION = "agent_decision"
logger = logging.getLogger(__name__)
_NATIVE_INSTRUCTION = (
    'The only callable function is agent_decision. Emit exactly one agent_decision call per response, '
    'with exactly one {"decision": {...}} envelope in its arguments. '
    'Never issue multiple calls, even when the user requests several tools: choose the next single '
    'action and wait for its tool observation before choosing another. Do not include assistant prose. '
    'Scientific tool names in the catalog are NOT callable API functions. '
    'To request a scientific tool, put its authorized name in decision.tool_name, '
    'set decision.action to "tool", and follow the active profile for decision.arguments: '
    'step_ref for immutable compiled Web actions; input_ref only for profiles that authorize it. '
    'Never put a scientific tool name in function.name or call it directly. '
    'Include decision.version as the string "1" and all fields required by the schema. '
    'For clarify and finish, still call agent_decision rather than returning free text. '
    'The harness alone validates and executes authorized scientific tools.'
)
_CALL_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_FINISH_REASONS = frozenset({"stop", "tool_calls", "length", "content_filter"})
_MAX_WIRE_BYTES = 131072
_INTENT_INSTRUCTION = (
    'The only callable function is ordinary_intent. Classify the whole current request '
    'using the supplied conversation history, without truncating or ignoring any part. '
    'Call ordinary_intent with exactly one {"intent": {...}} envelope matching the schema. '
    'Include intent.version as the string "1". This is only an intent proposal, '
    'not admission or permission to execute tools. Do not answer or execute the request.'
)
_DOCKING_COVERAGE_INSTRUCTION = (
    'For a docking_request or docking_refinement include one full-current-text request span '
    'using the supplied current source_id and exact range, plus one exact value span per '
    'explicitly named field in that current text. Offsets count Unicode code points, '
    'start-inclusive and end-exclusive; never use an empty span. Do not borrow history spans. '
    'A PDB ID or SMILES is not a receptor_ref or ligand_ref; those fields require explicit '
    'named references. Omit absent fields, never null or inferred defaults. Missing scientific '
    'inputs must not be invented. For docking_request, missing scientific inputs make unresolved true. '
    'For docking_refinement, unresolved concerns only ambiguity in the current refinement; '
    'missing inputs from the original request do not make the refinement unresolved. '
    'Only syntactic NAME=VALUE assignments in the CURRENT text are fields: receptor_ref=..., '
    'ligand_ref=..., center=..., size=..., exhaustiveness=..., num_modes=.... Natural-language '
    'PDB IDs and SMILES belong to the request, NOT these fields. If no such assignments appear, '
    'fields must be {} and source_spans must contain only the full-current-text request span. '
    'Never bind a field to the request span; each named assignment needs its own exact value '
    'span with role field. '
)
_DOCKING_INSTRUCTION = (
    'The only callable function is docking_preparation. Propose preparation of the whole '
    'current docking request or refinement using all supplied history, without truncation. '
    'Call docking_preparation with exactly one {"proposal": {...}} envelope matching the schema. '
    'Include proposal.version as the string "1". Copy only explicit fields with source spans; '
    'Do not infer missing inputs. This is not admission, consent or execution authority. '
    'Do not invent inputs, approve consent, execute tools or answer with scientific results. '
    + _DOCKING_COVERAGE_INSTRUCTION
)


class ProtocolProfile(Enum):
    DECISION_V1 = "decision_v1"
    ORDINARY_INTENT_V1 = "ordinary_intent_v1"
    REVIEWABLE_INTENT_V1 = "reviewable_intent_v1"
    DOCKING_PREPARATION_V1 = "docking_preparation_v1"


_INTENT_PROFILES = (ProtocolProfile.ORDINARY_INTENT_V1, ProtocolProfile.REVIEWABLE_INTENT_V1)


def _function_name(profile):
    if profile is ProtocolProfile.DECISION_V1:
        return _FUNCTION
    if profile in _INTENT_PROFILES:
        return "ordinary_intent"
    if profile is ProtocolProfile.DOCKING_PREPARATION_V1:
        return "docking_preparation"
    raise DecisionProtocolError("invalid_protocol_profile")


def _parse_protocol(raw, profile):
    if profile is ProtocolProfile.DECISION_V1:
        return parse_decision_json(raw)
    if profile in _INTENT_PROFILES:
        return parse_ordinary_intent_json(raw, offer_review=profile is ProtocolProfile.REVIEWABLE_INTENT_V1)
    if profile is ProtocolProfile.DOCKING_PREPARATION_V1:
        return parse_docking_preparation_json(raw)
    raise DecisionProtocolError("invalid_protocol_profile")


def _journal_metadata(raw, *, success=False, error_code=None):
    """Transport-local equivalent of model_call_metadata; never import the harness."""
    if type(raw) is not dict:
        raise DecisionProtocolError("invalid_intent_journal")
    clean = {"success": success, "usage": None}
    for name in ("request_id", "provider", "model", "mode", "finish_reason"):
        value = raw.get(name)
        if type(value) is str and len(value) <= 256:
            # Descriptors are configuration, not payloads. Do not retain URLs or
            # secret-like configuration even if legacy redaction leaves it intact.
            clean[name] = ("[REDACTED]" if "://" in value or contains_sensitive_text(value)
                           else redact_sensitive(value))
    for name in ("elapsed_ms", "request_attempts"):
        value = raw.get(name)
        if type(value) is int and 0 <= value <= 10**9:
            clean[name] = value
    usage = _usage(raw.get("usage"))
    if usage is not None:
        clean["usage"] = {key.removesuffix("_tokens"): value for key, value in usage.items()}
        clean["usage_unit"] = "tokens"
    if error_code is not None:
        if type(error_code) is not AgentErrorCode:
            raise DecisionProtocolError("invalid_intent_journal")
        clean["error_code"] = error_code.value
    return clean


class IntentJournal:
    """One bounded factual record, owned by the turn; not a store or callback.

    Request entry binds the real transport ID once. Only detached JSON copies
    leave this object, including during cancellation and before loop carry-in.
    """

    __slots__ = ("_record",)
    _ERROR = "invalid_intent_journal"
    _NEXT = {
        "created": frozenset({"validated", "failed"}),
        "validated": frozenset({"dispatch_started", "failed"}),
        "dispatch_started": frozenset({"response_received", "failed", "cancelled", "timeout"}),
        "response_received": frozenset({"parsed", "failed", "cancelled", "timeout"}),
    }

    def __init__(self, *, intent_id, trace_id, turn_id, model_generation, capability_generation):
        identifiers = dict(intent_id=intent_id, trace_id=trace_id, turn_id=turn_id,
                           model_generation=model_generation, capability_generation=capability_generation)
        for value in identifiers.values():
            if (type(value) is not str or not _CALL_ID.fullmatch(value)
                    or contains_sensitive_text(value)):
                raise DecisionProtocolError(self._ERROR)
        self._record = {
            **identifiers, "phase": "ordinary_intent", "protocol_name": "ordinary_intent",
            "protocol_version": "1", "request_id": None, "stage": "created",
            "stages": ["created"], "http_status": None, "parser_outcome": "not_started",
            "completion": "not_started", "model_call_metadata": {},
        }

    @property
    def request_id(self):
        return self._record["request_id"]

    def snapshot(self):
        return json.loads(json.dumps(self._record, ensure_ascii=True, allow_nan=False))

    def to_dict(self):
        return self.snapshot()

    def _replace(self, record):
        if len(json.dumps(record, ensure_ascii=True, allow_nan=False).encode("utf-8")) > 8192:
            raise DecisionProtocolError(self._ERROR)
        self._record = record

    def _bind(self, metadata):
        request_id = metadata.get("request_id")
        if (self.request_id is not None or self._record["stage"] != "created"
                or type(request_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", request_id)
                or metadata.get("request_attempts") != 0):
            raise DecisionProtocolError(self._ERROR)
        self._replace({**self._record, "request_id": request_id,
                       "model_call_metadata": _journal_metadata(metadata)})

    def transition(self, stage, *, metadata=None, http_status=None, error_code=None):
        if (type(stage) is not str or stage not in self._NEXT.get(self._record["stage"], ())
                or len(self._record["stages"]) >= 8 or self.request_id is None
                or (http_status is not None and (type(http_status) is not int or not 100 <= http_status <= 599))
                or (error_code is not None and type(error_code) is not AgentErrorCode)):
            raise DecisionProtocolError(self._ERROR)
        record = {**self._record, "stage": stage, "stages": [*self._record["stages"], stage]}
        if metadata is not None:
            if type(metadata) is not dict or metadata.get("request_id") != self.request_id:
                raise DecisionProtocolError(self._ERROR)
            record["model_call_metadata"] = _journal_metadata(
                metadata, success=stage == "parsed", error_code=error_code,
            )
        if http_status is not None:
            record["http_status"] = http_status
        if stage == "dispatch_started":
            record["completion"] = "unknown"
        elif stage == "parsed":
            record.update(parser_outcome="parsed", completion="received")
        elif stage in {"cancelled", "timeout"}:
            record.update(parser_outcome="interrupted", completion="unknown")
        elif stage == "failed" and error_code is AgentErrorCode.INVALID_OUTPUT:
            record["parser_outcome"] = "rejected"
        self._replace(record)


class ReviewableIntentJournal(IntentJournal):
    """Only the web turn owner can opt a first intent read into the extended schema."""
    __slots__ = ()


class DockingPreparationJournal(IntentJournal):
    """C proposal facts, not durable root accounting or consent authority."""

    __slots__ = ()
    _ERROR = "invalid_docking_preparation_journal"

    def __init__(self, *, proposal_id, trace_id, turn_id, query_digest, refinement_revision,
                 model_generation, capability_generation):
        identifiers = dict(proposal_id=proposal_id, trace_id=trace_id, turn_id=turn_id,
                           model_generation=model_generation, capability_generation=capability_generation)
        if any(type(value) is not str or not _CALL_ID.fullmatch(value)
               or contains_sensitive_text(value) for value in identifiers.values()):
            raise DecisionProtocolError(self._ERROR)
        if (type(query_digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", query_digest)
                or type(refinement_revision) is not int or not 0 <= refinement_revision <= 3):
            raise DecisionProtocolError(self._ERROR)
        self._record = {
            **identifiers, "query_digest": query_digest, "refinement_revision": refinement_revision,
            "phase": "docking_preparation", "protocol_name": "docking_preparation",
            "protocol_version": "1", "request_id": None, "stage": "created",
            "stages": ["created"], "http_status": None, "parser_outcome": "not_started",
            "completion": "not_started", "model_call_metadata": {},
        }

    def _bind(self, metadata):
        if (type(metadata) is not dict or type(metadata.get("request_attempts")) is not int
                or metadata["request_attempts"] != 0):
            raise DecisionProtocolError(self._ERROR)
        super()._bind(metadata)

    def transition(self, stage, *, metadata=None, http_status=None, error_code=None):
        if self.request_id is not None:
            return super().transition(stage, metadata=metadata, http_status=http_status, error_code=error_code)
        # C alone may fail before request-ID binding. No validated/dispatch stage
        # is manufactured, and a terminal null-ID record cannot be rebound.
        if (type(stage) is not str or stage != "failed" or self._record["stage"] != "created"
                or len(self._record["stages"]) >= 8 or http_status is not None
                or type(metadata) is not dict or metadata.get("request_id") is not None
                or type(metadata.get("request_attempts")) is not int or metadata["request_attempts"] != 0
                or (error_code is not None and type(error_code) is not AgentErrorCode)):
            raise DecisionProtocolError(self._ERROR)
        self._replace({**self._record, "stage": "failed", "stages": [*self._record["stages"], "failed"],
                       "model_call_metadata": _journal_metadata(metadata, error_code=error_code)})


@dataclass(frozen=True)
class DecisionResponse:
    decision: AgentDecision | None
    error: AgentExecutionError | None
    tool_call_id: str | None
    metadata: dict[str, Any]

    @property
    def success(self) -> bool:
        return self.decision is not None and self.error is None


MODEL_HTTP_FAILURES = {
    401: 'model_authentication_failed',
    402: 'model_payment_required',
    503: 'model_service_unavailable',
}


def model_failure_reason(error):
    """A bounded public failure code for an unsuccessful model proposal."""
    if error is None:
        return 'model_decision_unavailable'
    details = error.details or {}
    if error.code == AgentErrorCode.INVALID_OUTPUT:
        return 'invalid_decision_schema'
    if details.get('reason') == 'decision_input_budget_exceeded':
        return 'decision_input_budget_exceeded'
    if details.get('reason') == 'decision_timeout':
        return 'task_deadline_exceeded'
    if details.get('reason') == 'decision_http_error':
        status = details.get('http_status')
        if type(status) is int:
            return MODEL_HTTP_FAILURES.get(status, 'model_decision_unavailable')
    return 'model_decision_unavailable'


@dataclass(frozen=True)
class IntentResponse:
    intent: OrdinaryIntent | None
    error: AgentExecutionError | None
    tool_call_id: str | None
    metadata: dict[str, Any]

    @property
    def success(self) -> bool:
        return self.intent is not None and self.error is None


@dataclass(frozen=True)
class DockingPreparationResponse:
    proposal: DockingPreparationProposal | None
    error: AgentExecutionError | None
    tool_call_id: str | None
    metadata: dict[str, Any]

    @property
    def success(self) -> bool:
        return self.proposal is not None and self.error is None


def _function_call(call, profile=ProtocolProfile.DECISION_V1):
    if not isinstance(call, dict) or call.get("type") != "function":
        raise DecisionProtocolError("invalid_function_call")
    call_id = call.get("id")
    function = call.get("function")
    if profile is ProtocolProfile.DOCKING_PREPARATION_V1 and (
        type(call) is not dict or set(call) not in (
            {"id", "type", "function"}, {"id", "type", "function", "index"})
        # Some compatible providers retain the single tool call's index in a
        # non-streamed response. It is metadata, never another call or authority.
        or "index" in call and (type(call["index"]) is not int or call["index"] != 0)
        or type(function) is not dict or set(function) != {"name", "arguments"}
        or type(function["arguments"]) is not str
    ):
        raise DecisionProtocolError("invalid_function_call")
    if (
        type(call_id) is not str or not _CALL_ID.fullmatch(call_id)
        or not isinstance(function, dict) or function.get("name") != _function_name(profile)
    ):
        raise DecisionProtocolError("invalid_function_call")
    return call_id, _parse_protocol(function.get("arguments"), profile)


def _snapshot_messages(messages, profile=ProtocolProfile.DECISION_V1):
    _function_name(profile)
    if type(messages) is not list or not 1 <= len(messages) <= 64:
        raise DecisionProtocolError("invalid_decision_messages")
    pending = None
    seen_calls = set()
    for message in messages:
        if type(message) is not dict or len(message) > 3:
            raise DecisionProtocolError("invalid_decision_messages")
        role, content = message.get("role"), message.get("content")
        if (profile in _INTENT_PROFILES or profile is ProtocolProfile.DOCKING_PREPARATION_V1) and (
            set(message) != {"role", "content"} or type(role) is not str
            or role not in {"system", "user", "assistant"} or type(content) is not str
        ):
            raise DecisionProtocolError("invalid_intent_messages" if profile in _INTENT_PROFILES
                                        else "invalid_docking_preparation_messages")
        if type(role) is not str or role not in {"system", "user", "assistant", "tool"}:
            raise DecisionProtocolError("invalid_decision_messages")
        allowed = {"role", "content"}
        if role == "assistant":
            allowed.add("tool_calls")
        if role == "tool":
            allowed.add("tool_call_id")
        if set(message) - allowed or (content is not None and type(content) is not str):
            raise DecisionProtocolError("invalid_decision_messages")
        if type(content) is str and len(content) > _MAX_WIRE_BYTES:
            raise DecisionProtocolError("invalid_decision_messages")
        calls = message.get("tool_calls")
        if role == "tool":
            if pending is None or message.get("tool_call_id") != pending or type(content) is not str:
                raise DecisionProtocolError("unmatched_tool_message")
            pending = None
            continue
        if pending is not None:
            raise DecisionProtocolError("missing_tool_observation")
        if calls is not None:
            if type(calls) is not list or len(calls) != 1 or (content or "").strip():
                raise DecisionProtocolError("invalid_function_call")
            call = calls[0]
            if (type(call) is not dict or len(call) != 3
                    or set(call) != {"id", "type", "function"}):
                raise DecisionProtocolError("invalid_function_call")
            function = call["function"]
            if (type(function) is not dict or len(function) != 2
                    or set(function) != {"name", "arguments"}
                    or type(function["arguments"]) is not str
                    or len(function["arguments"]) > _MAX_WIRE_BYTES):
                raise DecisionProtocolError("invalid_function_call")
            pending, _ = _function_call(calls[0])
            if pending in seen_calls:
                raise DecisionProtocolError("duplicate_call_id")
            seen_calls.add(pending)
        elif type(content) is not str:
            raise DecisionProtocolError("invalid_decision_messages")
    if pending is not None:
        raise DecisionProtocolError("missing_tool_observation")
    # History is now a shallow, closed shape with bounded strings. Stream its
    # snapshot so aggregate messages cannot allocate beyond the byte budget.
    try:
        parts = []
        size = 0
        encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False)
        for part in encoder.iterencode(messages):
            size += len(part.encode("utf-8"))
            if size > _MAX_WIRE_BYTES:
                raise DecisionProtocolError("invalid_decision_messages")
            parts.append(part)
        copied = decode_protocol_json("".join(parts), max_bytes=_MAX_WIRE_BYTES)
    except (TypeError, ValueError, RecursionError):
        raise DecisionProtocolError("invalid_decision_messages") from None
    return copied, seen_calls


def _validate_options(mode, max_tokens, timeout_seconds, temperature=0.0):
    if (
        type(mode) is not str or mode not in {"native", "json"}
        or type(max_tokens) is not int or not 1 <= max_tokens <= 8192
        or type(timeout_seconds) not in {int, float}
        or not 0 < timeout_seconds <= 60
        or type(temperature) not in {int, float} or not 0 <= temperature <= 2
    ):
        raise DecisionProtocolError("invalid_decision_options")


def _payload(model, messages, mode, max_tokens, profile=ProtocolProfile.DECISION_V1, *, temperature=0.0):
    function = _function_name(profile)
    payload = model._payload("", temperature, max_tokens, stream=False)
    payload["messages"] = messages
    if profile is ProtocolProfile.DECISION_V1:
        schema = decision_json_schema()
        instruction = _NATIVE_INSTRUCTION
        description = ("Submit one decision envelope to the harness. Scientific tool names "
                       "belong in decision.tool_name, never in function.name.")
        json_instruction = "Return one JSON decision envelope matching this schema, without markdown: "
    elif profile in _INTENT_PROFILES:
        schema = ordinary_intent_json_schema(offer_review=profile is ProtocolProfile.REVIEWABLE_INTENT_V1)
        instruction = _INTENT_INSTRUCTION
        description = "Submit one ordinary intent proposal, not execution authority."
        json_instruction = ("Return one JSON intent envelope classifying the whole request and supplied history; "
                            "this is a proposal, not execution authority. Match this schema, without markdown: ")
    elif profile is ProtocolProfile.DOCKING_PREPARATION_V1:
        schema = docking_preparation_json_schema()
        instruction = _DOCKING_INSTRUCTION
        description = "Submit one docking preparation proposal, not consent or execution authority."
        json_instruction = (
            "Return one JSON docking preparation proposal for the whole request and supplied history. "
            "Copy explicit fields with source spans, leave missing inputs unresolved; do not invent inputs. "
            + _DOCKING_COVERAGE_INSTRUCTION +
            "This is not admission, consent or execution authority. Match this schema, without markdown: ")
    else:
        raise DecisionProtocolError("invalid_protocol_profile")
    if mode == "native":
        payload["messages"] = [{"role": "system", "content": instruction}, *messages]
        payload.update(
            tools=[{"type": "function", "function": {
                "name": function,
                "description": description,
                "parameters": schema,
            }}],
            tool_choice={"type": "function", "function": {"name": function}},
            parallel_tool_calls=False,
        )
    else:
        field = {
            ProtocolProfile.DECISION_V1: "decision",
            ProtocolProfile.ORDINARY_INTENT_V1: "intent",
            ProtocolProfile.REVIEWABLE_INTENT_V1: "intent",
            ProtocolProfile.DOCKING_PREPARATION_V1: "proposal",
        }[profile]
        if getattr(model, "provider", None) == "ollama":
            json_instruction = (
                f'Return exactly one JSON object with the required top-level key "{field}"; '
                'do not return markdown, prose, or duplicate keys. '
                f'{field}.version must be the string "1". Use only fields allowed by the schema, '
                'and omit no required field. Follow the selected action or proposal kind exactly. '
                'If required scientific input is missing, represent that state in the schema; '
                'never invent values. Schema: '
            )
            response_format = {
                "type": "json_schema",
                "json_schema": {
                    "name": _function_name(profile),
                    "strict": True,
                    "schema": schema,
                },
            }
            # Detach and bound the provider-facing schema so future schema
            # changes cannot smuggle non-JSON values or an oversized payload.
            try:
                response_format = json.loads(json.dumps(
                    response_format, ensure_ascii=False, allow_nan=False,
                ))
                if len(json.dumps(response_format, ensure_ascii=False,
                                  allow_nan=False).encode("utf-8")) > _MAX_WIRE_BYTES:
                    raise DecisionProtocolError("decision_too_large")
            except (TypeError, ValueError, RecursionError):
                raise DecisionProtocolError("invalid_decision_schema") from None
        else:
            response_format = {"type": "json_object"}
        payload["messages"] = [{
            "role": "system",
            "content": json_instruction + json.dumps(schema, ensure_ascii=False),
        }, *messages]
        payload["response_format"] = response_format
    return payload


_HISTORY_OMITTED = ('\nSome complete earlier conversation pairs were omitted for the input character budget. '
                    'Do not infer omitted content, scientific values, or task completion.')


def _budget_messages(messages, budget):
    """Bound the final protocol input; only frozen ordinary history is optional.

    This is a character limit, not a tokenizer estimate. Count message content
    and native function arguments (which contain the JSON decision in that
    protocol). Never slice a question, observation, proof, or protocol repair.
    The durable Pi transcript and requirements remain complete and unchanged.
    """
    if (type(budget) is not dict or set(budget) != {'max_chars', 'history_max_chars', 'history'}
            or any(type(budget[key]) is not int or budget[key] < 0
                   for key in ('max_chars', 'history_max_chars'))):
        raise DecisionProtocolError('invalid_decision_input_budget')
    pairs = budget['history']
    if type(pairs) is not list or len(pairs) > 20:
        raise DecisionProtocolError('invalid_decision_input_budget')
    optional = []
    costs = []
    for pair in pairs:
        if (type(pair) is not dict or set(pair) != {'user', 'assistant'}
                or any(type(value) is not str for value in pair.values())):
            raise DecisionProtocolError('invalid_decision_input_budget')
        costs.append(len(pair['user']) + len(pair['assistant']))
        optional.extend({'role': role, 'content': pair[role]} for role in ('user', 'assistant'))
    start = 0
    while start < len(messages) and messages[start]['role'] == 'system':
        start += 1
    if messages[start:start + len(optional)] != optional:
        # Only an exact trusted prefix is eligible, never an inferred tool pair.
        raise DecisionProtocolError('invalid_decision_input_budget')
    count = lambda message: len(message.get('content') or '') + sum(
        len(call['function']['arguments']) for call in message.get('tool_calls', []))
    total = sum(map(count, messages))
    history_size = sum(costs)
    dropped = 0
    while dropped < len(costs) and (
            history_size > budget['history_max_chars'] or total > budget['max_chars']):
        if not dropped:
            total += len(_HISTORY_OMITTED)
        total -= costs[dropped]
        history_size -= costs[dropped]
        dropped += 1
    if total > budget['max_chars']:
        logger.warning('Decision input budget exceeded: total_chars=%d limit=%d system_chars=%d tool_chars=%d',
                       total, budget['max_chars'], sum(count(m) for m in messages if m['role'] == 'system'),
                       sum(count(m) for m in messages if m['role'] == 'tool'))
        raise DecisionProtocolError('decision_input_budget_exceeded')
    selected = [dict(message) for message in messages[:start]] + messages[start + dropped * 2:]
    if dropped:
        # The protocol always supplies a leading system message; count this
        # fixed omission notice before accepting the selected input.
        selected[0]['content'] += _HISTORY_OMITTED
    return selected


def _usage(value):
    if not isinstance(value, dict):
        return None
    known = {
        key: value[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        if type(value.get(key)) is int and 0 <= value[key] <= 10**9
    }
    return known or None


def _parse_response(body, mode, previous_calls, metadata, profile=ProtocolProfile.DECISION_V1):
    _function_name(profile)
    if not isinstance(body, dict):
        raise DecisionProtocolError("invalid_decision_response")
    if body.get("error") is not None:
        raise DecisionProtocolError("ambiguous_decision_response")
    choices = body.get("choices")
    if type(choices) is not list or len(choices) != 1 or not isinstance(choices[0], dict):
        raise DecisionProtocolError("invalid_decision_choices")
    choice = choices[0]
    reason = choice.get("finish_reason")
    metadata["finish_reason"] = reason if type(reason) is str and reason in _FINISH_REASONS else "unknown"
    metadata["usage"] = _usage(body.get("usage"))
    if reason != ("tool_calls" if mode == "native" else "stop"):
        raise DecisionProtocolError("incomplete_decision_response")
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise DecisionProtocolError("invalid_decision_message")
    refusal = message.get("refusal")
    if refusal is not None and type(refusal) is not str:
        raise DecisionProtocolError("invalid_decision_refusal")
    if refusal:
        raise DecisionProtocolError("decision_refused")
    if message.get("function_call") is not None:
        raise DecisionProtocolError("ambiguous_decision_response")
    if mode == "native":
        calls, content = message.get("tool_calls"), message.get("content")
        # Public shape only: never retain provider text, names, IDs or arguments.
        first = calls[0] if type(calls) is list and calls and type(calls[0]) is dict else {}
        function = first.get('function')
        metadata['native_response_shape'] = {
            'call_count': min(len(calls), 65) if type(calls) is list else -1,
            'content_present': content is not None and (type(content) is not str or bool(content.strip())),
            'function_name_valid': type(function) is dict and function.get('name') == _function_name(profile),
            'call_id_valid': type(first.get('id')) is str and bool(_CALL_ID.fullmatch(first['id'])),
        }
        if (
            type(calls) is not list or len(calls) != 1
            or (content is not None and (type(content) is not str or content.strip()))
        ):
            raise DecisionProtocolError("ambiguous_decision_response")
        call_id, decision = _function_call(calls[0], profile)
        if call_id in previous_calls:
            raise DecisionProtocolError("duplicate_call_id")
        return decision, call_id
    if message.get("tool_calls") is not None:
        raise DecisionProtocolError("ambiguous_decision_response")
    return _parse_protocol(message.get("content"), profile), None


async def _drain_docking_task(task):
    """Join an owned task without forwarding repeated caller cancellations."""
    interrupted = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            interrupted = True
    return interrupted


async def _join_docking_close(task):
    interrupted = await _drain_docking_task(task)
    if interrupted:
        if not task.cancelled():
            task.exception()  # Retrieve cleanup failure without replacing cancellation.
        raise asyncio.CancelledError
    task.result()


async def _close_docking_resource(close):
    await _join_docking_close(asyncio.create_task(close()))


class _DockingClosingStream(httpx.AsyncByteStream):
    """Protect HTTPX's implicit end-of-body close as well as explicit close."""

    def __init__(self, stream):
        self._stream = stream
        self._close_task = None

    def __aiter__(self):
        return self._stream.__aiter__()

    async def aclose(self):
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._stream.aclose())
        # Retain the actual result even if HTTPX already set response.is_closed,
        # or a later user hook caught a close exception. Never retry a failed close.
        await _join_docking_close(self._close_task)


@dataclass
class _DockingResponseOwner:
    request: httpx.Request | None = None
    stream: _DockingClosingStream | None = None


_DOCKING_RESPONSE_OWNER = ContextVar("docking_response_owner", default=None)


async def docking_preparation_response_guard(response: httpx.Response) -> None:
    """Install FIRST at client construction for borrowed C requests.

    Later hooks must not reorder/remove this hook, replace its protected stream,
    or detach cleanup. No client/hooks are mutated during a request. Other
    profiles and foreign requests (even in an inherited C context) are untouched.
    """
    owner = _DOCKING_RESPONSE_OWNER.get()
    if owner is None or response.request is not owner.request:
        return
    # No suspension before installation: HTTPX may close inside send when the
    # next response hook or redirect processing raises, before send returns.
    if owner.stream is None and not response.is_closed:
        owner.stream = _DockingClosingStream(response.stream)
        response.stream = owner.stream


@asynccontextmanager
async def _docking_stream(client, url, headers, payload, timeout_seconds, dispatch):
    # This is the actual request sent below, not a disposable encoding probe.
    request = client.build_request(
        "POST", url, headers={**headers, "Accept-Encoding": "identity"},
        json=payload, timeout=timeout_seconds,
    )
    _DOCKING_RESPONSE_OWNER.get().request = request
    dispatch()
    response = await client.send(request, stream=True, follow_redirects=False)
    try:
        yield response
    finally:
        # A pre-buffered/fully closed response needs no new scheduling point.
        # For a live body, the wrapper also covers aiter_bytes' internal aclose.
        await response.aclose()


async def _await_docking_post(operation, deadline):
    child = asyncio.create_task(operation)
    try:
        done, _ = await asyncio.wait(
            {child}, timeout=max(0.0, deadline - time.perf_counter()),
        )
        if not done or time.perf_counter() >= deadline:
            raise asyncio.TimeoutError
        return child.result()
    except BaseException:
        # Latch the interruption before draining. A cancellation-resistant late
        # value cannot become success; repeated cancellation never detaches owner.
        if not child.done():
            child.cancel()
        interrupted = await _drain_docking_task(child)
        if not child.cancelled():
            child.exception()
        if interrupted:
            raise asyncio.CancelledError
        raise


async def _read_post(client, url, headers, payload, timeout_seconds, journal=None, *, _dispatch=None):
    stream = client.stream(
        "POST", url,
        headers={**headers, "Accept-Encoding": "identity"}, json=payload,
        timeout=timeout_seconds, follow_redirects=False,
    ) if _dispatch is None else _docking_stream(
        client, url, headers, payload, timeout_seconds, _dispatch,
    )
    async with stream as response:
        if journal is not None:
            journal.transition("response_received", http_status=response.status_code)
        if response.status_code != 200:
            return response.status_code, b""
        # HTTPX decompresses before chunking aiter_bytes. Reject compression
        # before consuming the stream so the decoded byte limit cannot be bypassed.
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise DecisionProtocolError("unsupported_decision_encoding")
        parts = []
        size = 0
        async for part in response.aiter_bytes(chunk_size=8192):
            size += len(part)
            if size > _MAX_WIRE_BYTES:
                raise DecisionProtocolError("decision_response_too_large")
            parts.append(part)
        return response.status_code, b"".join(parts)


async def _post(client, url, headers, payload, timeout_seconds, journal=None, *, _dispatch=None):
    with private_decision_request():
        if _dispatch is not None:
            owned = client is None
            owner = _DockingResponseOwner()
            token = _DOCKING_RESPONSE_OWNER.set(owner)
            try:
                if owned:
                    client = create_pinned_async_client(
                        timeout_seconds,
                        event_hooks={"response": [docking_preparation_response_guard]},
                        httpx_module=httpx,
                    )
                return await _read_post(
                    client, url, headers, payload, timeout_seconds, journal, _dispatch=_dispatch,
                )
            finally:
                try:
                    try:
                        if owner.stream is not None:
                            await owner.stream.aclose()
                    finally:
                        if owned and client is not None:
                            await _close_docking_resource(client.aclose)
                finally:
                    _DOCKING_RESPONSE_OWNER.reset(token)
        if client is not None:
            return await _read_post(client, url, headers, payload, timeout_seconds, journal)
        async with create_pinned_async_client(timeout_seconds, httpx_module=httpx) as owned:
            return await _read_post(owned, url, headers, payload, timeout_seconds, journal)


async def request_decision(model, messages, *, mode="native", max_tokens=1500, timeout_seconds=60.0,
                           temperature=0.0, input_budget=None):
    return await _request_protocol(model, messages, mode=mode, max_tokens=max_tokens,
        timeout_seconds=timeout_seconds, profile=ProtocolProfile.DECISION_V1,
        temperature=temperature, input_budget=input_budget)


async def request_ordinary_intent(model, messages, *, mode="native", max_tokens=256,
                                  timeout_seconds=30.0, _journal=None, input_budget=None):
    profile = (ProtocolProfile.REVIEWABLE_INTENT_V1 if type(_journal) is ReviewableIntentJournal
               else ProtocolProfile.ORDINARY_INTENT_V1)
    return await _request_protocol(model, messages, mode=mode, max_tokens=max_tokens,
        timeout_seconds=timeout_seconds, profile=profile, journal=_journal,
        input_budget=input_budget)


async def request_docking_preparation(model, messages, *, mode="native", max_tokens=256,
                                      timeout_seconds=30.0, _journal=None):
    return await _request_protocol(model, messages, mode=mode, max_tokens=max_tokens,
        timeout_seconds=timeout_seconds, profile=ProtocolProfile.DOCKING_PREPARATION_V1, journal=_journal)


async def _request_protocol(model, messages, *, mode, max_tokens, timeout_seconds, profile, journal=None,
                            temperature=0.0, input_budget=None):
    started = time.perf_counter()
    docking = profile is ProtocolProfile.DOCKING_PREPARATION_V1
    metadata = {
        "request_id": None if docking else uuid4().hex, "provider": model.provider_name, "model": model.model_name,
        "mode": mode if type(mode) is str and mode in {"native", "json"} else "invalid",
        "request_attempts": 0, "finish_reason": None, "usage": None,
    }
    if profile is ProtocolProfile.DOCKING_PREPARATION_V1:
        response_type, error_message = DockingPreparationResponse, "Model docking preparation unavailable"
    elif profile in _INTENT_PROFILES:
        response_type, error_message = IntentResponse, "Model intent unavailable"
    else:
        # Unknown profiles still fail _function_name below, never dispatch.
        response_type, error_message = DecisionResponse, "Model decision unavailable"
    bound_journal = None

    def record(stage, *, error_code=None):
        metadata["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        if bound_journal is not None:
            bound_journal.transition(stage, metadata=metadata, error_code=error_code)

    def failure(code, reason, *, http_status=None, schema_issues=None, stage="failed"):
        record(stage, error_code=code)
        details = {"reason": reason}
        if http_status is not None:
            details["http_status"] = http_status
        if schema_issues:
            details["schema_issues"] = schema_issues
        diagnostic = {
            "code": code.value,
            "reason": reason,
            "mode": metadata.get("mode"),
            "http_status": http_status,
            "finish_reason": metadata.get("finish_reason"),
        }
        shape = metadata.get("native_response_shape")
        if isinstance(shape, dict):
            diagnostic["native_response_shape"] = {
                key: shape[key] for key in (
                    "call_count", "content_present", "function_name_valid", "call_id_valid",
                ) if key in shape
            }
        logger.warning("Agent decision transport failed: %s", json.dumps(
            diagnostic, ensure_ascii=True, sort_keys=True,
        ))
        return response_type(None, AgentExecutionError(
            code, error_message, details,
        ), None, dict(metadata))

    try:
        _function_name(profile)
        if journal is not None:
            if docking:
                if (type(journal) is not DockingPreparationJournal or journal.request_id is not None
                        or journal.snapshot()["stage"] != "created"):
                    raise DecisionProtocolError("invalid_docking_preparation_journal")
            else:
                expected = (ReviewableIntentJournal if profile is ProtocolProfile.REVIEWABLE_INTENT_V1
                            else IntentJournal)
                if type(journal) is not expected or profile not in _INTENT_PROFILES:
                    raise DecisionProtocolError("invalid_intent_journal")
                journal._bind(metadata)  # Preserve ordinary bind-before-validation.
            bound_journal = journal
    except DecisionProtocolError as exc:
        return failure(AgentErrorCode.INTERNAL_ERROR, exc.code)
    try:
        _validate_options(mode, max_tokens, timeout_seconds, temperature)
        history, previous_calls = _snapshot_messages(messages, profile)
    except DecisionProtocolError as exc:
        return failure(AgentErrorCode.INVALID_INPUT, exc.code)
    if not model.api_key or not model.model_name or not model.base_url:
        return failure(AgentErrorCode.MODEL_UNAVAILABLE, "decision_model_not_configured")
    try:
        model._validate_request_endpoint()
    except (ValueError, TypeError):
        return failure(AgentErrorCode.MODEL_UNAVAILABLE, "decision_endpoint_rejected")
    if docking:
        # C records no request ID or validated stage until *all* synchronous
        # construction succeeds. Never erase an early-bound ID after failure.
        try:
            payload = _payload(model, history, mode, max_tokens, profile)
            client, url, headers = model.client, model.base_url, model._headers()
        except Exception:
            return failure(AgentErrorCode.INTERNAL_ERROR, "docking_preparation_build_failed")
        if client is not None:
            try:
                hooks = client.event_hooks.get("response", ())
                opted_in = bool(hooks) and hooks[0] is docking_preparation_response_guard
            except Exception:
                opted_in = False
            if not opted_in:
                return failure(AgentErrorCode.INTERNAL_ERROR, "docking_preparation_client_not_opted_in")
    else:
        record("validated")
        payload = _payload(model, history, mode, max_tokens, profile, temperature=temperature)
        if input_budget is not None:
            try:
                payload['messages'] = _budget_messages(payload['messages'], input_budget)
            except DecisionProtocolError as exc:
                return failure(AgentErrorCode.INVALID_INPUT, exc.code)
        # Capture configuration before the first await; retain legacy ordering.
        client, url, headers = model.client, model.base_url, model._headers()
        metadata["request_attempts"] = 1
        record("dispatch_started")
    deadline = time.perf_counter() + timeout_seconds if docking else None

    def docking_dispatch():
        # Called synchronously only after HTTPX has encoded the actual Request.
        # An expired pre-dispatch budget never acquires an ID or spends an attempt.
        if time.perf_counter() >= deadline:
            raise asyncio.TimeoutError
        metadata["request_id"] = uuid4().hex
        if bound_journal is not None:
            bound_journal._bind(metadata)
        record("validated")
        metadata["request_attempts"] = 1
        record("dispatch_started")

    try:
        if docking:
            status, raw_body = await _await_docking_post(
                _post(client, url, headers, payload, timeout_seconds, bound_journal,
                      _dispatch=docking_dispatch), deadline,
            )
        else:
            status, raw_body = await asyncio.wait_for(
                _post(client, url, headers, payload, timeout_seconds, bound_journal), timeout=timeout_seconds,
            )
    except asyncio.CancelledError:
        record("failed" if docking and metadata["request_attempts"] == 0 else "cancelled",
               error_code=AgentErrorCode.CANCELLED)
        raise
    except DecisionProtocolError as exc:
        return failure(AgentErrorCode.INVALID_OUTPUT, exc.code)
    except (asyncio.TimeoutError, httpx.TimeoutException):
        return failure(AgentErrorCode.PROVIDER_ERROR, "decision_timeout",
                       stage="failed" if docking and metadata["request_attempts"] == 0 else "timeout")
    except Exception:
        if docking and metadata["request_attempts"] == 0:
            return failure(AgentErrorCode.INTERNAL_ERROR, "docking_preparation_build_failed")
        return failure(AgentErrorCode.PROVIDER_ERROR, "decision_provider_unavailable")
    if status != 200:
        return failure(AgentErrorCode.PROVIDER_ERROR, "decision_http_error",
                       http_status=status)
    try:
        body = decode_protocol_json(raw_body.decode("utf-8"), max_bytes=_MAX_WIRE_BYTES)
        decision, call_id = _parse_response(body, mode, previous_calls, metadata, profile)
    except DecisionProtocolError as exc:
        return failure(AgentErrorCode.INVALID_OUTPUT, exc.code, schema_issues=exc.schema_issues)
    except (UnicodeError, ValueError, TypeError, RecursionError):
        return failure(AgentErrorCode.INVALID_OUTPUT, "invalid_decision_response")
    if docking and time.perf_counter() >= deadline:
        return failure(AgentErrorCode.PROVIDER_ERROR, "decision_timeout", stage="timeout")
    record("parsed")
    return response_type(decision, None, call_id, dict(metadata))
