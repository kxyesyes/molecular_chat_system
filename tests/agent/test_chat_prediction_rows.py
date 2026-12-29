"""A prediction may consume a verified row from the same homepage chat."""
import asyncio
import json

import pytest

from tests.agent.test_web_decision_runtime import ActualSocket, actual_app, cookie_for, result_of


@pytest.mark.parametrize('followup,name,step', [
    ('第二个能不能穿过血脑屏障？', 'admet_predictor', 'admet'),
    ('第二个在人源 BuChE 上表现怎么样？', 'activity_predictor', 'activity_prediction'),
    ('第二个的潜在作用对象有哪些？', 'reverse_target_predictor', 'reverse_target_prediction'),
])
def test_prediction_uses_original_display_order_and_session(actual_app, monkeypatch, followup, name, step):
    from src.agent.tools import get_core_tools
    from src.agent.tools.activity_predictor_tool import ActivityPredictorTool
    from src.agent.tools.reverse_target_tool import ReverseTargetTool
    from src.admet.predictor import ADMETPredictor

    monkeypatch.setattr('src.agent.tools.get_all_tools', lambda model, **kw:
                        [*get_core_tools(model), ActivityPredictorTool(), ReverseTargetTool()])
    target = {'admet_predictor': ADMETPredictor, 'activity_predictor': ActivityPredictorTool,
              'reverse_target_predictor': ReverseTargetTool}[name]
    calls = []

    def unavailable(_self, value, **kw):
        calls.append(value)
        return {'tool_name': name, 'success': False, 'data': [], 'error': 'service unavailable'}

    monkeypatch.setattr(target, 'execute', unavailable)

    async def scenario():
        async def respond(payload):
            message = payload['messages'][-1]['content']
            if '"subjects":' in message and (subjects := json.loads(message).get('subjects')):
                compare = len(subjects) == 2
                return dict(version='1', action='tool', tool_name='property_calculator' if compare else name,
                            purpose='回答用户本轮问题', arguments={'subject_ids': list(subjects)})
            if not calls:
                return dict(version='1', action='tool', tool_name=name, purpose='执行预测',
                            arguments={'step_ref': step})
            return dict(version='1', action='clarify', question='预测暂不可用。', missing_fields=['model'])

        async with actual_app(ordinary_policy=None, respond=respond) as b:
            async with ActualSocket(b.app, await cookie_for(b.app)) as owner:
                await owner.ready()
                if name == 'admet_predictor':
                    old = result_of(await owner.turn({'message': 'CCCC、CO，哪种块头更大？'}))
                    assert old['status'] == 'completed' and 'CCCC' in old['final_answer']
                initial = result_of(await owner.turn({'message': 'CCO、CCN，哪种块头更大？'}))
                assert initial['status'] == 'completed' and 'CCN' in initial['final_answer']
                if name == 'admet_predictor':
                    invalid = result_of(await owner.turn({'message': '第三个能不能穿过血脑屏障？'}))
                    assert invalid['status'] == 'rejected' and not calls
                result = result_of(await owner.turn({'message': followup}))
                assert len(calls) == 1, result['final_answer']
                if name == 'activity_predictor':
                    assert calls[0]['query'] == followup
                    assert calls[0]['smiles'] == ['CCN']
                else:
                    assert calls[0] == 'CCN'
            async with ActualSocket(b.app, await cookie_for(b.app)) as other:
                await other.ready()
                await other.turn({'message': followup})
                assert len(calls) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize('query,tool,proposed,rows', [
    ('第二个能不能穿过血脑屏障？', 'admet_predictor', ['CCO'], {'2': 'CCN'}),
    ('第二个能不能穿过血脑屏障？', 'admet_predictor', ['CCN'], {'1': 'CCN'}),
    ('第二个能不能穿过血脑屏障？请保存结果。', 'admet_predictor', ['CCN'], {'2': 'CCN'}),
    ('第二个在人源 BuChE 上的 pIC50 和 EC50 怎样？', 'activity_predictor', ['CCN'], {'2': 'CCN'}),
    ('第二个在人源和小鼠 BuChE 上表现怎么样？', 'activity_predictor', ['CCN'], {'2': 'CCN'}),
    ('请用 3D 药效团预测第二个的潜在作用对象。', 'reverse_target_predictor', ['CCN'], {'2': 'CCN'}),
])
def test_row_resolution_preserves_original_constraints(query, tool, proposed, rows):
    from src.web.decision_request import DecisionAdmissionError
    from src.web.web_request import prepare_web_request

    with pytest.raises(DecisionAdmissionError):
        prepare_web_request({'message': query}, session_id='owner', trace_id='trace',
                            prediction_tool=tool, prediction_smiles=proposed, prediction_rows=rows)


