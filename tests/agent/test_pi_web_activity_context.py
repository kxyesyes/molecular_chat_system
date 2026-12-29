"""Accepted activity facts support explanations, never new scientific authority."""
import asyncio
import json
from copy import deepcopy

import pytest

from src.agent.evidence_followup import accepted_activity_evidence
from src.agent.tools.activity_input import parse_activity_input, requested_activity_endpoint, requested_activity_species
from src.agent.tools.activity_predictor_tool import ActivityPredictorTool
from src.web.web_business import WebTurnProjection
from src.web.web_request import prepare_web_request
from tests.agent.test_browser_evidence_followup import accepted_result
from tests.agent.test_family_activity_tool import family_row
from tests.agent.test_web_decision_runtime import actual_app, ActualSocket, assert_scope_then, cookie_for, chat_decision, result_of


QUESTION = ('这些 PDE 结果能否直接作为人源 PDE4D 的实验效力写进报告？'
            '请结合刚才两个分子的原始预测说明依据和限制，不要重新计算，也不要把家族模型当作亚型模型。')
SUMMARY = '请用两句话概括这些结果的报告写法和限制，保留两个分子的预测数值，不要重新计算。'
PRIORITY = ('基于刚才的结果，我应该先把哪个送去做人源 PDE4D 实验？'
            '我注意到第二个 pIC50 更高，但第一个分类分数更高，'
            '请解释这种差别能否支持优先级，不要重新预测。')


@pytest.mark.parametrize('intent,success', [('general_knowledge', True), ('mixed', False)])
def test_rejected_phrase_about_selected_activity_can_only_resume_as_explanation(actual_app, intent, success):
    from tests.agent.ordinary_chat_fixtures import intent_http_response

    query = '请用自己的话解释刚才选中的那个分子，写出它的 SMILES，并说说两项预测为什么需要复核。'

    async def run():
        async def respond(payload):
            if len(bundle.calls) == 1:
                instruction = ' '.join(m['content'] for m in payload['messages'] if m['role'] == 'system')
                assert 'Accepted scientific records: activity predictions (selected row).' in instruction
                assert 'CCN' not in instruction
                return intent_http_response(intent)
            marker = '. Immutable result requirements (not a tool sequence): '
            prompt = next(m['content'] for m in payload['messages'] if marker in (m.get('content') or ''))
            requirements = json.loads(prompt.split(marker, 1)[1])
            assert requirements['steps'] == []
            assert requirements['request']['metadata']['prior_activity_context']['selected_smiles'] == 'CCN'
            return chat_decision('当前选中 CCN。')

        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                sender, = bundle.app.decision_runtime.sockets
                sender.scientific_memory[:] = [{'activity_evidence': activity_evidence(sender.scope['agent_session_id']),
                    'activity_display_order': ['CCO', 'CCN'], 'activity_position': 2,
                    'activity_conversion': {'unit': 'nM', 'explain': False}}]
                frames = await socket.turn({'message': query, 'enable_rag': False})
                result = result_of(frames)
                assert result['success'] == success, (len(bundle.calls), result.get('metadata'), frames[-1]['content'])
                assert len(bundle.calls) == (2 if success else 1)
                assert not bundle.app.agent_state_store.get_tool_executions(result['trace_id'])
                if success:
                    for question, selected, value in (('那它呢？', 'CCN', '8.318e+04'),
                                                      ('那第一个呢？', 'CCO', '1.072e+05')):
                        frames = await socket.turn({'message': question, 'enable_rag': False})
                        assert selected in frames[-1]['content'] and value + ' nM' in frames[-1]['content']
                        assert not bundle.app.agent_state_store.get_tool_executions(result_of(frames)['trace_id'])
                    assert len(bundle.calls) == 2
                assert not bundle.protocol_errors, bundle.protocol_errors

    asyncio.run(run())


