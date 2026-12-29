"""Prior values are read-only evidence, including when paired with concepts."""
import asyncio
import json
from copy import deepcopy

import pytest

from src.web.activity_quantity import activity_explanation_pair
from tests.agent.pi_web_support import cleanup_web_handlers, WebSocket, run_web_turn  # noqa: F401
from tests.agent.test_activity_evidence_inspection import accepted_snapshot, SESSION
from tests.agent.test_browser_evidence_followup import handler_for, turn


@pytest.mark.parametrize('query', [
    'What was my previous pIC50?',
    '我上一轮的 pIC50 是多少？',
])
def test_missing_prior_value_is_read_only(tmp_path, query):
    handler, activity, admet = handler_for(tmp_path, [])
    reader = plan_history(handler, concept=None)
    answer, _ = turn(handler, query, [], SESSION)
    assert answer['status'] == 'not_calculated' and '缺少' in answer['content']
    assert len(reader.calls) == 1 and not activity.calls and not admet.calls


@pytest.mark.parametrize('query', [
    'What is pIC50? What was my previous pIC50?',
    '什么是 pIC50？我上一轮的 pIC50 是多少？',
])
def test_mixed_concept_and_missing_history_uses_model_without_prediction(tmp_path, query):
    handler, activity, admet = handler_for(tmp_path, [])
    history = []
    plan_history(handler, concept='什么是 pIC50' if query.startswith('什么') else 'What is pIC50')
    complete, _ = turn(handler, query, history, SESSION)
    assert 'Scripted protocol-only response' in complete['content']
    assert '缺少' in complete['content']
    assert handler.model.messages
    assert not activity.calls and not admet.calls
    assert not any(item.get('activity_evidence') for item in history)


def test_concept_model_receives_assay_specific_interpretation_guidance(tmp_path):
    handler, _, _ = handler_for(tmp_path, [])
    plan_history(handler)
    turn(handler, 'What is pIC50? What was my previous pIC50?', [], SESSION)
    system = handler.model.messages[0][0]['content']
    assert 'Potency depends on target and assay' in system
    assert 'in-vitro potency is not clinical efficacy' in system
    assert 'Log transformation does not guarantee normality' in system


@pytest.mark.parametrize('query', [
    'What was my previous pIC50?',
    '我上一轮的 pIC50 是多少？',
])
def test_prior_value_uses_all_validated_same_session_rows(tmp_path, query):
    handler, activity, admet = handler_for(tmp_path, [])
    reader = plan_history(handler, concept=None)
    evidence = accepted_snapshot()
    before = deepcopy(evidence)
    answer, _ = turn(handler, query, [{'activity_evidence': evidence}], SESSION)
    assert 'CCO' in answer['content'] and 'CCN' in answer['content']
    assert evidence == before and not activity.calls and not admet.calls
    assert len(reader.calls) == 1


def test_prior_value_summary_hides_model_identifiers_but_full_view_keeps_them():
    from tests.agent.test_activity_evidence_inspection import read_inspection
    answer = read_inspection('What was my previous pIC50?',
                             [{'activity_evidence': accepted_snapshot()}], group='all')
    assert '分类模型：' in answer['content']
    assert '分类模型：' not in answer['summary_content']
    assert '回归模型：' not in answer['summary_content']
    assert '来源：' not in answer['summary_content']
    assert 'CCO' in answer['summary_content'] and 'CCN' in answer['summary_content']


def test_mixed_concept_preserves_original_user_history_and_accepted_values(tmp_path):
    handler, activity, admet = handler_for(tmp_path, [])
    evidence = accepted_snapshot()
    before = deepcopy(evidence)
    history = [{'activity_evidence': evidence}]
    query = 'What is pIC50? What was my previous pIC50?'
    plan_history(handler)
    complete, _ = turn(handler, query, history, SESSION)
    assert 'Scripted protocol-only response' in complete['content']
    assert 'CCO' in complete['content'] and 'CCN' in complete['content']
    assert not activity.calls and not admet.calls and evidence == before
    sender = next(sender for old, session, sender in handler.web_senders if old is history)
    assert sender.memory[-1]['user'] == query


