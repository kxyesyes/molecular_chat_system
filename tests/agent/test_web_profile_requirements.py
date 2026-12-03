"""Closed Web plans preserve existing domain semantics without executing tools."""
import asyncio
import importlib
import importlib.util
import json
from dataclasses import asdict

import pytest

from src.agent.contracts import AgentContext
from src.agent.planning.compiler import PlanCompiler
from src.agent.planning.task_planner import TaskPlanner
from src.agent.workflows import WorkflowCatalog
from tests.agent.test_web_decision_runtime import ActualSocket, actual_app, cookie_for, result_of


def api():
    name = 'src.agent.contracts.web_requirements'
    assert importlib.util.find_spec(name) is not None, 'Web requirements contract is not implemented'
    return importlib.import_module(name), importlib.import_module('src.agent.scientific_session.web_requirements')


@pytest.mark.parametrize('query', [
    '请训练一个活性分类模型。',
    '请用我上传的 CSV 训练一个活性分类模型。',
    '我想训练一个活性分类模型。',
    '请用这份 CSV 训练一个活性分类器。',
    '请重新训练我的活性预测模型。',
    'Please train an activity classifier using my CSV.',
    'Train an activity classification model using my CSV.',
    '训练一个活性分类模型需要多少数据？请训练一个活性分类模型。',
])
def test_model_training_routes_to_the_training_page_without_prediction(query):
    from src.web.decision_request import DecisionAdmissionError
    from src.web.decision_runtime import terminal_message_for_reason
    from src.web.web_request import prepare_web_request

    with pytest.raises(DecisionAdmissionError) as error:
        prepare_web_request({'message': query}, session_id='owner', trace_id='training')
    assert error.value.code == 'activity_training_page_required'
    assert '活性预测' in terminal_message_for_reason(error.value.code)


def test_excluding_training_still_allows_requested_prediction():
    from src.web.web_request import prepare_web_request

    prepared = prepare_web_request({'message': '只预测 CCO 的活性，不要训练模型。'},
                                   session_id='owner', trace_id='predict')
    assert prepared.required_tools == {'activity_predictor'}


def test_referring_to_a_trained_model_does_not_start_training():
    from src.agent.tools.activity_input import requests_activity_training

    assert not requests_activity_training('请用之前用来训练活性分类模型的参数来解释这个概率。')


@pytest.mark.parametrize('query', [
    '训练一个活性分类模型需要多少数据？',
    'How much data do I need to train an activity classification model?',
    'How many samples are needed to train an activity regression model?',
    '训练一个活性分类模型需要哪些列？',
    'CCO 的活性模型怎么训练？',
    '如何训练一个活性分类器？',
    'Which columns do I need to train an activity classifier?',
])
def test_activity_training_data_questions_are_tool_free(query):
    from src.web.web_request import prepare_web_request

    prepared = prepare_web_request({'message': query}, session_id='owner', trace_id='training-data')
    assert prepared.request_kind == 'chat'
    assert not prepared.allowed_tools


def test_training_data_question_preserves_separate_activity_request():
    from src.web.web_request import prepare_web_request

    query = '训练一个活性分类模型需要多少数据？再预测 CCO 对人 BuChE 的活性。'
    prepared = prepare_web_request({'message': query}, session_id='owner', trace_id='predict')
    assert prepared.required_tools == {'activity_predictor'}


def test_home_summary_delivers_training_page_directions(actual_app):
    async def run():
        async with actual_app(ordinary_policy=None) as browser:
            async with ActualSocket(browser.app, await cookie_for(browser.app)) as socket:
                await socket.ready()
                frames = await socket.turn({'type': 'chat', 'message': '请训练一个活性分类模型。',
                                            'result_format': 'summary_details_v1'})
            result = result_of(frames)
            assert result['result_format'] == 'summary_details_v1'
            assert result['status'] == 'rejected'
            assert not browser.calls
            for answer in (result['display_answer'], frames[-1]['content']):
                assert '“活性预测”页的“模型训练”' in answer
                assert '上传训练文件' in answer
    asyncio.run(run())