def test_selected_activity_values_come_from_one_display_row_without_model_prose(actual_app):
    from tests.agent.ordinary_chat_fixtures import intent_http_response

    query = ('不要调用任何工具。请复述刚才选中的分子的 SMILES、活性概率和预测 pIC50，'
             '两项数值都保留四位有效数字。')

    async def run():
        async def respond(payload):
            if len(bundle.calls) == 1:
                return intent_http_response('general_knowledge')
            return chat_decision('CCN 的活性概率为 0.3444，预测 pIC50 为 4.354。')

        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                sender, = bundle.app.decision_runtime.sockets
                record = activity_evidence(sender.scope['agent_session_id'])
                rows = record['observations'][0]['data']
                rows[0].update(activity_probability=.34441, predicted_pIC50=4.35379)
                rows[1].update(activity_probability=.42256, predicted_pIC50=5.00759,
                               success=False, status='partial', execution_status='passed',
                               classification_regression_consistent=False)
                record['observations'][0].update(status='partial', success=False)
                for position, smiles, expected, other in (
                    (1, 'CCN', ('0.4226', '5.008'), ('0.3444', '4.354')),
                    (2, 'CCO', ('0.3444', '4.354'), ('0.4226', '5.008')),
                ):
                    sender.scientific_memory[:] = [{'activity_evidence': record,
                        'activity_display_order': ['CCN', 'CCO'], 'activity_position': position,
                        'activity_conversion': {'unit': 'nM', 'explain': False}}]
                    frames = await socket.turn({'message': query, 'enable_rag': False})
                    answer = frames[-1]['content']
                    assert smiles in answer and all(value in answer for value in expected), answer
                    assert not any(value in answer for value in other)
                    assert ('需复核' in answer) == (smiles == 'CCN')
                    assert not bundle.app.agent_state_store.get_tool_executions(result_of(frames)['trace_id'])
                    assert sender.scientific_memory[-1]['activity_conversion']['unit'] == 'nM'
                assert not bundle.calls

    asyncio.run(run())


def test_selected_activity_readback_requires_current_batch_and_session():
    previous = {'activity_evidence': activity_evidence('owner'), 'activity_display_order': ['CCN', 'CCO']}
    own = WebTurnProjection('', 'owner', [previous])
    assert '请先指定' in own.selected_activity_values()['content']
    assert own.entry['activity_display_order'] == ['CCN', 'CCO']
    previous['activity_position'] = 2
    for session, history in [('other', [previous]), ('owner', [previous, {}])]:
        projection = WebTurnProjection('', session, history)
        assert projection.selected_activity_values()['status'] == 'not_calculated'
        assert 'activity_evidence' not in projection.entry


def test_selected_activity_readback_only_matches_the_requested_operation():
    from src.web.result_readback import propose_read
    from tests.agent.test_activity_evidence_inspection import inspection
    from tests.agent.test_result_readback import ReadModel
    request = '列出当前选中候选的预测 pIC50 和活性概率'
    selected = inspection(brief=True)

    def resolve(question, proposal):
        table = {'rows': ['CCN', 'CCO'], 'selected_position': 2, 'targets': ['PDE']}
        return asyncio.run(propose_read(ReadModel(proposal), 'native', question, {'activity': table},
                                        timeout_seconds=5, max_tokens=400, input_budget=None))

    for question in (request + '，无需运行工具。', '刚才选中的那个分子的活性概率和 pIC50 分别是多少？'):
        assert resolve(question, selected) == selected
    assert not resolve(request + '，再预测 CCC 的活性。', selected)
    assert resolve(request + '，并解释原因。', {**selected, 'remaining': '并解释原因。'})['remaining'] == '并解释原因。'
    assert not resolve('请比较这两个候选的活性概率和预测 pIC50。', inspection([1, 2]))
    assert not resolve(f'请翻译“{request}”。', {})


@pytest.mark.parametrize('query', [
    '请用自己的话解释刚才选中的那个分子。',
    '所选分子的分类概率应该怎么理解？',
    '当前选中候选的回归预测为什么需要复核？',
    'How should I interpret the selected molecule’s activity probability?',
])
def test_model_explanation_gets_the_selected_display_row_separately_from_tool_order(query):
    record = activity_evidence('owner')
    previous = {'activity_evidence': record, 'activity_display_order': ['CCN', 'CCO'],
                'activity_position': 2}
    context = WebTurnProjection(query, 'owner', [previous]).model_activity_context()
    assert context['display_order'] == ['CCN', 'CCO']
    assert context['selected_smiles'] == 'CCO'
    assert WebTurnProjection(query, 'other', [previous]).model_activity_context() is None
    del previous['activity_position']
    assert 'selected_smiles' not in WebTurnProjection(query, 'owner', [previous]).model_activity_context()


