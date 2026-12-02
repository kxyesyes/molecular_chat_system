"""The ordinary socket may admit a supplied measurement without creating a prediction."""
from copy import deepcopy

import pytest

from src.agent.contracts.decision import ClarifyDecision, FinishDecision, ToolDecision
from src.agent.decision_transport import DecisionResponse
from src.agent.persistence import SQLiteAgentStateStore
from tests.agent.pi_web_support import PlannedWebModel, cleanup_web_handlers, make_web_handler, run_web_turn
from tests.agent.test_browser_evidence_followup import SyntheticActivity, prediction


MEASURED = '这份实验把半数抑制浓度记成 25 nM，换成 pIC50 写多少？'
CONCEPT = '不需要做预测，只解释 pIC50 为什么和浓度朝相反方向变化'
PREDICT = '预测 CCO 对 BuChE 的 pIC50'
EXPLANATION = 'pIC50 等于以 mol/L 为单位的 IC50 的负常用对数。浓度越低，负对数越大。'


class QuantityModel(PlannedWebModel):
    def __init__(self, decisions):
        super().__init__()
        self.decisions = iter(decisions)
        self.intent_calls = []

    async def decide(self, messages, **kwargs):
        if 'interpret_activity' not in messages[0]['content']:
            return await super().decide(messages, **kwargs)
        self.intent_calls.append(deepcopy(messages))
        decision = next(self.decisions)
        return DecisionResponse(decision, None, 'quantity-intent', {'request_attempts': 1})


def interpret(**args):
    return ToolDecision(version='1', action='tool', tool_name='interpret_activity',
                        arguments=args, purpose='识别本轮交付要求')


def test_quoted_prohibition_about_a_target_is_preserved():
    from src.web.activity_quantity import interpret_quantity
    query = '预测 CCO 的 pIC50，不要给 PDE 的数值。'
    intent = interpret_quantity(interpret(prediction=query), query)
    assert intent.status == 'partial' and intent.pending_prediction is None and intent.prediction is None


@pytest.mark.parametrize('query,decision,expected', [
    (MEASURED, interpret(measurement=dict(quantity='IC50', reading='25 nM', output='pIC50')), '7.6021'),
    (CONCEPT, FinishDecision(version='1', action='finish', response_kind='chat',
                             text=EXPLANATION, evidence_ids=[]), '负常用对数'),
    ('我需要 CCO 的 pIC50 预测。', interpret(prediction='我需要 CCO 的 pIC50 预测。'), '靶点'),
    ('请预测 BuChE 的 pIC50。', interpret(prediction='请预测 BuChE 的 pIC50。'), 'SMILES'),
])
def test_ordinary_quantity_intent_precedes_tool_obligations(tmp_path, query, decision, expected):
    model = QuantityModel([decision])
    activity = SyntheticActivity([])
    handler = make_web_handler([activity], SQLiteAgentStateStore(tmp_path / 'q.sqlite'), model=model)
    complete, _ = run_web_turn(handler, query)
    assert expected in complete['content'] and not activity.calls, complete['content']
    assert len(model.intent_calls) == 1
    assert query in model.intent_calls[0][-1]['content']


def test_ordinary_conversion_and_an_independent_prediction_are_both_delivered(tmp_path):
    measure = dict(quantity='IC50', reading='25 nM', output='pIC50')
    model = QuantityModel([interpret(measurement=measure, prediction=PREDICT),
                           FinishDecision(version='1', action='finish', response_kind='chat',
                                          text=EXPLANATION, evidence_ids=[])])
    activity = SyntheticActivity([prediction('CCO', 4.8)])
    handler = make_web_handler([activity], SQLiteAgentStateStore(tmp_path / 'mixed.sqlite'), model=model)
    history = []
    query = f'实验 IC50 是 25 nM，请换成 pIC50；同时{PREDICT}。'
    result, _ = run_web_turn(handler, query, history, 'mixed', result_format='summary_details_v1')
    assert result['status'] == 'completed' and len(activity.calls) == 1, result['content']
    assert all(word in result['content'] for word in ('7.6021', '4.8', '提供', '预测', 'CCO')), result['content']
    after, _ = run_web_turn(handler, CONCEPT, history, 'mixed')
    assert '负常用对数' in after['content'] and len(activity.calls) == 1
    assert '4.8' not in str(model.intent_calls[-1])


@pytest.mark.parametrize('available,measurement_first,labelled', [(True, True, False), (False, True, False),
    (True, False, False), (True, True, True)], ids=['available', 'unavailable', 'prediction-first', 'labelled'])