def test_mixed_after_ordinary_conversation_keeps_sealed_context_valid(tmp_path):
    handler, activity, admet = handler_for(tmp_path, [])
    history = []
    original = handler.model.decide
    reviews = []

    async def choose_source(messages, **kwargs):
        if 'knowledge_request' in messages[0]['content']:
            from src.agent.contracts.decision import FinishDecision
            from src.agent.decision_transport import DecisionResponse
            reviews.append(json.loads(messages[-1]['content']))
            decision = FinishDecision(version='1', action='finish', response_kind='chat',
                                      text='{"route":"chat"}', evidence_ids=[])
            return DecisionResponse(decision, None, 'chat-source', {})
        return await original(messages, **kwargs)

    handler.model.decide = choose_source
    first, _ = turn(handler, 'What is pIC50?', history, SESSION)
    handler.model.decide = original
    assert reviews == [{'knowledge_request': 'What is pIC50?'}]
    assert first['status'] == 'completed'
    plan_history(handler)
    complete, _ = turn(handler, 'What is pIC50? What was my previous pIC50?', history, SESSION)
    assert 'Scripted protocol-only response' in complete['content']
    assert '缺少' in complete['content']
    assert not activity.calls and not admet.calls


@pytest.mark.parametrize('mode', ['foreign', 'corrupt', 'prose', 'intervening'])
def test_mixed_concept_never_uses_untrusted_history_values(tmp_path, mode):
    handler, activity, admet = handler_for(tmp_path, [])
    evidence = accepted_snapshot()
    if mode == 'corrupt':
        evidence['observations'][0]['data'][1]['activity_probability'] = 'bad'
    history = [{'activity_evidence': evidence}]
    if mode == 'prose':
        history = [{'assistant': 'previous pIC50 = 99.9'}]
    elif mode == 'intervening':
        history.append({'user': 'hello'})
    plan_history(handler)
    complete, _ = turn(handler, 'What is pIC50? What was my previous pIC50?', history,
                       'foreign-socket' if mode == 'foreign' else SESSION)
    assert '99.9' not in complete['content']
    assert '缺少' in complete['content'] or '完整性' in complete['content']
    assert not activity.calls and not admet.calls


@pytest.mark.parametrize('query', [
    'What is pIC50? What was my previous pIC50? Predict CCO activity.',
    'What is pIC50? What was my previous pIC50? Search the literature.',
    '什么是 pIC50？我上一轮的 pIC50 是多少？请检索文献。',
    '什么是 pIC50？我上一轮的 pIC50 是多少？计算 CCO 的分子量。',
    'What is pIC50? What was my previous pIC50? Delete my results.',
    'What is pIC50? What was my previous pIC50? What was my last pIC50?',
])
def test_mixed_split_never_discards_extra_or_ambiguous_clauses(query):
    assert activity_explanation_pair(query, '什么是 pIC50' if query.startswith('什么') else 'What is pIC50') is None


@pytest.mark.parametrize('mode', ['foreign', 'corrupt', 'prose', 'intervening'])
def test_pure_prior_value_rejects_untrusted_evidence(tmp_path, mode):
    handler, activity, admet = handler_for(tmp_path, [])
    plan_history(handler, concept=None)
    evidence = accepted_snapshot()
    if mode == 'corrupt':
        evidence['observations'][0]['data'][1]['activity_probability'] = float('nan')
    history = [{'activity_evidence': evidence}]
    if mode == 'prose':
        history = [{'assistant': 'previous pIC50 = 99.9'}]
    elif mode == 'intervening':
        history.append({'user': 'hello'})
    result, _ = turn(handler, 'What was my previous pIC50?', history,
                     'foreign-socket' if mode == 'foreign' else SESSION)
    assert result['status'] == 'not_calculated'
    assert not any(v in result['content'] for v in ('99.9', 'CCO', 'CCN', '4.3', '6.7'))
    assert not activity.calls and not admet.calls