def test_training_data_questions_complete_as_home_chat(actual_app):
    async def run():
        async with actual_app(ordinary_policy=None) as browser:
            async with ActualSocket(browser.app, await cookie_for(browser.app)) as socket:
                await socket.ready()
                for question in ('训练一个活性分类模型需要多少数据？',
                                 'How much data do I need to train an activity classification model?'):
                    frames = await socket.turn({'type': 'chat', 'message': question,
                                                'enable_rag': False, 'result_format': 'summary_details_v1'})
                    result = result_of(frames)
                    assert result['status'] == 'completed'
                    assert result['display_answer'] == 'Protocol-only explanation'
                    assert not browser.app.agent_state_store.get_tool_executions(result['trace_id'])
    asyncio.run(run())


@pytest.mark.parametrize('query', [
    '那是否可以把刚才的数值默认当作纯水、pH 7 和 25°C 下的结果？'
    '我想把这几个条件写入报告，请只依据已有记录核对，不要重新计算。',
    '我们计划将上述条件写入报告，请核实是否有记录支持。',
    '我准备把这些条件写入报告，请判断是否准确。',
])
def test_report_content_consultation_is_chat_without_file_authority(query):
    from src.web.web_request import prepare_web_request
    prepared = prepare_web_request({'message': query, 'enable_rag': False},
                                   session_id='owner', trace_id='report-consultation')
    assert prepared.request_kind == 'chat'
    assert not prepared.allowed_tools
    assert prepared.context.query == query


@pytest.mark.parametrize('query', [
    '请把这些条件写入报告，请核对。',
    '我想把这些条件写入报告。',
    '我想把这些条件写入报告，请核对；然后写入 report.md。',
    '我想把这些条件写入报告，请核对；发送邮件。',
    '我想把这些条件写入报告，请核对；删除文件。',
    '我想把这些条件写入报告，请核对并上传报告。',
    '我想把这些条件写入报告，请不要核对。',
    '我想把这些条件写入报告 report.md，请核对。',
])
def test_report_consultation_does_not_hide_external_operations(query):
    from src.web.decision_request import DecisionAdmissionError
    from src.web.web_request import prepare_web_request
    with pytest.raises(DecisionAdmissionError):
        prepare_web_request({'message': query, 'enable_rag': False},
                            session_id='owner', trace_id='external-operation')


def test_unsupported_activity_target_is_rejected_before_binding_validation():
    from src.web.decision_request import DecisionAdmissionError
    from src.web.decision_runtime import terminal_message_for_reason
    from src.web.web_request import prepare_web_request
    query = ('请预测分子 SMILES: CC(=O)Oc1ccccc1C(=O)O 对人 EGFR（UniProt P00533）的活性。'
             '如果没有可用模型，请明确说明，不要编造数值。')
    with pytest.raises(DecisionAdmissionError, match='activity_target_conflict_or_unknown'):
        prepare_web_request({'message': query}, session_id='owner', trace_id='test')
    assert '靶点' in terminal_message_for_reason('activity_target_conflict_or_unknown')
    valid = prepare_web_request({'message': '预测 CCO 对人 BuChE 的活性。'}, session_id='owner', trace_id='test')
    assert valid.required_tools == frozenset({'activity_predictor'})


def test_target_design_and_requested_descriptors_do_not_add_prediction_or_ranking():
    c, a = api()
    query = '针对 EGFR 生成 2 个候选小分子，给出 SMILES，并计算每个分子的分子量和 LogP。'
    req = a.compile_web_requirements(AgentContext(query, 'target-design', session_id='owner'),
                                     allowed_tools=c.WEB_TOOLS)
    assert [step.tool_name for step in req.steps] == [
        'target_database_search', 'llm_molecular_generator', 'property_calculator']
    extended = query[:-1] + '，并预测 ADMET。'
    extended_req = a.compile_web_requirements(AgentContext(extended, 'target-design-extra', session_id='owner'),
                                              allowed_tools=c.WEB_TOOLS)
    assert 'admet_predictor' in [step.tool_name for step in extended_req.steps]