def test_valid_mixed_proposal_executes_once_without_requesting_a_second_decision(tmp_path, available, measurement_first, labelled):
    from src.agent.tools.activity_input import parse_activity_input
    from src.agent.tools.base_tool import BaseMolecularTool
    prediction_clause = ('让模型估一下乙胺（SMILES：CCN）对 BuChE 的 pIC50'
                         if labelled else '用活性模型预测 CCN 对 BuChE 的 pIC50')
    measurement = '实验 IC50 为 25 nM，请换成 pIC50'
    ordered = (measurement, prediction_clause) if measurement_first else (prediction_clause, measurement)
    query = '；同时'.join(ordered) + '。'

    class Model(PlannedWebModel):
        async def decide(self, messages, **kwargs):
            self.messages.append(deepcopy(messages))
            if len(self.messages) == 1 and 'interpret_activity' in messages[0]['content']:
                decision = interpret(measurement=dict(quantity='IC50', reading='25 nM', output='pIC50'),
                                     prediction=prediction_clause)
            else:
                decision = ClarifyDecision(version='1', action='clarify', question='请提供分子和靶点。',
                                           missing_fields=['SMILES', 'target'])
            return DecisionResponse(decision, None, 'mixed-quantity-call', {'request_attempts': 1})

    model = Model()
    row = prediction('CCN', 4.8)

    class UnavailableActivity(SyntheticActivity):
        def execute(self, query):
            self.calls.append(deepcopy(query))
            return dict(success=False, status='unavailable', message='活性模型当前不可用。', data=None)

    activity = SyntheticActivity([row]) if available else UnavailableActivity([])
    store = SQLiteAgentStateStore(tmp_path / 'single-decision.sqlite')
    handler = make_web_handler([activity], store, model=model)
    answer, _ = run_web_turn(handler, query, result_format='summary_details_v1')

    assert len(model.messages) == 1 and len(activity.calls) == 1
    _, structures, target = parse_activity_input(activity.calls[0], BaseMolecularTool('test', ''))
    assert structures == ['CCN'] and target.casefold() == 'buche'
    assert all(word in answer['content'] for word in ('提供', '25 nM', '7.6021')), answer
    audit = store.get_run(answer['trace_id'])['metadata']['decision_loop']
    assert audit['model_requests'] == 0 and audit['decision_source'] == 'server_admission'
    execution, = store.get_tool_executions(answer['trace_id'])
    assert execution['tool_name'] == 'activity_predictor'
    if not available:
        assert answer['status'] == 'partial' and '4.8' not in answer['content'], answer
        assert execution['output']['success'] is False
        return
    assert answer['status'] == 'completed' and execution['error'] is None, answer
    assert all(word in answer['content'] for word in ('预测', 'CCN', 'BuChE', '4.8'))
    saved, = execution['output']['data']
    assert (saved['smiles'], saved['requested_target'], saved['predicted_pIC50']) == ('CCN', 'BuChE', 4.8)
    assert saved['provenance']['request']['identity'] == row['provenance']['request']['identity']


@pytest.mark.parametrize('omitted', ['和对 EGFR 的 pIC50', '和对 PDE 的 pIC50', '，并预测 CCO 对 PDE 的 pIC50',
                                    '，并对 CCO 做同样预测', '和对 FAK99 的 pIC50'],
                         ids=['unsupported-target', 'second-supported-target', 'second-molecule-and-target',
                              'second-molecule', 'unregistered-target'])
def test_mixed_prediction_cannot_execute_a_truncated_target_or_molecule_list(tmp_path, omitted):
    quoted = '用活性模型预测 CCN 对 BuChE 的 pIC50'
    query = f'实验 IC50 为 25 nM，请换成 pIC50；同时{quoted}{omitted}。'
    model = QuantityModel([interpret(measurement=dict(quantity='IC50', reading='25 nM', output='pIC50'),
                                     prediction=quoted)])
    activity = SyntheticActivity([prediction('CCN', 4.8)])
    store = SQLiteAgentStateStore(tmp_path / 'truncated-prediction.sqlite')
    handler = make_web_handler([activity], store, model=model)
    answer, _ = run_web_turn(handler, query, result_format='summary_details_v1')

    assert not activity.calls, activity.calls
    assert not store.get_tool_executions(answer['trace_id'])
    assert answer['status'] == 'partial' and '7.6021' in answer['content'] and '4.8' not in answer['content']