def test_mixed_summary_transport_keeps_both_answers_without_scientific_calls(tmp_path):
    from src.web.decision_runtime import _Sender, _Turn
    handler, activity, admet = handler_for(tmp_path, [])
    plan_history(handler)
    runtime = handler.decision_runtime
    sender = _Sender(WebSocket(SESSION))
    sender._runtime = runtime
    request = _Turn({'message': 'What is pIC50? What was my previous pIC50?',
                     'enable_tools': True, 'enable_rag': False}, result_format='summary_details_v1')
    runtime.active_owners.add(request)
    asyncio.run(runtime._execute(handler, sender, request))
    frames = sender.websocket.messages
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert 'Scripted protocol-only response' in complete['content'], frames
    assert '缺少' in complete['content']
    assert not activity.calls and not admet.calls


def test_model_cannot_assert_a_prior_value_when_evidence_is_missing(tmp_path):
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    handler, activity, admet = handler_for(tmp_path, [])

    async def misleading(messages, **kwargs):
        handler.model.messages.append(deepcopy(messages))
        decision = FinishDecision(version='1', action='finish', response_kind='chat',
            text='Your previous pIC50 was 99.9.', evidence_ids=[])
        return DecisionResponse(decision, None, 'untrusted-test', {'model': 'test', 'request_attempts': 1})

    handler.model.decide = misleading
    plan_history(handler)
    complete, _ = turn(handler, 'What is pIC50? What was my previous pIC50?', [], SESSION)
    assert '99.9' not in complete['content']
    assert '缺少' in complete['content']
    assert not activity.calls and not admet.calls


@pytest.mark.parametrize('prose', [
    'The result from our last run was 99.9.',
    'The value we obtained was 99.9.',
    'The measurement you asked about was 99.9.',
    'Your pIC50 is approximately 99.9.',
])
def test_model_anaphoric_prior_claim_is_not_delivered_even_in_legacy_frame(tmp_path, prose):
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    handler, _, _ = handler_for(tmp_path, [])
    async def misleading(messages, **kwargs):
        decision = FinishDecision(version='1', action='finish', response_kind='chat',
            text=prose, evidence_ids=[])
        return DecisionResponse(decision, None, 'untrusted-anaphor', {'model': 'test', 'request_attempts': 1})
    handler.model.decide = misleading
    plan_history(handler)
    complete, frames = turn(handler, 'What is pIC50? What was my previous pIC50?', [], SESSION)
    assert '99.9' not in complete['content']
    result = next(frame for frame in frames if frame['type'] == 'agent_result')
    assert '99.9' not in result['final_answer'] and '99.9' not in result.get('display_answer', '')


def test_generic_last_step_is_not_confused_with_a_history_claim(tmp_path):
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    handler, _, _ = handler_for(tmp_path, [])
    async def answer(messages, **kwargs):
        decision = FinishDecision(version='1', action='finish', response_kind='chat',
            text='The last step is to take the negative logarithm of IC50.', evidence_ids=[])
        return DecisionResponse(decision, None, 'benign-step', {'model': 'test', 'request_attempts': 1})
    handler.model.decide = answer
    plan_history(handler)
    complete, _ = turn(handler, 'What is pIC50? What was my previous pIC50?', [], SESSION)
    assert 'The last step' in complete['content'] and '缺少' in complete['content']


def test_mixed_scientific_values_are_not_written_to_model_history(tmp_path):
    handler, _, _ = handler_for(tmp_path, [])
    history = [{'activity_evidence': accepted_snapshot()}]
    plan_history(handler)
    turn(handler, 'What is pIC50? What was my previous pIC50?', history, SESSION)
    sender = next(sender for old, _, sender in handler.web_senders if old is history)
    assert all('CCO' not in pair['assistant'] and 'CCN' not in pair['assistant']
               for pair in sender.memory)