def test_web_frame_cannot_supply_displayed_rows():
    from src.web.decision_request import DecisionAdmissionError
    from src.web.web_request import prepare_web_request

    with pytest.raises(DecisionAdmissionError):
        prepare_web_request({'message': '第二个能不能穿过血脑屏障？', 'prediction_rows': {'2': 'CCN'}},
                            session_id='other', trace_id='trace')


@pytest.mark.parametrize('query,tool,expected', [
    ('CCO、CCN，第二个能否进脑？', 'admet_predictor', ['CCN']),
    ('CCO、CCN、CCC，第二个到第三个能否进脑？', 'admet_predictor', ['CCN', 'CCC']),
    ('Please consider CCO and CCN; can the second molecule cross the blood-brain barrier?', 'admet_predictor', ['CCN']),
    ('CCO、CCN、CCC，第三个和第一个在人源 BuChE 上表现怎么样？', 'activity_predictor', ['CCC', 'CCO']),
    ('CCO、CCN，第二个的潜在作用对象有哪些？', 'reverse_target_predictor', ['CCN']),
])
def test_prediction_selects_only_requested_rows_of_current_list(query, tool, expected):
    from src.web.decision_request import DecisionAdmissionError
    from src.web.web_request import prepare_web_request

    def prepare(smiles):
        return prepare_web_request({'message': query}, session_id='s', trace_id='t',
                                   prediction_tool=tool, prediction_smiles=smiles)

    (step,) = prepare(expected).requirements.steps
    assert (list(step.input_data['smiles']) if tool == 'activity_predictor'
            else step.input_data.splitlines()) == expected
    with pytest.raises(DecisionAdmissionError):
        prepare(['CCO', 'CCN', 'CCC'] if len(expected) > 1 else ['CCO', 'CCN'])


@pytest.mark.parametrize('query', [
    'CCO、CCN，上一批的第二个能否进脑？',
    'CCO、CCN，第三个能否进脑？',
    'CCO、CCN，第二个和其他分子能否进脑？',
    'CCO、CCN、CCC，第三个到第一个能否进脑？',
    'CCO、CCN，第一个到第二个除外，预测 ADMET。',
])
def test_unclear_or_invalid_current_rows_never_authorize_a_partial_prediction(query):
    from src.web.decision_request import DecisionAdmissionError
    from src.web.web_request import prepare_web_request

    for proposal in (['CCN'], ['CCO', 'CCN'], ['CCO', 'CCN', 'CCC'], ['CCO', 'CCC']):
        with pytest.raises(DecisionAdmissionError):
            prepare_web_request({'message': query}, session_id='s', trace_id='t',
                                prediction_tool='admet_predictor', prediction_smiles=proposal)


def test_explicit_prediction_routes_respect_current_row_subset():
    from src.web.scientific_obligations import ScientificObligationCompiler
    from src.web.web_request import prepare_web_request

    query = 'CCO、CCN，仅预测第二个的 ADMET。'
    plan = ScientificObligationCompiler().compile(query)
    assert plan.status == 'ready' and plan.smiles == 'CCN'
    assert not ScientificObligationCompiler.is_profile_candidate('CCO、CCN，仅预测第二个能否进脑？')
    for q, name in ((query, 'admet_predictor'),
                    ('CCO、CCN，仅预测第二个对 BuChE 的活性。', 'activity_predictor'),
                    ('CCO、CCN，仅对第二个反向寻靶。', 'reverse_target_predictor')):
        (step,) = prepare_web_request({'message': q}, session_id='s', trace_id='t').requirements.steps
        assert step.tool_name == name
        assert (list(step.input_data['smiles']) if name == 'activity_predictor'
                else step.input_data.splitlines()) == ['CCN']


