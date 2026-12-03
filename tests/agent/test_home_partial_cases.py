"""Homepage admission and continuation for scientific acceptance examples."""
import json
from pathlib import Path

import pytest

from src.agent.contracts import AgentContext
from src.agent.contracts.docking_intent import explicit_docking_action
from src.agent.scientific_session.web_requirements import WEB_TOOLS, compile_web_requirements
from src.agent.tools.activity_input import activity_target
from src.web.scientific_obligations import ScientificObligationCompiler
from tests.agent.test_reverse_receipt_consumption import strict_source_factory

CASES = {row['case_id']: row['prompt'] for dataset in ('golden', 'diverse')
         for line in (Path(__file__).resolve().parents[2] / 'data' / 'agent_evals'
                      / f'{dataset}_scientific_cases.jsonl').read_text(encoding='utf8').splitlines()
         if (row := json.loads(line))}


@pytest.mark.parametrize('case_id', ['GOLD-003', 'DIVERSE-006', 'DIVERSE-020'])
def test_comprehensive_requests_reach_full_workflow(case_id):
    query = CASES[case_id]
    if case_id != 'DIVERSE-020':
        assert not ScientificObligationCompiler.is_profile_candidate(query)
    assert not explicit_docking_action(query)
    requirements = compile_web_requirements(AgentContext(query, 'test'), allowed_tools=WEB_TOOLS)
    assert requirements.workflow_name == 'comprehensive_evaluation'
    assert 'reverse_target_predictor' in {step.tool_name for step in requirements.steps}


@pytest.mark.parametrize('case_id', ['GOLD-003', 'DIVERSE-006'])
def test_comprehensive_molecule_and_target_evidence_are_not_activity_target_names(case_id):
    from src.agent.tools.base_tool import BaseMolecularTool
    assert activity_target(CASES[case_id], BaseMolecularTool('test', '').validate_smiles) is None


def test_future_docking_ranking_preserves_independent_execution():
    query = CASES['DIVERSE-007']
    assert not explicit_docking_action(query)
    assert explicit_docking_action(query + '然后执行对接')
    requirements = compile_web_requirements(AgentContext(query, 'test'), allowed_tools=WEB_TOOLS)
    assert requirements.workflow_name == 'target_driven_design'


def test_targetless_cco_waits_for_target(tmp_path):
    from pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_activity_quantity_chat import QuantityModel, interpret
    from test_web_decision_runtime import result_of
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.agent.tools.activity_predictor_tool import ActivityPredictorTool

    handler = make_web_handler([ActivityPredictorTool()], SQLiteAgentStateStore(tmp_path / 'state.sqlite'),
                               model=QuantityModel([interpret(prediction=CASES['DIVERSE-003'])]))
    try:
        _, frames = run_web_turn(handler, CASES['DIVERSE-003'])
        result = result_of(frames)
        assert result['status'] == 'waiting_for_input'
        assert 'BuChE' in result['final_answer']
        assert not result['tool_result_sequence']
    finally:
        handler.agent_system.tool_registry.close()


def test_egfr_screening_without_requested_activity_keeps_ranking():
    plan = compile_web_requirements(AgentContext(CASES['DIVERSE-007'], 'test'), allowed_tools=WEB_TOOLS)
    assert plan.metadata['unsupported_activity_target'] == 'EGFR'
    assert 'candidate_ranker' in {step.tool_name for step in plan.steps}
    assert 'activity_predictor' not in {step.tool_name for step in plan.steps}
    assert list(plan.steps[-1].metadata['required_evidence']) == ['properties']


def test_optimization_model_observation_preserves_full_admet_for_verifier():
    from src.agent.contracts import ToolResult
    from src.agent.scientific_session.decision_policy import model_observation
    result = ToolResult.success_result('admet_predictor', data=[{'smiles': 'CCO',
        'admet': {'risk_count': 1, 'total_endpoints': 2, 'endpoints': {'one': 0.5}}}])
    view = model_observation(result, {'profile': 'medchat-web-v1', 'checks': [
        {'tool_name': 'lead_optimization_verifier'}]})
    assert 'endpoints' not in view['data'][0]['admet']
    assert result.data[0]['admet']['endpoints'] == {'one': 0.5}