def test_retrieval_enabled_mixed_question_reuses_valid_evidence(tmp_path):
    handler, activity, _ = handler_for(tmp_path, [])
    history = [{'activity_evidence': accepted_snapshot()}]
    query = 'What is pIC50? What was my previous pIC50?'
    plan_history(handler)
    result, _ = run_web_turn(handler, query, history, SESSION, enable_rag=True)
    assert 'CCO' in result['content'] and 'CCN' in result['content']
    assert 'Scripted protocol-only response' in result['content']
    assert not activity.calls


def test_long_concept_answer_cannot_hide_missing_history_in_summary(tmp_path, monkeypatch):
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    from src.web.decision_runtime import _Sender, _Turn
    from src.web import result_summary
    monkeypatch.setattr(result_summary, 'MAX_SUMMARY_BYTES', 1024)
    handler, activity, admet = handler_for(tmp_path, [])

    async def long_answer(messages, **kwargs):
        decision = FinishDecision(version='1', action='finish', response_kind='chat',
            text='Explanation. ' * 300, evidence_ids=[])
        return DecisionResponse(decision, None, 'long-test', {'model': 'test', 'request_attempts': 1})

    handler.model.decide = long_answer
    plan_history(handler)
    runtime = handler.decision_runtime
    sender = _Sender(WebSocket(SESSION))
    sender._runtime = runtime
    request = _Turn({'message': 'What is pIC50? What was my previous pIC50?',
                     'enable_tools': True, 'enable_rag': False}, result_format='summary_details_v1')
    runtime.active_owners.add(request)
    asyncio.run(runtime._execute(handler, sender, request))
    complete = next(frame for frame in sender.websocket.messages if frame['type'] == 'complete')
    assert '缺少' in complete['content']
    assert not activity.calls and not admet.calls


def test_retrieval_enabled_does_not_block_pure_concept_and_history(tmp_path):
    handler, activity, admet = handler_for(tmp_path, [])
    plan_history(handler)
    complete, _ = run_web_turn(handler, 'What is pIC50? What was my previous pIC50?', [], SESSION,
                               enable_rag=True)
    assert '缺少' in complete['content']
    assert 'Scripted protocol-only response' in complete['content']
    assert not activity.calls and not admet.calls and handler.model.messages
    assert not handler.web_results[-1].to_legacy_dict()['tool_result_sequence']


def test_unexpected_retrieval_result_cannot_silently_drop_history():
    from src.agent.contracts import AgentContext, AgentResult, RunOutcome, ToolResult
    query = 'What is pIC50? What was my previous pIC50?'
    projection = mixed_projection(query, [])
    result = AgentResult('trace', True, 'retrieval output', final_answer='untrusted result',
        tool_results=[ToolResult('rag_search', True, 'retrieval output')],
        outcome=RunOutcome.COMPLETED, metadata={'binding_profile': 'medchat-web-v1'})
    view = projection.capture(result, context=AgentContext('What is pIC50', 'trace', session_id=SESSION))
    assert view is not None and view['status'] == 'partial'
    assert '缺少' in view['summary_answer'] and '未能' in view['summary_answer']
    assert 'untrusted result' not in view['summary_answer']


def test_failed_concept_model_keeps_prior_evidence_and_failure_status(tmp_path):
    from src.agent.contracts import AgentContext, AgentResult, RunOutcome
    from src.web.web_business import WebTurnProjection
    from src.web.result_summary import prepare_summary
    handler, _, _ = handler_for(tmp_path, [])
    query = 'What is pIC50? What was my previous pIC50?'
    projection = mixed_projection(query, [{'activity_evidence': accepted_snapshot()}])
    result = AgentResult('trace', False, 'concept request failed', final_answer='concept request failed',
        outcome=RunOutcome.FAILED, metadata={'binding_profile': 'medchat-web-v1'})
    view = projection.capture(result, context=AgentContext('What is pIC50', 'trace', session_id=SESSION))
    assert view is not None and 'CCO' in view['summary_answer'] and '未能' in view['summary_answer']
    frame, _ = prepare_summary(handler, result, business_view=view)
    assert frame['status'] == 'failed'
    assert 'CCO' in frame['display_answer'] and '未能' in frame['display_answer']
    from src.web.decision_chat import _result_frame
    legacy = [json.loads(item) for item in _result_frame(handler, result, False, business_view=view)]
    assert all(item['status'] == 'failed' for item in legacy)
    assert 'CCO' in legacy[-1]['content'] and '未能' in legacy[-1]['content']


