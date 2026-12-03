"""Exercise both Pi entry points when a valid-looking first proposal omits work."""
import asyncio

import pytest

from src.agent.persistence import SQLiteAgentStateStore
from src.agent.tooling.factory import build_tool_registry
from src.web.goal_planning import GoalState
from src.web.goal_tools import GoalTools
from tests.agent.pi_web_support import cleanup_web_handlers, make_web_handler, run_web_turn
from tests.agent.test_activity_quantity_chat import QuantityModel, interpret
from tests.agent.test_browser_evidence_followup import SyntheticActivity, prediction
from tests.agent.test_goal_planning import run


READING = {'measurement': {'quantity': 'IC50', 'reading': '25 nM', 'output': 'pIC50'}}
CLAUSE = '请预测 CCN 对 BuChE 的 pIC50'
PREDICTION = {'prediction': CLAUSE}
QUERY = f'实验 IC50 = 25 nM，请换算成 pIC50；另外{CLAUSE}。'


def execute(entry, tmp_path, query, decisions):
    model = QuantityModel(decisions)
    activity = SyntheticActivity([prediction('CCN', 4.8)])
    if entry == 'chat':
        store = SQLiteAgentStateStore(tmp_path / 'coverage.sqlite')
        handler = make_web_handler([activity], store, model=model)
        answer, _ = run_web_turn(handler, query, result_format='summary_details_v1')
        text = answer['content']
    else:
        registry = build_tool_registry([activity])
        try:
            answer = asyncio.run(run(GoalState(query), model, GoalTools(registry)))
        finally:
            registry.close()
        text = answer['text']
    return answer['status'], text, model.intent_calls, activity.calls


@pytest.mark.parametrize('entry', ['chat', 'goal'])
@pytest.mark.parametrize('first,second', [(READING, PREDICTION), (PREDICTION, READING)],
                         ids=['missed-prediction', 'missed-conversion'])
def test_remaining_operation_can_complete_the_plan(entry, tmp_path, first, second):
    status, text, decisions, calls = execute(entry, tmp_path, QUERY, [interpret(**first), interpret(**second)])
    assert status == 'completed' and len(calls) == 1
    assert all(value in text for value in ('7.6021', '4.8', 'CCN', 'BuChE'))
    assert len(decisions) == 2
    assert QUERY in str(decisions[1])
    assert ('7.6021' if first == READING else CLAUSE) in str(decisions[1])


@pytest.mark.parametrize('entry', ['chat', 'goal'])
def test_repeating_an_incomplete_proposal_preserves_only_the_verified_scalar(entry, tmp_path):
    status, text, decisions, calls = execute(entry, tmp_path, QUERY, [interpret(**READING), interpret(**READING)])
    assert status == 'partial' and len(decisions) == 2 and not calls
    assert '7.6021' in text and '预测' in text and '4.8' not in text


@pytest.mark.parametrize('entry', ['chat', 'goal'])
def test_prediction_prohibition_and_experimental_subject_do_not_grant_tool_authority(entry, tmp_path):
    query = 'CCN 对 BuChE 的实验 IC50 为 25 nM，请换算成 pIC50。不要再预测活性。'
    status, text, decisions, calls = execute(entry, tmp_path, query, [interpret(**READING)])
    assert status == 'completed' and '7.6021' in text and not calls and len(decisions) == 1


def test_the_request_itself_cannot_be_returned_as_background(tmp_path):
    status, text, _, calls = execute('chat', tmp_path, QUERY, [interpret(**READING), interpret(background=QUERY)])
    assert status == 'partial' and '7.6021' in text and not calls


def test_a_repair_can_account_for_a_separate_background_label(tmp_path):
    source = '样品标签是 CCN 对 BuChE'
    query = f'{source}。实验 IC50 为 25 nM，请换成 pIC50。'
    status, text, messages, calls = execute('chat', tmp_path, query,
        [interpret(**READING), interpret(background=[source])])
    assert status == 'completed' and '7.6021' in text and not calls
    assert source in messages[1][-1]['content'] and source not in messages[1][0]['content']


def test_numeric_evidence_inside_an_overbroad_prediction_quote_still_needs_coverage(tmp_path):
    status, _, messages, calls = execute('chat', tmp_path, QUERY,
        [interpret(prediction=QUERY), interpret(prediction=QUERY)])
    assert status == 'partial' and len(messages) == 2 and not calls