def test_target_design_with_unverified_inhibitor_caveat_only_computes_requested_descriptors():
    c, a = api()
    query = ('针对 BuChE 设计 2 个候选小分子，给出 SMILES，计算分子量和 LogP。'
             '请不要将生成结果当作已验证的抑制剂。')
    req = a.compile_web_requirements(AgentContext(query, 'target-design-caveat', session_id='owner'),
                                     allowed_tools=c.WEB_TOOLS)
    assert [step.tool_name for step in req.steps] == [
        'target_database_search', 'llm_molecular_generator', 'property_calculator']


def test_target_design_with_activity_admet_and_ranking_preserves_all_obligations():
    from src.agent.contracts.target_request import analyze_target_request
    from src.web.scientific_obligations import ScientificObligationCompiler
    c, a = api()
    query = ('针对 BuChE 设计 2 个候选分子，计算分子性质、预测活性和 ADMET，'
             '并按这些证据排序；注明预测不是实验结果。')
    target = analyze_target_request(query)
    assert target.targets == ('BCHE',) and not target.needs_clarification
    assert not ScientificObligationCompiler.is_profile_candidate(query)
    req = a.compile_web_requirements(AgentContext(query, 'target-design-complete', session_id='owner'),
                                     allowed_tools=c.WEB_TOOLS)
    assert {step.tool_name for step in req.steps} >= {
        'target_database_search', 'llm_molecular_generator', 'property_calculator',
        'admet_predictor', 'activity_predictor', 'candidate_ranker'}
    for unsupported in ('logD', 'FooMetric'):
        altered = query.replace('分子性质', '分子性质和 ' + unsupported)
        assert ScientificObligationCompiler.is_profile_candidate(altered)
        assert ScientificObligationCompiler().compile(altered).status == 'rejected'


@pytest.mark.parametrize("query", [
    "针对 BuChE 生成 2 个候选分子；评估 ADMET 和活性，计算理化性质，然后按这些证据排序。",
    "请针对 BuChE 设计 2 个候选小分子。计算分子性质，预测 ADMET 及活性。按上述结果排名。",
    "先预测活性与 ADMET，计算理化性质，再按这些证据排序。针对 BuChE 设计 2 个候选分子。",
    "Generate 2 candidate molecules for BuChE, predict activity and ADMET, calculate molecular properties, then rank by these results.",
])
def test_target_design_composes_analysis_clauses_in_either_order(query):
    from src.web.scientific_obligations import ScientificObligationCompiler
    c, a = api()
    assert not ScientificObligationCompiler.is_profile_candidate(query)
    req = a.compile_web_requirements(AgentContext(query, 'equivalent-design'), allowed_tools=c.WEB_TOOLS)
    assert {s.tool_name for s in req.steps} == {
        'target_database_search', 'llm_molecular_generator', 'property_calculator',
        'admet_predictor', 'activity_predictor', 'candidate_ranker'}
    assert set(req.steps[-1].metadata['required_evidence']) == {'properties', 'activity', 'admet'}
    altered = query.replace('性质', '性质和 FooMetric').replace('properties', 'properties and FooMetric')
    assert ScientificObligationCompiler.is_profile_candidate(altered)
    assert ScientificObligationCompiler().compile(altered).status == 'rejected'


@pytest.mark.parametrize('suffix', ['', '不要将预测结果当作实验事实。'])
def test_target_design_with_admet_reaches_generated_candidate_workflow(suffix):
    from src.web.scientific_obligations import ScientificObligationCompiler
    c, a = api()
    query = '请针对人源 EGFR 设计 2 个候选小分子，给出 SMILES，计算分子量和 LogP，并预测 ADMET。' + suffix
    assert not ScientificObligationCompiler.is_profile_candidate(query)
    req = a.compile_web_requirements(AgentContext(query, 'target-design-admet', session_id='owner'),
                                     allowed_tools=c.WEB_TOOLS)
    assert [step.tool_name for step in req.steps] == [
        'target_database_search', 'llm_molecular_generator', 'property_calculator', 'admet_predictor']


def test_target_design_with_unknown_metric_is_not_silently_forwarded():
    from src.web.scientific_obligations import ScientificObligationCompiler
    query = '请针对人源 EGFR 设计 2 个候选小分子，计算 logD，并预测 ADMET。'
    assert ScientificObligationCompiler.is_profile_candidate(query)
    assert ScientificObligationCompiler().compile(query).status == 'rejected'