def test_cancelled_concept_does_not_publish_prior_evidence():
    from src.agent.contracts import AgentContext, AgentResult, RunOutcome
    query = 'What is pIC50? What was my previous pIC50?'
    projection = mixed_projection(query, [{'activity_evidence': accepted_snapshot()}])
    result = AgentResult('trace', False, 'cancelled', outcome=RunOutcome.CANCELLED,
                         metadata={'binding_profile': 'medchat-web-v1'})
    assert projection.capture(result, context=AgentContext('What is pIC50', 'trace', session_id=SESSION)) is None


def plan_history(handler, *, concept='What is pIC50', position=None, abstain=False):
    """Script only Pi's classification, leaving the explanation to the original model."""
    from src.agent.decision_transport import DecisionResponse
    from tests.agent.test_activity_quantity_chat import interpret
    from tests.agent.test_result_readback import ReadModel
    from tests.agent.test_activity_evidence_inspection import inspection
    proposal = (inspection([position]) if position is not None else inspection(group='all'))
    extra = {} if concept is None else dict(concept_clause=concept)
    reader = ReadModel(*([{}] if abstain else []), dict(proposal, **extra))
    original = handler.model.decide

    async def decide(messages, **kwargs):
        prompt = messages[0]['content']
        if 'Task: review_execution_scope.' in prompt or 'Resolve a reference' in prompt:
            return await reader.decide(messages, **kwargs)
        if 'interpret_activity' in prompt:
            reader.calls.append(messages)
            return DecisionResponse(interpret(source='previous', **extra), None,
                                    'history', {'request_attempts': 1})
        return await original(messages, **kwargs)

    handler.model.decide = decide
    return reader


@pytest.mark.parametrize('query,concept', [
    ('pIC50 为啥要取负对数？再把上次表里第二项的读数贴过来。', 'pIC50 为啥要取负对数'),
    ('把上次的第二项读数给我。顺带讲讲 pIC50 这个量怎么理解？', '顺带讲讲 pIC50 这个量怎么理解？'),
    ('Can I get the second result from last time? Walk me through the meaning of pIC50.', 'Walk me through the meaning of pIC50'),
])
def test_pi_separates_verbatim_concept_from_one_verified_row(tmp_path, query, concept):
    handler, activity, admet = handler_for(tmp_path, [])
    reader = plan_history(handler, concept=concept, position=2)
    history = [{'activity_evidence': accepted_snapshot(), 'activity_display_order': ['CCN', 'CCO']}]
    result, frames = run_web_turn(handler, query, history, SESSION, result_format='summary_details_v1')
    assert 'Scripted protocol-only response' in result['content'], result['content']
    assert 'CCO' in result['content'] and '4.3' in result['content'] and 'CCN' not in result['content']
    assert history[-1]['activity_position'] == 2
    assert len(reader.calls) == 1 and '"concept_clause":' in reader.calls[0][0]['content']
    parts = json.loads(reader.calls[0][-1]['content'])['clauses']
    assert len(parts) == 2 and any(concept in p for p in parts)
    conversation = json.dumps(handler.model.messages, ensure_ascii=False)
    assert 'pIC50' in conversation and 'CCO' not in conversation and 'CCN' not in conversation
    assert '第二项' not in conversation and 'second result' not in conversation
    assert not activity.calls and not admet.calls and not any(f.get('tool_result_sequence') for f in frames)