def test_exhausted_review_budget_retains_the_verified_measurement_without_dispatch(tmp_path):
    model = QuantityModel([interpret(**READING), interpret(**PREDICTION)])
    activity = SyntheticActivity([prediction('CCN', 4.8)])
    handler = make_web_handler([activity], SQLiteAgentStateStore(tmp_path / 'budget.sqlite'), model=model)
    handler.decision_runtime.max_model_requests = 1
    answer, _ = run_web_turn(handler, QUERY, result_format='summary_details_v1')
    assert answer['status'] == 'partial' and '7.6021' in answer['content']
    assert len(model.intent_calls) == 1 and not activity.calls


@pytest.mark.parametrize('entry', ['chat', 'goal'])
def test_prediction_cannot_ignore_an_original_threshold_on_the_conversion(entry, tmp_path):
    query = f'实验 IC50 为 25 nM，先换算；若 pIC50 > 8，{CLAUSE}。'
    status, text, _, calls = execute(entry, tmp_path, query, [interpret(**READING, **PREDICTION)])
    assert status == 'partial' and '7.6021' in text and '条件' in text
    assert not calls


def test_a_generic_finish_cannot_discard_both_scientific_outputs(tmp_path):
    from src.agent.contracts.decision import FinishDecision
    finish = FinishDecision(version='1', action='finish', response_kind='chat', evidence_ids=[], text='已经处理。')
    status, _, proposals, calls = execute('chat', tmp_path, QUERY, [finish, finish])
    assert status == 'partial' and len(proposals) == 2 and not calls


def test_a_successful_repair_exhausting_the_chat_budget_keeps_its_scientific_result(tmp_path):
    model = QuantityModel([interpret(**READING), interpret(**PREDICTION)])
    activity = SyntheticActivity([prediction('CCN', 4.8)])
    handler = make_web_handler([activity], SQLiteAgentStateStore(tmp_path / 'last.sqlite'), model=model)
    handler.decision_runtime.max_model_requests = 2
    answer, _ = run_web_turn(handler, QUERY)
    assert answer['status'] in {'partial', 'completed'} and '7.6021' in answer['content']
    assert len(model.intent_calls) == 2 and len(activity.calls) <= 1


def test_repeated_prediction_does_not_execute_while_a_prerequisite_is_unresolved(tmp_path):
    query = f'实验 IC50 为 25 nM，先换算；若 pIC50 > 8，{CLAUSE}。'
    status, _, proposals, calls = execute('chat', tmp_path, query,
        [interpret(**PREDICTION), interpret(**PREDICTION)])
    assert status == 'partial' and len(proposals) == 2 and not calls


@pytest.mark.parametrize('entry', ['chat', 'goal'])
@pytest.mark.parametrize('scope,independent', [
    ('如果换算成功，才请预测 CCN 对 BuChE 的 pIC50', False),
    ('另外请独立预测 CCN 对 BuChE 的 pIC50', True),
])
def test_a_failed_reading_requires_review_before_prediction(entry, tmp_path, scope, independent):
    clause = '预测 CCN 对 BuChE 的 pIC50'
    query = 'CCO 对 PDE 的实验 IC50 是 0 nM，请换算成 pIC50。' + scope + '。'
    reading = dict(quantity='IC50', reading='0 nM', output='pIC50')
    # Even a reviewer quoting the whole conditional as if it were an independent
    # instruction cannot grant authority over the failed prerequisite.
    status, text, proposals, calls = execute(entry, tmp_path, query, [
        interpret(measurement=reading, prediction=clause), interpret(independent_prediction=scope)])
    assert len(proposals) == 2 and 'IC50 必须大于零' in str(proposals[-1])
    assert status == 'partial' and '必须大于零' in text
    assert len(calls) == int(independent)
    assert ('4.8' in text) == independent
    if calls:
        from src.agent.tools.activity_input import parse_activity_input
        from src.agent.tools.base_tool import BaseMolecularTool
        _, smiles, target = parse_activity_input(calls[0], BaseMolecularTool('inspect_input', ''))
        assert smiles == ['CCN'] and target == 'BuChE'


def test_a_late_measurement_failure_cannot_release_a_dependent_prediction(tmp_path):
    scope = '转换无误才请预测 CCN 对 BuChE 的 pIC50'
    query = '实验 IC50 是 0 nM，请换算成 pIC50。' + scope + '。'
    status, text, proposals, calls = execute('chat', tmp_path, query, [
        interpret(prediction='预测 CCN 对 BuChE 的 pIC50'),
        interpret(measurement=dict(quantity='IC50', reading='0 nM', output='pIC50'))])
    assert len(proposals) == 2 and status == 'partial'
    assert '必须大于零' in text and not calls