@pytest.mark.parametrize('endpoint,required', [('活性', 'activity'), ('ADMET', 'admet')])
def test_rank_explicit_evidence_across_all_candidates(endpoint, required):
    c, a = api()
    query = f'针对 BuChE 生成 8 个候选分子；评估{endpoint}，计算理化性质，然后按这些证据排序。'
    req = a.compile_web_requirements(AgentContext(query, 'partial-catalog'), allowed_tools=c.WEB_TOOLS)
    rank = req.steps[-1]
    assert rank.tool_name == 'candidate_ranker'
    assert tuple(rank.metadata['workflow_output_keys']) == ('molecules', 'properties', required)
    assert set(rank.metadata['required_evidence']) == {'properties', required}
    assert rank.metadata['docking_top_n'] == 8


def context(query='生成 3 个候选分子', skill='molecular_design', **kwargs):
    return AgentContext(query, 'web-requirements', session_id='owner', active_skill=skill, **kwargs)


@pytest.mark.parametrize('query,skill', [
    ('生成 3 个候选分子', 'molecular_design'),
    ('生成 3 个候选分子，要求 logP < 3', 'molecular_design'),
    ('针对 PDE5A 设计 3 个候选分子并筛选前 2 个', 'target_driven_design'),
    ('优化 CCO，降低 logP，生成 3 个候选分子', 'hit_to_lead_optimization'),
    ('全面分析 CCO', 'comprehensive_evaluation'),
    ('计算 CCO 的 ADMET', 'admet_assessment'),
    ('预测 CCO 的 PDE5A 活性', 'activity_prediction'),
    ('对 CCO 反向寻靶', 'reverse_target_prediction'),
    ('检索知识库中的乙醇', 'rag_search'),
    ('查找 PDE5A 靶点结构', 'target_database_search'),
])
def test_exact_compiled_step_roundtrip(query, skill):
    c, a = api()
    ctx = context(query, skill, temperature=0.25)
    expected = PlanCompiler().compile(TaskPlanner().plan(ctx), WorkflowCatalog().require(skill))
    req = a.compile_web_requirements(ctx, allowed_tools=c.WEB_TOOLS)
    restored = c.parse_web_requirements(req.model_dump(mode='json'))
    assert [asdict(s) for s in a.workflow_steps(restored)] == [asdict(s) for s in expected.plan.steps]
    assert dict(restored.dependencies) == dict(expected.dependencies)
    assert restored.metadata == expected.plan.metadata
    assert restored.request['query'] == query
    assert restored.request['temperature'] == 0.25
    assert restored.plan_sha256 == req.plan_sha256
    assert a.prepare_web_requirements(restored, context=ctx, request_kind='scientific',
        allowed_tools=c.WEB_TOOLS, required_tools=()) == req


def test_deep_immutability_and_reconstruction_isolation():
    c, a = api()
    req = a.compile_web_requirements(context(), allowed_tools=c.WEB_TOOLS)
    with pytest.raises((TypeError, ValueError)):
        req.steps[0].input_data['metadata']['requested_count'] = 9
    with pytest.raises((TypeError, ValueError)):
        req.dependencies['molecular_design'] = ()
    with pytest.raises((TypeError, ValueError)):
        req.metadata['requested_count'] = 9
    steps = a.workflow_steps(req)
    steps[0].input_data['metadata']['requested_count'] = 9
    assert a.workflow_steps(req)[0].input_data['metadata']['requested_count'] == 3


def test_generation_metadata_override_and_temperature_are_committed():
    c, a = api()
    ctx = context(metadata={'requested_count': 4}, temperature=0.3)
    req = a.compile_web_requirements(ctx, allowed_tools=c.WEB_TOOLS)
    assert req.metadata['requested_count'] == 4
    assert req.steps[0].input_data['metadata']['requested_count'] == 4
    ctx.temperature = 0.6
    with pytest.raises(ValueError):
        a.prepare_web_requirements(req, context=ctx, request_kind='scientific', allowed_tools=c.WEB_TOOLS, required_tools=())


