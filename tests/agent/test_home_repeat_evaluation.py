import pytest

from src.web.web_request import prepare_web_request


@pytest.mark.parametrize('query,excerpt,n', [
    ('重复 -2 次', '2 次', 2), ('repeat 2.3 times', '3 times', 3),
    ('两次或三遍', '两次或三遍', 3), ('two or four times', 'two or four times', 2),
    ('four times or twice', 'four times or twice', 2), ('try two or three runs', 'three runs', 3),
    ('完整评二至三次', '三次', 3), ('复评十二次', '二次', 2), ('做三次', '三次', 2),
    ('做四次', '四次', 4), ('做几次', '几次', 2), ('做两次', '两次', 2.0),
])
def test_unverified_run_quantity_cannot_support_a_series(query, excerpt, n):
    from src.web.repeat_evaluation import verified_count
    assert verified_count(query, dict(parts=[dict(text=excerpt, runs=n)])) is None


@pytest.mark.parametrize('query,excerpt,count', [
    ('请重复执行 3 次 CCO 的综合评价，比较每次调用的工具顺序、事件流和最终结论是否一致。', '3 次', 3),
    ('同一份 CCO 帮我完整评两遍，把两份结论连同工具顺序摆在一起。', '两遍', 2),
    ('Run a complete evaluation of CCO twice and compare the results.', 'twice', 2),
    ('对 CCO 做两份独立结果对照一下。', '两份', 2),
    ('上次只解释，这次我想让 CCO 完整评两遍，对比结论。', '两遍', 2),
    ('对 CCO 独立综合评两次，最后只解读差异。', '两次', 2),
    ('For CCO, produce three independent assessments and compare the conclusions.', 'three', 3),
])
def test_reviewed_repeat_freezes_the_original_question_and_scientific_workflow(query, excerpt, count):
    from src.web.repeat_evaluation import RepeatEvaluation, verified_count
    assert verified_count(query, dict(parts=[dict(text=excerpt, runs=count)])) == count
    series = RepeatEvaluation(count, 'a' * 32, query, 'CCO')
    prepared = prepare_web_request(dict(type='chat', message=query, enable_tools=True),
        session_id='owner', trace_id='a' * 32, repeat_evaluation=series)
    assert prepared.context.query == query
    assert prepared.requirements.workflow_name == 'comprehensive_evaluation'
    assert prepared.context.metadata['repeat_evaluation'] == dict(count=count, run=1, series='a' * 32)
    assert prepared.required_tools == {'property_calculator', 'drug_likeness_assessment', 'admet_predictor',
                                      'activity_predictor', 'reverse_target_predictor', 'target_database_search'}


@pytest.mark.parametrize('query,eligible', [
    ('对 CCO 做两份独立结果对照一下。', True),
    ('给我两个理由。', False),
    ('把 CCO、CCN 这两个分子放在一起比较。', False),
    ('给两个理由说明 CCO 为什么常作例子。', True),
    ('以 CCO 为母体，我需要两个候选分子，logP 比它低。', True),
    ('Two analogues of CCO with lower logP, please.', True),
    ('列出 CCO 的前 3 个候选靶点。', True),
    ('Show the top 2 targets for CCO', True),
    ('Show the top 2 targets for CCO.', False),  # Never repair a trailing SMILES component separator.
])
def test_only_one_grounded_molecule_can_offer_a_report(query, eligible):
    from src.agent.contracts.web_requirements import WEB_TOOLS
    from src.agent.planning.evaluation_request import evaluation_offer
    inputs = evaluation_offer(query, WEB_TOOLS)
    assert bool(inputs and inputs.can_repeat) is eligible


@pytest.mark.parametrize('query', [
    '请对 CCO 和 CCN 各做两次综合评价', '请对 CCO 做两次综合评价然后保存结果',
    '请对 CCO 做三次综合评价', '请对 CCO 做两次综合评价，条件达到后执行对接',
])
def test_reviewed_repeat_rejects_changed_or_extra_work(query):
    from src.web.decision_request import DecisionAdmissionError
    from src.web.repeat_evaluation import RepeatEvaluation
    with pytest.raises(DecisionAdmissionError):
        prepare_web_request(dict(type='chat', message=query, enable_tools=True),
            session_id='owner', trace_id='a' * 32, repeat_evaluation=RepeatEvaluation(2, 'a' * 32))