@pytest.mark.parametrize(('bad_calls', 'wrong_name', 'expected_tool', 'smiles'), [
    (1, 'unknown_property_tool', 'property_calculator', 'CCO'),
    (2, 'unknown_property_tool', 'property_calculator', 'CCO'),
    (1, 'admet_predictor', 'property_calculator', 'CCO'),
    (2, 'admet_predictor', 'property_calculator', 'CCO'),
    (2, 'admet_predictor', 'drug_likeness_assessment', 'CCO'),
    pytest.param(1, 'admet_predictor', 'property_calculator', 'C' + '[CH2]' * 60 + 'O', id='long-smiles'),
])
def test_repeat_rejects_mismatched_tool_for_valid_step_before_dispatch(
        tmp_path, strict_source_factory, bad_calls, wrong_name, expected_tool, smiles):
    from dataclasses import replace
    from pi_web_support import PlannedWebModel, make_web_handler, run_web_turn
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.agent.tools.property_calculator import PropertyCalculator
    from src.agent.tools.reverse_target_tool import ReverseTargetTool
    from tests.agent.test_target_driven_design_workflow import FakeTool

    class MismatchedName(PlannedWebModel):
        accepts_repeat = True
        mismatches = 0

        async def decide(self, messages, **kwargs):
            response = await super().decide(messages, **kwargs)
            if self.mismatches < bad_calls and getattr(response.decision, 'tool_name', None) == expected_tool:
                self.mismatches += 1
                return replace(response, decision=response.decision.model_copy(
                    update={'tool_name': wrong_name}))
            return response

    query = CASES['DIVERSE-020'].replace('CCO', smiles)
    plan = compile_web_requirements(AgentContext(query, 'test'), allowed_tools=WEB_TOOLS)
    tools = {step.tool_name: FakeTool(step.tool_name) for step in plan.steps}
    tools.update(property_calculator=PropertyCalculator(),
                 reverse_target_predictor=ReverseTargetTool(strict_source_factory(('[Na+]',))))
    model = MismatchedName()
    handler = make_web_handler(tools, SQLiteAgentStateStore(tmp_path / 'repeat.sqlite'), model=model)
    try:
        complete, frames = run_web_turn(handler, query, result_format='summary_details_v1')
        events = [f['event'] for f in frames if f['type'] == 'agent_event']
        started = [e['tool'] for e in events if e['event'] == 'tool_started']
        assert model.mismatches == bad_calls
        assert sum((e.get('payload') or {}).get('accepted') is False for e in events) == 1
        if bad_calls == 1:
            assert complete['status'] == 'partial'
            assert started == [s.tool_name for s in plan.steps if s.tool_name != 'target_database_search']
            assert handler.web_results[-1].tool_results[-1].quality['prediction_status'] == 'verified_empty'
        elif expected_tool == 'property_calculator':
            assert len(model.messages) == 2 and not started and complete['status'] == 'failed'
        else:
            assert started == ['property_calculator'] and complete['status'] == 'partial'
            assert handler.web_results[-1].metadata['stop_reason'] == 'tool_not_authorized'
            frame = next(f for f in frames if f['type'] == 'agent_result')
            assert frame['metadata']['stop_reason'] == 'tool_not_authorized'
            assert frame['details_state'] == 'available'
            row, = handler.web_results[-1].tool_results[0].data
            props = row['properties']
            assert '| SMILES | 分子式 | 分子量 (Da) |' in frame['final_answer']
            assert (f"| `{row['smiles']}` | {props['molecular_formula']} | {props['molecular_weight']} | "
                    f"{props['logp']} | {props['tpsa']} |") in frame['final_answer']
        assert not tools['target_database_search'].inputs
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize(('http_status', 'reason', 'user_message'), [
    (401, 'model_authentication_failed', '401'), (503, 'model_service_unavailable', '503'),
    (None, 'task_deadline_exceeded', '超时'),
])
def test_provider_failure_after_properties_publishes_verified_row_and_stop_reason(tmp_path, http_status, reason, user_message):
    from pi_web_support import PlannedWebModel, make_web_handler, run_web_turn
    from src.agent.contracts import AgentErrorCode, AgentExecutionError
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.result_details import read_result_details
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.agent.tools.property_calculator import PropertyCalculator
    from tests.agent.test_target_driven_design_workflow import FakeTool

    class ProviderFailureAfterProperties(PlannedWebModel):
        accepts_repeat = True
        async def decide(self, messages, **kwargs):
            if self.messages:
                details = ({'reason': 'decision_http_error', 'http_status': http_status} if http_status is not None
                           else {'reason': 'decision_timeout'})
                return DecisionResponse(None, AgentExecutionError(AgentErrorCode.PROVIDER_ERROR,
                    'Provider request failed', details),
                    None, {'request_attempts': 1})
            return await super().decide(messages, **kwargs)

    query = CASES['DIVERSE-020']
    plan = compile_web_requirements(AgentContext(query, 'test'), allowed_tools=WEB_TOOLS)
    tools = {step.tool_name: FakeTool(step.tool_name) for step in plan.steps}
    tools['property_calculator'] = PropertyCalculator()
    store = SQLiteAgentStateStore(tmp_path / 'auth-stop.sqlite')
    handler = make_web_handler(tools, store, model=ProviderFailureAfterProperties())
    try:
        complete, frames = run_web_turn(handler, query, session='auth-stop', result_format='summary_details_v1')
        frame = next(f for f in frames if f['type'] == 'agent_result')
        assert complete['status'] == frame['status'] == 'partial'
        assert frame['metadata']['stop_reason'] == reason
        assert user_message in frame['error']['message'] and user_message in frame['display_answer']
        assert '未完成' in frame['display_answer'] and '继续' in frame['display_answer']
        assert frame['details_state'] == 'available'
        step, = store.get_tool_executions(frame['trace_id'])
        assert step['tool_name'] == 'property_calculator'
        ref = frame['details']
        snapshot = read_result_details(store, frame['trace_id'], session_id='auth-stop',
                                       view_id=ref['view_id'], revision=ref['revision'])
        detail, = snapshot['payload']['tool_result_sequence']
        assert detail['tool_name'] == step['tool_name'] and detail['data'] == step['output']['data']
        row, = step['output']['data']
        props = row['properties']
        assert f"| `{row['smiles']}` | {props['molecular_formula']} | {props['molecular_weight']} |" in frame['display_answer']
        assert frame['display_answer'].index(str(props['molecular_weight'])) < frame['display_answer'].index(user_message)
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize('measured,reconnect,result_format', [
    (False, False, None), (True, False, None), (False, True, None), (True, False, 'summary_details_v1')],
    ids=['prediction', 'conversion-and-prediction', 'reconnected-prediction', 'browser-mixed-summary'])