@pytest.mark.parametrize('query,skill', [
    ('生成 11 个候选分子', 'molecular_design'),
    ('针对 PDE5A 和 EGFR 设计 3 个候选分子', 'target_driven_design'),
    ('执行对接', 'docking_simulation'),
    ('计算 CCO 的性质；发送电子邮件', 'admet_assessment'),
    ('计算 CCO 的性质并预测其 ADMET；生成 3 个候选分子', 'admet_assessment'),
])
def test_rejects_invalid_empty_or_uncovered_requests(query, skill):
    c, a = api()
    with pytest.raises(ValueError):
        a.compile_web_requirements(context(query, skill), allowed_tools=c.WEB_TOOLS)


def test_disabled_tools_and_unregistered_names_fail_closed():
    c, a = api()
    assert not {'molecular_docking', 'run_docking', 'prepare_receptor'} & c.WEB_TOOLS
    for tools, metadata in [(c.WEB_TOOLS - {'llm_molecular_generator'}, {}),
                            (c.WEB_TOOLS, {'capabilities': {'scientific_tools': False}}),
                            (c.WEB_TOOLS | {'arbitrary_shell'}, {})]:
        with pytest.raises(ValueError):
            a.compile_web_requirements(context(metadata=metadata), allowed_tools=tools)


def test_explicit_forbidden_clause_does_not_authorize_optional_defaults():
    c, a = api()
    req = a.compile_web_requirements(context('计算 CCO 的性质，不要计算类药性', 'admet_assessment'), allowed_tools=c.WEB_TOOLS)
    assert 'drug_likeness_assessment' in req.forbidden_tools
    assert [s.tool_name for s in req.steps] == ['property_calculator']


@pytest.mark.parametrize(('query', 'tools'), [
    ('计算 CCO 的分子量，不要检索文献。', ['property_calculator']),
    ('计算 CCO 的分子量和 logP，不要预测毒性。', ['property_calculator']),
    ('计算 CCO 的分子量并评估类药性，不要检索文献。',
     ['property_calculator', 'drug_likeness_assessment']),
])
def test_automatic_property_workflow_excludes_unrequested_assessments(query, tools):
    c, a = api()
    req = a.compile_web_requirements(context(query, None), allowed_tools=c.WEB_TOOLS)
    assert [step.tool_name for step in req.steps] == tools


@pytest.mark.parametrize('query', [
    '查询 BuChE 的靶点信息',
    '查询人源 BuChE 靶点的基础信息和可用实验结构，不要运行对接。',
    'Lookup BuChE target information',
])
def test_target_query_synonyms_compile_without_unrelated_tool_steps(query):
    c, a = api()
    req = a.compile_web_requirements(context(query, None), allowed_tools=c.WEB_TOOLS)
    assert [step.tool_name for step in req.steps] == ['target_database_search']
    assert req.steps[0].input_data == 'BCHE'


def test_wire_rejects_tampering_unknown_fields_native_objects_and_weakening():
    c, a = api()
    ctx = context('计算 CCO 的基础理化性质', 'admet_assessment')
    req = a.compile_web_requirements(ctx, allowed_tools=c.WEB_TOOLS)
    for change in [lambda p: p.update(unknown=True), lambda p: p.update(profile='ordinary-semantic-b1-v1'),
                   lambda p: p['steps'][0].update(required=False), lambda p: p.update(steps=[]),
                   lambda p: p.update(metadata={'bad': object()})]:
        raw = req.model_dump(mode='json')
        change(raw)
        with pytest.raises(ValueError):
            c.parse_web_requirements(raw)