@pytest.mark.parametrize('query', [
    'CCO、CCN、CCC，第二个除外，都预测 ADMET。',
    'CCO、CCN、CCC，第二个先跳过，只预测其它分子的 ADMET。',
])
def test_excluded_candidate_is_never_sent_to_prediction(query):
    from src.web.scientific_obligations import ScientificObligationCompiler
    from src.web.web_request import prepare_web_request

    plan = ScientificObligationCompiler().compile(query)
    assert plan.status == 'ready' and plan.smiles.splitlines() == ['CCO', 'CCC']
    step, = prepare_web_request({'message': query}, session_id='s', trace_id='t').requirements.steps
    assert step.input_data.splitlines() == ['CCO', 'CCC']


def test_lipinski_followup_counts_backwards_from_the_current_display():
    from src.web.property_rows import descriptor_completion_subject
    from src.web.result_readback import descriptor_work_offer
    from src.web.scientific_obligations import ScientificObligationCompiler

    order = ['CCO', 'CCN', 'CCC', 'CCCC']
    context = {'batch_property_evidence': {'session_id': 'owner', 'evidence_id': 'batch',
                                           'rows': [{'smiles': s} for s in order]}}
    query = '检查倒数第二个分子的 Lipinski 规则。'
    offer = descriptor_work_offer(query, {'rows': order}, context, card=False)
    assert offer['complete_descriptor']['operations'] == ['values', 'lipinski']
    assert offer['complete_descriptor']['position'] == 3
    position = offer['complete_descriptor']['position']
    assert descriptor_completion_subject(context, position, 'other') is None
    smiles = descriptor_completion_subject(context, position, 'owner')
    plan = ScientificObligationCompiler().compile_bound_descriptors(query, 'drug_likeness_assessment', [smiles])
    assert plan.status == 'ready' and plan.smiles == 'CCC'


def test_history_prediction_range_cannot_omit_middle_rows():
    from src.web.decision_request import DecisionAdmissionError
    from src.web.web_request import prepare_web_request

    query = '第一个到第三个能不能穿过血脑屏障？'
    def prepare(smiles, rows):
        return prepare_web_request({'message': query}, session_id='s', trace_id='t',
                                   prediction_tool='admet_predictor', prediction_smiles=smiles, prediction_rows=rows)
    selected = ['CCO', 'CCN', 'CCC']
    step, = prepare(selected, dict(zip(('1', '2', '3'), selected))).requirements.steps
    assert step.input_data.splitlines() == selected
    with pytest.raises(DecisionAdmissionError):
        prepare(['CCO', 'CCC'], {'1': 'CCO', '3': 'CCC'})


@pytest.mark.parametrize('query,positions', [
    ('倒数第二个能不能穿过血脑屏障？', [3]),
    ('第二个除外，都预测一下能否进脑？', [1, 3, 4]),
])
def test_history_prediction_uses_complete_display_size(query, positions):
    from src.web.web_request import prepare_web_request

    display = ['CCO', 'CCN', 'CCC', 'CCCC']
    rows = {str(i): display[i - 1] for i in positions}
    step, = prepare_web_request({'message': query}, session_id='s', trace_id='t',
                                prediction_tool='admet_predictor', prediction_smiles=list(rows.values()),
                                prediction_rows=rows, prediction_row_count=len(display)).requirements.steps
    assert step.input_data.splitlines() == list(rows.values())


def test_row_bounds_do_not_turn_an_invalid_selection_into_a_single_molecule():
    from src.web.scientific_obligations import ScientificObligationCompiler
    from src.agent.contracts.displayed_row import displayed_row_position, descriptor_positions

    assert descriptor_positions('第一到第三个分子', 4) == [1, 2, 3]
    assert displayed_row_position('倒数第二个', count=4) == 3
    assert ScientificObligationCompiler().compile('CCO，第一个除外，预测 ADMET。').status != 'ready'