@pytest.mark.parametrize('query,expected_target', [
    ('预测 CCN 对 BuChE 的 pIC50 和对 PDE 的 pIC50 并把实验 IC50 = 25 nM 换算成 pIC50。', 'PDE'),
    ('CCO 对 PDE 的实验 IC50 为 25 nM，请换成 pIC50；预测 CCN 对 BuChE 的 pIC50。结果标上 CCN 和 BuChE。', None),
])
def test_only_new_prediction_inputs_require_clarification(query, expected_target):
    from src.web.activity_quantity import interpret_quantity
    clause = '预测 CCN 对 BuChE 的 pIC50'
    decision = interpret(measurement=dict(quantity='IC50', reading='25 nM', output='pIC50'), prediction=clause)
    intent = interpret_quantity(decision, query)
    assert '7.6021' in intent.text
    if expected_target:
        assert intent.status == 'partial' and intent.prediction is None and expected_target in intent.text
    else:
        assert intent.status == 'completed' and intent.prediction == clause


@pytest.mark.parametrize('query', [MEASURED, CONCEPT])
def test_finish_cannot_supply_an_unverified_endpoint_result(tmp_path, query):
    claim = FinishDecision(version='1', action='finish', response_kind='chat',
                           text='实测 pIC50 为 9.987。', evidence_ids=[])
    model = QuantityModel([claim, claim])
    activity = SyntheticActivity([])
    handler = make_web_handler([activity], SQLiteAgentStateStore(tmp_path / 'claim.sqlite'), model=model)
    response, _ = run_web_turn(handler, query)
    assert '9.987' not in response['content'] and not activity.calls


@pytest.mark.parametrize('query,reading,expected', [
    ('测得的是 IC50 大于 25 nM。对应的 pIC50 边界怎么写？', '>25 nM', 'pIC50 < 7.6021'),
    ('我的检测记录是 IC50 < 100 nM。放到负对数标度上，应该报哪一边的界限？', '<100 nM', 'pIC50 > 7.0000'),
])
@pytest.mark.parametrize('repeated_finish', [False, True])
def test_numeric_finish_cannot_hide_a_bound_or_supply_its_value(tmp_path, query, reading, expected, repeated_finish):
    draft = FinishDecision(version='1', action='finish', response_kind='chat',
                           text='据此 pIC50 = 9.987。', evidence_ids=[])
    second = draft if repeated_finish else interpret(measurement=dict(quantity='IC50', reading=reading, output='pIC50'))
    model = QuantityModel([draft, second])
    activity = SyntheticActivity([])
    handler = make_web_handler([activity], SQLiteAgentStateStore(tmp_path / 'bound.sqlite'), model=model)
    answer, _ = run_web_turn(handler, query)
    assert answer['status'] == 'completed' and expected in answer['content'] and '9.987' not in answer['content']
    assert len(model.intent_calls) == 2 and not activity.calls
    assert query in str(model.intent_calls[1]) and '9.987' not in str(model.intent_calls[1])


