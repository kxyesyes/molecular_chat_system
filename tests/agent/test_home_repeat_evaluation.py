import pytest

from src.web.web_request import prepare_web_request


@pytest.mark.parametrize('query', ['重复 -2 次', 'repeat 2.3 times', '两次或三遍', 'two or four times',
                                  'four times or twice', 'try two or three runs', '完整评二至三次', '复评十二次'])
def test_unresolved_or_out_of_range_count_cannot_offer_a_series(query):
    from src.web.repeat_evaluation import repeat_count
    assert repeat_count(query) is None


@pytest.mark.parametrize('query,count', [
    ('请重复执行 3 次 CCO 的综合评价，比较每次调用的工具顺序、事件流和最终结论是否一致。', 3),
    ('同一份 CCO 帮我完整评两遍，把两份结论连同工具顺序摆在一起。', 2),
    ('Run a complete evaluation of CCO twice and compare the results.', 2),
    ('对 CCO 做两份独立结果对照一下。', 2),
    ('For CCO, produce three independent assessments and compare the conclusions.', 3),
])
def test_reviewed_repeat_freezes_the_original_question_and_scientific_workflow(query, count):
    from src.web.repeat_evaluation import RepeatEvaluation, repeat_count
    assert repeat_count(query) == count
    series = RepeatEvaluation(count, 'a' * 32)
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
])
def test_generic_quantity_offers_only_one_grounded_molecule_for_whole_request_review(query, eligible):
    from src.web.decision_request import validate_request_envelope
    from src.web.repeat_evaluation import has_repeat_subject, repeat_count
    envelope = validate_request_envelope({'message': query}, session_id='owner', trace_id='trace')
    assert repeat_count(query) == 2
    assert has_repeat_subject(envelope) is eligible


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
    series = RepeatEvaluation(2, 'a' * 32)
    def plan(query, owner='owner'):
        return prepare_web_request(dict(type='chat', message=query, enable_tools=True,
            reference=pointer, selection={'ordinal': 2}), session_id=owner, trace_id='a' * 32,
            references=refs, repeat_evaluation=series)

    selected = '对当前选中的结构完整评两遍，比一比结论。'
    explicit = '对 CCO 完整评两遍，比一比结论。'
    assert plan(selected).requirements.steps[0].input_data == 'CCN'
    assert plan(explicit).requirements.steps[0].input_data == 'CCO'
    from src.web.decision_request import validate_request_envelope
    from src.web.repeat_evaluation import has_repeat_subject, repeat_count
    question = '给第二个候选做三份独立评估，然后对照结论。'
    envelope = validate_request_envelope({'message': question, 'reference': pointer},
        session_id='owner', trace_id='trace')
    assert has_repeat_subject(envelope) and repeat_count(question) == 3
    numbered = prepare_web_request({'message': question, 'reference': pointer},
        session_id='owner', trace_id='trace', references=refs, repeat_evaluation=RepeatEvaluation(3, 'trace'))
    assert numbered.requirements.steps[0].input_data == 'CCN'
    with pytest.raises(DecisionAdmissionError, match='scientific_reference_unavailable'):
        plan(selected, 'other-owner')