def test_action_and_proof_are_closed_native_contracts():
    c, _ = api()
    assert c.parse_web_action_arguments({'step_ref': 'molecular_design'}).step_ref == 'molecular_design'
    for raw in [{'step_ref': 'x', 'smiles': 'CCO'}, {'step_ref': ''}, {'input_ref': 'user'}, {'step_ref': 'x\n'}]:
        with pytest.raises(ValueError):
            c.parse_web_action_arguments(raw)
    proof = dict(version='1', profile=c.WEB_PROFILE_REVISION, requirements_sha256='a'*64,
        action_sha256='b'*64, input_sha256='c'*64, plan_sha256='d'*64, step_ref='properties',
        roles=[dict(role='dependency', step_ref='molecular_design', evidence_id='evidence-1', output_sha256='e'*64)],
        own_source=None, selection_sha256=None, policy='web-v1')
    assert c.parse_web_binding_proof(proof).roles[0].step_ref == 'molecular_design'
    for raw in [dict(proof, policy='b1-v1'), dict(proof, roles=proof['roles']*13), dict(proof, extra='x')]:
        with pytest.raises(ValueError):
            c.parse_web_binding_proof(raw)


def test_preparation_cannot_accept_empty_scientific_plan():
    c, a = api()
    req = a.compile_web_requirements(context('hello', None), allowed_tools=c.WEB_TOOLS)
    assert req.steps == ()
    with pytest.raises(ValueError):
        a.prepare_web_requirements(req, context=context('hello', None), request_kind='scientific',
            allowed_tools=c.WEB_TOOLS, required_tools=())


def test_explicit_generated_property_action_is_not_dropped_by_old_planner():
    c, a = api()
    req = a.compile_web_requirements(context('生成 3 个候选分子，并计算理化性质'), allowed_tools=c.WEB_TOOLS)
    assert [s.tool_name for s in req.steps] == ['llm_molecular_generator', 'property_calculator']
    assert req.dependencies['properties'] == ('molecular_design',)
    assert req.steps[1].metadata['candidate_source'] == 'result'


def test_full_prompt_budget_rejects_instead_of_truncating_request():
    c, a = api()
    assert c.WEB_REQUIREMENTS_MAX_BYTES == 32768
    ctx = context(metadata={'audit_context': 'x' * 33000})
    with pytest.raises(ValueError):
        a.compile_web_requirements(ctx, allowed_tools=c.WEB_TOOLS)
    assert len(ctx.metadata['audit_context']) == 33000


@pytest.mark.parametrize('query', [
    'Calculate properties and predict quantum orbital energies',
    '计算 CCO 的性质并预测量子轨道能量',
    '计算 CCO 的性质然后预测量子轨道能量',
    'Calculate properties and then predict quantum orbital energies',
])
def test_known_clause_cannot_hide_unknown_conjoined_imperative(query):
    c, a = api()
    with pytest.raises(ValueError, match='uncovered_web_obligation'):
        a.compile_web_requirements(context(query, 'admet_assessment'), allowed_tools=c.WEB_TOOLS)


@pytest.mark.parametrize('query', [
    'Calculate properties and drug-likeness for CCO',
    '计算 CCO 的性质并评估类药性',
    '计算 CCO 的性质然后评估类药性',
])
def test_complete_known_conjoined_requests_still_compile(query):
    c, a = api()
    req = a.compile_web_requirements(context(query, 'admet_assessment'), allowed_tools=c.WEB_TOOLS)
    assert {s.tool_name for s in req.steps} == {'property_calculator', 'drug_likeness_assessment'}


@pytest.mark.parametrize('query', ['hello', '你好', '今天我们聊聊科研生活吧',
    '什么是ADMET', '什么是药物分子设计'])
def test_ordinary_chat_compiles_and_rebuilds_without_tool_permissions(query):
    c, a = api()
    ctx = context(query, None)
    req = a.compile_web_requirements(ctx, allowed_tools=c.WEB_TOOLS)
    assert req.workflow_name == 'ordinary_chat' and not req.steps
    assert a.prepare_web_requirements(req, context=ctx, request_kind='chat',
        allowed_tools=frozenset(), required_tools=frozenset()) == req


@pytest.mark.parametrize('query', ['什么是ADMET；计算 CCO 的 ADMET'])
def test_explanation_prefix_does_not_erase_execution_obligations(query):
    c, a = api()
    req = a.compile_web_requirements(context(query, None), allowed_tools=c.WEB_TOOLS)
    assert req.steps and req.workflow_name != 'ordinary_chat'
    with pytest.raises(ValueError):
        a.compile_web_requirements(context(query, None), allowed_tools=frozenset())