def test_scoped_prohibition_predicts_only_the_remaining_molecule():
    from src.web.scientific_obligations import ScientificObligationCompiler
    from src.web.default_tool_selection import eligible_default_question
    from src.web.web_request import prepare_web_request

    followup = '第二个到第三个不要预测，预测剩下的 ADMET。'
    current = 'CCO、CCN、CCC，' + followup
    assert ScientificObligationCompiler().compile(current).smiles == 'CCO'
    assert eligible_default_question(followup)
    for q, binding in [(current, {}), (followup, dict(
            prediction_tool='admet_predictor', prediction_smiles=['CCO'],
            prediction_rows={'1': 'CCO'}, prediction_row_count=3))]:
        step, = prepare_web_request({'message': q}, session_id='s', trace_id='t', **binding).requirements.steps
        assert step.input_data == 'CCO'


@pytest.mark.parametrize('followup', [
    '第二个不要跳过，都预测 ADMET。',
    '跳过第二个以外的，预测 ADMET。',
    '第一个除外，第三个也除外，预测 ADMET。',
    '第二个不要预测 ADMET。',
])
def test_ambiguous_or_prohibited_rows_cannot_authorize_a_prediction(followup):
    from src.agent.contracts.displayed_row import descriptor_positions
    from src.web.decision_request import DecisionAdmissionError
    from src.web.default_tool_selection import eligible_default_question
    from src.web.scientific_obligations import ScientificObligationCompiler
    from src.web.web_request import prepare_web_request

    assert ScientificObligationCompiler().compile('CCO、CCN、CCC，' + followup).status != 'ready'
    assert not eligible_default_question(followup)
    with pytest.raises(ValueError, match='prediction_row_clarification_required'):
        descriptor_positions(followup, 3)
    with pytest.raises(DecisionAdmissionError):
        prepare_web_request({'message': followup}, session_id='s', trace_id='t', prediction_tool='admet_predictor',
                            prediction_smiles=['CCN'], prediction_rows={'2': 'CCN'}, prediction_row_count=3)


def test_descriptor_plan_does_not_compute_an_excluded_molecule():
    from src.web.scientific_obligations import ScientificObligationCompiler
    plan = ScientificObligationCompiler().compile('CCO、CCN、CCC，第二个除外，都计算分子量。')
    assert plan.status == 'ready' and plan.smiles.splitlines() == ['CCO', 'CCC']


def test_new_prediction_list_takes_precedence_over_previous_display(actual_app, monkeypatch):
    from src.admet.predictor import ADMETPredictor

    calls = []
    proposed = []
    def unavailable(self, smiles):
        calls.append(smiles)
        return {'tool_name': 'admet_predictor', 'success': False, 'data': [], 'error': 'service unavailable'}
    monkeypatch.setattr(ADMETPredictor, 'execute', unavailable)

    async def scenario():
        async def respond(payload):
            msg = payload['messages'][-1]['content']
            if '"subjects":' in msg:
                request = json.loads(msg)
                if request['query'].startswith('CO、'):
                    return dict(version='1', action='tool', tool_name='property_calculator', purpose='比较分子',
                                arguments={'subject_ids': list(request['subjects'])})
                assert list(request['subjects'].values()) == ['CCO', 'CCN']
                proposed.append(request['query'])
                return dict(version='1', action='tool', tool_name='admet_predictor', purpose='检查第二个分子',
                            arguments={'subject_ids': ['smiles:2']})
            if not calls:
                return dict(version='1', action='tool', tool_name='admet_predictor', purpose='预测',
                            arguments={'step_ref': 'admet'})
            return dict(version='1', action='clarify', question='预测服务不可用。', missing_fields=['model'])
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                old = result_of(await ws.turn({'message': 'CO、CCC，哪种块头更大？'}))
                assert old['status'] == 'completed'
                question = 'CCO、CCN，仅预测第二个能否进脑？'
                result = result_of(await ws.turn({'message': question}))
                assert proposed == [question], result['final_answer']
                assert calls == ['CCN'], result['final_answer']
    asyncio.run(scenario())