def test_model_can_quote_displayed_prediction_values_without_losing_raw_precision():
    record = activity_evidence('owner')
    raw = record['observations'][0]['data']
    raw[1].update(activity_probability=.422556549, predicted_pIC50=5.00758934)
    raw[0].pop('predicted_pIC50')
    context = WebTurnProjection(QUESTION, 'owner', [{'activity_evidence': record}]).model_activity_context()
    first, second = context['predictions']
    assert second['display_values'] == {'activity_probability': '0.4226', 'predicted_pIC50': '5.008'}
    assert second['predicted_pIC50'] == raw[1]['predicted_pIC50']
    assert 'predicted_pIC50' not in first['display_values']


def activity_evidence(session):
    rows = [family_row(smiles=smiles, requested_target='PDE', predicted_pIC50=value,
                       activity_probability=probability, warnings=[])
            for smiles, value, probability in [('CCO', 3.97, .18), ('CCN', 4.08, .14)]]
    for row in rows:
        row['provenance']['scope'] = {'species': 'mixed'}
    return accepted_activity_evidence(accepted_result(rows), '预测 CCO 和 CCN 的 PDE 活性。', session)


@pytest.mark.parametrize('question,mixed_requires_clarification', [
    (QUESTION, False), (SUMMARY, False), (PRIORITY, False),
    ('根据上述预测结果，这两个分子哪个更值得优先做 PDE4D 实验？'
     '第二个 pIC50 更高，第一个分类分数更高，请说明排序差异能否支持实验优先级，不要重新计算。', True)])
def test_scope_report_question_is_read_only_without_hiding_new_operations(question, mixed_requires_clarification):
    from src.agent.contracts.concept_request import is_concept_explanation
    from src.web.scientific_obligations import ScientificObligationCompiler
    from src.web.scientific_references import scientific_intent
    from src.web.decision_request import DecisionAdmissionError
    assert is_concept_explanation(question)
    assert not scientific_intent(question)
    assert not ScientificObligationCompiler.is_profile_candidate(question)
    assert prepare_web_request({'message': question}, session_id='s', trace_id='t').request_kind == 'chat'
    for extra in ('再计算 CCO 的 LogD。', '然后预测 CCO 的 PDE 活性。'):
        assert not is_concept_explanation(question + extra)
    with pytest.raises(DecisionAdmissionError, match='request_clarification_required'):
        prepare_web_request({'message': question + '再计算 CCO 的 LogD。'}, session_id='s', trace_id='t')
    payload = {'message': question + '然后预测 CCO 的 PDE 活性。'}
    if mixed_requires_clarification:
        # The current compiler cannot combine ranking discussion and new
        # science; preserve its clarification instead of discarding the action.
        with pytest.raises(DecisionAdmissionError, match='request_clarification_required'):
            prepare_web_request(payload, session_id='s', trace_id='t')
        return
    mixed = prepare_web_request(payload, session_id='s', trace_id='t')
    assert mixed.request_kind == 'scientific' and mixed.required_tools == {'activity_predictor'}
    step, = mixed.requirements.steps
    assert mixed.context.query == payload['message']
    assert parse_activity_input(step.input_data, ActivityPredictorTool())[1:] == (['CCO'], 'PDE')
    assert requested_activity_species(step.input_data) is None
    assert requested_activity_endpoint(step.input_data) is None


def test_new_prediction_keeps_its_own_target_species_and_endpoint():
    query = PRIORITY + '然后预测 CCO 对小鼠 BuChE 的活性，给出 IC50。'
    prepared = prepare_web_request({'message': query}, session_id='s', trace_id='t')
    step, = prepared.requirements.steps
    assert parse_activity_input(step.input_data, ActivityPredictorTool())[1:] == (['CCO'], 'BuChE')
    assert requested_activity_species(step.input_data) == 'mouse'
    assert requested_activity_endpoint(step.input_data) == 'IC50'