def test_unroutable_explanation_plus_generation_requires_clarification_not_chat():
    c, a = api()
    # The existing generation router excludes explanation-prefixed requests.
    # Coverage must still notice the later instruction, never drop it as chat.
    with pytest.raises(ValueError, match='uncovered_web_obligation'):
        a.compile_web_requirements(context('什么是药物分子设计；生成 1 个候选分子', None),
            allowed_tools=c.WEB_TOOLS)


@pytest.mark.parametrize('query', ['预测量子轨道能量', '执行对接', '查找上述排名第一个靶点结构'])
def test_unresolved_scientific_request_cannot_become_empty_chat(query):
    c, a = api()
    with pytest.raises(ValueError):
        a.compile_web_requirements(context(query, None), allowed_tools=c.WEB_TOOLS)


def test_server_resolved_molecule_guides_routing_without_rewriting_original_query():
    from src.agent.contracts.resolved_molecule import ResolvedScientificMolecule
    c, a = api()
    query = '计算刚才第二个分子的属性'
    selected = ResolvedScientificMolecule('source', 'presentation', 'a' * 64,
                                          'observation', 'candidate', 'CCN')
    ctx = context(query, None, resolved_molecule=selected)
    req = a.compile_web_requirements(ctx, allowed_tools=c.WEB_TOOLS)
    assert req.request['query'] == query
    assert req.request['resolved_molecule']['canonical_smiles'] == 'CCN'
    assert {s.tool_name for s in req.steps} == {'property_calculator', 'drug_likeness_assessment'}
    assert all(s.input_data == 'CCN' for s in req.steps)


def test_server_resolved_optimization_remains_optimization_not_new_target_design():
    from src.agent.contracts.resolved_molecule import ResolvedScientificMolecule
    c, a = api()
    query = '对第 2 个候选做两种优化，优先降低 logP，仍保留分子量小于 450 的约束。\n靶点: PDE'
    selected = ResolvedScientificMolecule('source', 'presentation', 'a' * 64,
                                          'observation', 'candidate', 'CCN')
    ctx = context(query, None, resolved_molecule=selected)
    req = a.compile_web_requirements(ctx, allowed_tools=c.WEB_TOOLS)
    assert req.workflow_name == 'hit_to_lead_optimization'
    assert req.request['query'] == query
    assert 'target_database_search' not in {step.tool_name for step in req.steps}
    assert 'lead_optimization_verifier' in {step.tool_name for step in req.steps}


@pytest.mark.parametrize(('suffix', 'skill', 'activity_expected'), [
    ('', None, False),
    ('，不要预测活性', None, False),
    ('，并预测 PDE5A 活性', 'hit_to_lead_optimization', True),
])
def test_automatic_lead_plan_only_includes_requested_activity(suffix, skill, activity_expected):
    c, a = api()
    query = '优化 CCO，降低 logP，生成 2 个候选分子' + suffix
    req = a.compile_web_requirements(context(query, skill), allowed_tools=c.WEB_TOOLS)
    steps = a.workflow_steps(req)
    assert ('activity_predictor' in {step.tool_name for step in steps}) is activity_expected
    verification = next(step for step in steps if step.tool_name == 'lead_optimization_verifier')
    keys = verification.metadata['workflow_output_keys']
    assert ('baseline_activity' in keys and 'candidate_activity' in keys) is activity_expected
    assert {'baseline', 'candidates', 'candidate_properties'} <= set(keys)


def test_automatic_lead_optimization_with_candidate_activity_keeps_both_obligations():
    c, a = api()
    query = ('优化 CC(=O)Oc1ccccc1C(=O)O，降低 logP，生成 2 个候选分子，'
             '并预测候选分子对人源 BChE 的活性。')
    req = a.compile_web_requirements(context(query, None), allowed_tools=c.WEB_TOOLS)
    assert req.workflow_name == 'hit_to_lead_optimization'
    steps = a.workflow_steps(req)
    assert {'llm_molecular_generator', 'property_calculator', 'activity_predictor',
            'lead_optimization_verifier'} <= {step.tool_name for step in steps}
    candidate_activity = next(step for step in steps if step.name == 'candidate_activity')
    assert candidate_activity.input_from == 'candidates'