def test_repeat_uses_explicit_structure_or_the_owned_selected_card(tmp_path):
    from tests.agent.test_scientific_reference_execution import confirmed
    from src.web.decision_request import DecisionAdmissionError
    from src.web.repeat_evaluation import RepeatEvaluation

    _, refs, pointer = confirmed(tmp_path)
    def plan(query, owner='owner'):
        card = refs.resolve(query, pointer, {'ordinal': 2}, session_id='owner',
                            enable_tools=True, conditional_goal=True)
        series = RepeatEvaluation(2, 'a' * 32, query, card or 'CCO')
        return prepare_web_request(dict(type='chat', message=query, enable_tools=True,
            reference=pointer, selection={'ordinal': 2}), session_id=owner, trace_id='a' * 32,
            references=refs, repeat_evaluation=series)

    selected = '对当前选中的结构完整评两遍，比一比结论。'
    explicit = '对 CCO 完整评两遍，比一比结论。'
    assert plan(selected).requirements.steps[0].input_data == 'CCN'
    assert plan(explicit).requirements.steps[0].input_data == 'CCO'
    question = '给第二个候选做三份独立评估，然后对照结论。'
    card = refs.resolve(question, pointer, session_id='owner', enable_tools=True, conditional_goal=True)
    from src.web.repeat_evaluation import verified_count
    assert verified_count(question, dict(parts=[dict(text='三份', runs=3)])) == 3
    numbered = prepare_web_request({'message': question, 'reference': pointer},
        session_id='owner', trace_id='trace', references=refs, repeat_evaluation=RepeatEvaluation(3, 'trace', question, card))
    assert numbered.requirements.steps[0].input_data == 'CCN'
    with pytest.raises(DecisionAdmissionError, match='scientific_reference_unavailable'):
        plan(selected, 'other-owner')


@pytest.mark.parametrize('query,parts,count', [
    ('评两轮，每轮给三个候选分子。', [('两轮', 2)], 2),
    ('对 CCO 独立评价两次，每轮列出前 3 个候选靶点。', [('两次', 2)], 2),
    ('先做一份，另外再独立做两份。', [('一份', 1), ('两份', 2)], 3),
    ('做一遍', [('一遍', 1), ('一遍', 1)], None),
    ('先做一份，另外再独立做两份。', [('两份', 2), ('一份', 1)], None),
    ('重做一遍', [('重做', 1), ('做一遍', 1)], None),
    ('做一遍', [('三次', 3)], None),
])
def test_only_distinct_verified_run_excerpts_count(query, parts, count):
    from src.web.repeat_evaluation import verified_count
    review = dict(parts=[dict(text=text, runs=n) for text, n in parts])
    assert verified_count(query, review) == count


@pytest.mark.parametrize('question', [
    '对 CCO 做两次综合评价，靶点: CCO。',
    '对 CCO 和 FUTUREX 做两次综合评价。',
    '对 CCO 做两次综合评价，靶点: EGFR。',
    '对 CCO 做两次综合评价，靶点: FUTUREX。',
    '对 CCO 做两次综合评价，对比结果，靶点: FUTUREX。',
    '对 CCO 做两次综合评价，对比它对 UNKNOWN 的活性。',
    'CCO 对 CCO 做两次综合评价。',
])
def test_repeat_molecule_binding_cannot_erase_a_target(question):
    from types import SimpleNamespace
    from src.agent.scientific_session.decision_inputs import activity_input_target
    from src.agent.scientific_session.decision_policy import DecisionBoundaryError
    from src.web.repeat_evaluation import RepeatEvaluation

    prepared = prepare_web_request({'message': question, 'enable_tools': True}, session_id='owner',
                                   trace_id='a' * 32, repeat_evaluation=RepeatEvaluation(2, 'a' * 32, question, 'CCO'))
    with pytest.raises(DecisionBoundaryError, match='activity_target_conflict_or_unknown'):
        activity_input_target(SimpleNamespace(context=prepared.context))