def test_rephrased_concept_with_no_record_explains_the_topic_but_never_invents_values(tmp_path):
    handler, activity, admet = handler_for(tmp_path, [])
    reader = plan_history(handler, concept='顺带讲讲 pIC50 这个量怎么理解')
    query = '我上次那张表里的读数是多少？顺带讲讲 pIC50 这个量怎么理解？'
    result, _ = turn(handler, query, [], SESSION)
    assert '缺少' in result['content'] and 'Scripted protocol-only response' in result['content']
    assert len(reader.calls) == 1 and not activity.calls and not admet.calls


def mixed_projection(query, history):
    from src.web.web_business import WebTurnProjection
    from src.web.displayed_science import read_displayed
    from tests.agent.test_activity_evidence_inspection import inspection
    projection = WebTurnProjection(query, SESSION, history)
    concept, question = activity_explanation_pair(query, 'What is pIC50')
    view = read_displayed(WebTurnProjection(question, SESSION, history), inspection(group='all')) if history else {
        'content': '缺少本会话的活性结果。', 'status': 'not_calculated'}
    projection.bind_concept_history(concept, view)
    return projection


@pytest.mark.parametrize('index', [True, 0, -1, 1, 2, '1', 'pIC50', '我上一轮', '自创的句子', None])
def test_concept_quote_is_bound_to_original_clause(index):
    assert activity_explanation_pair('什么是 pIC50？我上一轮的值呢？', index) is None


def test_explicit_iodine_never_means_the_english_pronoun(tmp_path):
    handler, activity, admet = handler_for(tmp_path, [])
    plan_history(handler, concept='Walk me through the meaning of pIC50', position=2)
    history = [{'activity_evidence': accepted_snapshot(), 'activity_display_order': ['CCN', 'CCO']}]
    query = 'Show the second result for SMILES: I. Walk me through the meaning of pIC50.'
    result, _ = turn(handler, query, history, SESSION)
    assert '4.3' not in result['content'] and 'CCO' not in result['content']
    assert not activity.calls and not admet.calls


def test_incomplete_educational_quote_is_repaired_from_original_clauses_only(tmp_path):
    from src.agent.decision_transport import DecisionResponse
    from tests.agent.test_activity_quantity_chat import interpret
    handler, activity, admet = handler_for(tmp_path, [])
    clauses = ['上次表里的读数是多少？', '顺带讲讲 pIC50 这个量怎么理解？']
    calls = []
    original = handler.model.decide

    async def decide(messages, **kwargs):
        if 'interpret_activity' not in messages[0]['content']:
            return await original(messages, **kwargs)
        calls.append(messages)
        quote = 'pIC50 这个量怎么理解？' if len(calls) == 1 else json.loads(messages[-1]['content'])['clauses'][1]
        return DecisionResponse(interpret(source='previous', concept_clause=quote), None,
                                'history', {'request_attempts': 1})

    handler.model.decide = decide
    result, _ = turn(handler, ''.join(clauses), [], SESSION)
    assert len(calls) == 2 and json.loads(calls[1][-1]['content'])['clauses'] == clauses
    assert '缺少' in result['content'] and 'Scripted protocol-only response' in result['content']
    assert not activity.calls and not admet.calls


def test_mixed_question_binds_named_structure_even_if_pi_points_at_other_row(tmp_path):
    handler, activity, admet = handler_for(tmp_path, [])
    plan_history(handler, position=1)
    history = [{'activity_evidence': accepted_snapshot(), 'activity_display_order': ['CCN', 'CCO']}]
    query = 'What is pIC50? What was my previous pIC50 for CCO?'
    result, _ = turn(handler, query, history, SESSION)
    assert 'CCO' in result['content'] and '4.3' in result['content'] and 'CCN' not in result['content']
    assert history[-1]['activity_position'] == 2 and not activity.calls and not admet.calls