@pytest.mark.parametrize(('query', 'reading', 'unit', 'output', 'expected'), [
    ('抄录的原表把数值列放在左边，写作 0.04 μM ≥ IC50。负对数标度那一栏应当保留怎样的范围？',
     'IC50 ≤ 0.04 μM', 'μM', 'pIC50', 'pIC50 ≥ 7.3979'),
    ('附表里的 pIC50 > 7。若想改用 nM 填这一栏，应报什么界限？',
     'pIC50 > 7', None, 'nM', 'IC50 < 100 nM'),
])
def test_revision_offers_source_bound_measurement_without_accepting_a_prose_result(query, reading, unit, output, expected):
    import asyncio
    import json
    from src.web.activity_quantity import request_activity_intent

    class Model:
        calls = 0

        async def decide(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                decision = FinishDecision(version='1', action='finish', response_kind='chat',
                                          text='pIC50 = 9.987', evidence_ids=[])
            else:
                assert '9.987' not in str(messages)
                request = json.loads(messages[-1]['content'])
                assert request['query'] == query
                basis = request['measurement_options']
                assert basis['unit'] == unit and basis['reading'] == reading
                assert output in basis['outputs']
                decision = interpret(measurement=dict(quantity=basis['quantity'], reading=basis['reading'], output=output))
            return DecisionResponse(decision, None, 'test', {})

    model = Model()
    intent = asyncio.run(request_activity_intent(model, 'native', query, timeout_seconds=3, max_tokens=1200,
        input_budget=dict(max_chars=20000, history_max_chars=0, history=[])))
    assert intent.status == 'completed' and expected in intent.text and '9.987' not in intent.text
    assert model.calls == 2 and intent.prediction is None


def test_reviewing_numeric_finish_preserves_an_independent_prediction(tmp_path):
    query = f'实验 IC50 是 25 nM，请换成 pIC50；同时{PREDICT}。'
    draft = FinishDecision(version='1', action='finish', response_kind='chat', text='pIC50 为 9.987。', evidence_ids=[])
    model = QuantityModel([draft, interpret(measurement=dict(quantity='IC50', reading='25 nM', output='pIC50'),
                                            prediction=PREDICT)])
    activity = SyntheticActivity([prediction('CCO', 4.8)])
    handler = make_web_handler([activity], SQLiteAgentStateStore(tmp_path / 'mixed-finish.sqlite'), model=model)
    answer, _ = run_web_turn(handler, query, result_format='summary_details_v1')
    assert answer['status'] == 'completed' and '7.6021' in answer['content'] and '4.8' in answer['content']
    assert len(activity.calls) == 1 and len(model.intent_calls) == 2 and '9.987' not in answer['content']


@pytest.mark.parametrize('query,draft', [
    ('测得 IC50 为 25 nM，换算成 pIC50。', '答案是 9.987。'),
    ('实验 IC50 为 25 nM，换成 pIC50；同时预测另一个分子的活性。', 'pIC50 = 9.987。'),
])
def test_repeated_finish_does_not_drop_unresolved_work(tmp_path, query, draft):
    claim = FinishDecision(version='1', action='finish', response_kind='chat', text=draft, evidence_ids=[])
    model = QuantityModel([claim, claim])
    activity = SyntheticActivity([])
    handler = make_web_handler([activity], SQLiteAgentStateStore(tmp_path / 'unresolved.sqlite'), model=model)
    answer, _ = run_web_turn(handler, query)
    assert answer['status'] == 'partial' and '7.6021' not in answer['content'] and '9.987' not in answer['content']
    assert len(model.intent_calls) == 2 and not activity.calls


@pytest.mark.parametrize('extra', ['', '；同时计算该读数的 pIC50', '；另外预测 CCO 对 PDE 的活性', '并把这个数换算出来'])
def test_numeric_background_does_not_hide_an_explanation_or_other_work(tmp_path, extra):
    query = '报告的 IC50 是 25 nM。我关心的是概念：为什么 pIC50 越大，对应的半数抑制浓度越小' + extra + '？'
    claim = FinishDecision(version='1', action='finish', response_kind='chat', text='pIC50 = 9.987。', evidence_ids=[])
    model = QuantityModel([claim, claim])
    activity = SyntheticActivity([])
    handler = make_web_handler([activity], SQLiteAgentStateStore(tmp_path / 'background.sqlite'), model=model)
    answer, _ = run_web_turn(handler, query)
    assert not activity.calls and '9.987' not in answer['content'] and '7.6021' not in answer['content']
    if extra:
        assert answer['status'] == 'partial'
    else:
        assert answer['status'] == 'completed' and '负常用对数' in answer['content'] and '浓度越低' in answer['content']


@pytest.mark.parametrize('entry', ['ordinary', 'goal'])
@pytest.mark.parametrize('repeat_error', [False, True])
def test_quantity_repairs_a_malformed_native_decision_once_before_any_tool(entry, repeat_error):
    import asyncio
    from src.agent.contracts import AgentErrorCode, AgentExecutionError
    from src.agent.tooling.factory import build_tool_registry
    from src.web.activity_quantity import request_activity_intent
    from src.web.decision_request import DecisionAdmissionError
    from src.web.goal_planning import GoalState
    from src.web.goal_tools import GoalTools
    from tests.agent.test_goal_planning import run

    class Provider:
        calls = 0

        async def decide(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 2:
                assert 'invalid_decision_json' in str(messages)
                assert MEASURED in str(messages)
                if not repeat_error:
                    return DecisionResponse(interpret(measurement=dict(quantity='IC50', reading='25 nM', output='pIC50')),
                                            None, 'fixed', {})
            error = AgentExecutionError(AgentErrorCode.INVALID_OUTPUT, 'invalid json', {'reason': 'invalid_decision_json'})
            return DecisionResponse(None, error, None, {'mode': 'native', 'native_response_shape': {
                'call_count': 1, 'content_present': False, 'function_name_valid': True, 'call_id_valid': True}})

    provider = Provider()
    activity = SyntheticActivity([])
    if entry == 'ordinary':
        request = request_activity_intent(provider, 'native', MEASURED, timeout_seconds=3, max_tokens=1200,
                                          input_budget=dict(max_chars=20000, history_max_chars=0, history=[]))
        if repeat_error:
            with pytest.raises(DecisionAdmissionError):
                asyncio.run(request)
        else:
            assert '7.6021' in asyncio.run(request).text
    else:
        registry = build_tool_registry([activity])
        try:
            answer = asyncio.run(run(GoalState(MEASURED), provider, GoalTools(registry)))
        finally:
            registry.close()
        assert ('7.6021' in answer['text']) is (not repeat_error)
    assert provider.calls == 2 and not activity.calls