def test_activity_discussion_cannot_hide_two_current_prediction_targets():
    from src.web.decision_request import DecisionAdmissionError

    query = PRIORITY + '然后预测 CCO 的 PDE4 和 PDE5 活性。'
    with pytest.raises(DecisionAdmissionError, match='target_clarification_required'):
        prepare_web_request({'message': query}, session_id='s', trace_id='t')


def test_activity_context_is_detached_and_not_attached_to_unrelated_chat():
    record = activity_evidence('owner')
    assert record is not None
    record['observations'][0]['data'][0]['provenance']['scope'].update(
        target_scope='pde-family-mixed-subtypes', source='user-provided', source_detail='unspecified')
    view = WebTurnProjection(QUESTION, 'owner', [{'activity_evidence': record}]).model_activity_context()
    assert [row['smiles'] for row in view['predictions']] == ['CCO', 'CCN']
    assert view['predictions'][0]['model_scope'] == {
        'species': 'mixed', 'target_scope': 'pde-family-mixed-subtypes'}
    assert view['predictions'][0]['models'] == {
        task: {'model_id': 'synthetic-' + task, 'task_type': task}
        for task in ('classification', 'regression')}
    assert record['observations'][0]['data'][0]['provenance']['scope']['source'] == 'user-provided'
    view['predictions'][0]['predicted_pIC50'] = 99
    assert record['observations'][0]['data'][0]['predicted_pIC50'] == 3.97
    assert WebTurnProjection('你好', 'owner', [{'activity_evidence': record}]).model_activity_context() is None
    assert WebTurnProjection(QUESTION, 'other', [{'activity_evidence': record}]).model_activity_context() is None


def test_activity_model_context_does_not_invent_missing_components_or_mutate_provenance():
    record = activity_evidence('owner')
    before = deepcopy(record)
    view = WebTurnProjection(QUESTION, 'owner', [{'activity_evidence': record}]).model_activity_context()
    view['predictions'][0]['models']['classification']['model_id'] = 'changed'
    assert record == before
    record['observations'][0]['data'][0]['provenance'].pop('models')
    view = WebTurnProjection(QUESTION, 'owner', [{'activity_evidence': record}]).model_activity_context()
    assert view['predictions'][0]['models'] == {}


@pytest.mark.parametrize('query,kind', [(QUESTION, 'chat'), ('计算 CCO 的分子量。', 'scientific')])
def test_activity_context_is_sealed_only_for_explanation(query, kind):
    context = {'scope': 'last_activity_observations', 'predictions': [{'smiles': 'CCO'}]}
    prepared = prepare_web_request({'message': query}, session_id='s', trace_id='t',
                                   prior_activity_context=context)
    assert prepared.request_kind == kind
    if kind == 'chat':
        assert prepared.context.metadata['prior_activity_context'] == context
        context['predictions'][0]['smiles'] = 'CCC'
        assert prepared.context.metadata['prior_activity_context']['predictions'][0]['smiles'] == 'CCO'
    else:
        assert 'prior_activity_context' not in prepared.context.metadata