def test_supplied_target_dispatches_pending_activity_even_if_model_asks_again(tmp_path, measured, reconnect, result_format):
    import asyncio
    from dataclasses import replace
    from pi_web_support import WebSocket, make_web_handler
    from tests.agent.test_activity_quantity_chat import QuantityModel, interpret
    from src.agent.contracts.decision import ClarifyDecision
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.web.decision_runtime import _Sender, _Turn
    from tests.agent.test_target_driven_design_workflow import FakeTool

    class RedundantClarification(QuantityModel):
        async def decide(self, messages, **kwargs):
            response = await super().decide(messages, **kwargs)
            if len(self.messages) == 2:
                return replace(response, decision=ClarifyDecision(version='1', action='clarify',
                    question='请提供结构', missing_fields=['SMILES']))
            return response

    clause = '预测 CCO 的活性或 pIC50'
    query = CASES['DIVERSE-003']
    proposal = {'prediction': clause}
    if measured:
        query = f'实验 IC50 为 25 nM，请换成 pIC50；同时{clause}。'
        proposal['measurement'] = dict(quantity='IC50', reading='25 nM', output='pIC50')
    activity = FakeTool('activity_predictor')
    handler = make_web_handler([activity], SQLiteAgentStateStore(tmp_path / 'resume.sqlite'),
                               model=RedundantClarification([interpret(**proposal)]))

    async def drive():
        runtime = handler.decision_runtime
        sender = _Sender(WebSocket('resume-target'))
        sender._runtime = runtime
        for message in (query, 'BuChE'):
            turn = _Turn(dict(message=message, enable_tools=True, enable_rag=False),
                         **({'trace_id': sender.waiting.context.trace_id, 'waiting': sender.waiting}
                            if sender.waiting else {}))
            turn.result_format = result_format
            runtime.active_owners.add(turn)
            await runtime._execute(handler, sender, turn)
            if message == query:
                assert sender.waiting and not activity.inputs
                if measured:
                    agent_frame = next(frame for frame in sender.websocket.messages if frame['type'] == 'agent_result')
                    # The homepage renders agent_result, then keeps that text after complete.
                    visible = agent_frame.get('display_answer', agent_frame['final_answer'])
                    complete = sender.websocket.messages[-1]
                    assert agent_frame['status'] == complete['status'] == 'waiting_for_input'
                    assert complete['content'] == visible
                    assert all(value in visible for value in ('25 nM', '0.025 μM', '7.6021', 'PDE 或 BuChE'))
                if reconnect:
                    pending = sender.waiting
                    sender = _Sender(WebSocket('resume-target'))
                    sender._runtime = runtime
                    sender.waiting = runtime._restore_durable_waiting(sender, pending.context.trace_id, pending.continuation_id)
                    assert sender.waiting is not None
        assert len(activity.inputs) == 1
        assert 'BuChE' in str(activity.inputs[0]) and 'CCO' in str(activity.inputs[0])

    try:
        asyncio.run(drive())
    finally:
        handler.agent_system.tool_registry.close()