@pytest.mark.parametrize('entry', ['chat', 'goal'])
def test_failed_measurement_accepts_the_full_independent_citation_twice(entry, tmp_path):
    query = '实验单上 IC50 为 0 nM，试着换成 pIC50。另有单独一项：请预测 CCN 对 BuChE 的活性，这项与实验单无关。'
    clause = '请预测 CCN 对 BuChE 的活性，这项与实验单无关'
    proposal = interpret(measurement=dict(quantity='IC50', reading='0 nM', output='pIC50'), prediction=clause)
    status, text, proposals, calls = execute(entry, tmp_path, query, [proposal, proposal])
    assert status == 'partial' and '必须大于零' in text and len(proposals) == 2
    assert '4.8' in text
    assert calls == ([{'query': clause, 'smiles': ['CCN'], 'target': 'BuChE'}] if entry == 'chat' else [clause])


@pytest.mark.parametrize('modifier,field,allowed', [
    ('，这项不取决于换算所得的结果', 'prediction', True),
    ('，这两项各自办理', 'prediction', True),
    ('', 'prediction', False),
    ('，这项取决于换算所得的结果', 'independent_prediction', False),
    ('，这项要以实验单的结果为准', 'independent_prediction', False),
    ('。这项预测取决于换算所得的结果', 'independent_prediction', False),
    ('，这项无法独立执行', 'prediction', False),
    ('，这是独立交付的报告。得到换算结果后，才执行预测', 'independent_prediction', False),
])
def test_failed_conversion_uses_the_relationship_in_the_original_request(modifier, field, allowed):
    from src.web.activity_quantity import ActivityRequestReview
    clause = '请预测 CCN 对 BuChE 的活性'
    query = '样品 IC50 为 0 nM，请换算成 pIC50。' + clause + modifier + '。'
    source = clause + modifier.split('。')[0]
    reading = dict(quantity='IC50', reading='0 nM', output='pIC50')
    review = ActivityRequestReview()
    assert isinstance(review.accept(interpret(measurement=reading, prediction=source), query, can_revise=True), str)
    result = review.accept(interpret(**{field: source}), query, can_revise=False)
    assert result.status == 'partial' and '必须大于零' in result.text
    assert result.prediction == (source if allowed else None)


@pytest.mark.parametrize('container,reviewed,field,allowed', [
    ('另开一张单：请预测 CCN 对 BuChE 的活性，两份报告各算各的',
     '请预测 CCN 对 BuChE 的活性，两份报告各算各的', 'prediction', True),
    ('研究问题二：请预测 CCN 对 BuChE 的活性，把它单独交付',
     '请预测 CCN 对 BuChE 的活性', 'independent_prediction', True),
    ('如果换算成功，另开一张单：请预测 CCN 对 BuChE 的活性',
     '另开一张单：请预测 CCN 对 BuChE 的活性', 'independent_prediction', False),
    ('请预测 CCN 对 BuChE 的活性，仅在换算成功后执行',
     '请预测 CCN 对 BuChE 的活性', 'independent_prediction', False),
    ('换算成功后：请预测 CCN 对 BuChE 的活性',
     '请预测 CCN 对 BuChE 的活性', 'independent_prediction', False),
    ('请预测 CCN 对 BuChE 的活性，换算失败就不要预测',
     '请预测 CCN 对 BuChE 的活性', 'independent_prediction', False),
    ('请预测 CCN 对 BuChE 的活性。换算失败就不要预测',
     '请预测 CCN 对 BuChE 的活性', 'independent_prediction', False),
    ('请预测 CCN 对 BuChE 的活性，另预测 CCO 对 PDE 的活性',
     '另预测 CCO 对 PDE 的活性', 'independent_prediction', False),
    ('换算成功才请预测 CCN 对 BuChE 的活性',
     '请预测 CCN 对 BuChE 的活性', 'prediction', False),
])
def test_the_failed_result_review_binds_the_revised_citation_to_the_entire_instruction(container, reviewed, field, allowed):
    from src.web.activity_quantity import ActivityRequestReview
    clause = '请预测 CCN 对 BuChE 的活性'
    query = '样品 IC50 为 0 nM，请换算成 pIC50。' + container + '。'
    reading = dict(quantity='IC50', reading='0 nM', output='pIC50')
    review = ActivityRequestReview()
    assert isinstance(review.accept(interpret(measurement=reading, prediction=clause), query, can_revise=True), str)
    proposal = {field: reviewed}
    if field == 'prediction':
        proposal['measurement'] = reading
    result = review.accept(interpret(**proposal), query, can_revise=False)
    assert result.status == 'partial' and '必须大于零' in result.text
    assert result.prediction == (clause if allowed else None)
    assert result.prediction_smiles == (('CCN',) if allowed else ())
