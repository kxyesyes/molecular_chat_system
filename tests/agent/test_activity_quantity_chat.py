"""The ordinary socket may admit a supplied measurement without creating a prediction."""
from copy import deepcopy

import pytest

from src.agent.contracts.decision import FinishDecision, ToolDecision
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


@pytest.mark.parametrize('query', [MEASURED, CONCEPT])
def test_finish_cannot_supply_an_unverified_endpoint_result(tmp_path, query):
    model = QuantityModel([FinishDecision(version='1', action='finish', response_kind='chat',
                                          text='实测 pIC50 为 9.987。', evidence_ids=[])])
    activity = SyntheticActivity([])
    handler = make_web_handler([activity], SQLiteAgentStateStore(tmp_path / 'claim.sqlite'), model=model)
    response, _ = run_web_turn(handler, query)
    assert '9.987' not in response['content'] and not activity.calls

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
