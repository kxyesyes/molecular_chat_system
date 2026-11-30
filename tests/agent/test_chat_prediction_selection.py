"""User phrasing and registry capabilities follow the actual WebSocket decision path."""
import asyncio

import pytest

from tests.agent.test_web_decision_runtime import ActualSocket, actual_app, cookie_for, result_of


def test_read_only_proposal_cannot_replace_prediction_and_export(actual_app, monkeypatch):
    from src.agent.tools.property_calculator import PropertyCalculator
    calls = []
    monkeypatch.setattr(PropertyCalculator, 'execute', lambda *args, **kw: calls.append('calculated'))

    async def scenario():
        async def respond(payload):
            calls.append('proposed')
            return dict(version='1', action='tool', tool_name='property_calculator',
                        purpose='计算性质', arguments={'subject_ids': ['smiles:1']})

        async with actual_app(ordinary_policy=None, respond=respond) as app:
            async with ActualSocket(app.app, await cookie_for(app.app)) as ws:
                await ws.ready()
                result = result_of(await ws.turn({'message': 'CCO 能不能穿过血脑屏障？随后导出为表格。'}))
                assert result['status'] == 'rejected'
        assert calls == []
    asyncio.run(scenario())


def test_unsupported_prediction_settings_explain_how_to_restate_the_request():
    from src.web.decision_runtime import terminal_message_for_reason

    answer = terminal_message_for_reason('prediction_options_clarification_required')
    assert '模型' in answer and '筛选条件' in answer and '重新提交' in answer


@pytest.mark.parametrize('query,expected', [
    ('帮我看看 CCO 的吸收、代谢和毒性。', 'admet_predictor'),
    ('CCO 能不能穿过血脑屏障？', None),
    ('帮我看看 CCO 的吸收、代谢和毒性，并且上传文件。', None),
    ('帮我看看 CCO 的吸收、代谢和毒性，然后预测蛋白的三维折叠。', None),
])
def test_only_a_single_unrouted_prediction_can_be_reconsidered(query, expected):
    from src.web.web_request import prepare_web_request
    from src.web.decision_request import DecisionAdmissionError

    try:
        prepare_web_request({'message': query}, session_id='x', trace_id='one')
    except DecisionAdmissionError as exc:
        assert getattr(exc.__cause__, 'tool_name', None) == expected
        assert exc.code == 'request_clarification_required'
    else:
        assert expected is None


@pytest.mark.parametrize('query,name,step', [
    ('CCO 能不能穿过血脑屏障？', 'admet_predictor', 'admet'),
    ('帮我看看 CCO 的吸收、代谢和毒性。', 'admet_predictor', 'admet'),
    ('CCO 在人源 BuChE 上表现怎么样？', 'activity_predictor', 'activity_prediction'),
    ('CCO 的潜在作用对象有哪些？', 'reverse_target_predictor', 'reverse_target_prediction'),
])
def test_selected_prediction_reaches_one_registered_domain_adapter(actual_app, monkeypatch, query, name, step):
    from src.agent.tools import get_core_tools
    from src.agent.tools.activity_predictor_tool import ActivityPredictorTool
    from src.agent.tools.reverse_target_tool import ReverseTargetTool
    from src.admet.predictor import ADMETPredictor

    monkeypatch.setattr('src.agent.tools.get_all_tools', lambda model, **kw:
        [*get_core_tools(model), ActivityPredictorTool(), ReverseTargetTool()])
    calls = []
    def unavailable(self, value, **kw):
        calls.append(value)
        return {'tool_name': name, 'success': False, 'data': [], 'error': 'prediction service unavailable'}
    target = {'admet_predictor': ADMETPredictor, 'activity_predictor': ActivityPredictorTool,
              'reverse_target_predictor': ReverseTargetTool}[name]
    monkeypatch.setattr(target, 'execute', unavailable)

    async def scenario():
        proposals = []
        async def respond(payload):
            msg = payload['messages'][-1]['content']
            if '"subjects":' in msg and 'smiles:1' in msg:
                proposals.append(name)
                return dict(version='1', action='tool', tool_name=name, purpose='分析该分子',
                            arguments={'subject_ids': ['smiles:1']})
            if not calls:
                return dict(version='1', action='tool', tool_name=name, purpose='执行已核验步骤',
                            arguments={'step_ref': step})
            return dict(version='1', action='clarify', question='预测服务不可用。', missing_fields=['model'])
        async with actual_app(ordinary_policy=None, respond=respond) as b:
            async with ActualSocket(b.app, await cookie_for(b.app)) as ws:
                await ws.ready()
                result = result_of(await ws.turn({'message': query}))
            assert proposals == [name], result['final_answer']
            assert len(calls) == 1 and 'CCO' in str(calls[0]), (calls, result.get('error'), result.get('metadata'))
            assert result['status'] != 'completed'
    asyncio.run(scenario())