def test_concept_repair_cannot_switch_to_prediction():
    from src.web.activity_quantity import ActivityRequestReview
    from tests.agent.test_activity_quantity_chat import interpret
    review = ActivityRequestReview()
    query = 'What is pIC50? What was my previous pIC50 for CCO?'
    first = review.accept(interpret(source='previous', concept_clause='pIC50'), query, can_revise=True)
    assert isinstance(first, str) and review.clauses
    retry = review.accept(interpret(prediction=query), query, can_revise=False)
    assert not (retry.prediction or retry.pending_prediction or retry.other) and retry.status == 'partial'


@pytest.mark.parametrize('resolved', [True, False])
def test_second_pass_uses_only_record_clause_after_initial_abstention(tmp_path, resolved):
    from src.agent.decision_transport import DecisionResponse
    from tests.agent.test_activity_quantity_chat import interpret
    from tests.agent.test_result_readback import ReadModel
    from tests.agent.test_activity_evidence_inspection import inspection
    handler, activity, admet = handler_for(tmp_path, [])
    original = handler.model.decide
    reader = ReadModel({}, inspection([2]) if resolved else {'route': 'new_work'})
    concept = '顺带讲讲 pIC50 这个量怎么理解'
    question = '把上次的第二项读数给我'

    async def decide(messages, **kwargs):
        prompt = messages[0]['content']
        if 'Resolve a reference' in prompt:
            return await reader.decide(messages, **kwargs)
        if 'interpret_activity' in prompt:
            return DecisionResponse(interpret(source='previous', concept_clause=concept), None,
                                    'history', {'request_attempts': 1})
        return await original(messages, **kwargs)

    handler.model.decide = decide
    history = [{'activity_evidence': accepted_snapshot(), 'activity_display_order': ['CCN', 'CCO']}]
    result, frames = turn(handler, question + '。' + concept + '？', history, SESSION)
    assert '缺少' not in result['content'] and 'Scripted protocol-only response' in result['content']
    assert ('CCO' in result['content']) == resolved and 'CCN' not in result['content']
    assert ('4.3' in result['content']) == resolved
    if not resolved:
        assert '请确认' in result['content']
    assert len(reader.calls) == 2 and json.loads(reader.calls[-1][-1]['content'])['question'] == question
    assert not activity.calls and not admet.calls and not any(f.get('tool_result_sequence') for f in frames)


@pytest.mark.parametrize('query', [
    '我上一轮的 pIC50 是多少？',
    'What was my previous pIC50?',
    '把刚才表里的 pIC50 按展示顺序念一遍。',
    'Could you recap the pIC50 readings as they appeared on screen?',
])
def test_prior_values_always_follow_display_order_via_pi(tmp_path, query):
    handler, activity, admet = handler_for(tmp_path, [])
    reader = plan_history(handler, concept=None)
    history = [{'activity_evidence': accepted_snapshot(), 'activity_display_order': ['CCN', 'CCO']}]
    before = deepcopy(history[0])
    result, frames = run_web_turn(handler, query, history, SESSION, result_format='summary_details_v1')
    answer = result['content']
    assert answer.index('CCN') < answer.index('6.7') < answer.index('CCO') < answer.index('4.3')
    assert '不一致' in answer and '来源：' not in answer
    assert len(reader.calls) == 1 and 'Resolve a reference' in reader.calls[0][0]['content']
    assert history[-1]['activity_evidence'] == before['activity_evidence']
    assert history[-1]['activity_display_order'] == before['activity_display_order']
    assert not activity.calls and not admet.calls and not any(f.get('tool_result_sequence') for f in frames)


def test_activity_interpreter_can_recover_existing_values_after_read_abstention(tmp_path):
    handler, activity, admet = handler_for(tmp_path, [])
    reader = plan_history(handler, concept=None, abstain=True)
    history = [{'activity_evidence': accepted_snapshot(), 'activity_display_order': ['CCN', 'CCO']}]
    result, _ = turn(handler, 'What was my previous pIC50?', history, SESSION)
    assert '缺少' not in result['content'] and '4.3' in result['content'] and '6.7' in result['content']
    assert len(reader.calls) == 3 and not activity.calls and not admet.calls
