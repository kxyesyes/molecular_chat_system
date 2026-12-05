"""Actual Pi/Web execution with scripted decisions, never live model evidence.

Only the model boundary and socket transport are fixtures. Requirements, registry,
references, SQLite, Pi child, tool execution and completion publication are real.
Scientific history is server-owned and never copied into plain model history.
"""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.agent.contracts.decision import FinishDecision, ToolDecision
from src.agent.decision_transport import DecisionResponse
from src.agent.tooling.factory import build_tool_registry
from src.web.chat_handler import ChatHandler
from src.web.decision_runtime import WebDecisionRuntime, _Sender, _Turn
from src.web.model_lifecycle import ModelRequestGate
from src.web.scientific_references import ScientificReferenceService


_HANDLERS = []


def scripted_structure_reply(messages):
    """Model decisions for the single-input recovery scenarios in these fixtures."""
    if 'structure_reply' not in (messages[-1].get('content') or ''):
        return None
    payload = json.loads(messages[-1]['content'])
    replies = {
        '更正为 CCO，请继续': 'CCO',
        '更正为 SMILES: CCO，请继续计算分子量和 LogP。': 'CCO',
        '更正为 C1CC1，请继续原来的计算。': 'C1CC1',
        '更正为 CC(=O)Oc1ccccc1C(=O)O，请继续。': 'CC(=O)Oc1ccccc1C(=O)O',
    }
    replacement = replies.get(payload['structure_reply'])
    decision = (dict(intent='supply', position=1, smiles_ref=replacement)
                if replacement and payload.get('invalid_position') == 1 else dict(intent='other'))
    return FinishDecision(version='1', action='finish', response_kind='chat',
                          text=json.dumps(decision), evidence_ids=[])


class PlannedWebModel:
    """Propose each immutable compiled step once; Pi still owns the loop."""
    accepts_repeat = False
    def __init__(self):
        self.messages = []
        self.errors = []

    async def generate(self, *args, **kwargs):
        pytest.fail('scientific presentation must not invoke model prose generation')

    async def decide(self, messages, **kwargs):
        structure = scripted_structure_reply(messages)
        if structure is not None:
            return DecisionResponse(structure, None, 'structure-reply-fixture', {})
        if 'offered_count' in (messages[-1].get('content') or ''):
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text='repeat' if self.accepts_repeat else 'other', evidence_ids=[]), None, 'repeat-review',
                {'model': 'offline-business-protocol', 'request_attempts': 1})
        self.messages.append(deepcopy(messages))
        try:
            prompt = messages[0]['content']
            if prompt.startswith('Resolve a reference to a previously displayed result.'):
                # This fixture scripts compiled obligations. A structured read it did not
                # select is an abstention, rather than a malformed scientific protocol.
                decision = FinishDecision(version='1', action='finish', response_kind='chat',
                                          text='{}', evidence_ids=[])
                return DecisionResponse(decision, None, 'read-' + str(len(self.messages)), {})
            marker = '. Immutable result requirements (not a tool sequence): '
            requirements, _ = json.JSONDecoder().raw_decode(prompt.split(marker, 1)[1])
            assert requirements['profile'] == 'medchat-web-v1'
            seen, ids = set(), []
            for message in messages:
                for call in message.get('tool_calls', []):
                    decision = json.loads(call['function']['arguments'])['decision']
                    if decision['action'] == 'tool':
                        seen.add(decision['arguments']['step_ref'])
                if message.get('role') == 'tool':
                    observation = json.loads(message['content'])
                    identity = observation.get('quality', {}).get('evidence_id')
                    if identity and identity not in ids:
                        ids.append(identity)
            step = next((step for step in requirements['steps'] if step['name'] not in seen), None)
            if step is not None:
                decision = ToolDecision(version='1', action='tool', tool_name=step['tool_name'],
                    arguments={'step_ref': step['name']}, purpose='attempt compiled business obligation')
            else:
                decision = FinishDecision(version='1', action='finish',
                    response_kind='scientific' if requirements['steps'] else 'chat',
                    text='Scripted protocol-only response; not scientific claims.', evidence_ids=ids)
            return DecisionResponse(decision, None, 'web-call-' + str(len(self.messages)),
                {'model': 'offline-business-protocol', 'request_attempts': 1})
        except Exception as exc:
            self.errors.append(exc)
            raise