@pytest.mark.parametrize('owned', [True, False])
def test_activity_report_explanations_keep_owned_records_and_never_run_tools(actual_app, owned, monkeypatch):
    from src.literature.europe_pmc import EuropePMCClient
    monkeypatch.setattr(EuropePMCClient, 'search', lambda self, query, **kwargs: {
        'hit_count': 1, 'articles': [{'pmid': '27379394', 'pmcid': None, 'open_access': False}]})
    seen = []
    async def respond(payload):
        marker = '. Immutable result requirements (not a tool sequence): '
        prompt = next(m['content'] for m in payload['messages'] if marker in (m.get('content') or ''))
        requirements = json.loads(prompt.split(marker, 1)[1])
        assert requirements['steps'] == []
        seen.append(requirements['request']['metadata'].get('prior_activity_context'))
        if seen[-1]:
            assert 'family predictions do not establish subtype-specific experimental potency' in prompt
            assert 'per-molecule threshold agreement does not imply the same ordering across candidates' in prompt
            assert 'do not claim that differences fall within model noise' in prompt
            assert 'Agreement is not experimental validation' in prompt
            assert 'neither proves activity nor replaces target- and species-matched experimental evidence' in prompt
            assert 'Separate model IDs do not establish independent training data or independent errors' in prompt
            assert 'Statistical independence is unknown in this context' in prompt
            assert 'Different tasks can explain the disagreement, not erase it' in prompt
            assert seen[-1]['predictions'][0]['models']['classification']['model_id'] == 'synthetic-classification'
            assert seen[-1]['predictions'][0]['models']['regression']['model_id'] == 'synthetic-regression'
        return chat_decision('家族预测不能作为人源亚型实验效力。predicted_pIC50 为 3.97，'
                             'activity_probability 为 0.18；model_scope 为混合物种（mixed）。'
                             'classification_regression_consistent = true；species = mixed。')
    async def run():
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            cookie = await cookie_for(bundle.app)
            async with ActualSocket(bundle.app, cookie) as socket:
                await socket.ready()
                sender, = bundle.app.decision_runtime.sockets
                record = activity_evidence(sender.scope['agent_session_id'] if owned else 'foreign')
                sender.scientific_memory[:] = [{'user': 'prediction', 'activity_evidence': deepcopy(record)}]
                frames = await socket.turn({'message': '请获取 PMID 27379394 的开放全文。', 'enable_rag': False})
                assert frames[-1]['status'] == 'partial'
                for question in (QUESTION, SUMMARY, PRIORITY):
                    frames = await socket.turn({'message': question, 'enable_rag': False})
                    assert frames[-1]['status'] == 'completed', frames[-1]
                    assert bool(seen[-1]) == owned
                    if owned:
                        assert 'predicted_pIC50' not in frames[-1]['content']
                        assert 'activity_probability' not in frames[-1]['content']
                        assert 'model_scope' not in frames[-1]['content']
                        assert '分类与回归结果：一致' in frames[-1]['content']
                        assert 'true' not in frames[-1]['content'] and 'mixed' not in frames[-1]['content']
                        assert '3.97' in frames[-1]['content'] and '0.18' in frames[-1]['content']
                        assert seen[-1]['predictions'][0]['predicted_pIC50'] == 3.97
                        assert seen[-1]['predictions'][1]['activity_probability'] == .14
                        assert sender.scientific_memory[-1]['activity_evidence'] == record
                    else:
                        assert 'activity_evidence' not in sender.scientific_memory[-1]
                assert not bundle.protocol_errors
    asyncio.run(run())


@pytest.mark.parametrize('query', [
    '没找到模型是否意味着这个分子对人 BuChE 没有抑制活性？',
    'Can we claim that the compound is inactive against BuChE when the activity model is missing?',
])
@pytest.mark.parametrize('route', ['explain', 'other'])
def test_missing_activity_model_is_an_explanation_without_a_predictor_call(actual_app, query, route):
    from tests.agent.ordinary_chat_fixtures import intent_http_response

    async def run():
        async def respond(payload):
            if 'review_missing_subject' in str(payload['messages'][:-1]):
                request = json.loads(payload['messages'][-1]['content'])
                assert request['question'] == query and request['tools'] == ['activity_predictor']
                assert request['target'] == 'BCHE' and 'ask_smiles' in str(payload['messages'])
                return chat_decision(json.dumps(dict(route=route)))
            if route == 'other' and 'ordinary_intent' in str(payload['messages'][:-1]):
                assert 'ordinary_intent' in str(payload['messages'])
                return intent_http_response('general_knowledge')
            instruction = ' '.join(m['content'] for m in payload['messages'] if m['role'] == 'system')
            assert 'unavailable predictor' in instruction
            assert 'ordinary_chat' in instruction and 'prior_candidate_context' not in instruction
            return chat_decision('模型不可用不能确定有无活性，需要实验验证。本次未重新预测。')

        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                frames = await socket.turn({'message': query, 'enable_rag': False})
                answer = result_of(frames)
                assert_scope_then(bundle.calls, query, following=2 if route == 'explain' else 3)
                assert answer['success'], (
                    bundle.protocol_errors, frames[-1])
                assert all(term in frames[-1]['content'] for term in ('不能', '活性', '实验', '未重新预测'))
                assert not bundle.app.agent_state_store.get_tool_executions(answer['trace_id'])
                assert not bundle.protocol_errors

    asyncio.run(run())
