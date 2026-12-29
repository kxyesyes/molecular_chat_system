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


def fresh_operation(query, inputs, metrics, *, tool='property_calculator'):
    """Quote the expected rows verbatim, independently of the proposed tool and server IDs."""
    if isinstance(inputs, list):
        spans = {sep.join(inputs) for sep in ('、', ' 和 ', ' and ', ', ')}
        inputs, = [span for span in spans if span in query]
    assert inputs and inputs in query and bool(metrics) == (tool == 'property_calculator')
    ref = dict(intent='operations', metrics=list(metrics), steps=[
        dict(text=query, tool=tool, permission='allow', inputs=inputs)])
    if isinstance(metrics, dict):
        ref['metric_refs'] = metrics
    return ref


def script_execution_intent(handler, query):
    from src.agent.decision_transport import IntentResponse
    from src.agent.contracts.ordinary_intent import OrdinaryIntent

    async def review_request(messages, **kwargs):
        assert messages[-1]['content'] == query
        choice = OrdinaryIntent(version='1', kind='scientific_execution', history_relation='none', unresolved=False)
        return IntentResponse(choice, None, 'review', {})

    handler.decision_runtime.application.capability_generation = 'test-scope-v1'
    handler.model.propose_ordinary_intent = review_request


class PlannedWebModel:
    """Propose each immutable compiled step once; Pi still owns the loop."""
    scripted_answer = 'Scripted protocol-only response; not scientific claims.'
    accepts_repeat = False
    independent_runs = 3
    run_parts = (('3 次', 3),)
    descriptor_repeats = frozenset()

    def __init__(self):
        self.messages = []
        self.operation_questions = []
        self.errors = []
        self.fresh_operations = {}

    def expect_measurement(self, query, inputs, metrics, *, tool='property_calculator'):
        """Register a test's reference decision independently of any proposed tool arguments."""
        self.fresh_operations[query] = fresh_operation(query, inputs, metrics, tool=tool)

    async def generate(self, *args, **kwargs):
        pytest.fail('scientific presentation must not invoke model prose generation')

    async def decide(self, messages, **kwargs):
        if 'Task: review_execution_scope.' in messages[0]['content']:
            decision = dict(intent='ordinary')
            if hasattr(self, 'consultation_topic'):
                decision = dict(intent='consultation', topic=self.consultation_topic)
            if 'Independently review fresh operations.' in messages[0]['content']:
                request = json.loads(messages[-1]['content'])
                assert set(request) == {'original_message', 'metrics', 'holdable_tools', 'operation_tools'}
                decision = self.fresh_operations.get(request['original_message'], decision)
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(decision), evidence_ids=[]), None, 'scope', {})
        if 'Task: identify_activity_table.' in messages[0]['content']:
            # Named reads install an explicit batch proposal. Other requests continue normally.
            assert set(json.loads(messages[-1]['content'])) == {'query'}
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(dict(scope='other')), evidence_ids=[]), None, 'batch-review', {})
        if 'Task: verify_independent_runs.' in messages[0]['content']:
            assert self.accepts_repeat and set(json.loads(messages[-1]['content'])) == {'request'}
            review = dict(parts=[dict(text=text, runs=n) for text, n in self.run_parts])
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(review), evidence_ids=[]), None, 'independent-runs', {})
        if self.accepts_repeat and 'plan_evaluation' in messages[0]['content']:
            decision = ToolDecision(version='1', action='tool', tool_name='plan_evaluation',
                arguments=dict(operation='repeat', runs=self.independent_runs, compare=True),
                purpose='Compare independent complete evaluations')
            return DecisionResponse(decision, None, 'repeat-review',
                {'model': 'offline-business-protocol', 'request_attempts': 1})
        self.messages.append(deepcopy(messages))
        try:
            from src.web.first_read import READ_GUIDE
            assert messages[0]['role'] == 'system'
            prompt = messages[0]['content'].removeprefix(READ_GUIDE)
            if 'Task: review_single_operation.' in prompt:
                data = json.loads(messages[-1]['content'])
                if messages[0]['content'].startswith(READ_GUIDE):
                    assert data.pop('original_message') == ''.join(data['clauses'])
                assert set(data) == {'clauses'}
                self.operation_questions.append(''.join(data['clauses']))
                if hasattr(self, 'operation_review'):
                    review = self.operation_review
                else:
                    # The basic fixture accepts all rows of one predefined profile.
                    # Ambiguity, changes of scope and competing choices are scripted separately.
                    question, tool = self.direct_profile
                    assert question == self.operation_questions[-1]
                    roles = ['task'] + ['input'] * (len(data['clauses']) - 1)
                    review = dict(operation=tool, roles=roles)
                decision = FinishDecision(version='1', action='finish', response_kind='chat',
                    text=json.dumps(review), evidence_ids=[])
                return DecisionResponse(decision, None, 'operation', {})
            if 'Task: review_profile_exclusions.' in prompt:
                scope = self.exclusion_reply if hasattr(self, 'exclusion_reply') else {'reporting_only': self.display_only}
                decision = FinishDecision(version='1', action='finish', response_kind='chat',
                    text=json.dumps(scope), evidence_ids=[])
                return DecisionResponse(decision, None, 'exclusions', {})
            if 'review_science_scope' in prompt:
                request = json.loads(messages[-1]['content'])
                assert request['review_science_scope'] in self.descriptor_repeats
                decision = FinishDecision(version='1', action='finish', response_kind='chat',
                    text=json.dumps(dict(scope='refresh', runs=1, current=request['review_science_scope'],
                                         subject=request['available_repeat']['subject'],
                                         metrics=self.descriptor_repeats[request['review_science_scope']])), evidence_ids=[])
                return DecisionResponse(decision, None, 'repeat-scope', {})
            if 'plan_comparison' in prompt or 'plan_evaluation' in prompt:
                # Joint reports install explicit proposals. Ordinary prediction
                # fixtures request a single measurement through the original selector.
                name = 'plan_comparison' if 'plan_comparison' in prompt else 'plan_evaluation'
                decision = ToolDecision(version='1', action='tool', tool_name=name,
                                        arguments={'operation': 'other'}, purpose='Keep the atomic workflow')
                return DecisionResponse(decision, None, 'single-measurement', {})
            if 'review_missing_subject' in prompt:
                request = json.loads(messages[-1]['content'])
                if 'unavailable' in request:
                    assert request.pop('unavailable') in (['descriptors'], ['admet'], ['descriptors', 'admet'])
                assert set(request) == {'question', 'tools', 'metrics'}
                choice = getattr(self, 'missing_subject_decision', None)
                if choice is None:
                    assert request['tools'] == ['property_calculator'] and request['metrics'] in (['mw'], ['logp'], ['logp', 'mw'])
                    choice = dict(route='ask_smiles', subjects=['unbound'], requires=['smiles'],
                                  tools=request['tools'], metrics=request['metrics'])
                decision = FinishDecision(version='1', action='finish', response_kind='chat',
                                          text=json.dumps(choice), evidence_ids=[])
                return DecisionResponse(decision, None, 'missing-structure', {})
            if 'interpret_activity' in prompt and 'existing_workflow' in prompt:
                # This fixture follows compiled obligations. QuantityModel scripts
                # direct explanations and conversions in the quantity protocol.
                decision = ToolDecision(version='1', action='tool', tool_name='existing_workflow',
                                        arguments={}, purpose='Use the compiled business workflow')
                return DecisionResponse(decision, None, 'quantity-review', {})
            if prompt.startswith('Return one MedChat tool decision named filter_intent.'):
                # These fixtures script a report for every input row. A shortlist
                # or pending action needs its own explicit model decisions.
                request = json.loads(messages[-1]['content'])
                assert request['current_filter'] is None and 'original_message' not in request
                assert request['allowed_intents']['other']['arguments'] == {'intent': 'other'}
                decision = ToolDecision(version='1', action='tool', tool_name='filter_intent',
                                        arguments={'intent': 'other'}, purpose='Report each row without selection')
                return DecisionResponse(decision, None, 'report-review', {})
            if 'knowledge_request' in prompt and hasattr(self, 'target_fields'):
                decision = FinishDecision(version='1', action='finish', response_kind='chat',
                    text=json.dumps({'route': 'lookup'}), evidence_ids=[])
                return DecisionResponse(decision, None, 'target-source', {})
            if 'target_fields_request' in messages[-1]['content'] and hasattr(self, 'target_fields'):
                decision = ToolDecision(version='1', action='tool', tool_name='target_fields',
                                        arguments={'fields': self.target_fields, **getattr(self, 'target_source', {})},
                                        purpose='Select lookup fields')
                return DecisionResponse(decision, None, 'target-fields', {})
            if 'classify_instructions' in prompt and hasattr(self, 'instructions'):
                decision = ToolDecision(version='1', action='tool', tool_name='classify_instructions',
                                        arguments=self.instructions, purpose='Check the requested data')
                return DecisionResponse(decision, None, 'coverage', {})
            if 'Independently verify the complete scope.' in prompt and hasattr(self, 'measurement_scope'):
                decision = ToolDecision(version='1', action='tool', tool_name='plan_goal',
                                        arguments=deepcopy(self.measurement_scope), purpose='Verify requested analysis')
                return DecisionResponse(decision, None, 'measurement-review', {})
            if 'review_descriptor_display' in prompt and hasattr(self, 'display'):
                decision = ToolDecision(version='1', action='tool', tool_name='review_descriptor_display',
                                        arguments=(self.display.pop(0) if isinstance(self.display, list)
                                                   else self.display), purpose='Review the table')
                return DecisionResponse(decision, None, 'display', {})
            if 'display_clauses' in messages[-1]['content'] and hasattr(self, 'selection'):
                decision = ToolDecision(version='1', action='tool', tool_name='property_calculator',
                                        arguments=deepcopy(self.selection), purpose='Compare structures')
                return DecisionResponse(decision, None, 'selection', {})
            if 'The catalog lists the only available read-only tools' in prompt:
                # The test fixes the exact operations requested before confirming a joint plan.
                request = json.loads(messages[-1]['content'])
                if hasattr(self, 'profile_reply'):
                    return DecisionResponse(self.profile_reply, None, 'descriptor-scope', {})
                if (request['subjects'] == {'smiles:1': {'source': 'selected_card'}}
                        and hasattr(self, 'card_metrics')):
                    # The available columns are no longer a script for the selected card.
                    tool = 'property_calculator'
                    assert set(self.card_metrics) <= set(request['catalog'][tool]['metrics'])
                    self.direct_profile = request['query'], tool
                    decision = ToolDecision(version='1', action='tool', tool_name=tool,
                        arguments=dict(subject_ids=['smiles:1'], metrics=list(self.card_metrics)),
                        purpose='Measure the selected card')
                    return DecisionResponse(decision, None, 'card-property', {})
                # In an open catalog the fixture must choose a tool explicitly.
                prediction = getattr(self, 'prediction_choice', None)
                if prediction in request['catalog']:
                    subjects = request['subjects']
                    assert list(subjects) == [f'smiles:{i}' for i in range(1, len(subjects) + 1)]
                    decision = ToolDecision(version='1', action='tool', tool_name=prediction,
                        arguments={'subject_ids': list(subjects)}, purpose='Predict the supplied structures in order')
                    return DecisionResponse(decision, None, 'prediction', {})
                # This fixture simulates compiled requests only. Never assume that the
                # catalog itself is a script. Free-form tasks supply profile_reply above.
                tools = tuple(request['catalog'])
                if request['goal_tools']:
                    from src.web.scientific_obligations import ScientificObligationCompiler
                    assert 'measurement_plan' not in request
                    assert set(request['goal_tools']) == set(tools)
                    tools = ScientificObligationCompiler.profile_tools(request['query'])
                    assert tools and set(tools) <= set(request['catalog'])
                if len(tools) > 1:
                    assert 'clauses' in request
                    args = {}
                    if len(request['subjects']) > 1:
                        rows = getattr(self, 'profile_rows', ('CCO', 'CCN'))
                        subjects = {f'smiles:{i}': row for i, row in enumerate(rows, 1)}
                        assert list(request['subjects'].items()) == list(subjects.items())
                        expected = {'property_calculator', 'admet_predictor'}
                    else:
                        expected = getattr(self, 'profile_tools', {'property_calculator', 'drug_likeness_assessment'})
                        assert list(request['subjects']) == ['smiles:1']
                    assert set(tools) == expected
                    args['assignments'] = {tool: list(request['subjects']) for tool in tools}
                    self.whole_profile = request['query'], expected, len(request['subjects'])
                    if 'admet_predictor' in expected and hasattr(self, 'admet_report'):
                        assert 'admet_report' in prompt
                        args['admet_report'] = self.admet_report
                    decision = ToolDecision(version='1', action='tool', tool_name='plan_goal',
                                            arguments=args, purpose='Confirm both descriptor steps')
                    return DecisionResponse(decision, None, 'descriptor-scope', {})
                tool, = tools
                assert tool in {'property_calculator', 'drug_likeness_assessment', 'admet_predictor',
                                'activity_predictor', 'reverse_target_predictor'}
                subjects = request['subjects']
                assert 1 <= len(subjects) <= 16
                assert list(subjects) == [f'smiles:{i}' for i in range(1, len(subjects) + 1)]
                if len(subjects) > 1 or tool == 'admet_predictor':
                    assert tool != 'drug_likeness_assessment'
                    assert all(row in request['query'] for row in subjects.values())
                args = {'subject_ids': list(subjects)}
                if tool in {'property_calculator', 'drug_likeness_assessment', 'admet_predictor'}:
                    self.direct_profile = request['query'], tool
                if tool == 'property_calculator':
                    from src.web.scientific_obligations import requested_descriptor_metrics
                    args['metrics'] = request.get('default_metrics') or list(requested_descriptor_metrics(request['query']))
                    assert args['metrics'] and set(args['metrics']) <= set(request['catalog'][tool]['metrics'])
                if tool == 'admet_predictor' and hasattr(self, 'admet_report'):
                    assert 'admet_report' in prompt
                    args['admet_report'] = self.admet_report
                decision = ToolDecision(version='1', action='tool', tool_name=tool,
                                        arguments=args, purpose='Confirm the supplied descriptor plan')
                return DecisionResponse(decision, None, 'descriptor-scope', {})
            if 'review_descriptor_display' in prompt and hasattr(self, 'consultation'):
                decision = ToolDecision(version='1', action='tool', tool_name='review_descriptor_display',
                                        arguments={'extrema': [], 'interpretations': self.consultation['interpretations']},
                                        purpose='Interpret the calculated table')
                return DecisionResponse(decision, None, 'display', {})
            if 'review_descriptor_subjects' in prompt:
                payload = json.loads(messages[-1]['content'])
                assert set(payload) in ({'clauses'}, {'clauses', 'available_metrics'})
                decision = FinishDecision(version='1', action='finish', response_kind='chat',
                    text=json.dumps({'prerequisites': [], **self.subject_review}), evidence_ids=[])
                return DecisionResponse(decision, None, 'subject-review', {})
            if 'review_profile_work' in prompt:
                payload = json.loads(messages[-1]['content'])
                assert set(payload) == {'clauses', 'topics', 'selected_card'}
                proposal = getattr(self, 'profile_work', {})
                if not hasattr(self, 'profile_work') and hasattr(self, 'whole_profile'):
                    query, expected, count = self.whole_profile
                    assert ''.join(payload['clauses'].values()) == query
                    assert set(payload['topics']) == expected
                    proposal = dict(prerequisites=[], calculation=list(map(int, payload['clauses'])),
                                    assignments={name: list(range(1, count + 1)) for name in expected})
                decision = FinishDecision(version='1', action='finish', response_kind='chat',
                    text=json.dumps(proposal), evidence_ids=[])
                return DecisionResponse(decision, None, 'profile-review', {})
            if 'review_descriptor_work' in prompt:
                payload = json.loads(messages[-1]['content'])
                proposal = {'calculation': getattr(self, 'independent_work', [])}
                proposal.update(getattr(self, 'calculation_scope', {'prerequisites': []}))
                if hasattr(self, 'independent_reporting'):
                    proposal['reporting_only'] = self.independent_reporting
                if 'quantities_outside_calculator' in payload:
                    proposal['fields'] = getattr(self, 'independent_fields', {})
                    assert set(payload) == {'clauses', 'selected_card', 'quantities_outside_calculator'}
                else:
                    assert set(payload) == {'clauses', 'selected_card'}
                decision = FinishDecision(version='1', action='finish', response_kind='chat',
                    text=json.dumps(proposal), evidence_ids=[])
                return DecisionResponse(decision, None, 'work-review', {})
            if 'review_consultation' in prompt:
                payload = json.loads(messages[-1]['content'])
                clauses = payload['clauses']
                last = len(clauses)
                default = (dict(intent='other', calculation=[]) if 'descriptor_concept' in payload['intents']
                           else dict(intent=payload['intents'][0],
                                     calculation=[last] if clauses[str(last)].startswith('再计算') else []))
                proposal = getattr(self, 'consultation', default)
                decision = FinishDecision(version='1', action='finish', response_kind='chat',
                                          text=json.dumps(proposal), evidence_ids=[])
                return DecisionResponse(decision, None, 'consultation', {})
            if 'correct_structure' in prompt:
                request = json.loads(messages[-1]['content'])
                decision = ToolDecision(version='1', action='tool', tool_name='correct_structure',
                    arguments=dict(intent='resume', position=request['invalid_position'], request_ref=request['question']),
                    purpose='Resume the rejected descriptor request')
                return DecisionResponse(decision, None, 'correction', {})
            if messages[-1]['role'] == 'user' and '"rule_request"' in messages[-1]['content']:
                request = json.loads(messages[-1]['content'])
                assert request['batch_tools'] and 'independent' in request['allowed']
                decision = ToolDecision(version='1', action='tool', tool_name='rule_scope',
                    arguments={'selection': 'independent', 'quote': request['rule_request']},
                    purpose='Verify the requested checks cover the same complete input list')
                return DecisionResponse(decision, None, 'scope-' + str(len(self.messages)), {})
            if prompt.startswith('Resolve a reference to a previously displayed result.'):
                payload = json.loads(messages[-1]['content']) if self.descriptor_repeats else {}
                if payload.get('question') in self.descriptor_repeats:
                    assert payload.get('repeat_descriptor')
                    decision = ToolDecision(version='1', action='tool', tool_name='read_displayed_result',
                        arguments=dict(route='repeat_descriptor', request_ref=payload['question'],
                                       current=payload['question'], metrics=self.descriptor_repeats[payload['question']]),
                        purpose='Request a fresh calculation for the current subject')
                    return DecisionResponse(decision, None, 'repeat-' + str(len(self.messages)), {})
                if hasattr(self, 'unavailable_read') and 'unavailable' in json.loads(messages[-1]['content']):
                    decision = FinishDecision(version='1', action='finish', response_kind='chat',
                                              text=json.dumps(self.unavailable_read), evidence_ids=[])
                    return DecisionResponse(decision, None, 'missing-read', {})
                # This fixture scripts compiled obligations. A structured read it did not
                # select is an abstention, rather than a malformed scientific protocol.
                decision = FinishDecision(version='1', action='finish', response_kind='chat',
                                          text='{}', evidence_ids=[])
                return DecisionResponse(decision, None, 'read-' + str(len(self.messages)), {})
            marker = '. Immutable result requirements (not a tool sequence): '
            assert marker in prompt, ('Unscripted decision protocol', prompt[:120])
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
                    text=self.scripted_answer, evidence_ids=ids)
            return DecisionResponse(decision, None, 'web-call-' + str(len(self.messages)),
                {'model': 'offline-business-protocol', 'request_attempts': 1})
        except Exception as exc:
            self.errors.append(exc)
            raise


class KnowledgeReviewModel(PlannedWebModel):
    # The independent reading authorizes one local query. Multi-clause and
    # disagreement scenarios script their own complete scope.
    operation_review = dict(operation='rag_search', roles=['task'])

    def __init__(self, proposal, *, previous=False):
        super().__init__()
        self.proposal = proposal
        self.previous = previous
        self.reviews = []

    async def decide(self, messages, **kwargs):
        prompt = messages[0]['content']
        if self.previous and 'Resolve a reference to a previously displayed result' in prompt:
            proposal = {'route': 'new_work'}
        elif 'Decide whether the complete user question asks you to retrieve biomedical publications' in prompt:
            proposal = {'route': 'other'}
        elif 'knowledge_request' in prompt:
            payload = json.loads(messages[-1]['content'])
            assert set(payload) == {'knowledge_request'}
            self.reviews.append(payload)
            proposal = self.proposal
        else:
            return await super().decide(messages, **kwargs)
        decision = FinishDecision(version='1', action='finish', response_kind='chat',
                                  text=json.dumps(proposal), evidence_ids=[])
        return DecisionResponse(decision, None, 'scope-review', {})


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