class AskForOperation(PlannedWebModel):
    question = '请说明想用这个结构做什么计算？'

    def __init__(self, *operation_decisions):
        super().__init__()
        self.selections = []
        self.operation_decisions = iter(operation_decisions)
        self.operation_replies = []

    async def decide(self, messages, **kwargs):
        from src.agent.contracts.decision import ClarifyDecision
        if 'operation_reply' in (messages[-1].get('content') or ''):
            self.operation_replies.append(json.loads(messages[-1]['content']))
            reply = FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(next(self.operation_decisions)), evidence_ids=[])
            return DecisionResponse(reply, None, 'bind-operation', {})
        if 'catalog' in (messages[-1].get('content') or ''):
            payload = json.loads(messages[-1]['content'])
            self.selections.append(payload)
            clarify = ClarifyDecision(version='1', action='clarify', question=self.question,
                                      missing_fields=['operation'])
            return DecisionResponse(clarify, None, 'clarify-operation', {})
        return await super().decide(messages, **kwargs)


class WebSocket:
    def __init__(self, session=None):
        self.scope = {'agent_session_id': session} if session is not None else {}
        self.messages = []
        self.closed = []

    async def send_text(self, text):
        self.messages.append(json.loads(text))

    async def close(self, **kwargs):
        self.closed.append(kwargs)


def make_web_handler(tools, store, model=None):
    tools = dict(tools) if isinstance(tools, dict) else {tool.name: tool for tool in tools}
    registry = build_tool_registry(list(tools.values()))
    references = ScientificReferenceService(store)
    model = model if model is not None else PlannedWebModel()

    async def refresh():
        return None

    app = SimpleNamespace(model=model, model_generation='offline-web-business-v1',
        model_request_gate=ModelRequestGate(), ordinary_chat_policy='medchat-web-v1',
        _get_agent_tool_registry=lambda: registry, _get_agent_state_store=lambda: store,
        _get_scientific_references=lambda: references, _refresh_llm_config_from_env=refresh)
    # Domain lookup helpers need the registered tool/store, not a Supervisor or
    # any execute()/should_use_tools() legacy entrypoint.
    agent = SimpleNamespace(tools=tools, tool_registry=registry, state_store=store)
    handler = ChatHandler(model, None, agent, {}, scientific_references=references)
    handler.decision_runtime = WebDecisionRuntime(app, wire_mode='native')
    handler.web_results = []
    handler.web_turns = []
    handler.web_senders = []
    original = handler.process_decision_message

    async def observe(*args, **kwargs):
        result = await original(*args, **kwargs)
        handler.web_results.append(result)
        return result

    handler.process_decision_message = observe
    _HANDLERS.append(handler)
    return handler


def run_web_turn(handler, query, history=None, session=None, **kwargs):
    """Await real completion, returning its frame and this turn's transport frames.

    Explicit list+session identifies one server socket. Missing legacy caller
    context instead creates a fresh authenticated socket, never handler-global
    memory. Tests may deliberately alias a foreign/adversarial history list.
    """
    runtime = handler.decision_runtime
    bound = type(history) is list and type(session) is str and bool(session)
    sender = next((sender for old, identity, sender in handler.web_senders
        if bound and old is history and identity == session), None)
    if sender is None:
        sender = _Sender(WebSocket(session if type(session) is str and session else 'socket-' + uuid4().hex))
        sender._runtime = runtime
        sender.scientific_memory = history if bound else []
        if bound:
            handler.web_senders.append((history, session, sender))
    start = len(sender.websocket.messages)
    result_format = kwargs.pop('result_format', None)
    payload = dict(message=query, enable_tools=True, enable_rag=False)
    payload.update(kwargs)
    turn = _Turn(payload)
    turn.result_format = result_format
    handler.web_turns.append(turn)

    async def execute():
        turn.task = asyncio.current_task()
        runtime.active_owners.add(turn)
        await runtime._execute(handler, sender, turn)
        assert turn.worker_owner.pending_roots == 0
        assert runtime.application.model_request_gate._readers == 0

    asyncio.run(execute())
    assert not getattr(handler.model, 'errors', []), getattr(handler.model, 'errors', [])
    # No typed evidence/pointers may leak into model chat-history storage.
    assert all(set(pair) == {'user', 'assistant'} for pair in sender.memory)
    frames = sender.websocket.messages[start:]
    complete = [frame for frame in frames if frame['type'] == 'complete']
    assert len(complete) == 1, frames
    assert turn.terminal_sent, frames
    return complete[0], frames


@pytest.fixture(autouse=True)
def cleanup_web_handlers():
    yield
    while _HANDLERS:
        handler = _HANDLERS.pop()
        assert not handler.decision_runtime.active_owners
        handler.agent_system.tool_registry.close()
