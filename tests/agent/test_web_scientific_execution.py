"""Task 3 Web execution contract: server-owned property obligations."""

import asyncio
from dataclasses import replace
import json

import pytest

from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
from src.agent.contracts.decision import FinishDecision, ToolDecision
from src.agent.tools.admet_predictor import ADMETPredictor
from src.agent.tools.property_calculator import PropertyCalculator
from test_admet_ai_integration import FakeBackend
from test_web_decision_runtime import ActualSocket, actual_app, cookie_for, result_of
from pi_web_support import PlannedWebModel, WebSocket, make_web_handler, run_web_turn, script_execution_intent
from src.web.decision_runtime import _Sender, _Turn
from src.web.default_tool_selection import missing_subject_offer
from src.web.scientific_obligations import ScientificObligationCompiler


@pytest.fixture
def web_handler(tmp_path):
    store = SQLiteAgentStateStore(tmp_path / "agent.sqlite")
    handler = make_web_handler([PropertyCalculator()], store, model=PlannedWebModel())
    try:
        yield handler
    finally:
        assert not handler.decision_runtime.active_owners
        handler.agent_system.tool_registry.close()


@pytest.fixture
def admet_web_handler(tmp_path):
    store = SQLiteAgentStateStore(tmp_path / "agent.sqlite")
    handler = make_web_handler(
        [PropertyCalculator(), ADMETPredictor(backend=FakeBackend())],
        store,
        model=PlannedWebModel(),
    )
    try:
        yield handler
    finally:
        assert not handler.decision_runtime.active_owners
        handler.agent_system.tool_registry.close()


def test_property_request_with_result_only_clause_executes_rdkit(web_handler):
    _, frames = run_web_turn(web_handler, "请计算 CCO 的分子量和 QED，并只输出工具结果。")
    result = result_of(frames)
    assert result["status"] == "completed"
    step, = result["tool_result_sequence"]
    assert step["tool_name"] == "property_calculator"
    record, = step["data"]
    assert record["smiles"] == "CCO"
    assert record["properties"]["molecular_weight"] == pytest.approx(46.07, abs=0.01)
    assert record["properties"]["qed"] == pytest.approx(0.407, abs=0.001)


def test_ready_property_plan_executes_real_rdkit_tool_and_publishes_evidence(web_handler):
    _, frames = run_web_turn(
        web_handler,
        "请分析 CCO 的分子性质，返回 LogP 和 TPSA。",
    )
    result = result_of(frames)

    assert result["status"] == "completed", result
    assert result["metadata"]["required_tools"] == ["property_calculator"]
    assert result["metadata"]["workflow_version"] == "web-property-v1"
    assert result["tool_result_sequence"][0]["status"] == "succeeded"
    assert result["tool_result_sequence"][0]["provenance"]
    assert result["tool_result_sequence"][0]["quality"]["evidence_id"]
    assert "CCO" in json.dumps(result, ensure_ascii=False)
    assert "46.07" in json.dumps(result, ensure_ascii=False) or "46.069" in json.dumps(result, ensure_ascii=False)
    assert "gmm-llama:latest" not in json.dumps(result, ensure_ascii=False)
    assert not any(frame.get("type") == "agent_event" and
                   frame.get("event", {}).get("event") == "tool_failed"
                   for frame in frames)


@pytest.mark.parametrize('query', [
    ('我计划将 PDB 1M17 与配体 SMILES: CCO 进行分子对接，但还没有确定口袋。'
     '请先说明开始之前需要准备什么，不要执行对接。'),
    ('我想把 SMILES: CCO 与 EGFR 的 PDB 1M17 进行分子对接，但口袋尚未确定。'
     '请先告诉我还需要哪些输入和准备，不要执行对接。'),
    ('我准备使用 PDB 1M17 和配体 SMILES: CCO 做分子对接，现在还没有确定口袋。'
     '请说明开始之前需要准备什么，暂时不要运行对接。'),
    ('我计划使用 PDB 1M17 和配体 SMILES: CCN 做分子对接，目前尚未确定口袋。'
     '请说明开始之前需要准备什么，暂时不要执行对接。'),
    ('我有 EGFR 结构 1M17 和配体 SMILES: CCO，想做分子对接，但还不知道结合口袋。'
     '对接前需要准备什么？先别运行。'),
    ('配体 SMILES: CCN，受体 PDB 1M17。口袋尚未确定，计划做分子对接。'
     '对接前需要准备什么？先不要执行。'),
])
def test_docking_preparation_consultation_does_not_execute_docking(web_handler, query):
    from src.web.web_business import WebTurnProjection
    complete, frames = run_web_turn(web_handler, query)
    assert complete['status'] == 'partial'
    assert all(term in complete['content'] for term in ('口袋', '受体', '配体', '盒子', '未执行'))
    assert not result_of(frames)['tool_result_sequence']
    extended = query + '再计算 CCO 的 LogP。'
    assert WebTurnProjection(extended, 's', []).followup(enable_tools=True) is None
    assert WebTurnProjection(query + '然后执行对接。', 's', []).followup(enable_tools=True) is None
    assert WebTurnProjection(query + '请查询 EGFR 结构。', 's', []).followup(enable_tools=True) is None


def test_docking_preparation_with_property_calculation_fulfills_both(web_handler):
    query = ('我有 EGFR 结构 1M17 和配体 SMILES: CCO，想做分子对接，但还不知道结合口袋。'
             '对接前需要准备什么？先别运行。再计算 CCO 的 LogP。')
    complete, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert '口袋' in complete['content'] and '未执行对接' in complete['content']
    assert 'logp' in complete['content'].lower()
    assert [item['tool_name'] for item in result['tool_result_sequence']] == ['property_calculator']
    assert result['tool_result_sequence'][0]['status'] == 'succeeded'


def test_docking_preparation_with_invalid_property_input_reports_failure(web_handler):
    query = ('我有 EGFR 结构 1M17 和配体 SMILES: CCO，想做分子对接，但还不知道结合口袋。'
             '对接前需要准备什么？先别运行。再计算 C1CC 的 LogP。')
    complete, frames = run_web_turn(web_handler, query)
    assert '未执行对接' in complete['content']
    assert '无法验证' in complete['content'] or '无效' in complete['content']
    assert not result_of(frames)['tool_result_sequence']


def test_docking_preparation_with_extra_action_is_not_split():
    from src.web.web_business import WebTurnProjection
    query = ('我有 EGFR 结构 1M17 和配体 SMILES: CCO，想做分子对接，但还不知道结合口袋。'
             '对接前需要准备什么？先别运行。再计算 CCO 的 LogP。然后执行对接。')
    assert WebTurnProjection(query, 's', []).mixed_execution_query is None


@pytest.mark.parametrize('query', [
    '检索布洛芬与阿司匹林口服生物利用度的文献，列出来源。',
    '请给出支持刚才两药口服生物利用度比较的具体数据和文献来源。',
])
def test_literature_request_does_not_claim_molecular_index_is_literature(web_handler, query, monkeypatch):
    from src.agent.decision_transport import DecisionResponse

    async def unavailable_search_plan(messages, **kwargs):
        assert messages[-1]['content'] == query
        decision = FinishDecision(version='1', action='finish', response_kind='chat', text='{}', evidence_ids=[])
        return DecisionResponse(decision, None, 'no-search-terms', {})

    monkeypatch.setattr(web_handler.model, 'decide', unavailable_search_plan)
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert result['status'] == 'not_calculated'
    assert not result['tool_result_sequence']
    assert '文献' in result['display_answer'] and '未' in result['display_answer']


@pytest.mark.parametrize('query', [
    '布洛芬的口服生物利用度一定比阿司匹林更好吗？',
    '所以布洛芬的口服生物利用度一定比阿司匹林更好吗？',
    '阿司匹林和布洛芬，哪个口服生物利用度更高？',
    '阿司匹林和布洛芬哪个口服生物利用度更高？请给出大概数值。',
])
def test_drug_bioavailability_comparison_requires_verified_evidence(web_handler, query):
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert result['status'] == 'not_calculated'
    assert not result['tool_result_sequence']
    assert '无法' in result['display_answer'] and '药代' in result['display_answer']


def test_bioavailability_comparison_does_not_consume_additional_calculation():
    from src.web.web_business import WebTurnProjection
    query = '阿司匹林和布洛芬，哪个口服生物利用度更高？再计算 CCO 的分子量。'
    projection = WebTurnProjection(query, 'separate-operations', [])
    assert projection.followup(enable_tools=True) is None


def test_bioavailability_comparison_and_independent_property_are_partial(web_handler):
    query = '阿司匹林和布洛芬，哪个口服生物利用度更高？再计算 CCO 的分子量。'
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert result['status'] == 'partial'
    assert [item['tool_name'] for item in result['tool_result_sequence']] == ['property_calculator']
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert all(term in complete['content'] for term in ('药代', '无法', 'CCO', '46.07'))


def test_bioavailability_and_property_summary_shows_both_obligations(web_handler):
    query = '阿司匹林和布洛芬，哪个口服生物利用度更高？再计算 CCO 的分子量。'
    _, frames = run_web_turn(web_handler, query, result_format='summary_details_v1')
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'partial'
    assert all(term in complete['content'] for term in ('药代', '无法', 'CCO', '46.07'))


def test_bioavailability_and_unknown_metric_do_not_publish_partial_calculation(web_handler):
    query = '阿司匹林和布洛芬，哪个口服生物利用度更高？再计算 CCO 的分子量和 FooMetric。'
    _, frames = run_web_turn(web_handler, query, result_format='summary_details_v1')
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'rejected'
    assert '药代' in complete['content'] and '未运行' in complete['content']
    assert '46.07' not in complete['content']


def test_correcting_mixed_invalid_structure_resumes_only_requested_calculation(web_handler):
    history = []
    session = 'mixed-invalid-correction'
    query = '阿司匹林和布洛芬，哪个口服生物利用度更高？再计算 C1CC 的分子量。'
    first, _ = run_web_turn(web_handler, query, history=history, session=session,
                            result_format='summary_details_v1')
    assert first['status'] == 'rejected'
    complete, frames = run_web_turn(web_handler, '更正为 CCO，请继续', history=history,
                                    session=session, result_format='summary_details_v1')
    assert complete['status'] == 'partial'
    assert all(value in complete['content'] for value in ('药代', '无法', 'CCO', '46.07'))
    assert 'logP' not in complete['content']


def test_herg_score_mismatch_is_explained_in_page_summary(admet_web_handler):
    from src.agent.candidate_evidence_followup import accepted_candidate_evidence
    from test_candidate_evidence_followup import observation
    session = 'herg-mismatch-summary'
    raw = {'trace_id': 'herg-trace', 'tool_result_sequence': [
        observation('admet_predictor', [{'smiles': 'CCO', 'admet': {
            'total_endpoints': 1, 'risk_count': 0, 'risk_threshold': .5,
            'risk_endpoint_ids': [], 'endpoints': {'hERG': {'value': .01059,
            'unit': '-', 'task_type': 'classification', 'category': 'Toxicity',
            'source': 'admet_ai_model'}}}}], 'herg-evidence')]}
    evidence = accepted_candidate_evidence(raw, '预测 CCO 的 ADMET，列出 hERG。', session)
    history = [{'candidate_evidence': evidence}]
    query = 'hERG 预测值 0.5 是否意味着 CCO 有 50% 的概率出现心脏毒性？'
    complete, _ = run_web_turn(admet_web_handler, query, history=history, session=session,
                               result_format='summary_details_v1')
    assert complete['status'] == 'not_calculated'
    assert '不一致' in complete['content'] and '核对' in complete['content']
    corrected = 'hERG 预测值 0.01059 是否意味着 CCO 有 1.059% 的概率出现心脏毒性？'
    complete, _ = run_web_turn(admet_web_handler, corrected, history=history, session=session,
                               result_format='summary_details_v1')
    assert complete['status'] == 'completed'
    assert all(term in complete['content'] for term in ('0.01059', '分类', '不能', '概率'))


@pytest.mark.parametrize('invalid_first', [False, True])
def test_named_admet_request_continues_after_user_supplies_smiles(tmp_path, invalid_first):
    class EndpointBackend(FakeBackend):
        def predict_batch(self, smiles, molecule_ids):
            rows = super().predict_batch(smiles, molecule_ids)
            for row in rows:
                other = ['AMES', 'BBB_Martins', 'Bioavailability_Ma', 'CYP1A2_Veith',
                         'CYP2C19_Veith', 'CYP2C9_Veith', 'CYP2D6_Veith', 'CYP3A4_Veith']
                for endpoint, value in [(name, .2) for name in other] + [('hERG', .12), ('DILI', .34)]:
                    row['admet']['endpoints'][endpoint] = {'value': value, 'unit': '-',
                        'task_type': 'classification', 'source': 'admet_ai_model', 'category': 'Toxicity'}
                    row['admet']['units'][endpoint] = '-'
            return rows
    handler = make_web_handler([ADMETPredictor(backend=EndpointBackend())],
        SQLiteAgentStateStore(tmp_path / 'named-resume.sqlite'), model=PlannedWebModel())
    try:
        history = []
        session = 'named-admet-resume'
        first, _ = run_web_turn(handler, '请预测阿司匹林的 ADMET，重点查看 hERG 和肝毒性。',
                                history=history, session=session, result_format='summary_details_v1')
        assert first['status'] == 'rejected' and 'SMILES:' in first['content']
        assert '下一条' in first['content']
        if invalid_first:
            invalid, _ = run_web_turn(handler, 'SMILES: C1CC', history=history, session=session,
                                      result_format='summary_details_v1')
            assert invalid['status'] == 'rejected' and 'SMILES' in invalid['content']
        complete, _ = run_web_turn(handler, 'SMILES: CC(=O)Oc1ccccc1C(=O)O',
                                   history=history, session=session, result_format='summary_details_v1')
        assert complete['status'] in ('completed', 'partial')
        assert all(term in complete['content'] for term in ('hERG', 'DILI', '0.12', '0.34', '未核验'))
    finally:
        handler.agent_system.tool_registry.close()


def test_named_admet_resume_rejects_ambiguous_or_extended_inputs():
    from src.web.web_business import WebTurnProjection
    previous = '请预测阿司匹林的 ADMET，重点查看 hERG 和肝毒性。'
    for supplied, history in [
        ('SMILES: C1CC', [{'user': previous, 'agent_used': False}]),
        ('SMILES: CCO，再预测活性', [{'user': previous, 'agent_used': False}]),
        ('SMILES: CCO', [{'user': previous + '再查询靶点。', 'agent_used': False}]),
        ('SMILES: CCO', [{'user': previous, 'agent_used': True}]),
        ('SMILES: CCO', [{'user': previous, 'agent_used': False}, {'user': '你好', 'agent_used': False}]),
    ]:
        projection = WebTurnProjection(supplied, 'named-boundary', history)
        assert projection.resumed_named_admet is None

    pending = [{'user': 'SMILES: C1CC', 'agent_used': False, 'pending_named_admet': previous}]
    unrelated = WebTurnProjection('你好', 'named-boundary', pending)
    assert 'pending_named_admet' not in unrelated.entry
    later = WebTurnProjection('SMILES: CCO', 'named-boundary', [unrelated.entry])
    assert later.resumed_named_admet is None


def test_mixed_correction_does_not_rewrite_valid_or_extended_request():
    from src.web.web_business import WebTurnProjection
    old = '阿司匹林和布洛芬，哪个口服生物利用度更高？再计算 C1CC 的分子量。'
    for correction, previous in [
        ('更正为 CCO，请继续，再预测活性。', old),
        ('更正为 CCO，请继续', old.replace('C1CC', 'CCN')),
    ]:
        projection = WebTurnProjection(correction, 'correction-boundary',
                                       [{'user': previous, 'agent_used': False}])
        assert projection.mixed_execution_query is None


def test_oral_absorption_and_bioavailability_concept_distinguishes_systemic_exposure(web_handler):
    _, frames = run_web_turn(web_handler, '口服吸收和口服生物利用度有什么区别？')
    result = result_of(frames)
    assert result['status'] == 'completed'
    assert not result['tool_result_sequence']
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert all(term in complete['content'] for term in ('肠壁', '体循环', '原形', '首过', '作用部位'))


@pytest.mark.parametrize('truncated', [False, True])
def test_target_resolution_ranking_does_not_claim_complete_corpus(tmp_path, truncated):
    from src.agent.tools.target_database_tool import TargetDatabaseTool
    calls = []
    class Service:
        def search_targets(self, query, **kwargs):
            calls.append(query)
            return {'status': 'resolved', 'results': [{'target_id': 1, 'gene_symbol': 'EGFR',
                'uniprot_id': 'P00533', 'organism': 'Homo sapiens', 'structure_count': 21 if truncated else 2}],
                'warnings': [], 'lookup_path': ['local']}
        def get_target_structures(self, target_id):
            return {'structures': [
                {'structure_id': '1M17', 'source': 'RCSB_PDB', 'structure_type': 'experimental',
                 'resolution': 2.6, 'ligand_ids': ['AQ4']},
                {'structure_id': '1MOX', 'source': 'RCSB_PDB', 'structure_type': 'experimental',
                 'resolution': 2.5, 'ligand_ids': ['NAG']}] + ([
                    {'structure_id': f'2A{i:02}', 'source': 'RCSB_PDB', 'structure_type': 'experimental',
                     'resolution': 2.0 if i == 0 else 1.0 if i == 18 else 3.0, 'ligand_ids': []}
                    for i in range(19)] if truncated else [])}
        def close(self):
            pass
    tool = TargetDatabaseTool()
    tool._service = Service()
    handler = make_web_handler([tool], SQLiteAgentStateStore(tmp_path / 'target.sqlite'), model=PlannedWebModel())
    try:
        query = '请查询人源 EGFR 的 UniProt 编号和实验解析结构，列出分辨率最高的三个 PDB 条目并说明是否有配体。'
        history = []
        _, frames = run_web_turn(handler, query, history, 'ranked-structures', result_format='summary_details_v1')
        result = result_of(frames)
        assert result['status'] == 'partial', result
        answer = result['final_answer']
        assert all(term in answer for term in ('无法确认全库分辨率最高', 'P00533', '1MOX', 'NAG'))
        if truncated:
            assert answer.index('2A18') < answer.index('2A00') < answer.index('1MOX')
            assert '2A01' not in answer and '1M17' not in answer and '21' in answer
            assert not any(word in answer for word in ('structure_list_truncated', 'partial_authoritative_results', '失败'))
            assert answer.startswith('## 靶点数据库检索结果'), answer
            assert not any(f.get('event', {}).get('event') == 'tool_failed' for f in frames)
            assert [s['structure_id'] for s in history[-1]['target_structure_evidence']['structures']] == ['2A18', '2A00', '1MOX']
            next_result, _ = run_web_turn(handler, '刚才列出的结构中哪个分辨率最高？', history,
                                          'ranked-structures', result_format='summary_details_v1')
            assert '2A18' in next_result['content'] and '1 Å' in next_result['content']
            assert next_result['status'] == 'completed' and '对接' not in next_result['content']
            assert len(calls) == 1
        else:
            assert answer.index('1MOX') < answer.index('1M17') and 'AQ4' in answer
    finally:
        handler.agent_system.tool_registry.close()


def test_property_comparison_explains_oral_absorption_limits(web_handler, oral_review):
    query = ('比较阿司匹林（CC(=O)Oc1ccccc1C(=O)O）和布洛芬（CC(C)Cc1ccc(C(C)C(=O)O)cc1）'
             '的 logP 与 TPSA，并解释这些差异对口服吸收的意义。')
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert result['status'] == 'completed', result
    assert [item['tool_name'] for item in result['tool_result_sequence']] == ['property_calculator']
    answer = result['display_answer']
    assert all(value in answer for value in ('1.31', '3.073', '63.6', '37.3', 'LogP', 'TPSA'))
    assert all(value in answer for value in ('不能', '口服吸收', '溶解', '离子'))


def _quantity_review(handler, fields, calculation=(1,), kinds=()):
    handler.model.independent_work = list(calculation)
    handler.model.independent_fields = fields
    handler.model.consultation = dict(intent='descriptor_concept', calculation=list(calculation),
                                      fields=fields, interpretations=list(kinds))


def _script_reads(handler, *reads, extremum=None):
    from tests.agent.test_result_readback import MixedModel
    replies = [{'source': 'descriptors', 'positions': [1], 'remaining': '', **r} for r in reads]
    if extremum:
        field, order = extremum
        replies.append(dict(extrema=[dict(clause=0, field=field, order=order)]))
    model = MixedModel(*replies)
    handler.model.decide = model.decide
    return model


def test_oral_comparison_only_interprets_the_displayed_metric(web_handler, monkeypatch):
    from unittest.mock import AsyncMock
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1], interpretations=['oral'])
    web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles={'2': 'oral'})
    web_handler.model.profile_reply = ToolDecision(
        version='1', action='tool', tool_name='property_calculator', purpose='Explain the calculated difference',
        arguments=dict(subject_ids=['smiles:1', 'smiles:2'], metrics=['mw'],
                       interpretation=dict(clauses=[2], interpretations=['oral'])))
    explain = AsyncMock(return_value='计算的分子量可辅助初筛，单凭它无法判断口服吸收。')
    monkeypatch.setattr(web_handler.decision_runtime.application.model, 'generate', explain)
    complete, _ = run_web_turn(web_handler, '比较 CCO 和 CCN 的分子量。这样的差异对口服吸收意味着什么？',
                               result_format='summary_details_v1')
    assert complete['status'] == 'completed' and '单凭它无法判断' in complete['content']
    assert 'TPSA' not in complete['content'] and 'logp' not in complete['content'].lower()
    explain.assert_awaited_once()
    run, = web_handler.agent_system.state_store.get_tool_executions(web_handler.web_turns[-1].trace_id)
    assert run['tool_name'] == 'property_calculator'
    assert [row['smiles'] for row in run['output']['data']] == ['CCO', 'CCN']


@pytest.mark.parametrize('question,restrictions', [
    ('下一轮调整结构时，凭这些结果能决定先改哪里吗？', []),
    ('Can these figures tell me which part to change first?', []),
    ('并指出结果对后续优化的意义。', []),
    ('只讨论这些数据能否决定位点，暂时别生成新结构。', [3]),
])
def test_design_decision_uses_only_the_calculated_evidence(web_handler, question, restrictions):
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1],
                                          interpretations=['design_scope'])
    from src.agent.planning.request_parsing import request_clauses
    ids = [i for i in range(2, 2 + len(request_clauses(question))) if i not in restrictions]
    discussion = _one_question(ids, 'design_scope')
    web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles=discussion)
    if restrictions:
        web_handler.model.independent_reporting = restrictions
        web_handler.model.consultation['reporting_only'] = restrictions
    complete, _ = run_web_turn(web_handler, '请计算 CCO 的理化性质。' + question, result_format='summary_details_v1')
    assert complete['status'] == 'completed'
    assert all(fact in complete['content'] for fact in ('CCO', '46.07', '整分子', '位点', '优化目标'))
    calls = web_handler.agent_system.state_store.get_tool_executions(web_handler.web_turns[-1].trace_id)
    assert [call['tool_name'] for call in calls] == ['property_calculator']


@pytest.mark.parametrize('goal, focus, accepted', [
    ('想调整亲脂性', 'logp', True), ('想调整亲脂性', 'tpsa', False),
    ('想以 logP 为基准', 'mw', False),
])
def test_design_evidence_focus_is_bound_to_requested_observations(web_handler, goal, focus, accepted):
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1],
                                          interpretations=['design_scope'], focus_metric=focus)
    web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles=_one_question([2, 3], 'design_scope'))
    complete, _ = run_web_turn(web_handler, f'计算 CCO 的分子量和 logP。{goal}，这些数能告诉我先改哪里吗？',
                               result_format='summary_details_v1')
    calls = web_handler.agent_system.state_store.get_tool_executions(web_handler.web_turns[-1].trace_id)
    if accepted:
        assert complete['status'] == 'completed' and '以表中的 logP 为比较基准' in complete['content']
        assert '-0.001' in complete['content'] and len(calls) == 1
    else:
        assert complete['status'] == 'rejected' and not calls


def test_generic_descriptor_explanation_does_not_complete_optimization_request(web_handler, monkeypatch):
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1],
                                          interpretations=['design', 'design_advice'])
    web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles={'2': 'design', '3': 'design_advice'})

    async def explain(*args, **kwargs):
        return 'LogP 描述分子亲脂性，可作为研究参考。'
    monkeypatch.setattr(web_handler.decision_runtime.application.model, 'generate', explain)
    _, frames = run_web_turn(web_handler, '请计算 CCO 的理化性质。解释这些数值，给我一个有证据支持的具体改动位点。')
    result = result_of(frames)
    assert result['status'] == 'partial', result
    assert '优化建议尚未生成' in json.dumps(result, ensure_ascii=False)


def test_reviewed_calculation_with_declined_explanation_does_not_generate_prose(web_handler, monkeypatch):
    from unittest.mock import AsyncMock
    explain = AsyncMock(return_value='不应展示的说明')
    monkeypatch.setattr(web_handler.decision_runtime.application.model, 'generate', explain)
    web_handler.model.independent_work = [1]
    web_handler.model.independent_reporting = [2, 3]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1],
                                          interpretations=[], reporting_only=[2, 3])
    complete, _ = run_web_turn(web_handler, '计算 CCO 的分子量。不必再说明这些结果，只把表给我。',
                               result_format='summary_details_v1')
    assert complete['status'] == 'completed' and '46.07' in complete['content']
    assert sum('review_descriptor_work' in m[0]['content'] for m in web_handler.model.messages) == 1
    explain.assert_not_awaited()


@pytest.mark.parametrize('subject, expected_warning', [
    ('阿司匹林（SMILES: CCO）', True),
    ('分子（SMILES: CCO）', False),
])
def test_property_and_drug_likeness_preserve_missing_optimization_warning(tmp_path, subject, expected_warning):
    from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment
    store = SQLiteAgentStateStore(tmp_path / 'mixed.sqlite')
    handler = make_web_handler([PropertyCalculator(), DrugLikenessAssessment()], store, model=PlannedWebModel())
    handler.model.independent_work = [1]
    handler.model.consultation = dict(intent='descriptor_concept', calculation=[1], interpretations=['design_advice'])
    handler.model.calculation_scope = dict(prerequisites=[], discussion_roles={'2': 'design_advice'})
    try:
        query = (f'请评估{subject}的理化性质和类药性，'
                 '请据此推荐一个具体改动位点。')
        _, frames = run_web_turn(handler, query)
        result = result_of(frames)
        assert result['status'] == 'partial', (result.get('metadata'), [x.get('tool_name') for x in result.get('tool_result_sequence', [])])
        assert '优化建议尚未生成' in json.dumps(result, ensure_ascii=False)
        assert [t['tool_name'] for t in result['tool_result_sequence']] == ['property_calculator', 'drug_likeness_assessment']
        assert ('名称与所给结构的对应关系未核验' in json.dumps(result, ensure_ascii=False)) is expected_warning
    finally:
        handler.agent_system.tool_registry.close()


def test_oral_explanation_does_not_discard_a_later_operation():
    from src.web.web_business import WebTurnProjection
    query = '比较 CCO 和 CCN 的 logP 与 TPSA，并解释这些差异对口服吸收的意义。再预测 CCO 的活性。'
    assert WebTurnProjection(query, 'session', []).execution_query() == query


def test_oral_explanation_keeps_an_explicit_property_bound(web_handler, oral_review):
    query = ('比较 CCO 和 CCN 的 logP 与 TPSA，并判断 logP < 1，'
             '并解释这些差异对口服吸收的意义。')
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert result['status'] == 'completed', result
    assert [item['tool_name'] for item in result['tool_result_sequence']] == ['property_calculator']
    assert '约束检查' in result['display_answer'] and result['display_answer'].count('满足') == 2
    assert '口服吸收' in result['display_answer'] and '不能' in result['display_answer']


def test_oral_explanation_with_ambiguous_bound_is_not_reported_complete(web_handler, oral_review):
    query = ('比较 CCO 和 CCN 的 logP 与 TPSA，并判断 logP = 1，'
             '并解释这些差异对口服吸收的意义。')
    _, frames = run_web_turn(web_handler, query)
    assert result_of(frames)['status'] != 'completed'


def test_oral_explanation_uses_unrounded_logp_for_bound(web_handler, oral_review):
    query = ('比较 CCO 和 CCN 的 logP 与 TPSA，并判断 logP < -0.001，'
             '并解释这些差异对口服吸收的意义。')
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert result['status'] == 'completed', result
    assert '| `CCO` | logP < -0.001 | 满足 |' in result['display_answer']
    assert '按原始值相差 0.0336' in result['display_answer']
    assert '口服吸收' in result['display_answer']


def test_clogp_request_reaches_property_calculator(web_handler):
    _, frames = run_web_turn(web_handler, '计算 CCO 的 cLogP。')
    result = result_of(frames)
    assert result['status'] == 'completed'
    assert result['tool_result_sequence'][0]['tool_name'] == 'property_calculator'


@pytest.mark.parametrize('query', [
    '计算阿司匹林（SMILES: CC(=O)Oc1ccccc1C(=O)O）的分子量、logP、氢键供体和受体数，并判断是否符合 Lipinski 五规则。',
    '计算 CC(=O)Oc1ccccc1C(=O)O 的分子量、logP、HBD、HBA，并判断是否符合 Lipinski 规则。',
])
def test_lipinski_request_runs_both_requested_assessments(tmp_path, query):
    from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment
    handler = make_web_handler([PropertyCalculator(), DrugLikenessAssessment()],
        SQLiteAgentStateStore(tmp_path / 'lipinski.sqlite'), model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, query)
        result = result_of(frames)
        assert result['status'] == 'completed', result
        assert {item['tool_name'] for item in result['tool_result_sequence']} == {
            'property_calculator', 'drug_likeness_assessment'}
        assert set(result['metadata']['metrics']) >= {'mw', 'logp', 'hbd', 'hba'}
        complete = next(frame for frame in frames if frame['type'] == 'complete')
        assert 'Lipinski' in complete['content'] and '180' in complete['content']
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize('query', [
    '请分别判断 CCO 和 CCN 是否符合 Lipinski 五规则。',
    '请分别评估 SMILES: CC(=O)Oc1ccccc1C(=O)O 和 SMILES: CC(C)Cc1ccc(cc1)C(C)C(=O)O 是否符合 Lipinski 五规则。',
])
def test_explicit_batch_lipinski_runs_real_assessment(tmp_path, query):
    from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment
    handler = make_web_handler([DrugLikenessAssessment()],
        SQLiteAgentStateStore(tmp_path / 'batch-lipinski.sqlite'), model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, query)
        result = result_of(frames)
        complete = next(frame for frame in frames if frame['type'] == 'complete')
        assert result['status'] == 'completed', result
        assert [item['tool_name'] for item in result['tool_result_sequence']] == ['drug_likeness_assessment']
        assert len(result['tool_result_sequence'][0]['data']) == 2
        assert 'Lipinski' in complete['content'] and '生物利用度' in complete['content']
        assert 'QED' not in complete['content'] and '综合评分' not in complete['content']
    finally:
        handler.agent_system.tool_registry.close()


def test_batch_lipinski_plan_rejects_invalid_structure():
    plan = ScientificObligationCompiler().compile('请分别判断 CCO 和 C1CC 是否符合 Lipinski 五规则。')
    assert plan.status == 'rejected' and not plan.steps


def test_batch_lipinski_keeps_explicit_property_request(tmp_path):
    from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment
    handler = make_web_handler([PropertyCalculator(), DrugLikenessAssessment()],
        SQLiteAgentStateStore(tmp_path / 'combined-batch-lipinski.sqlite'), model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, '计算 CCO 和 CCN 的分子量、logP，并判断是否符合 Lipinski 五规则。')
        result = result_of(frames)
        complete = next(frame for frame in frames if frame['type'] == 'complete')
        assert result['status'] == 'completed', result
        assert {item['tool_name'] for item in result['tool_result_sequence']} == {'property_calculator', 'drug_likeness_assessment'}
        assert all(value in complete['content'] for value in ('CCO', 'CCN', 'Lipinski', '46.07', '45.08'))
    finally:
        handler.agent_system.tool_registry.close()


def test_batch_lipinski_does_not_accept_missing_result_row(tmp_path):
    from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment
    class IncompleteAssessment(DrugLikenessAssessment):
        def execute(self, query):
            result = super().execute(query)
            result['data'] = result['data'][:1]
            return result
    handler = make_web_handler([IncompleteAssessment()],
        SQLiteAgentStateStore(tmp_path / 'missing-batch-lipinski.sqlite'), model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, '请分别判断 CCO 和 CCN 是否符合 Lipinski 五规则。',
                                 result_format='summary_details_v1')
        result = result_of(frames)
        assert result['status'] == 'partial'
        assert handler.agent_system.state_store.get_run(result['trace_id'])['status'] == 'partial'
        assert all(text in result['display_answer'] for text in ('CCO', '符合', 'CCN', '未返回'))
    finally:
        handler.agent_system.tool_registry.close()


def test_missing_property_tool_does_not_skip_independent_lipinski(tmp_path):
    from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment
    handler = make_web_handler([DrugLikenessAssessment()],
        SQLiteAgentStateStore(tmp_path / 'independent.sqlite'), model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, '计算 CCO 和 CCN 的分子量、logP，并判断是否符合 Lipinski 五规则。',
                                 result_format='summary_details_v1')
        result = result_of(frames)
        assert result['status'] == 'partial'
        assert all(text in result['display_answer'] for text in ('性质', '不可用', 'CCO', 'CCN', 'Lipinski'))
        assert handler.agent_system.state_store.get_run(result['trace_id'])['status'] == 'partial'
    finally:
        handler.agent_system.tool_registry.close()


def test_failed_descriptor_row_keeps_original_position_and_only_succeeded_values(tmp_path):
    class RowFailure(PropertyCalculator):
        def execute(self, query):
            result = super().execute(query)
            result['data'][0] = {'smiles': 'CCO', 'properties': {}, 'status': 'failed'}
            return result
    handler = make_web_handler([RowFailure()],
        SQLiteAgentStateStore(tmp_path / 'row-status.sqlite'), model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, '比较 CCO 和 CCN 的分子性质。', result_format='summary_details_v1')
        result = result_of(frames)
        assert result['status'] == 'partial'
        assert all(text in result['display_answer'] for text in ('第 1 项 CCO', '失败', 'CCN', '45.08'))
        record, = handler.agent_system.state_store.get_tool_executions(result['trace_id'])
        assert [row['smiles'] for row in record['output']['data']] == ['CCN']
        assert [row['status'] for row in record['output']['quality']['batch_rows']] == ['failed', 'succeeded']
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize(('subject', 'warning'), [
    ('阿司匹林（SMILES: CCO）', True),
    ('阿司匹林（SMILES: CC(=O)Oc1ccccc1C(=O)O）', True),
    ('CC(=O)Oc1ccccc1C(=O)O', False),
])
def test_combined_lipinski_reports_unverified_molecule_names(tmp_path, subject, warning):
    from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment
    handler = make_web_handler([PropertyCalculator(), DrugLikenessAssessment()],
        SQLiteAgentStateStore(tmp_path / 'identity.sqlite'), model=PlannedWebModel())
    try:
        query = f'计算{subject}的分子量、logP、HBD、HBA，并判断是否符合 Lipinski 规则。'
        _, frames = run_web_turn(handler, query)
        result = result_of(frames)
        assert result['status'] == 'completed'
        assert any('名称与所给结构的对应关系未核验' in item for item in result['warnings']) is warning
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize(('query', 'warning'), [
    ('计算 Cc1cc(O)cc(F)c1 和 CCc1cc(N)cc(OC)c1 的分子量和 logP。', False),
    ('计算 CC(=O)Oc1ccccc1C(=O)O 的分子量。', False),
    ('请计算乙醇（CCO）的分子量和 logP。', True),
    ('请计算乙醇（CCN）的分子量和 logP。', True),
    ('请计算乙醇 CCN 的分子量和 logP。', True),
    ('请计算乙醇 CCO 的分子量和 logP。', True),
    ('请计算 CCO 的分子量和 logP。', False),
    ('比较阿司匹林 CCO 和 对乙酰氨基酚 CCN 的分子量和 logP。', True),
    ('比较 CCO 和 阿司匹林 CCN 的分子量和 logP。', True),
    ('比较 CCO 和 CCN 的分子量和 logP。', False),
    ('比较乙醇（CCO）和 CCc1cc(N)cc(OC)c1 的分子量。', True),
])
def test_name_structure_warning_ignores_smiles_branches(web_handler, query, warning):
    _, frames = run_web_turn(web_handler, query)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'completed', complete
    assert any('名称与所给结构的对应关系未核验' in item for item in result_of(frames)['warnings']) is warning


def test_property_threshold_checks_compare_full_precision(web_handler):
    _, frames = run_web_turn(web_handler,
        '比较 CCO 和 CCN 的分子量与 logP，判断它们是否满足分子量不大于 45.08 Da。')
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'completed'
    assert 'CCO' in complete['content'] and '不满足' in complete['content']
    assert '| `CCN` | 分子量 <= 45.08 Da | 不满足 |' in complete['content'], result_of(frames)


def test_two_molecule_natural_threshold_question_uses_full_precision(web_handler):
    query = '比较 CCO 和 CCN 的分子量和 logP，判断两者是否都不超过分子量 45.08 Da。'
    _, frames = run_web_turn(web_handler, query)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'completed'
    assert 'CCO' in complete['content'] and '不满足' in complete['content']
    assert '| `CCN` | 分子量 <= 45.08 Da | 不满足 |' in complete['content']


def test_unrecognized_constraint_never_displays_an_empty_markdown_table(web_handler):
    query = '比较 CCO 和 CCN 的分子量和 logP，判断两者是否都不超过分子量 45.08 kDa。'
    _, frames = run_web_turn(web_handler, query)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'partial'
    assert '部分约束无法识别或存在歧义，未验证' in complete['content']
    assert '| SMILES | 约束 | 结果 |' not in complete['content']


def test_mixed_supported_and_unrecognized_constraints_are_not_dropped(web_handler):
    query = ('比较 CCO 和 CCN 的分子量和 logP，判断它们是否满足'
             '分子量不大于 50 Da 和 logP 不大于 2 kDa。')
    _, frames = run_web_turn(web_handler, query)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'partial'
    assert '分子量 <= 50.0 Da' in complete['content'] and '满足' in complete['content']
    assert '部分约束无法识别或存在歧义，未验证' in complete['content']
    assert '未验证：logP' in complete['content']


def test_unknown_constraints_name_each_unverified_metric():
    from src.web.property_constraints import property_constraint_report
    report, partial = property_constraint_report(
        '分子量不大于 50 kDa，logP 不大于 2 kDa。',
        [{'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': -0.001}}])
    assert partial
    assert '未验证：分子量、logP' in report
    assert '| SMILES | 约束 | 结果 |' not in report


def test_property_threshold_question_is_answered_without_hiding_extra_metrics(web_handler):
    query = '请计算 CCO 的分子量，并判断其分子量是否小于 50 Da。'
    _, frames = run_web_turn(web_handler, query)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'completed', complete
    assert 'CCO' in complete['content'] and '分子量 < 50.0 Da' in complete['content']
    assert '满足' in complete['content']
    _, frames = run_web_turn(web_handler, query[:-1] + '，并计算 FooMetric。')
    assert result_of(frames)['status'] == 'rejected'


@pytest.mark.parametrize('query,properties,state,incomplete', [
    ('分子量不大于 50 Da', {'molecular_weight': 46.07}, '满足', False),
    ('分子量小于 46.07 Da', {'molecular_weight': 46.07}, '未验证', True),
    ('HBA 不大于 1', {'hba': 1}, '满足', False),
    ('logP 小于 2', {}, '未验证', True),
    ('分子量约为 50', {'molecular_weight': 46.07}, '未验证', True),
])
def test_property_threshold_report_respects_precision_and_missing_values(query, properties, state, incomplete):
    from src.web.property_constraints import property_constraint_report
    report, partial = property_constraint_report(query, [{'smiles': 'CCO', 'properties': properties}])
    assert state in report
    assert partial is incomplete


def test_human_buche_full_name_activity_reaches_the_tool(tmp_path):
    from src.agent.tools.activity_predictor_tool import ActivityPredictorTool
    handler = make_web_handler([ActivityPredictorTool()], SQLiteAgentStateStore(tmp_path / 'activity.sqlite'),
                               model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, '请预测 SMILES: CCO 对人丁酰胆碱酯酶（BuChE）的活性。')
        result = result_of(frames)
        assert result['tool_result_sequence'], result
        assert result['tool_result_sequence'][0]['tool_name'] == 'activity_predictor'
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize('query', [
    '请预测 SMILES: CCO 对人丁酰胆碱酯酶（BuChE）的抑制活性。',
    '请预测 SMILES: CCO 对人丁酰胆碱酯酶（BuChE）的抑制活性，并说明模型是否支持该靶点以及该分子是否在模型适用域内。',
])
def test_human_buche_inhibitory_activity_reaches_the_tool(tmp_path, query):
    from src.agent.tools.activity_predictor_tool import ActivityPredictorTool
    handler = make_web_handler([ActivityPredictorTool()], SQLiteAgentStateStore(tmp_path / 'human-inhibition.sqlite'),
                               model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, query)
        result = result_of(frames)
        assert result['tool_result_sequence'], result
        assert result['tool_result_sequence'][0]['tool_name'] == 'activity_predictor'
    finally:
        handler.agent_system.tool_registry.close()


def test_explicit_generation_only_respects_prediction_exclusions():
    from src.agent.contracts import AgentContext
    from src.agent.contracts.web_requirements import WEB_TOOLS
    from src.agent.scientific_session.web_requirements import compile_web_requirements
    query = '请仅生成两个潜在 BuChE 抑制剂候选分子并给出 SMILES，不要预测活性或 ADMET。'
    plan = compile_web_requirements(AgentContext(query, 'gen-only', session_id='owner'), allowed_tools=WEB_TOOLS)
    assert [step.tool_name for step in plan.steps] == ['llm_molecular_generator']
    assert {'activity_predictor', 'admet_predictor'} <= set(plan.forbidden_tools)
    assert plan.metadata['requested_count'] == 2
    with pytest.raises(ValueError):
        compile_web_requirements(AgentContext(query + ' 然后对 CCO 执行分子对接。',
                                             'gen-and-dock', session_id='owner'), allowed_tools=WEB_TOOLS)


@pytest.mark.parametrize('first,expected', [
    ('计算 CCO 的 LogP。', 'completed'),
    ('计算 CCO 和 CCN 的 LogP。', 'not_calculated'),
])
def test_property_followup_resolves_only_one_prior_molecule(actual_app, first, expected):
    async def run():
        async with actual_app(mode='pi', ordinary_policy='medchat-web-v1') as app:
            cookie = await cookie_for(app.app)
            async with ActualSocket(app.app, cookie) as socket:
                await socket.ready()
                initial = result_of(await socket.turn({'message': first, 'enable_tools': True}))
                assert initial['status'] == 'completed'
                return result_of(await socket.turn({'message': '这个分子的分子量是多少？',
                                                    'enable_tools': True}))

    result = asyncio.run(run())
    assert result['status'] == expected
    assert result['tool_result_sequence'] == []
    if expected == 'completed':
        assert 'CCO' in json.dumps(result, ensure_ascii=False)
        assert '46.07' in json.dumps(result, ensure_ascii=False)
    else:
        assert all(smiles in result['final_answer'] for smiles in ('CCO', 'CCN'))
        assert '46.07' not in result['final_answer']


def test_property_followup_uses_most_recent_single_molecule(actual_app):
    async def run():
        async with actual_app(mode='pi', ordinary_policy='medchat-web-v1') as app:
            cookie = await cookie_for(app.app)
            async with ActualSocket(app.app, cookie) as socket:
                await socket.ready()
                for message in ('计算 CCO 的分子量和 LogP。', '再计算 CCN 的分子量和 LogP。'):
                    assert result_of(await socket.turn({'message': message, 'enable_tools': True}))['status'] == 'completed'
                return result_of(await socket.turn({'message': '刚才这个分子的 LogP 是多少？',
                                                    'enable_tools': True}))

    result = asyncio.run(run())
    assert result['status'] == 'completed'
    assert 'CCN' in json.dumps(result, ensure_ascii=False)
    assert 'CCO' not in json.dumps(result, ensure_ascii=False)


def test_ambiguous_property_followup_asks_for_a_structure(actual_app):
    async def run():
        async with actual_app(mode='pi', ordinary_policy='medchat-web-v1') as app:
            cookie = await cookie_for(app.app)
            async with ActualSocket(app.app, cookie) as socket:
                await socket.ready()
                assert result_of(await socket.turn({'message': '计算 CCO 和 CCN 的分子量和 LogP。',
                                                    'enable_tools': True}))['status'] == 'completed'
                clarification = result_of(await socket.turn({'message': '刚才这个分子的 LogP 是多少？',
                                                             'enable_tools': True}))
                resumed = result_of(await socket.turn({'message': 'CCN', 'enable_tools': True}))
                return clarification, resumed

    result, resumed = asyncio.run(run())
    rendered = json.dumps(result, ensure_ascii=False)
    assert '多个分子' in rendered and 'SMILES' in rendered
    assert 'LogP' in rendered
    assert '候选集合' not in rendered
    assert resumed['status'] == 'completed'
    assert result['tool_result_sequence'] == resumed['tool_result_sequence'] == []
    assert 'CCN' in json.dumps(resumed, ensure_ascii=False)
    assert 'CCO' not in json.dumps(resumed, ensure_ascii=False)


def test_property_clarification_does_not_inherit_across_boundaries():
    from src.web.web_business import WebTurnProjection
    history = [{'property_clarification': {'session_id': 'owner', 'metrics': 'LogP',
                                           'candidates': ['CCO', 'CCN']}}]
    assert WebTurnProjection('CCN', 'owner', history).execution_query() == '计算 CCN 的 LogP。'
    assert WebTurnProjection('CCN', 'other', history).execution_query() == 'CCN'
    assert WebTurnProjection('CCC', 'owner', history).execution_query() == 'CCC'
    assert WebTurnProjection('CCN，再预测活性', 'owner', history).execution_query() == 'CCN，再预测活性'
    assert WebTurnProjection('CCN', 'owner', history + [{'user': '其他问题'}]).execution_query() == 'CCN'


@pytest.mark.parametrize('query,expected,excluded', [
    ('请计算 CCO 的 LogP。', ('logP',), ('TPSA', '分子量', 'QED')),
    ('计算 CCO 的分子量和 TPSA。', ('分子量', 'TPSA'), ('logP', 'QED')),
    ('计算 CCO 的分子性质。', ('分子量', 'logP', 'TPSA', 'QED'), ()),
    ('计算 CCO 和 CCN 的 LogP。', ('CCO', 'CCN', 'logP'), ('TPSA', '分子量', 'QED')),
    ('计算 CCO 和 CCN 的分子量和 TPSA。', ('CCO', 'CCN', '分子量', 'TPSA'), ('logP', 'QED')),
])
def test_compiled_property_summary_shows_requested_metrics(web_handler, query, expected, excluded):
    from src.agent.contracts import AgentResult, RunOutcome
    from src.agent.orchestrators import WorkflowOrchestrator
    from src.web.result_summary import prepare_summary
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert result['status'] == 'completed'
    raw = result['tool_result_sequence'][0]
    observation = WorkflowOrchestrator._result_from_checkpoint(raw['tool_name'],
        {'output': raw, 'status': raw['status']})
    published = AgentResult(result['trace_id'], True, '', tool_results=[observation],
        outcome=RunOutcome.COMPLETED, metadata={**result['metadata'], 'binding_profile': 'medchat-web-v1'})
    frame, details = prepare_summary(web_handler, published)
    assert all(label in frame['display_answer'] for label in expected)
    assert all(label not in frame['display_answer'] for label in excluded)
    assert 'molecular_weight' in json.dumps(details, ensure_ascii=False)


def test_compiled_drug_likeness_displays_validated_result_in_summary(tmp_path):
    from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment
    handler = make_web_handler([DrugLikenessAssessment()], SQLiteAgentStateStore(tmp_path / 'agent.sqlite'),
                               model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, '请评估阿司匹林（SMILES: CC(=O)Oc1ccccc1C(=O)O）的成药性。')
        result = result_of(frames)
        assert result['status'] == 'completed'
        from src.agent.contracts import AgentResult, RunOutcome
        from src.agent.orchestrators import WorkflowOrchestrator
        from src.web.result_summary import prepare_summary
        raw = result['tool_result_sequence'][0]
        observation = WorkflowOrchestrator._result_from_checkpoint(raw['tool_name'],
            {'output': raw, 'status': raw['status']})
        published = AgentResult(result['trace_id'], True, '', tool_results=[observation],
            outcome=RunOutcome.COMPLETED, metadata={**result['metadata'], 'binding_profile': 'medchat-web-v1'})
        frame, _ = prepare_summary(handler, published)
        assert '类药性评估结果' in frame['display_answer']
        assert 'QED' in frame['display_answer'] and 'CC(=O)Oc1ccccc1C(=O)O' in frame['display_answer']
        assert '规则综合评分' in frame['display_answer']
        assert 'Lipinski' in frame['display_answer'] and '违反 0 项' in frame['display_answer']
        observation.quality['validated'] = False
        frame, _ = prepare_summary(handler, published)
        assert '类药性评估结果' not in frame['display_answer']
    finally:
        handler.agent_system.tool_registry.close()


def test_named_structure_discloses_that_name_was_not_verified(web_handler):
    _, frames = run_web_turn(web_handler, '计算阿司匹林（CCO）的分子量和 logP。')
    result = result_of(frames)
    assert result['status'] == 'completed'
    assert any('名称' in warning and '未核验' in warning for warning in result['warnings'])
    assert 'CCO' in result['display_answer']


def test_name_warning_does_not_mark_completed_explanation_as_partial(web_handler, monkeypatch):
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1], interpretations=['oral'])
    web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles={'2': 'oral'})

    async def explanation(*args, **kwargs):
        return '分子量和 logP 可用于初步描述分子的理化特征。'

    monkeypatch.setattr('src.web.models.generate_for_chat', explanation)
    _, frames = run_web_turn(web_handler,
        '比较阿司匹林（CCO）和布洛芬（CCN）的分子量和 logP，并说明结果对口服成药性的意义。')
    result = result_of(frames)
    assert result['status'] == 'completed'
    assert any('未核验' in warning for warning in result['warnings'])
    assert '结果解释' in result['display_answer']


@pytest.mark.parametrize('focus', [None, 'logp'])
def test_descriptor_significance_keeps_calculation_and_explanation(web_handler, monkeypatch, focus):
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1], interpretations=['design'],
                                          focus_metric=focus)
    web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles={'2': 'design'})
    async def explanation(*args, **kwargs):
        return 'logP 描述分子的亲脂性，可用于药物设计中的初步筛选。'

    monkeypatch.setattr('src.web.models.generate_for_chat', explanation)
    _, frames = run_web_turn(web_handler, '计算 CCO 的 logP，并解释这个数值对药物设计的意义。')
    result = result_of(frames)
    assert result['status'] == 'completed'
    assert result['tool_result_sequence'][0]['tool_name'] == 'property_calculator'
    assert 'CCO' in result['display_answer'] and '结果解释' in result['display_answer']


@pytest.mark.parametrize('question', [
    '做初筛时，这个数究竟能告诉我什么？',
    'How should I use this number in an initial screen?',
    '做 ADMET 初筛时，这个数能告诉我什么？',
])
def test_property_interpretation_uses_the_original_question_and_one_result(web_handler, monkeypatch, question):
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1], interpretations=['design'])
    from src.agent.planning.request_parsing import request_clauses
    explanation = list(range(2, 2 + len(request_clauses(question))))
    web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles=_one_question(explanation, 'design'))
    web_handler.model.profile_reply = ToolDecision(
        version='1', action='tool', tool_name='property_calculator', purpose='Explain only the calculated field',
        arguments=dict(subject_ids=['smiles:1'], metrics=['logp'],
                       interpretation=dict(clauses=explanation, interpretations=['design'])))
    seen = []
    async def explain(prompt, **kwargs):
        seen.append(prompt)
        return '计算的亲脂性可以辅助初筛，但不能确定药效。'
    monkeypatch.setattr(web_handler.decision_runtime.application.model, 'generate', explain)
    complete, _ = run_web_turn(web_handler, '计算 CCO 的 logP。' + question, result_format='summary_details_v1')
    assert complete['status'] == 'completed' and '可以辅助初筛' in complete['content']
    assert len(seen) == 1 and question in seen[0] and 'logp' in seen[0]
    runs = web_handler.agent_system.state_store.get_tool_executions(web_handler.web_turns[-1].trace_id)
    assert [run['tool_name'] for run in runs] == ['property_calculator']


def test_requested_origin_cannot_complete_a_missing_interpretation(web_handler, monkeypatch):
    from unittest.mock import AsyncMock
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1],
                                          interpretations=['origin', 'design'])
    web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles={'2': 'origin', '3': 'design'})
    explain = AsyncMock(side_effect=RuntimeError('unavailable'))
    monkeypatch.setattr(web_handler.decision_runtime.application.model, 'generate', explain)
    complete, _ = run_web_turn(web_handler, '计算 CCO 的 logP。这个数怎么来的？它对初筛有什么参考价值？',
                               result_format='summary_details_v1')
    assert complete['status'] == 'partial' and '非实测' in complete['content']
    assert '说明未生成' in complete['content']
    explain.assert_awaited_once()
    assert len(web_handler.agent_system.state_store.get_tool_executions(web_handler.web_turns[-1].trace_id)) == 1


@pytest.mark.parametrize('additional, other_tool', [
    ('请预测 CCO 的口服吸收。', 'admet_predictor'),
    ('请检查 Lipinski 规则。', 'drug_likeness_assessment'),
    ('请重新计算 CCN 的 logP。', None),
])
def test_interpretation_cannot_hide_an_additional_operation(web_handler, additional, other_tool):
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1], interpretations=['oral'])
    if other_tool:
        # The second operation has its own literal input only in the absorption request.
        positions = {'property_calculator': [1], other_tool: [2 if other_tool == 'admet_predictor' else 1]}
        explanation = dict(clauses=[2], interpretations=['design'])
        web_handler.model.profile_reply = ToolDecision(
            version='1', action='tool', tool_name='plan_goal', purpose='Keep both independent obligations',
            arguments=dict(assignments={name: [f'smiles:{i}' for i in ids] for name, ids in positions.items()},
                           interpretation=explanation))
        web_handler.model.profile_work = dict(prerequisites=[], calculation=[1, 3], assignments=positions,
                                              interpretation=dict(clauses=[2], interpretations=['design']))

    complete, _ = run_web_turn(web_handler, '计算 CCO 的 logP。这对初筛有什么参考价值？' + additional)
    runs = web_handler.agent_system.state_store.get_tool_executions(web_handler.web_turns[-1].trace_id)
    if other_tool:
        assert complete['status'] == 'partial'
        assert [(r['tool_name'], r['status']) for r in runs] == [
            ('property_calculator', 'succeeded'), (other_tool, 'unavailable')]
        assert [row['smiles'] for row in runs[0]['output']['data']] == ['CCO']
        reviews = [json.loads(m[-1]['content']) for m in web_handler.model.messages
                   if 'Task: review_profile_work' in m[0]['content']]
        assert len(reviews) == 1 and ''.join(reviews[0]['clauses'].values()).endswith(additional)
        assert not {'assignments', 'interpretation'}.intersection(reviews[0])
        assert not any('review_descriptor_work' in m[0]['content'] for m in web_handler.model.messages)
    else:
        assert complete['status'] == 'rejected' and not runs


def test_descriptor_significance_does_not_hide_unknown_metric(web_handler):
    from src.agent.decision_transport import DecisionResponse
    query = '计算 CCO 的 logP 和 FooMetric，并解释这个数值对药物设计的意义。'
    offers = []

    decide = web_handler.model.decide

    async def omit_field(messages, **kwargs):
        if 'Task: review_execution_scope.' in messages[0]['content']:
            assert json.loads(messages[-1]['content'])['original_message'] == query
            return await decide(messages, **kwargs)
        request = json.loads(messages[-1]['content'])
        assert ''.join(request['clauses'].values()) == query
        offers.append(request['subjects'])
        decision = ToolDecision(version='1', action='tool', tool_name='property_calculator',
            arguments=dict(subject_ids=['smiles:1'], metrics=['logp'], background_clauses=[2]),
            purpose='Attempt only the known column')
        return DecisionResponse(decision, None, 'omitted-column', {})

    web_handler.model.decide = omit_field
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert offers == [{'smiles:1': 'CCO'}]
    assert result['status'] == 'rejected' and result['tool_result_sequence'] == []
    assert not web_handler.agent_system.state_store.get_tool_executions(result['trace_id'])


def test_property_comparison_identifies_computed_values(web_handler):
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1], interpretations=['origin'])
    web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles={'2': 'origin'})
    _, frames = run_web_turn(web_handler,
        '比较 CCO 和 CCN 的理化性质，并指出哪些指标是计算值。')
    result = result_of(frames)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert result['status'] == complete['status'] == 'completed'
    assert result['tool_result_sequence'][0]['tool_name'] == 'property_calculator'
    assert 'CCO' in complete['content'] and 'CCN' in complete['content']
    assert '计算' in complete['content'] and '非实测' in complete['content']


def test_property_experiment_origin_and_followup_reuse_actual_evidence(web_handler):
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1], interpretations=['origin'])
    web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles={'2': 'origin'})
    history = []
    session = 'property-origin-followup'
    first, _ = run_web_turn(web_handler,
        '请计算 SMILES: CC(=O)Oc1ccccc1C(=O)O 的分子量和 LogP，并说明这些数值是否来自实验测量。',
        history=history, session=session)
    assert '计算' in first['content'] and '非实测' in first['content']
    from tests.agent.test_result_readback import ReadModel, origin
    web_handler.model.decide = ReadModel(origin()).decide
    followup, frames = run_web_turn(web_handler,
        '刚才的 LogP 是实验测得的吗？这两个数值是怎么得到的？', history=history, session=session)
    assert all(term in followup['content'] for term in ('1.31', '180.16', 'RDKit', '实验')), followup['content']
    assert not result_of(frames)['tool_result_sequence']


@pytest.mark.parametrize('question', [
    '请计算 SMILES: CCO 的分子量和 LogP。顺带说下，这两个数是仪器量的还是结构算的？',
    '请计算 SMILES: CCO 的分子量和 LogP。And how did you obtain those figures?',
    '请计算 SMILES: CCO 的分子量和 LogP。表中的分子量是怎么来的？',
])
def test_first_descriptor_calculation_delivers_requested_origin_from_one_execution(web_handler, question):
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1], interpretations=['origin'])
    from src.agent.planning.request_parsing import request_clauses
    clauses = request_clauses(question)
    web_handler.model.calculation_scope = dict(
        prerequisites=[], discussion_roles=_one_question(range(2, len(clauses) + 1), 'origin'))
    complete, _ = run_web_turn(web_handler, question, result_format='summary_details_v1')
    assert complete['status'] == 'completed' and '46.07' in complete['content']
    assert '结构计算' in complete['content'] and '非实测' in complete['content']
    run, = web_handler.agent_system.state_store.get_tool_executions(web_handler.web_turns[-1].trace_id)
    assert run['tool_name'] == 'property_calculator' and run['output']['data'][0]['smiles'] == 'CCO'
    assert sum('review_consultation' in messages[0]['content'] or 'review_descriptor_display' in messages[0]['content']
               for messages in web_handler.model.messages) == 1


def test_known_output_format_does_not_need_a_delivery_review(web_handler):
    query = '请计算 CCO 的分子量，并只输出工具结果。'
    web_handler.model.expect_measurement(query, 'CCO', ['mw'])
    web_handler.model.fresh_operations[query]['steps'][0]['output_ref'] = '并只输出工具结果。'
    complete, _ = run_web_turn(web_handler, query)
    run, = web_handler.agent_system.state_store.get_tool_executions(web_handler.web_turns[-1].trace_id)
    assert run['tool_name'] == 'property_calculator' and run['status'] == 'succeeded'
    assert [row['smiles'] for row in run['output']['data']] == ['CCO']
    assert complete['status'] == 'completed' and '46.07' in complete['content']
    assert '非实测' not in complete['content']
    assert not any('review_consultation' in messages[0]['content'] or 'review_descriptor_display' in messages[0]['content']
                   for messages in web_handler.model.messages)


@pytest.mark.parametrize('second_clause,proposal', [
    ('它是怎么算出来的？', {}),
    ('它是怎么算出来的？', dict(intent='descriptor_concept', calculation=[2], interpretations=['origin'])),
    ('请对 CCN 重新计算分子量。', dict(intent='descriptor_concept', calculation=[1], interpretations=['origin'])),
    ('请再算一次分子量。', dict(intent='descriptor_concept', calculation=[1], interpretations=['origin'])),
])
def test_unbound_origin_review_cannot_start_a_calculation(web_handler, second_clause, proposal):
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = proposal
    complete, _ = run_web_turn(web_handler, '请计算 CCO 的分子量。' + second_clause)
    assert complete['status'] != 'completed'
    assert not web_handler.agent_system.state_store.get_tool_executions(web_handler.web_turns[-1].trace_id)


@pytest.mark.parametrize('quality_change, provenance_change', [
    ({'evidence_id': ''}, {}), ({'validated': False}, {}),
    ({}, {'demo_mode': True}), ({}, {'fallback_used': True}), ({}, {'output_digest': 'mismatch'}),
])
def test_property_origin_needs_a_valid_receipt_for_every_observation(quality_change, provenance_change):
    from src.agent.contracts.result import AgentResult, RunOutcome
    from src.system.scientific_contracts import ToolProvenance, ToolResult
    from src.web.property_delivery import ReviewedDelivery, finish_property_delivery

    receipt = ToolResult.success_result('property_calculator',
        data=[{'smiles': 'CCO', 'properties': {'molecular_weight': 46.07}}],
        quality={'validated': True, 'evidence_id': 'observation'},
        provenance=ToolProvenance('property_calculator', input_digest='input'))
    unverified = replace(receipt, quality={**receipt.quality, **quality_change},
                         provenance=replace(receipt.provenance, **provenance_change))
    result = AgentResult('trace', True, '', outcome=RunOutcome.COMPLETED, tool_results=[receipt, unverified])
    delivery = ReviewedDelivery(ScientificObligationCompiler().compile('计算 CCO 的分子量。'), origin=True,
                                interpretation='design_evidence_scope')
    view = finish_property_delivery(result, {'final_answer': '既有结果'}, delivery)
    assert result.outcome == RunOutcome.PARTIAL and view['status'] == 'partial'
    assert '既有结果' in view['final_answer'] and '未能核实' in view['final_answer']
    assert '非实测' not in view['final_answer']
    assert '没有可核实的性质数据' in view['final_answer']


def test_salt_property_origin_and_followup_use_whole_input(web_handler):
    history = []
    session = 'salt-structure-evidence'
    first, _ = run_web_turn(web_handler,
        '请计算 SMILES: C[NH3+].[Cl-] 的分子量和 LogP，并说明这些值对应完整盐还是游离碱。',
        history=history, session=session)
    assert '67.52' in first['content'] and '-4.138' in first['content']
    assert '完整' in first['content'] and '游离碱' in first['content']
    from tests.agent.test_result_readback import ReadModel, origin
    web_handler.model.decide = ReadModel(origin('structure_scope')).decide
    followup, frames = run_web_turn(web_handler,
        '刚才的分子量包含氯离子吗？这个 LogP 能否直接作为游离碱的实验分配系数？',
        history=history, session=session)
    assert all(term in followup['content'] for term in ('氯离子', '67.52', '-4.138', '不能', '实验')), followup['content']
    assert not result_of(frames)['tool_result_sequence']


def test_property_calculation_reports_unavailable_pka_without_inventing_value(web_handler):
    _quantity_review(web_handler, {'pka': 'requested', 'ionization_fraction': 'requested'})
    query = ('请计算 SMILES: CC(=O)O 的分子量，并预测它的 pKa 和 pH 7.4 下的电离比例。'
             '若无法预测，请明确说明。')
    complete, frames = run_web_turn(web_handler, query)
    assert complete['status'] == 'partial'
    assert '60.05' in complete['content'] and 'pKa' in complete['content']
    assert '电离比例' in complete['content'] and '未' in complete['content']
    assert [item['tool_name'] for item in result_of(frames)['tool_result_sequence']] == ['property_calculator']
    invalid, _ = run_web_turn(web_handler, query.replace('CC(=O)O', 'CC(=O)O$bad'))
    assert invalid['status'] == 'rejected' and '60.05' not in invalid['content']
    from src.web.web_business import WebTurnProjection
    extra = query + '再预测活性。'
    assert WebTurnProjection(extra, 'session', []).execution_query() == extra


@pytest.mark.parametrize('result_format', [None, 'summary_details_v1'])
def test_property_turn_keeps_every_requested_measurement_with_conversational_wording(web_handler, result_format):
    _quantity_review(web_handler, {'pka': 'requested', 'ionization_fraction': 'requested'})
    query = ('请计算 SMILES: CC(=O)O 的分子量。它的 pKa 呢？'
             '在 pH 7.4 时有多少会电离？缺数据的部分请直接说。')
    history = []
    complete, frames = run_web_turn(web_handler, query, history, 'measurement', result_format=result_format)
    assert complete['status'] == 'partial', complete['content']
    assert all(word in complete['content'] for word in ('60.05', '未', 'pKa', '电离比例'))
    result = result_of(frames)
    assert result['status'] == 'partial'
    record, = web_handler.agent_system.state_store.get_tool_executions(result['trace_id'])
    assert record['tool_name'] == 'property_calculator'
    row, = record['output']['data']
    assert row['smiles'] == 'CC(=O)O' and row['properties']['molecular_weight'] == pytest.approx(60.05, abs=.01)
    read = _script_reads(web_handler, dict(operation='values', fields=['molecular_weight']))
    recalled, _ = run_web_turn(web_handler, '它刚才的分子量是多少？', history, 'measurement', result_format=result_format)
    assert len(read.calls) == 1
    assert recalled['status'] == 'completed' and '60.05' in recalled['content']
    assert not web_handler.agent_system.state_store.get_tool_executions(web_handler.web_turns[-1].trace_id)


def test_property_delivery_can_bind_a_later_calculation_and_one_missing_quantity(web_handler):
    _quantity_review(web_handler, {'pka': 'requested'}, [2])
    complete, frames = run_web_turn(web_handler, '能预测它的 pKa 吗？请计算 SMILES: CCO 的分子量。')
    assert complete['status'] == 'partial' and '46.07' in complete['content']
    assert '未计算 pKa' in complete['content'] and '电离比例' not in complete['content']
    step, = result_of(frames)['tool_result_sequence']
    assert step['tool_name'] == 'property_calculator' and step['data'][0]['smiles'] == 'CCO'


def test_property_delivery_does_not_advertise_a_background_quantity_as_missing(web_handler):
    _quantity_review(web_handler, {'pka': 'context'}, [2])
    complete, frames = run_web_turn(web_handler, 'pKa 已另有记录。请计算 SMILES: CCO 的分子量。')
    assert complete['status'] == 'completed' and '46.07' in complete['content']
    assert '未计算' not in complete['content']
    assert len(result_of(frames)['tool_result_sequence']) == 1


@pytest.mark.parametrize('proposal', [
    {}, dict(intent='descriptor_concept', calculation=[1], interpretations=[], fields={'pka': 'requested'}),
    dict(intent='descriptor_concept', calculation=[0], interpretations=[],
         fields={'pka': 'requested', 'ionization_fraction': 'requested'}),
])
def test_incomplete_measurement_review_never_executes_a_shortened_request(web_handler, proposal):
    _quantity_review(web_handler, {'pka': 'requested', 'ionization_fraction': 'requested'})
    web_handler.model.consultation = proposal
    complete, _ = run_web_turn(web_handler, '请计算 CCO 的分子量。还需要 pKa 和 pH 7 下的电离比例。')
    assert complete['status'] != 'completed' and '46.07' not in complete['content']
    turn = web_handler.web_turns[-1]
    assert not web_handler.agent_system.state_store.get_tool_executions(turn.trace_id)


def test_review_cannot_select_the_measurement_question_as_an_executable_calculation(web_handler):
    _quantity_review(web_handler, {'pka': 'requested'}, [2])
    complete, _ = run_web_turn(web_handler, '请计算 CCO 的分子量。它的 pKa 呢？')
    assert complete['status'] != 'completed'
    assert not web_handler.agent_system.state_store.get_tool_executions(web_handler.web_turns[-1].trace_id)


@pytest.mark.parametrize('include_design_question', [False, True])
def test_partial_property_batch_keeps_the_failed_row_and_unavailable_measurement(tmp_path, include_design_question):
    class PartialProperties(PropertyCalculator):
        def execute(self, query):
            output = super().execute(query)
            output['data'][0] = {'smiles': 'CCO', 'properties': {}, 'status': 'failed'}
            return output

    model = PlannedWebModel()
    model.independent_work = [1]
    # The independent cloud review locates the outside quantity as well as naming its role.
    model.independent_fields = {'pka': 'requested'}
    model.consultation = dict(intent='descriptor_concept', calculation=[1], fields={'pka': 'requested'},
                              interpretations=['origin'])
    model.calculation_scope = dict(prerequisites=[], field_clauses={'pka': [2]}, discussion_roles={'3': 'origin'})
    query = '计算 CCO 和 CCN 的分子量。还有各自的 pKa 呢？表中的数怎么得到的？'
    if include_design_question:
        model.calculation_scope['discussion_roles']['4'] = 'design_scope'
        model.consultation.update(interpretations=['origin', 'design_scope'], focus_metric='mw')
        query += '凭分子量能确定下一轮优先改哪个位点吗？'
    handler = make_web_handler([PartialProperties()], SQLiteAgentStateStore(tmp_path / 'partial.sqlite'), model)
    try:
        complete, _ = run_web_turn(handler, query, result_format='summary_details_v1')
        assert complete['status'] == 'partial'
        for expected in ('第 1 项 CCO', '失败', 'CCN', '45.08', '未计算 pKa', 'RDKit 根据输入结构计算', '非实测'):
            assert expected in complete['content'], complete['content']
        assert len(handler.agent_system.state_store.get_tool_executions(handler.web_turns[-1].trace_id)) == 1
        if include_design_question:
            assert '位点' in complete['content'] and '比较基准' in complete['content']
            prompt, = [m[0]['content'] for m in model.messages if 'Task: review_consultation.' in m[0]['content']]
            assert 'design_scope' in prompt and 'focus_metric' in prompt
            review, = [json.loads(m[1]['content']) for m in model.messages
                       if 'Task: review_descriptor_work.' in m[0]['content']]
            assert ''.join(review['clauses'].values()) == query
            assert review['quantities_outside_calculator'] == {'pka': {'name': 'pKa', 'mentions': [2]}}
            assert not {'fields', 'interpretations', 'discussion_roles'}.intersection(review)
    finally:
        handler.agent_system.tool_registry.close()


def test_single_molecule_natural_threshold_question_checks_each_bound(web_handler):
    query = ('请计算 SMILES: CC(=O)O 的分子量和 logP，并判断其是否符合'
             '分子量小于 500、logP 小于 5 的要求。')
    complete, frames = run_web_turn(web_handler, query)
    assert complete['status'] == 'completed'
    assert all(value in complete['content'] for value in ('60.05', '0.091', '约束检查', '500', '5'))
    assert complete['content'].count('满足') >= 2
    assert [item['tool_name'] for item in result_of(frames)['tool_result_sequence']] == ['property_calculator']


def test_threshold_request_reports_unavailable_ionization_as_partial(web_handler):
    _quantity_review(web_handler, {'ionization_fraction': 'requested'}, [1, 2])
    query = ('请计算 SMILES: CC(=O)O 的分子量和 logP，并判断其是否符合'
             '分子量小于 500、logP 小于 5 的要求；同时告诉我 pH 7.4 下的电离比例，'
             '无法预测的项目请明确说明。')
    complete, frames = run_web_turn(web_handler, query)
    assert complete['status'] == 'partial'
    assert all(term in complete['content'] for term in ('60.05', '0.091', '约束检查', '电离比例', '未'))
    assert complete['content'].count('满足') >= 2
    assert [item['tool_name'] for item in result_of(frames)['tool_result_sequence']] == ['property_calculator']
    from src.web.web_business import WebTurnProjection
    extra = query + '再预测活性。'
    assert WebTurnProjection(extra, 'session', []).execution_query() == extra
    invalid, _ = run_web_turn(web_handler, query.replace('CC(=O)O', 'CC(=O)O$bad'))
    assert invalid['status'] == 'rejected' and '60.05' not in invalid['content']
    unknown, _ = run_web_turn(web_handler, query.replace('logP，并', 'logP 和 FooMetric，并'))
    assert unknown['status'] != 'completed' and '60.05' not in unknown['content']


def test_user_assay_selectivity_comparison_uses_each_compound_and_unit(web_handler):
    query = ('我有一组假设的同条件酶实验数据：化合物 A 对靶点 X 的 IC50 为 80 nM，'
             '对靶点 Y 为 0.8 μM；化合物 B 对 X 为 0.2 μM，对 Y 为 400 nM。'
             '请比较各自对 X 相对于 Y 的选择性倍数，并说明谁对 X 更有选择性。')
    complete, frames = run_web_turn(web_handler, query)
    assert complete['status'] == 'completed'
    assert all(term in complete['content'] for term in ('A', 'B', '10', '2', 'X', 'Y'))
    assert not result_of(frames)['tool_result_sequence']


def test_assay_comparison_rejects_invalid_or_ambiguous_input():
    query = ('我有一组假设的同条件酶实验数据：化合物 A 对靶点 X 的 IC50 为 80 nM，'
             '对靶点 Y 为 0.8 μM；化合物 B 对 X 为 0.2 μM，对 Y 为 400 nM。'
             '请比较各自对 X 相对于 Y 的选择性倍数，并说明谁对 X 更有选择性。')
    result = _selectivity_view(query)
    assert '化合物 A：10' in result.text and '化合物 B：2' in result.text
    assert '化合物 A 对 X' in result.text and '亲和力' in result.text
    assert _selectivity_view(query.replace('80 nM', '0 nM')).status == 'partial'
    assert _selectivity_view(query.replace('对 Y 为 400 nM', '对 Z 为 400 nM')).status == 'partial'
    assert _selectivity_view(query.replace('化合物 B', '化合物 A')).status == 'partial'
    assert _selectivity_view(query + '再预测 CCO 的活性。').status == 'partial'
    reversed_query = query.replace('对 X 相对于 Y', '对 Y 相对于 X').replace('谁对 X', '谁对 Y')
    reversed_result = _selectivity_view(reversed_query, 'Y', 'X')
    assert '化合物 A：0.1' in reversed_result.text
    assert '化合物 B：0.5' in reversed_result.text
    assert '化合物 B 对 Y' in reversed_result.text


def test_censored_assay_selectivity_keeps_bounds_and_only_ranks_when_proven(web_handler):
    query = ('我有一组假设的同条件酶实验数据：化合物 A 对靶点 X 的 IC50 为 80 nM，'
             '对靶点 Y 为 >0.8 μM；化合物 B 对 X 为 0.2 μM，对 Y 为 400 nM。'
             '请比较各自对 X 相对于 Y 的选择性倍数，并说明谁对 X 更有选择性。')
    from tests.agent.test_activity_quantity_chat import QuantityModel
    web_handler.model.decide = QuantityModel([_assay_pair('X', 'Y')]).decide
    complete, _ = run_web_turn(web_handler, query)
    assert complete['status'] == 'completed'
    assert '> 10' in complete['content'] and 'B：2' in complete['content']
    assert '化合物 A 对 X' in complete['content']
    uncertain = _selectivity_view(query.replace('>0.8 μM', '>0.08 μM'))
    assert '无法确定' in uncertain.text
    reverse = query.replace('对 X 相对于 Y', '对 Y 相对于 X').replace('谁对 X', '谁对 Y')
    assert '< 0.1' in _selectivity_view(reverse, 'Y', 'X').text
    assert '化合物 B 对 Y' in _selectivity_view(reverse, 'Y', 'X').text
    touching = query.replace('>0.8 μM', '≥0.16 μM')
    assert '无法确定' in _selectivity_view(touching).text
    assert '化合物 A 对 X' in _selectivity_view(touching.replace('≥', '>')).text
    both = query.replace('80 nM', '<80 nM')
    assert '> 10' in _selectivity_view(both).text
    unresolved = query.replace('80 nM', '>80 nM')
    assert '无法确定' in _selectivity_view(unresolved).text
    rounded = query.replace('80 nM', '81 nM')
    assert '> 9.87' in _selectivity_view(rounded).text


def test_named_batch_compares_lipophilicity_from_computed_logp(web_handler):
    query = ('比较阿司匹林（CC(=O)Oc1ccccc1C(=O)O）和'
             '对乙酰氨基酚（CC(=O)Nc1ccc(O)cc1）的分子量和 logP，指出哪个更亲脂。')
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert result['status'] == complete['status'] == 'completed'
    assert result['tool_result_sequence'][0]['tool_name'] == 'property_calculator'
    assert 'CC(=O)Oc1ccccc1C(=O)O' in complete['content']
    assert 'CC(=O)Nc1ccc(O)cc1' in complete['content']
    assert 'logP：第二个结构较高' in complete['content']
    assert '第二个结构更亲脂' in complete['content']
    assert 'TPSA' not in complete['content'] and 'QED' not in complete['content']


def test_batch_property_followup_reuses_verified_values(web_handler):
    history = []
    session = 'property-followup'
    _, first_frames = run_web_turn(web_handler, '比较 CCO 和 CCN 的分子量和 logP。',
                                   history=history, session=session)
    assert result_of(first_frames)['status'] == 'completed'
    _, frames = run_web_turn(web_handler, '刚才这两个分子中哪个的分子量更高？各是多少？',
                             history=history, session=session)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'completed'
    assert all(value in complete['content'] for value in ('CCO', 'CCN', '46.07', '45.08'))
    assert 'CCO` 的计算分子量更高' in complete['content']


def test_oral_interpretation_preserves_actual_descriptor_evidence(web_handler):
    history = []
    session = 'oral-evidence-chain'
    run_web_turn(web_handler, '请计算 SMILES: CC(=O)Oc1ccccc1C(=O)O 的 LogP 和 TPSA。',
                 history=history, session=session)
    explanation, _ = run_web_turn(web_handler,
        '根据刚才的结果，这个分子的口服生物利用度一定很高吗？还需要哪些数据才能判断？',
        history=history, session=session)
    assert all(term in explanation['content'] for term in ('1.31', '63.60', '不能'))
    values, frames = run_web_turn(web_handler,
        '刚才该分子的 LogP 和 TPSA 分别是多少？请引用实际计算值。', history=history, session=session)
    assert all(term in values['content'] for term in ('1.31', '63.60'))
    assert not result_of(frames)['tool_result_sequence']


def test_oral_interpretation_does_not_guess_ambiguous_evidence(web_handler):
    history = []
    session = 'oral-ambiguous'
    run_web_turn(web_handler, '比较 CCO 和 CCN 的 logP 和 TPSA。', history=history, session=session)
    complete, _ = run_web_turn(web_handler,
        '根据刚才的结果，这个分子的口服生物利用度一定很高吗？还需要哪些数据才能判断？',
        history=history, session=session)
    assert '无法' in complete['content'] or '多个' in complete['content']


def test_property_recall_does_not_invent_unrequested_tpsa(web_handler):
    history = []
    session = 'oral-missing-tpsa'
    run_web_turn(web_handler, '计算 CCO 的 LogP。', history=history, session=session)
    complete, frames = run_web_turn(web_handler,
        '刚才该分子的 LogP 和 TPSA 分别是多少？请引用实际计算值。', history=history, session=session)
    assert '无法确认' in complete['content']
    assert not result_of(frames)['tool_result_sequence']


@pytest.mark.parametrize(('query', 'expected', 'excluded'), [
    ('刚才这个分子的 TPSA 具体是多少？', ('TPSA', '63.60'), 'logP'),
    ('刚才该分子的 LogP 是多少？', ('logP', '1.310'), 'TPSA'),
    ('上一轮这个分子的 TPSA 和 LogP 分别是多少？', ('TPSA', '63.60', 'logP', '1.310'), None),
])
def test_property_recall_selects_only_requested_verified_metrics(web_handler, query, expected, excluded):
    history = []
    session = 'property-recall-selection'
    run_web_turn(web_handler, '计算 SMILES: CC(=O)Oc1ccccc1C(=O)O 的 LogP 和 TPSA。',
                 history=history, session=session)
    complete, frames = run_web_turn(web_handler, query, history=history, session=session)
    assert all(value in complete['content'] for value in expected)
    assert excluded is None or excluded not in complete['content']
    assert not result_of(frames)['tool_result_sequence']


def test_property_recall_does_not_hide_new_computation():
    from src.web.web_business import WebTurnProjection
    query = '刚才这个分子的 TPSA 是多少？再计算 CCN 的 LogP。'
    assert WebTurnProjection(query, 's', []).followup(enable_tools=True) is None


@pytest.mark.parametrize(('selection', 'included', 'excluded'), [
    ('前两个。', ('CCO', 'CCN'), 'CCC'),
    ('第一个和第三个。', ('CCO', 'CCC'), 'CCN'),
    ('第三个和第一个。', ('CCC', 'CCO'), 'CCN'),
    ('CCO 和 CCC。', ('CCO', 'CCC'), 'CCN'),
    ('OCC 和 CCC。', ('CCO', 'CCC'), 'CCN'),
])
def test_batch_lipinski_clarification_continues_with_selected_rows(web_handler, selection, included, excluded):
    history = []
    session = 'lipinski-clarification'
    _, first = run_web_turn(web_handler, '请比较 CCO、CCN 和 CCC 的分子量、logP、HBA 和 HBD。', history=history, session=session)
    assert result_of(first)['status'] == 'completed'
    _, clarification = run_web_turn(web_handler, '根据刚才的结果，分别判断这两个分子是否符合 Lipinski 五规则。', history=history, session=session)
    assert result_of(clarification)['status'] == 'not_calculated'
    _, frames = run_web_turn(web_handler, selection, history=history, session=session)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'completed'
    assert all(value in complete['content'] for value in included)
    assert excluded not in complete['content']
    assert '生物利用度' in complete['content']
    comparison, frames = run_web_turn(web_handler, '哪一个的 logP 更低？',
                                      history=history, session=session)
    assert comparison['status'] == 'completed'
    content = comparison['content']
    assert content.index(f'`{included[0]}`') < content.index(f'`{included[1]}`')
    assert f'`{excluded}`' not in content
    assert not any(frame.get('event', {}).get('event') == 'tool_started' for frame in frames)


def test_natural_candidate_lipophilicity_followup_uses_previous_turn(web_handler):
    history = []
    session = 'candidate-lipophilicity'
    _, first = run_web_turn(web_handler, '比较 CCO 和 CCN 的分子量和 logP。',
                            history=history, session=session)
    assert result_of(first)['status'] == 'completed'
    _, frames = run_web_turn(web_handler, '这两个候选哪个更亲脂？各是多少？',
                             history=history, session=session)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'completed'
    assert all(value in complete['content'] for value in ('CCO', 'CCN', '-0.001', '-0.035'))
    assert '`CCO` 的计算LogP更高' in complete['content']


def test_lipophilicity_followup_can_reference_previous_logp(web_handler):
    history = []
    session = 'lipophilicity-previous-logp'
    _, first = run_web_turn(web_handler, '比较 CCO 和 CCN 的分子量和 logP。',
                            history=history, session=session)
    assert result_of(first)['status'] == 'completed'
    _, frames = run_web_turn(web_handler, '这两个分子哪个更亲脂？请根据刚才的 LogP 解释。',
                             history=history, session=session)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'completed'
    assert all(value in complete['content'] for value in ('CCO', 'CCN', '-0.001', '-0.035', '更高'))


def test_equal_rounded_logp_does_not_claim_equal_exact_values(web_handler):
    structures = 'Cc1cc(O)cc(F)c1 和 CCc1cc(N)cc(OC)c1'
    history = []
    _, first = run_web_turn(web_handler, f'计算 {structures} 的分子量和 logP。',
                            history=history, session='rounding-followup')
    assert result_of(first)['status'] == 'completed'
    _, frames = run_web_turn(web_handler, '刚才两个分子中哪个 LogP 更高？',
                             history=history, session='rounding-followup')
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'completed'
    assert '1.840' in complete['content'] and '原始' in complete['content']
    assert '`CCc1cc(N)cc(OC)c1` 的计算LogP更高' in complete['content']
    assert '两者的计算LogP相同' not in complete['content']


def test_equal_rounded_logp_does_not_claim_equal_lipophilicity(web_handler):
    structures = 'Cc1cc(O)cc(F)c1 和 CCc1cc(N)cc(OC)c1'
    _, frames = run_web_turn(web_handler, f'比较 {structures} 的 logP，指出哪个更亲脂。')
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'completed'
    assert '显示值相同，按原始数值比较' in complete['content']
    assert '第二个结构更亲脂' in complete['content']
    assert '亲脂性相同' not in complete['content']


def test_natural_lipophilicity_question_uses_calculated_values(web_handler):
    _, frames = run_web_turn(web_handler, '请计算 CCO 和 CCN 的 logP，哪个更亲脂？')
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'completed'
    assert all(value in complete['content'] for value in ('CCO', 'CCN', '-0.001', '-0.035', '第一个结构更亲脂'))


def test_hydrophobicity_question_compares_the_calculated_logp(web_handler):
    _, frames = run_web_turn(web_handler, '请计算 CCO 和 CCN 的 logP，并说明哪个更疏水。')
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'completed'
    assert all(value in complete['content'] for value in ('CCO', 'CCN', '-0.001', '-0.035', '第一个结构更亲脂'))


def test_property_first_structure_list_compares_calculated_lipophilicity(web_handler):
    query = ('比较这两个分子的理化性质：CCO 和 c1ccccc1O。'
             '请列出分子量、LogP、TPSA、氢键供体和受体，并说明哪个更亲脂。')
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert result['status'] == 'completed', complete
    assert result['tool_result_sequence'][0]['tool_name'] == 'property_calculator'
    assert all(value in complete['content'] for value in ('CCO', 'c1ccccc1O', '-0.001', '1.392', '第二个结构更亲脂'))


def test_property_first_structure_list_keeps_unknown_metric_rejected(web_handler):
    query = ('比较这两个分子的理化性质：CCO 和 c1ccccc1O。'
             '请列出分子量、LogP 和 FooMetric，并说明哪个更亲脂。')
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert result['status'] == 'rejected'
    assert result['tool_result_sequence'] == []


def test_natural_lipophilicity_question_keeps_unknown_metric_rejected(web_handler):
    _, frames = run_web_turn(web_handler, '请计算 CCO 和 CCN 的 logP 和 FooMetric，哪个更亲脂？')
    result = result_of(frames)
    assert result['status'] == 'rejected'
    assert result['tool_result_sequence'] == []


def test_batch_logd_followup_does_not_invent_values_or_formula(web_handler):
    history = []
    session = 'batch-logd-followup'
    _, first = run_web_turn(web_handler, '请计算 CCO 和 CCN 的 logP，哪个更亲脂？',
                            history=history, session=session)
    assert result_of(first)['status'] == 'completed'
    _, frames = run_web_turn(web_handler, '这些结果能直接推断 pH 7.4 时的 logD 吗？',
                             history=history, session=session)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'completed'
    assert all(value in complete['content'] for value in ('不能', 'logP', 'logD', '未计算'))
    assert '10^' not in complete['content']


def test_batch_logd_value_followup_recognizes_previous_molecules(web_handler):
    history = []
    session = 'batch-logd-value-followup'
    _, first = run_web_turn(web_handler, '请计算 CCO 和 CCN 的 logP，哪个更亲脂？',
                            history=history, session=session)
    assert result_of(first)['status'] == 'completed'
    _, frames = run_web_turn(web_handler, '那在 pH 7.4 下它们的 logD 呢？',
                             history=history, session=session)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'not_calculated'
    assert all(value in complete['content'] for value in ('CCO', 'CCN', 'logD', '未计算'))
    assert '请提供分子' not in complete['content']


def test_optimization_choice_followup_reuses_calculated_descriptors(web_handler):
    history = []
    session = 'optimization-choice'
    _, first = run_web_turn(web_handler, '请比较 CCO 和 CCN 的分子量、logP 和 TPSA。',
                            history=history, session=session)
    assert result_of(first)['status'] == 'completed'
    _, frames = run_web_turn(web_handler, '根据刚才的性质，哪个分子更适合继续优化？还需要哪些证据？',
                             history=history, session=session)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'partial'
    assert all(value in complete['content'] for value in ('CCO', 'CCN', '20.23', '26.02', '不能', '靶点'))


def test_lipophilicity_comparison_does_not_hide_unknown_metric(web_handler):
    _, frames = run_web_turn(web_handler,
        '比较 CCO 和 CCN 的 logP 和 FooMetric，指出哪个更亲脂。')
    result = result_of(frames)
    assert result['status'] == 'rejected'
    assert result['tool_result_sequence'] == []


def test_two_molecule_property_comparison_can_request_each_value(web_handler):
    query = ('请比较 CC(=O)Oc1ccccc1C(=O)O 和 CC(=O)Nc1ccc(O)cc1 '
             '的分子量、LogP 和 TPSA，并列出各自数值。')
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert result['status'] == 'completed'
    assert any(item['tool_name'] == 'property_calculator' for item in result['tool_result_sequence'])
    bad = query.replace('各自数值', '各自数值和 FooMetric')
    _, rejected = run_web_turn(web_handler, bad)
    assert result_of(rejected)['status'] == 'rejected'


def test_computed_value_explanation_does_not_hide_unknown_metric(web_handler):
    _, frames = run_web_turn(web_handler,
        '比较 CCO 和 CCN 的分子量和 FooMetric，并指出哪些指标是计算值。')
    result = result_of(frames)
    assert result['status'] == 'rejected'
    assert result['tool_result_sequence'] == []


@pytest.mark.parametrize(('structures', 'position'), [('CCO 和 C1CC', 2), ('C1CC 和 CCO', 1)])
def test_invalid_batch_structure_reports_position_without_partial_calculation(web_handler, structures, position):
    _, frames = run_web_turn(web_handler, f'请计算 {structures} 的分子量与 logP，并比较结果。')
    result = result_of(frames)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert result['status'] == 'rejected' and result['tool_result_sequence'] == []
    assert f'第 {position} 个' in complete['content'] and 'SMILES' in complete['content']
    assert 'C1CC' not in complete['content']


def test_correcting_invalid_second_batch_structure_resumes_original_properties(web_handler):
    history = []
    session = 'batch-invalid-correction'
    _, first = run_web_turn(web_handler, '请比较 CCO 和 C1CC 的分子量、logP 和 TPSA。',
                            history=history, session=session)
    assert result_of(first)['status'] == 'rejected'
    _, frames = run_web_turn(web_handler, '第二个改成 CCN，再算一次。', history=history, session=session)
    result = result_of(frames)
    assert result['status'] == 'completed'
    rows = result['tool_result_sequence'][0]['data']
    assert [row['smiles'] for row in rows] == ['CCO', 'CCN']
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert all(term in complete['content'] for term in ('CCO', 'CCN', 'logP', 'TPSA'))


def test_natural_batch_correction_does_not_treat_correction_words_as_name(web_handler):
    history = []
    session = 'batch-correction-no-name'
    run_web_turn(web_handler, '请比较 CCO 和 C1CC 的分子量和 LogP。', history=history, session=session)
    _, frames = run_web_turn(web_handler, '第二个写错了，应该是 C1CC1，请继续比较。',
                             history=history, session=session)
    result = result_of(frames)
    assert result['status'] == 'completed'
    assert not any('名称与所给结构' in warning for warning in result['warnings'])


@pytest.mark.parametrize('correction', ['更正为 CCO，请继续', '更正为 C1CC1，请继续原来的计算。'])
def test_correcting_unclosed_ring_single_structure_resumes_properties(web_handler, correction):
    history = []
    session = 'single-invalid-correction'
    _, first = run_web_turn(web_handler, '计算 C1CC 的分子量和 logP。', history=history, session=session)
    assert result_of(first)['status'] == 'rejected'
    _, frames = run_web_turn(web_handler, correction, history=history, session=session)
    result = result_of(frames)
    assert result['status'] == 'completed'
    assert result['tool_result_sequence']
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert all(term in complete['content'] for term in (('C1CC1' if 'C1CC1' in correction else 'CCO'), 'logP'))


def test_single_structure_correction_does_not_hide_additional_requests():
    original, reply, replacement = ('请计算 C1CC 的分子量和 LogP。', '更正为 C1CC1，请继续原来的计算。', 'C1CC1')
    from src.web.property_comparison import property_correction
    previous = dict(agent_used=False, rejected_property=dict(operation=original))
    assert property_correction(reply, previous).plan.original_query == original.replace('C1CC', replacement)
    assert property_correction(reply, {}) is None
    assert property_correction(reply, dict(previous, agent_used=True)) is None
    assert property_correction(reply, dict(user=original, agent_used=False)) is None
    assert property_correction(reply + '再预测活性。', previous) is None
    assert property_correction(reply + '再预测 CCN 的 ADMET。', previous) is None
    for operation in (original + '然后预测活性。', original.replace('C1CC', 'CCC')):
        assert property_correction(reply, dict(previous, rejected_property=dict(operation=operation))) is None
    if 'CCO' in original:
        assert property_correction('第一个改成 CCN，再算一次。', previous) is None


def test_batch_correction_does_not_override_valid_or_additional_requests():
    original, reply, replacement = ('请比较 CCO 和 C1CC 的分子量、logP 和 TPSA。', '第二个改成 CCN，再算一次。', 'CCN')
    from src.web.property_comparison import property_correction
    previous = dict(agent_used=False, rejected_property=dict(operation=original))
    assert property_correction(reply, previous).plan.original_query == original.replace('C1CC', replacement)
    assert property_correction(reply, {}) is None
    assert property_correction(reply, dict(previous, agent_used=True)) is None
    assert property_correction(reply, dict(user=original, agent_used=False)) is None
    assert property_correction(reply + '再预测活性。', previous) is None
    assert property_correction(reply + '再预测 CCN 的 ADMET。', previous) is None
    for operation in (original + '然后预测活性。', original.replace('C1CC', 'CCC')):
        assert property_correction(reply, dict(previous, rejected_property=dict(operation=operation))) is None
    if 'CCO' in original:
        assert property_correction('第一个改成 CCN，再算一次。', previous) is None


def test_natural_batch_correction_resumes_only_the_invalid_molecule():
    original, reply, replacement = ('请比较 CCO 和 C1CC 的分子量和 LogP。', '第二个写错了，应该是 C1CC1，请继续比较。', 'C1CC1')
    from src.web.property_comparison import property_correction
    previous = dict(agent_used=False, rejected_property=dict(operation=original))
    assert property_correction(reply, previous).plan.original_query == original.replace('C1CC', replacement)
    assert property_correction(reply, {}) is None
    assert property_correction(reply, dict(previous, agent_used=True)) is None
    assert property_correction(reply, dict(user=original, agent_used=False)) is None
    assert property_correction(reply + '再预测活性。', previous) is None
    assert property_correction(reply + '再预测 CCN 的 ADMET。', previous) is None
    for operation in (original + '然后预测活性。', original.replace('C1CC', 'CCC')):
        assert property_correction(reply, dict(previous, rejected_property=dict(operation=operation))) is None
    if 'CCO' in original:
        assert property_correction('第一个改成 CCN，再算一次。', previous) is None


def test_corrected_batch_can_calculate_and_compare_requested_results(web_handler):
    _, frames = run_web_turn(web_handler, '请计算 CCO 和 C1CC1 的分子量与 logP，并比较结果。')
    result = result_of(frames)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert result['status'] == complete['status'] == 'completed'
    assert result['tool_result_sequence'][0]['tool_name'] == 'property_calculator'
    assert 'CCO' in complete['content'] and 'C1CC1' in complete['content']
    assert '分子量' in complete['content'] and 'logP' in complete['content'] and '较高' in complete['content']


def test_comparison_clause_cannot_hide_unknown_metrics(web_handler):
    _, frames = run_web_turn(web_handler, '请计算 CCO 和 C1CC1 的分子量、FooMetric，并比较结果。')
    result = result_of(frames)
    assert result['status'] == 'rejected' and result['tool_result_sequence'] == []


def test_labeled_oral_lead_comparison_has_no_drug_name_warning(web_handler, monkeypatch):
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1], interpretations=['oral_choice', 'design'])
    web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles={'2': 'oral_choice', '3': 'design'})

    async def explanation(*args, **kwargs):
        return '分子量和 logP 可用于描述分子的理化特征，不能单独决定口服表现。'

    monkeypatch.setattr('src.web.models.generate_for_chat', explanation)
    query = ('比较两个候选分子：A 的 SMILES 是 CC(=O)Oc1ccccc1C(=O)O，'
             'B 的 SMILES 是 CC(C)Cc1ccc(cc1)[C@@H](C)C(=O)O。'
             '请计算它们的分子量和 LogP，说明哪个更适合作为口服药物先导物，并说明判断的局限。')
    script_execution_intent(web_handler, query)
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert len(result['tool_result_sequence'][0]['data']) == 2
    assert not any('名称与所给结构' in warning for warning in result['warnings'])


def test_oral_screening_keeps_calculated_results_and_partial_status(web_handler, monkeypatch):
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1], interpretations=['oral_choice'])
    web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles={'2': 'oral_choice'})

    async def explanation(*args, **kwargs):
        return '分子量、logP 和 TPSA 可用于初步描述分子的理化特征。'

    monkeypatch.setattr('src.web.models.generate_for_chat', explanation)
    _, frames = run_web_turn(web_handler,
        '比较 CCO 和 CCN 的分子量、logP 和 TPSA，并说明哪一个更适合口服筛选。')
    result = result_of(frames)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert result['status'] == complete['status'] == 'partial'
    assert result['tool_result_sequence'][0]['tool_name'] == 'property_calculator'
    assert 'CCO' in complete['content'] and 'CCN' in complete['content']
    assert '无法确定哪个分子更适合口服筛选' in complete['content']


@pytest.mark.parametrize('query,labels,values', [
    ('计算一下拓扑极性表面积和可旋转键数。SMILES: CCOC(=O)c1ccccc1',
     ('TPSA', '可旋转键数'), ('26.3', '2')),
    ('计算下面分子的分子式与分子量：CC(=O)NC1=CC=C(O)C=C1',
     ('分子式', '分子量'), ('C8H9NO2', '151.16')),
])
def test_everyday_descriptor_summary(web_handler, query, labels, values):
    complete, _ = run_web_turn(web_handler, query, result_format='summary_details_v1')
    assert complete['status'] == 'completed', complete['content']
    assert all(label in complete['content'] for label in labels)
    assert all('| ' + value + ' |' in complete['content'] for value in values)


def test_short_lower_logp_followup_uses_the_displayed_pair(web_handler):
    history = []
    complete, _ = run_web_turn(web_handler, '比较 CCO 和 CCCO 的分子量和 logP。',
                               history, 'owner', result_format='summary_details_v1')
    assert complete['status'] == 'completed'
    complete, frames = run_web_turn(web_handler, '哪一个的 logP 更低？',
                                    history, 'owner', result_format='summary_details_v1')
    assert complete['status'] == 'completed'
    assert '`CCO` 的 LogP 更低' in complete['content']
    assert '-0.001' in complete['content'] and '0.389' in complete['content']
    assert not any(frame.get('event', {}).get('event') == 'tool_started' for frame in frames)


@pytest.mark.parametrize('query', ['请计算这个分子的 LogP', '计算分子的分子量和 logP。'])
def test_missing_smiles_waits_for_input_without_scientific_tool(web_handler, query):
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)

    assert result["status"] == "waiting_for_input", result
    assert result["metadata"]["stop_reason"] == "clarification_required"
    assert result["tool_result_sequence"] == []
    assert not any(frame.get("type") == "agent_event" and
                   frame.get("event", {}).get("event") == "tool_started"
                   for frame in frames)


def test_model_generation_precondition_stops_before_model_or_tool_dispatch(actual_app):
    from test_pi_web_input_budget import compiled_decision

    async def run():
        async with actual_app(ordinary_policy='medchat-web-v1', respond=compiled_decision) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                query = dict(message='计算 CCO 的 LogP。', enable_tools=True)
                await socket.send(dict(query, expected_model_generation=None))
                assert (await socket.receive())['code'] == 'invalid_frame'
                first = await socket.turn(query)
                assert result_of(first)['status'] == 'completed'
                generation = first[-1].get('model_generation')
                assert generation == bundle.app.model_generation
                pinned = dict(query, expected_model_generation=generation)
                assert result_of(await socket.turn(pinned))['status'] == 'completed'
                async with bundle.app.model_request_gate.exclusive():
                    bundle.app.model_generation = 'replacement-generation'
                before = len(bundle.calls)
                stopped = result_of(await socket.turn(pinned))
                assert stopped['status'] == 'rejected'
                assert stopped['metadata']['stop_reason'] == 'repeat_model_changed'
                assert '已停止比较' in stopped['final_answer']
                assert len(bundle.calls) == before
                assert bundle.app.agent_state_store.get_tool_executions(stopped['trace_id']) == []
                assert result_of(await socket.turn(query))['status'] == 'completed'

    asyncio.run(run())


@pytest.mark.parametrize(('label', 'smiles'), [
    ('SMILES 是', 'CCO'),
    pytest.param('SMILES 是', 'C' + '[CH2]' * 60 + 'O', id='long-redundant-clarification'),
    ('SMILES 是', 'CO'), ('SMILES:', 'CO'),
    pytest.param('SMILES 是', 'O' + 'C' * 256, id='long-natural-label'),
    pytest.param('SMILES:', 'O' + 'C' * 256, id='long-colon-label'),
])
def test_missing_logp_value_resumes_with_supplied_smiles_over_websocket(actual_app, label, smiles):
    from test_pi_web_input_budget import compiled_decision

    async def respond(payload):
        if smiles != 'CCO' and not any(m.get('role') == 'tool' for m in payload['messages']):
            return {'version': '1', 'action': 'clarify', 'question': '请提供 SMILES', 'missing_fields': ['SMILES']}
        return await compiled_decision(payload)

    async def run():
        async with actual_app(ordinary_policy='medchat-web-v1', respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                first = await socket.turn({'message': '请计算一下这个分子的 LogP 值。',
                                           'enable_tools': True, 'result_format': 'summary_details_v1'})
                waiting = result_of(first)
                assert waiting['status'] == 'waiting_for_input'
                store = bundle.app.agent_state_store
                assert store.get_tool_executions(waiting['trace_id']) == []
                assert 'SMILES' in first[-1]['content']
                frames = await socket.turn({'type': 'resume', 'trace_id': waiting['trace_id'],
                                            'continuation_id': first[-1]['continuation_id'],
                                            'result_format': 'summary_details_v1',
                                            'message': f'{label} {smiles}。'})
                resumed = result_of(frames)
                assert resumed['status'] == 'completed'
                assert resumed['trace_id'] == waiting['trace_id']
                step, = store.get_tool_executions(resumed['trace_id'])
                assert step['tool_name'] == 'property_calculator' and step['status'] == 'succeeded'
                record, = step['output']['data']
                assert record['smiles'] == smiles
                assert 'logp' in frames[-1]['content'].lower()
                assert str(record['properties']['logp']) in frames[-1]['content']
                if smiles == 'CCO':
                    assert record['properties']['logp'] == pytest.approx(-0.0014, abs=0.0005)

    asyncio.run(run())


@pytest.mark.parametrize('reconnect', [False, True])
@pytest.mark.parametrize('query,field', [
    ('请计算这个分子的 LogP', 'CCO'),
    ('计算分子的分子量和 logP。', 'CCO'),
    ('计算分子量和 logP。', 'SMILES 是 CCO。'),
    ('请帮我计算一下分子的分子量和 logP。', 'SMILES 为 CCO'),
    ('只计算分子量和 logP，不要预测 ADMET。', 'SMILES: CCO'),
])
def test_missing_smiles_continuation_resumes_same_scientific_obligation(web_handler, reconnect, query, field):
    async def drive_two_turns():
        session = "missing-smiles-continuation"
        sender = _Sender(WebSocket(session))
        sender._runtime = web_handler.decision_runtime

        first = _Turn(dict(message=query,
                           enable_tools=True, enable_rag=False))
        web_handler.decision_runtime.active_owners.add(first)
        await web_handler.decision_runtime._execute(web_handler, sender, first)
        waiting_frames = sender.websocket.messages[:]
        waiting = result_of(waiting_frames)
        continuation_id = waiting["metadata"].get("continuation_id")
        assert waiting["status"] == "waiting_for_input"
        assert isinstance(continuation_id, str) and len(continuation_id) == 32
        assert sender.waiting is not None
        assert sender.waiting.context.query == query
        assert sender.waiting.prepared.required_tools == {'property_calculator'}
        assert waiting['tool_result_sequence'] == []
        runtime = web_handler.decision_runtime
        assert runtime._restore_durable_waiting(
            _Sender(WebSocket('another-owner')), first.trace_id, continuation_id) is None
        if reconnect:
            sender = _Sender(WebSocket(session))
            sender._runtime = runtime
            sender.waiting = runtime._restore_durable_waiting(sender, first.trace_id, continuation_id)
            assert sender.waiting is not None

        second = _Turn(dict(message=field, enable_tools=True, enable_rag=False),
                       trace_id=sender.waiting.context.trace_id,
                       waiting=sender.waiting)
        web_handler.decision_runtime.active_owners.add(second)
        start = len(sender.websocket.messages)
        await web_handler.decision_runtime._execute(web_handler, sender, second)
        assert runtime._restore_durable_waiting(sender, first.trace_id, continuation_id) is None
        return waiting, continuation_id, sender.websocket.messages[start:]

    waiting, continuation_id, resumed_frames = asyncio.run(drive_two_turns())

    assert waiting["status"] == "waiting_for_input"
    assert isinstance(continuation_id, str) and len(continuation_id) == 32
    resumed = result_of(resumed_frames)

    assert resumed["status"] == "completed", resumed
    assert len(resumed["tool_result_sequence"]) == 1
    assert resumed["tool_result_sequence"][0]["tool_name"] == "property_calculator"
    assert "46.07" in json.dumps(resumed, ensure_ascii=False)
    assert resumed['metadata']['task_requirements']['request']['query'] == query
    from src.agent.contracts import AgentResult, RunOutcome
    from src.agent.orchestrators import WorkflowOrchestrator
    from src.web.decision_chat import web_scientific_display
    from src.web.result_summary import prepare_summary
    raw = resumed['tool_result_sequence'][0]
    observation = WorkflowOrchestrator._result_from_checkpoint(raw['tool_name'],
        {'output': raw, 'status': raw['status']})
    published = AgentResult(resumed['trace_id'], True, '', final_answer=resumed['final_answer'],
        tool_results=[observation], outcome=RunOutcome.COMPLETED, metadata=resumed['metadata'])
    answer = web_scientific_display(published, concise=True)
    summary, _ = prepare_summary(web_handler, published)
    assert summary['display_answer'] == answer
    assert 'logP' in answer and '-0.001' in answer
    if query == '请计算这个分子的 LogP':
        assert '分子量' not in answer and 'TPSA' not in answer and 'QED' not in answer
    else:
        assert '分子量' in answer and '46.07' in answer and 'TPSA' not in answer


@pytest.mark.parametrize('query', ['计算阿司匹林的分子性质', '计算乙醇的分子性质',
                                  '请计算分子阿司匹林的分子性质'])
def test_browser_cannot_enable_missing_structure_admission(web_handler, query):
    _, frames = run_web_turn(web_handler, query,
                            allow_molecular_clarification=True)
    result = result_of(frames)
    assert result['status'] == 'rejected'
    assert not result['tool_result_sequence']
    assert not result['metadata'].get('continuation_id')


@pytest.mark.parametrize('query', [
    '计算分子的分子量和 logP。分子为阿司匹林。',
    '计算分子的分子量和 logP。对象为患者。',
    '计算分子的分子量和 logP；分子为阿司匹林。',
    '计算分子的分子量和 logP\n对象为患者。',
    '计算分子的分子量和 logP。这个分子为阿司匹林。',
    '计算分子量和 logP。这个分子为阿司匹林。',
    '请帮我计算分子的分子量和 logP。这个分子为阿司匹林。',
    '请计算这个分子的 logP。分子为阿司匹林。',
    '请计算一下这个分子的 LogP 值。分子为阿司匹林。',
    '计算这个分子的 logP。结构是阿司匹林。',
    '计算该分子的分子量。使用阿司匹林。',
    'Calculate the logP of this molecule. It is aspirin.',
    '预测该分子的 ADMET 特征，结构是阿司匹林。',
    '只计算阿司匹林的分子量和 logP，不要预测 ADMET。',
    '计算 LogP 并预测阿司匹林的 DILI',
    '计算这个分子的 LogP，并预测阿司匹林的 DILI',
])
def test_bare_subject_clarification_requires_the_entire_generic_request(web_handler, query):
    _review_missing_subject(web_handler, dict(route='other'), source_query=query)
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert not result['metadata'].get('continuation_id')
    assert not result['tool_result_sequence']


@pytest.mark.parametrize('query', [
    '请计算这个分子的 LogP，并预测 ADMET。',
    '请计算这个分子的 LogP。再预测 ADMET。',
])
def test_missing_molecule_preserves_a_second_reviewed_action(query):
    compiler = ScientificObligationCompiler()
    offer = missing_subject_offer(query, compiler.compile(query))
    assert offer.tools == compiler.clarification_tools(query) == ('property_calculator', 'admet_predictor')


@pytest.mark.parametrize('query', [
    '计算分子的分子量和 logP。分子为阿司匹林。',
    '计算分子的分子量和 logP。对象为患者。',
])
@pytest.mark.parametrize('reconnect', [False, True])
def test_later_subject_has_no_admission_or_authenticated_cco_continuation(actual_app, query, reconnect):
    async def run():
        async with actual_app(mode='pi', ordinary_policy='medchat-web-v1') as b:
            cookie = await cookie_for(b.app)

            async def reject_resume(socket, result):
                await socket.send({'type': 'resume', 'trace_id': result['trace_id'],
                    'continuation_id': result['metadata'].get('continuation_id', 'a' * 32),
                    'message': 'CCO'})
                assert await socket.receive() == {'type': 'error', 'code': 'continuation_unavailable'}

            async with ActualSocket(b.app, cookie) as socket:
                await socket.ready()
                result = result_of(await socket.turn({'message': query,
                    'enable_tools': True, 'enable_rag': False}))
                if not reconnect:
                    await reject_resume(socket, result)
            if reconnect:
                async with ActualSocket(b.app, cookie) as socket:
                    await socket.ready()
                    await reject_resume(socket, result)

            assert result['status'] == 'rejected'
            assert not result['metadata'].get('continuation_id')
            assert result['tool_result_sequence'] == []
            assert b.app.agent_state_store.get_run(result['trace_id']) is None
            assert b.app.agent_state_store.get_tool_executions(result['trace_id']) == []
            assert not b.calls and not b.claims

    asyncio.run(run())


@pytest.mark.parametrize('query,capability', [
    ('请分析这个分子的分子性质，返回LogP和LogD', 'metric:logd'),
    ('计算分子的分子量和 LogD。', 'metric:logd'),
    ('计算分子的 FooMetric 和 logP。', 'metric:unreviewed'),
    ('计算分子的分子量和 FooMetric。', 'metric:unreviewed'),
    ('计算分子的量子轨道能量和 logP。', 'metric:unreviewed'),
])
def test_missing_structure_cannot_drop_unsupported_metric_on_continuation(web_handler, query, capability):
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    assert result['status'] == 'rejected'
    assert result['metadata']['missing_capabilities'] == [capability]
    assert not result['tool_result_sequence']
    assert not result['metadata'].get('continuation_id')


def test_exclusion_cannot_drop_a_positive_unsupported_metric(web_handler):
    _, frames = run_web_turn(web_handler, '只计算 CCO 的 LogP 和 LogD，不要 ADMET')
    result = result_of(frames)
    assert result['status'] == 'rejected'
    assert 'metric:logd' in result['metadata']['missing_capabilities']
    assert not result['tool_result_sequence']


@pytest.mark.parametrize('query', [
    '请计算 CCO 的 logD（pH 7.4）。',
    '请计算 CCO 的 logP 和 pH 7.4 下的 logD，分别给出结果。',
])
def test_logd_rejection_identifies_unavailable_metric_without_substitution(web_handler, query):
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert result['status'] == 'rejected' and not result['tool_result_sequence']
    assert 'logD' in complete['content'] and '未' in complete['content']
    assert 'logP' in complete['content'] and '不能' in complete['content']
    assert '未执行' in complete['content'] or '未计算' in complete['content']


@pytest.mark.parametrize('fail_admet', [False, True])
@pytest.mark.parametrize('honor_correction', [False, True])
def test_resumed_compound_obligation_cannot_finish_after_only_one_tool(admet_web_handler, fail_admet, honor_correction):
    from src.agent.scientific_session.decision_policy import INCOMPLETE_PLAN_FEEDBACK
    attempts = []

    class EarlyFinishModel(PlannedWebModel):
        async def decide(self, messages, **kwargs):
            response = await super().decide(messages, **kwargs)
            if isinstance(response.decision, ToolDecision):
                ids = [identity for m in messages if m.get('role') == 'tool'
                       if (identity := json.loads(m['content']).get('quality', {}).get('evidence_id'))]
                if ids:
                    assert response.decision.tool_name == 'admet_predictor'
                    correction = [m['content'] for m in messages if m['role'] == 'system'][1:]
                    attempts.append(correction)
                    if correction and honor_correction:
                        assert correction == [INCOMPLETE_PLAN_FEEDBACK]
                        return response
                    return replace(response, decision=FinishDecision(version='1', action='finish',
                        response_kind='scientific', text='Protocol-only early finish', evidence_ids=ids))
            return response

    handler = admet_web_handler
    if fail_admet:
        handler.agent_system.tools['admet_predictor'].backend.fail_ids.add('molecule-001')
    runtime = handler.decision_runtime
    handler.model = runtime.application.model = EarlyFinishModel()
    review = _review_missing_subject(handler, dict(route='ask_smiles', subjects=['unbound'], requires=['smiles'],
        tools=['property_calculator', 'admet_predictor'], metrics=['logp']))

    async def run():
        sender = _Sender(WebSocket('compound-clarification'))
        sender._runtime = runtime
        first = _Turn(dict(message='请计算这个分子的 LogP 并预测 ADMET',
                           enable_tools=True, enable_rag=False))
        runtime.active_owners.add(first)
        await runtime._execute(handler, sender, first)
        assert sender.waiting is not None, sender.websocket.messages
        assert sender.waiting.prepared.required_tools == {'property_calculator', 'admet_predictor'}
        assert len(review.calls) == 1
        start = len(sender.websocket.messages)
        second = _Turn(dict(message='CCO'), trace_id=first.trace_id, waiting=sender.waiting)
        runtime.active_owners.add(second)
        await runtime._execute(handler, sender, second)
        return result_of(sender.websocket.messages[start:])

    result = asyncio.run(run())
    assert attempts == [[], [INCOMPLETE_PLAN_FEEDBACK]]
    executed = handler.agent_system.state_store.get_tool_executions(result['trace_id'])
    if not honor_correction:
        assert result['status'] == 'partial' and not result['success']
        assert [item['tool_name'] for item in executed] == ['property_calculator']
        assert [item['tool_name'] for item in result['tool_result_sequence']] == ['property_calculator']
        assert 'Protocol-only early finish' not in result['final_answer']
        return
    assert [item['tool_name'] for item in executed] == ['property_calculator', 'admet_predictor']
    assert result['status'] == ('partial' if fail_admet else 'completed'), result
    assert [item['tool_name'] for item in result['tool_result_sequence']] == [
        'property_calculator', 'admet_predictor']


def test_other_mixed_unsupported_request_is_rejected_before_execution(web_handler):
    _, frames = run_web_turn(web_handler, "请分析 CCO 的 docking 和 LogP")
    result = result_of(frames)

    assert result["status"] == "rejected"
    assert result["metadata"]["missing_capabilities"] == ["docking"]
    assert result["tool_result_sequence"] == []
    assert not any(frame.get("type") == "agent_event" and
                   frame.get("event", {}).get("event") == "tool_started"
                   for frame in frames)


def test_property_and_docking_rejection_explains_what_was_not_run(web_handler):
    query = '先计算 SMILES: CCO 的 LogP，再与人源 EGFR 对接并给出结合能。'
    _, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert result['status'] == 'rejected' and result['tool_result_sequence'] == []
    assert all(text in complete['content'] for text in ('对接', '未执行', '受体', '对接盒'))


def test_unavailable_property_tool_is_not_reported_as_success(web_handler):
    web_handler.decision_runtime.registry.resolve(
        "property_calculator", require_available=False
    ).set_available(False, "test tool unavailable")

    _, frames = run_web_turn(
        web_handler,
        "请分析 CCO 的分子性质，返回 LogP 和 TPSA。",
    )
    result = result_of(frames)

    assert result["status"] in {"unavailable", "failed", "partial"}
    assert result["success"] is False
    observation = result["tool_result_sequence"][0]
    assert observation["status"] != "succeeded"
    assert not result.get("evidence")


def test_ready_admet_plan_executes_real_tool_and_publishes_model_provenance(
    admet_web_handler,
):
    _, frames = run_web_turn(admet_web_handler, "请预测 CCO 的 ADMET 特征")
    result = result_of(frames)

    assert result["status"] == "completed", result
    assert result["metadata"]["workflow_version"] == "web-admet-v1"
    assert result["metadata"]["required_tools"] == ["admet_predictor"]
    observation = result["tool_result_sequence"][0]
    assert observation["tool_name"] == "admet_predictor"
    assert observation["status"] == "succeeded"
    assert observation["provenance"]["tool_name"] == "admet_predictor"
    assert observation["provenance"]["model_version"] == "1.4.0"
    assert "gmm-llama:latest" not in json.dumps(result, ensure_ascii=False)


def test_batch_admet_displays_requested_endpoint_for_each_input(tmp_path):
    class EndpointBackend(FakeBackend):
        def predict_batch(self, smiles, molecule_ids):
            rows = super().predict_batch(smiles, molecule_ids)
            for index, row in enumerate(rows):
                row['admet']['endpoints']['hERG'] = {
                    'value': (index + 1) / 10, 'unit': '-', 'task_type': 'classification',
                    'source': 'admet_ai_model', 'category': 'Toxicity'}
                row['admet']['units']['hERG'] = '-'
            return rows
    backend = EndpointBackend()
    handler = make_web_handler([ADMETPredictor(backend=backend)],
        SQLiteAgentStateStore(tmp_path / 'batch-admet.sqlite'), model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, '比较 CCO 和 CCN 的 ADMET，并列出各自的 hERG 预测值。')
        result = result_of(frames)
        assert result['status'] == 'completed', result
        assert backend.calls and backend.calls[0][0] == ['CCO', 'CCN']
        rows = result['tool_result_sequence'][0]['data']
        assert [row['smiles'] for row in rows] == ['CCO', 'CCN']
        complete = next(frame for frame in frames if frame['type'] == 'complete')
        assert 'CCO' in complete['content'] and 'CCN' in complete['content']
        assert 'hERG' in complete['content'] and '0.1' in complete['content'] and '0.2' in complete['content']
        assert '| 端点 | `CCO` | `CCN` |' in complete['content']
        assert '| hERG | 0.1 (-, 分类) | 0.2 (-, 分类) |' in complete['content']
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize('missing', [False, True])
def test_batch_admet_risk_comparison_displays_requested_endpoints(tmp_path, missing):
    class EndpointBackend(FakeBackend):
        def predict_batch(self, smiles, molecule_ids):
            rows = super().predict_batch(smiles, molecule_ids)
            for index, row in enumerate(rows):
                for endpoint in ('hERG', 'DILI'):
                    if missing and index == 1 and endpoint == 'hERG':
                        continue
                    row['admet']['endpoints'][endpoint] = {
                        'value': (index + 1) / 10, 'unit': '-', 'task_type': 'classification',
                        'source': 'admet_ai_model', 'category': 'Toxicity'}
                    row['admet']['units'][endpoint] = '-'
            return rows
    handler = make_web_handler([ADMETPredictor(backend=EndpointBackend())],
        SQLiteAgentStateStore(tmp_path / 'batch-risk.sqlite'), model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, '请预测 CCO 和 CCN 的 ADMET，比较它们的 hERG 和 DILI 风险。')
        complete = next(frame for frame in frames if frame['type'] == 'complete')
        assert complete['status'] == ('partial' if missing else 'completed')
        assert all(value in complete['content'] for value in ('CCO', 'CCN', 'hERG', 'DILI'))
        assert ('未返回' in complete['content']) is missing
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize('explain', [False, True])
def test_batch_property_and_admet_fulfills_both_obligations(tmp_path, explain):
    class EndpointBackend(FakeBackend):
        def predict_batch(self, smiles, molecule_ids):
            rows = super().predict_batch(smiles, molecule_ids)
            for index, row in enumerate(rows):
                row['admet']['endpoints']['hERG'] = {
                    'value': (index + 1) / 10, 'unit': '-', 'task_type': 'classification',
                    'source': 'admet_ai_model', 'category': 'Toxicity'}
                row['admet']['units']['hERG'] = '-'
            return rows
    backend = EndpointBackend()
    handler = make_web_handler([PropertyCalculator(), ADMETPredictor(backend=backend)],
        SQLiteAgentStateStore(tmp_path / 'batch-combined.sqlite'), model=PlannedWebModel())
    try:
        query = '请比较 CCO 和 CCN 的分子量、logP 和 ADMET，并列出各自的 hERG 预测值。'
        if explain:
            handler.model.admet_report = {'hERG': '这列是什么信号？'}
            query += '这列是什么信号？'
        answer, frames = run_web_turn(handler, query)
        assert ('通道阻断' in answer['content']) is explain, answer
        result = result_of(frames)
        assert result['status'] == 'completed', result
        assert [item['tool_name'] for item in result['tool_result_sequence']] == ['property_calculator', 'admet_predictor']
        assert all([row['smiles'] for row in item['data']] == ['CCO', 'CCN'] for item in result['tool_result_sequence'])
        complete = next(frame for frame in frames if frame['type'] == 'complete')
        assert all(value in complete['content'] for value in ('CCO', 'CCN', '分子量', 'logP', 'hERG', '0.1', '0.2'))
        assert 'TPSA' not in complete['content'] and 'QED' not in complete['content']
    finally:
        handler.agent_system.tool_registry.close()


def test_batch_property_and_admet_missing_requested_endpoint_is_partial(admet_web_handler):
    _, frames = run_web_turn(admet_web_handler, '请比较 CCO 和 CCN 的分子量、logP 和 ADMET，并列出各自的 hERG 预测值。')
    result = result_of(frames)
    assert result['status'] == 'partial'
    assert 'hERG' in result['display_answer'] and '未返回' in result['display_answer']


def test_focus_list_without_value_suffix_reports_missing_endpoints(admet_web_handler, monkeypatch):
    async def explanation(*args, **kwargs):
        return '模型预测不是实验结果，需要通过实验验证。'
    monkeypatch.setattr('src.web.models.generate_for_chat', explanation)
    query = '请计算 SMILES: CCO 的分子量和 LogP，并预测 ADMET，重点列出 hERG 和 DILI，说明结果的局限。'
    complete, _ = run_web_turn(admet_web_handler, query, result_format='summary_details_v1')
    assert complete['status'] == 'partial'
    assert all(term in complete['content'] for term in ('hERG', 'DILI', '未返回'))


@pytest.mark.parametrize('query', [
    '请预测 SMILES: CCO 的 ADMET，重点列出 hERG 和肝毒性预测结果。',
    '请预测 SMILES: CCO 的 ADMET，重点查看 hERG 和 DILI。',
])
def test_mixed_chinese_focus_reports_missing_requested_admet_endpoints(admet_web_handler, query):
    complete, _ = run_web_turn(admet_web_handler, query, result_format='summary_details_v1')
    assert complete['status'] == 'partial'
    assert all(term in complete['content'] for term in ('hERG', 'DILI', '未返回'))


def test_admet_out_of_range_endpoint_does_not_hide_valid_results(admet_web_handler, monkeypatch):
    backend = admet_web_handler.agent_system.tools['admet_predictor'].backend
    original = backend.predict_batch
    def predict(smiles, ids):
        rows = original(smiles, ids)
        for row in rows:
            row['admet']['endpoints']['Half_Life_Obach'] = {
                'value': -6.2, 'unit': 'hr', 'task_type': 'regression',
                'category': 'Excretion', 'source': 'admet_ai_model', 'validity': 'out_of_range'}
            row['admet']['units']['Half_Life_Obach'] = 'hr'
        return rows
    monkeypatch.setattr(backend, 'predict_batch', predict)
    complete, _ = run_web_turn(admet_web_handler, '预测 CCO 的 ADMET，并列出 HIA_Hou 的预测值。',
                               result_format='summary_details_v1')
    assert all(term in complete['content'] for term in ('HIA_Hou', '0.91', 'Half_Life_Obach', '超出', '不可用'))


def test_batch_property_and_admet_tool_failure_is_not_complete(tmp_path):
    backend = FakeBackend(fail_ids={'molecule-002'})
    handler = make_web_handler([PropertyCalculator(), ADMETPredictor(backend=backend)],
        SQLiteAgentStateStore(tmp_path / 'batch-combined-failure.sqlite'), model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, '比较 CCO 和 CCN 的分子量、logP 和 ADMET。')
        result = result_of(frames)
        assert result['status'] != 'completed' and not result['success']
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize(('threshold', 'status', 'expected'), [
    ('0', 'completed', '满足'),
    ('-0.001', 'completed', '满足'),
])
def test_batch_property_admet_checks_requested_bounds(admet_web_handler, threshold, status, expected):
    query = f'比较 CCO 和 CCN 的分子量、logP 和 ADMET，并判断哪些分子满足 logP < {threshold}。'
    _, frames = run_web_turn(admet_web_handler, query)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == status
    assert all(value in complete['content'] for value in ('CCO', 'CCN', 'ADMET', '约束检查', expected))


def test_batch_property_admet_reports_both_missing_endpoint_and_bound(admet_web_handler):
    query = '比较 CCO 和 CCN 的 logP 和 ADMET，判断 logP < 0，并列出各自的 hERG 预测值。'
    _, frames = run_web_turn(admet_web_handler, query)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'partial'
    assert all(value in complete['content'] for value in ('约束检查', '满足', 'hERG', '未返回'))


@pytest.mark.parametrize(('threshold', 'status', 'expected'), [
    ('0', 'completed', '满足'),
    ('-0.001', 'completed', '满足'),
])
def test_single_property_admet_checks_requested_bound(admet_web_handler, threshold, status, expected):
    query = f'请计算 CCO 的 logP 并预测 ADMET，判断 logP 是否小于 {threshold}。'
    _, frames = run_web_turn(admet_web_handler, query)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == status
    assert all(value in complete['content'] for value in ('CCO', 'logP', 'ADMET', '约束检查', expected))
    assert 'TPSA' not in complete['content'] and 'QED' not in complete['content']


def test_batch_admet_missing_endpoint_is_partial_for_each_molecule(tmp_path):
    backend = FakeBackend()
    handler = make_web_handler([ADMETPredictor(backend=backend)],
        SQLiteAgentStateStore(tmp_path / 'missing-endpoint.sqlite'), model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, '比较 CCO 和 CCN 的 ADMET，并列出各自的 hERG 预测值。')
        result = result_of(frames)
        assert result['status'] == 'partial'
        assert 'hERG' in result['display_answer'] and '未返回' in result['display_answer']
        assert 'CCO' in result['display_answer'] and 'CCN' in result['display_answer']
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize('failed_index', [0, 1])
def test_partial_admet_comparison_retains_successful_molecule_and_property_rows(tmp_path, failed_index):
    from src.agent.persistence.result_details import read_result_details

    class EndpointBackend(FakeBackend):
        def predict_batch(self, smiles, molecule_ids):
            rows = super().predict_batch(smiles, molecule_ids)
            for row in rows:
                if row['status'] == 'succeeded':
                    row['admet']['endpoints']['hERG'] = dict(value=.2346, source='admet_ai_model',
                        category='Toxicity', task_type='classification', unit='-')
                    row['admet']['units']['hERG'] = '-'
            return rows

    backend = EndpointBackend(fail_ids={f'molecule-{failed_index+1:03}'})
    handler = make_web_handler([PropertyCalculator(), ADMETPredictor(backend=backend)],
        SQLiteAgentStateStore(tmp_path / 'partial-comparison.sqlite'), model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, '请比较 CCO 和 CCN 的分子量、logP 和 ADMET，并列出各自的 hERG 预测值。',
                                 result_format='summary_details_v1', session='mixed-admet')
        result = result_of(frames)
        assert result['status'] == 'partial' and not result['success']
        text = result['display_answer']
        assert '46.07' in text and '45.08' in text
        assert '| 端点 | `CCO` | `CCN` |' in text
        cells = next(line for line in text.splitlines() if line.startswith('| hERG |')).split('|')[2:-1]
        assert '失败' in cells[failed_index] and '0.2346' in cells[1 - failed_index]
        assert '0.2346' not in cells[failed_index]
        ref = result['details']
        details = read_result_details(handler.decision_runtime.store, result['trace_id'],
            session_id='mixed-admet', view_id=ref['view_id'], revision=ref['revision'])
        step = details['payload']['tool_result_sequence'][1]
        assert step.get('verified_partial_rows') is True
        assert step['status'] == 'partial' and step['error']
        assert step['data'][failed_index]['status'] == 'failed'
        assert backend.calls == [(['CCO', 'CCN'], ['molecule-001', 'molecule-002'])]
    finally:
        handler.agent_system.tool_registry.close()


def test_partial_admet_rejects_stale_or_reordered_observations():
    from src.agent.contracts import AgentResult, RunOutcome
    from src.agent.validators.partial_observations import has_usable_observation, verified_mixed_admet
    from src.system.tool_adapter import execute_tool_compat
    from src.web.result_details_projection import project_result_details

    tool = ADMETPredictor(backend=FakeBackend(fail_ids={'molecule-002'}))
    try:
        item = execute_tool_compat(tool, 'CCO\nCCN')
        item.quality['evidence_id'] = 'fixture-evidence'
        assert verified_mixed_admet(item, 'CCO\nCCN')
        assert not has_usable_observation(item)  # Display cannot authorize dependent calculations.
        assert not verified_mixed_admet(item, 'CCN\nCCO')
        stale = replace(item, provenance=replace(item.provenance, output_digest='stale'))
        assert not verified_mixed_admet(stale, 'CCO\nCCN')
        for observation, expected in [(stale, 'CCO\nCCN'), (item, 'CCN\nCCO')]:
            result = AgentResult('mixed-admet', False, '', tool_results=[observation], outcome=RunOutcome.PARTIAL,
                metadata={'scientific_plan_status': 'ready', 'scientific_plan': {'smiles': expected}})
            detail = project_result_details(result, summary='', status='partial', error=None, warnings=[])
            step, = detail['tool_result_sequence']
            assert 'verified_partial_rows' not in step and step['status'] == 'partial'
    finally:
        tool.close()


def test_batch_admet_failed_row_cannot_be_reported_as_complete(tmp_path):
    backend = FakeBackend(fail_ids={'molecule-002'})
    handler = make_web_handler([ADMETPredictor(backend=backend)],
        SQLiteAgentStateStore(tmp_path / 'partial-batch.sqlite'), model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, '比较 CCO 和 CCN 的 ADMET，并列出各自的 hERG 预测值。')
        result = result_of(frames)
        assert result['status'] == 'partial'
        assert not result['success']
        assert backend.calls and backend.calls[0][0] == ['CCO', 'CCN']
        assert handler.agent_system.state_store.get_run(result['trace_id'])['status'] == 'partial'
        complete = next(frame for frame in frames if frame['type'] == 'complete')
        assert 'CCN' in complete['content'] and '失败' in complete['content'], json.dumps(result, ensure_ascii=False)
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize(('query', 'warning', 'status'), [
    ('预测阿司匹林（SMILES: CCO）的 ADMET。', True, 'completed'),
    ('预测阿司匹林（SMILES: CCO）的 ADMET，重点给出 hERG 端点的预测值。', True, 'partial'),
    ('预测 CCO 的 ADMET。', False, 'completed'),
])
def test_admet_preserves_name_warning_and_endpoint_status(admet_web_handler, query, warning, status):
    _, frames = run_web_turn(admet_web_handler, query)
    result = result_of(frames)
    assert result['status'] == status
    assert any('名称与所给结构的对应关系未核验' in item for item in result['warnings']) is warning
    if status == 'partial':
        assert 'hERG' in result['display_answer'] and '未返回' in result['display_answer']


@pytest.mark.parametrize('query', [
    '请预测 CCO 的 ADMET，重点给出 hERG 端点的预测值。',
    '请预测 CCO 的 hERG 毒性风险并给出预测值。',
])
def test_requested_admet_endpoint_missing_from_model_is_partial(admet_web_handler, query):
    _, frames = run_web_turn(admet_web_handler, query)
    result = result_of(frames)
    assert result['status'] == 'partial'
    assert 'hERG' in result['display_answer'] and '未返回' in result['display_answer']
    assert result['tool_result_sequence'][0]['tool_name'] == 'admet_predictor'


def test_multiple_admet_endpoints_missing_one_is_partial(admet_web_handler):
    _, frames = run_web_turn(admet_web_handler, '预测 CCO 的 ADMET，并列出 HIA_Hou 和 hERG 的预测值。')
    result = result_of(frames)
    assert result['status'] == 'partial'
    assert 'HIA_Hou' in result['display_answer'] and 'hERG' in result['display_answer']
    assert '未返回' in result['display_answer']


def test_multiple_endpoint_explanation_does_not_invent_missing_endpoint(admet_web_handler, monkeypatch):
    async def explain(*args, **kwargs):
        return '模型预测并非实验结果，需要通过实验验证。'
    monkeypatch.setattr('src.web.models.generate_for_chat', explain)
    _, frames = run_web_turn(admet_web_handler,
        '预测 CCO 的 ADMET，给出 HIA_Hou 和 hERG 的预测结果并说明它们的含义及局限。')
    result = result_of(frames)
    assert result['status'] == 'partial'
    assert 'hERG' in result['display_answer'] and '未返回' in result['display_answer']
    assert '端点数值解释未完成' in json.dumps(result, ensure_ascii=False)


def test_multiple_requested_admet_endpoints_are_visible_and_explained(tmp_path, monkeypatch):
    class EndpointBackend(FakeBackend):
        def predict_batch(self, smiles, molecule_ids):
            rows = super().predict_batch(smiles, molecule_ids)
            for row in rows:
                for endpoint, value in [('hERG', .12), ('DILI', .34)]:
                    row['admet']['endpoints'][endpoint] = {'value': value, 'unit': '-',
                        'task_type': 'classification', 'source': 'admet_ai_model', 'category': 'Toxicity'}
                    row['admet']['units'][endpoint] = '-'
            return rows
    async def explain(*args, **kwargs):
        return '模型预测并非实验结果，需结合适用域和实验验证。'
    monkeypatch.setattr('src.web.models.generate_for_chat', explain)
    handler = make_web_handler([ADMETPredictor(backend=EndpointBackend())],
        SQLiteAgentStateStore(tmp_path / 'multi-explain.sqlite'), model=PlannedWebModel())
    try:
        query = '预测 CCO 的 ADMET，给出 hERG 和 DILI 的预测结果并说明它们的含义及局限。'
        _, frames = run_web_turn(handler, query)
        result = result_of(frames)
        answer = result['display_answer']
        assert result['status'] == 'completed', result
        assert all(value in answer for value in ('hERG', '0.12', 'DILI', '0.34', '阻断', '肝损伤', '不能', '实验'))
    finally:
        handler.agent_system.tool_registry.close()


def test_direct_cyp3a4_inhibition_displays_model_endpoint_and_clinical_limit(tmp_path):
    class EndpointBackend(FakeBackend):
        def predict_batch(self, smiles, molecule_ids):
            rows = super().predict_batch(smiles, molecule_ids)
            for row in rows:
                row['admet']['endpoints']['CYP3A4_Veith'] = {'value': .12, 'unit': '-',
                    'task_type': 'classification', 'source': 'admet_ai_model', 'category': 'Metabolism'}
                row['admet']['units']['CYP3A4_Veith'] = '-'
            return rows
    handler = make_web_handler([ADMETPredictor(backend=EndpointBackend())],
        SQLiteAgentStateStore(tmp_path / 'cyp-inhibition.sqlite'), model=PlannedWebModel())
    try:
        query = '请预测分子 SMILES: CCO 的 CYP3A4 抑制风险，给出预测结果并说明能否直接当作人体不良反应概率。'
        _, frames = run_web_turn(handler, query)
        result = result_of(frames)
        assert result['status'] == 'completed'
        assert all(value in result['display_answer'] for value in ('CYP3A4_Veith', '0.12', '不能', '人体'))
    finally:
        handler.agent_system.tool_registry.close()


def test_direct_cyp3a4_inhibition_missing_endpoint_is_partial(admet_web_handler):
    query = '请预测分子 SMILES: CCO 的 CYP3A4 抑制风险，给出预测结果并说明能否直接当作人体不良反应概率。'
    _, frames = run_web_turn(admet_web_handler, query)
    result = result_of(frames)
    assert result['status'] == 'partial'
    assert 'CYP3A4_Veith' in result['display_answer'] and '未返回' in result['display_answer']


def test_herg_prediction_explains_classification_and_human_safety(tmp_path):
    class EndpointBackend(FakeBackend):
        def predict_batch(self, smiles, molecule_ids):
            rows = super().predict_batch(smiles, molecule_ids)
            for row in rows:
                row['admet']['endpoints']['hERG'] = {'value': .12, 'unit': '-',
                    'task_type': 'classification', 'source': 'admet_ai_model', 'category': 'Toxicity'}
                row['admet']['units']['hERG'] = '-'
            return rows
    handler = make_web_handler([ADMETPredictor(backend=EndpointBackend())],
        SQLiteAgentStateStore(tmp_path / 'herg-explain.sqlite'), model=PlannedWebModel())
    try:
        query = '预测 CCO 的 ADMET，给出 hERG 的预测值，并解释这个数值代表什么，能否直接当作人体心脏毒性的概率？'
        _, frames = run_web_turn(handler, query)
        complete = next(frame for frame in frames if frame['type'] == 'complete')
        assert complete['status'] == 'completed'
        assert all(value in complete['content'] for value in ('hERG', '0.12', '分类', '阻断', '不能', '人体'))
        _, other = run_web_turn(handler, '预测 CCO 的 ADMET，给出 hERG 的预测值，并解释 DILI 的数值代表什么。')
        other_complete = next(frame for frame in other if frame['type'] == 'complete')
        assert other_complete['status'] == 'partial'
        assert '解释未完成' in other_complete['content']
    finally:
        handler.agent_system.tool_registry.close()


def test_herg_explanation_missing_prediction_is_not_complete(admet_web_handler):
    query = '预测 CCO 的 ADMET，给出 hERG 的预测值，并解释这个数值代表什么，能否直接当作人体心脏毒性的概率？'
    _, frames = run_web_turn(admet_web_handler, query)
    complete = next(frame for frame in frames if frame['type'] == 'complete')
    assert complete['status'] == 'partial'
    assert 'hERG' in complete['content'] and '未返回' in complete['content']


@pytest.mark.parametrize('query', [
    '预测 CCO 的 ADMET，给出 DILI 的预测值，并解释这个数值代表什么，能否直接当作人体肝损伤的概率？',
    '预测 CCO 的 ADMET，给出 hERG 的预测值，并解释 DILI 的数值代表什么。',
])
def test_dili_explanation_uses_the_matching_validated_endpoint(tmp_path, query):
    class EndpointBackend(FakeBackend):
        def predict_batch(self, smiles, molecule_ids):
            rows = super().predict_batch(smiles, molecule_ids)
            for row in rows:
                for endpoint, value in [('hERG', .12), ('DILI', .34)]:
                    row['admet']['endpoints'][endpoint] = {'value': value, 'unit': '-',
                        'task_type': 'classification', 'source': 'admet_ai_model', 'category': 'Toxicity'}
                    row['admet']['units'][endpoint] = '-'
            return rows
    handler = make_web_handler([ADMETPredictor(backend=EndpointBackend())],
        SQLiteAgentStateStore(tmp_path / 'dili-explain.sqlite'), model=PlannedWebModel())
    try:
        _, frames = run_web_turn(handler, query)
        complete = next(frame for frame in frames if frame['type'] == 'complete')
        assert complete['status'] == 'completed'
        assert all(value in complete['content'] for value in ('DILI', '0.34', '分类', '肝损伤', '不能', '人体'))
        if 'hERG' in query:
            assert 'hERG' in complete['content'] and '0.12' in complete['content']
    finally:
        handler.agent_system.tool_registry.close()


def test_requested_endpoint_results_are_both_explained(tmp_path):
    class EndpointBackend(FakeBackend):
        def predict_batch(self, smiles, molecule_ids):
            rows = super().predict_batch(smiles, molecule_ids)
            for row in rows:
                for endpoint, value in [('hERG', .12), ('DILI', .34)]:
                    row['admet']['endpoints'][endpoint] = {'value': value, 'unit': '-',
                        'task_type': 'classification', 'source': 'admet_ai_model', 'category': 'Toxicity'}
                    row['admet']['units'][endpoint] = '-'
            return rows
    handler = make_web_handler([ADMETPredictor(backend=EndpointBackend())],
        SQLiteAgentStateStore(tmp_path / 'endpoint-explain.sqlite'), model=PlannedWebModel())
    query = '请预测 SMILES: CCO 的 ADMET 特征，重点给出 hERG 和 DILI 结果并说明这些结果的含义。'
    complete, _ = run_web_turn(handler, query, result_format='summary_details_v1')
    assert complete['status'] == 'completed'
    assert all(word in complete['content'] for word in ('hERG', 'DILI', '0.12', '0.34', '阻断', '肝损伤', '不能'))


def test_focused_endpoints_are_visible_even_without_screening_hits(tmp_path):
    class EndpointBackend(FakeBackend):
        def predict_batch(self, smiles, molecule_ids):
            rows = super().predict_batch(smiles, molecule_ids)
            for row in rows:
                for endpoint, value in [(f'other_{i}', .1) for i in range(9)] + [('hERG', .12), ('DILI', .34)]:
                    row['admet']['endpoints'][endpoint] = {'value': value, 'unit': '-',
                        'task_type': 'classification', 'source': 'admet_ai_model', 'category': 'Toxicity'}
                    row['admet']['units'][endpoint] = '-'
            return rows
    handler = make_web_handler([ADMETPredictor(backend=EndpointBackend())],
        SQLiteAgentStateStore(tmp_path / 'focused-preview.sqlite'), model=PlannedWebModel())
    try:
        complete, _ = run_web_turn(handler, '请预测 SMILES: CCO 的 ADMET，重点查看 hERG 和 DILI。',
                                   result_format='summary_details_v1')
        assert complete['status'] == 'completed'
        assert '| hERG | 0.12 |' in complete['content'] and '| DILI | 0.34 |' in complete['content']
        assert complete['content'].index('| hERG |') < complete['content'].index('| other_0 |')
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize('fails', [False, True])
def test_admet_risk_and_limitations_request_is_not_silently_dropped(admet_web_handler, monkeypatch, fails):
    calls = []
    async def explain(*args, **kwargs):
        calls.append(args)
        if fails:
            raise RuntimeError('offline explanation failure')
        return '这是模型预测而非实验结果；可靠性取决于训练数据覆盖和适用域，应通过实验验证。'
    monkeypatch.setattr('src.web.models.generate_for_chat', explain)
    _, frames = run_web_turn(admet_web_handler,
        '请预测 CCO 的 ADMET 特征，并说明结果中的主要风险和模型预测的局限。')
    result = result_of(frames)
    assert len(calls) == 1
    assert result['tool_result_sequence'][0]['tool_name'] == 'admet_predictor'
    assert result['status'] == ('partial' if fails else 'completed')
    if fails:
        assert any('说明未生成' in warning for warning in result['warnings'])
    else:
        assert '模型预测而非实验结果' in result['display_answer']


@pytest.mark.parametrize('failure', ['digits', 'exception'])
def test_admet_explanation_diagnostics_preserve_partial_without_logging_content(
        admet_web_handler, monkeypatch, caplog, failure):
    async def explain(*args, **kwargs):
        if failure == 'exception':
            raise RuntimeError('PRIVATE_DIAGNOSTIC_SENTINEL')
        return 'PRIVATE_DIAGNOSTIC_SENTINEL 42'
    monkeypatch.setattr('src.web.models.generate_for_chat', explain)
    caplog.set_level('INFO', logger='src.web.decision_runtime')
    _, frames = run_web_turn(admet_web_handler,
        '请预测 CCO 的 ADMET 特征，并说明结果中的主要风险和模型预测的局限。')
    result = result_of(frames)
    assert result['status'] == 'partial'
    assert any('说明未生成' in warning for warning in result['warnings'])
    assert 'Result interpretation unavailable:' in caplog.text
    assert ('digits=True' in caplog.text) is (failure == 'digits')
    assert 'PRIVATE_DIAGNOSTIC_SENTINEL' not in caplog.text


def test_mixed_property_admet_requires_both_observations(admet_web_handler):
    admet_web_handler.model.profile_tools = {'property_calculator', 'admet_predictor'}
    _, frames = run_web_turn(
        admet_web_handler,
        "请分析 CCO 的分子性质和 ADMET 特征",
    )
    result = result_of(frames)

    assert result["metadata"]["required_tools"] == [
        "property_calculator",
        "admet_predictor",
    ]
    assert [item["tool_name"] for item in result["tool_result_sequence"]] == [
        "property_calculator",
        "admet_predictor",
    ]
    assert all(
        item["status"] == "succeeded"
        for item in result["tool_result_sequence"]
    )


def test_admet_failure_is_not_reported_as_a_completed_scientific_result(
    admet_web_handler,
):
    admet_web_handler.agent_system.tools["admet_predictor"].backend.fail_ids.add(
        "molecule-001"
    )

    _, frames = run_web_turn(admet_web_handler, "请预测 CCO 的 ADMET 特征")
    result = result_of(frames)

    assert result["status"] in {"partial", "failed", "unavailable"}
    assert result["success"] is False
    assert result["tool_result_sequence"][0]["status"] != "succeeded"


@pytest.mark.parametrize('fails', [False, True])
@pytest.mark.parametrize('query', [
    '请预测 CCO 的 ADMET，不需要说明模型局限。',
    '请预测 CCO 的 ADMET 性质，不需要说明模型局限。',
])
def test_admet_only_excluding_explanation_runs_no_extra_tools(admet_web_handler, fails, query):
    if fails:
        admet_web_handler.agent_system.tools['admet_predictor'].backend.fail_ids.add('molecule-001')
    _, frames = run_web_turn(admet_web_handler, query)
    result = result_of(frames)
    assert [item['tool_name'] for item in result['tool_result_sequence']] == ['admet_predictor']
    if fails:
        assert result['status'] != 'completed'
    else:
        assert result['status'] == 'completed'


@pytest.fixture
def oral_review(web_handler, monkeypatch):
    from src.agent.contracts.decision import ToolDecision
    web_handler.model.profile_reply = ToolDecision(version='1', action='tool', tool_name='property_calculator',
        arguments=dict(subject_ids=['smiles:1', 'smiles:2'], metrics=['logp', 'tpsa'],
                       interpretation=dict(clauses=[2], interpretations=['oral'])),
        purpose='Explain both columns without predicting absorption')
    web_handler.model.independent_work = [1]
    web_handler.model.consultation = dict(intent='descriptor_concept', calculation=[1], interpretations=['oral'])
    web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles={'2': 'oral'})

    async def explain(prompt, **kwargs):
        return 'LogP 描述中性分子的亲脂性。'

    monkeypatch.setattr(web_handler.decision_runtime.application.model, 'generate', explain)
    return web_handler.model.consultation


def _one_question(ids, role):
    """A lead-in and its question count as one goal, including in the reversed order tests."""
    *context, question = ids
    return {**{str(i): {'context_for': question} for i in context}, str(question): role}


def _review_missing_subject(handler, decision, *, source_query=None):
    from tests.agent.test_result_readback import ReadModel

    review = ReadModel(decision)
    regular = handler.model.decide

    async def decide(messages, **kwargs):
        if source_query and 'knowledge_request' in messages[0]['content']:
            assert json.loads(messages[-1]['content']) == {'knowledge_request': source_query}
            return await ReadModel(dict(route='clarify')).decide(messages, **kwargs)
        if 'review_missing_subject' in messages[0]['content']:
            return await review.decide(messages, **kwargs)
        return await regular(messages, **kwargs)

    handler.model.decide = decide
    return review


@pytest.mark.parametrize('query,ids,kind,confirmed,smiles', [
    ('计算 CCO 的 logP，如果用在药物设计中，这个值有什么意义？', [1], 'design', [1], ['CCO']),
    ('如果用在药物设计中，这个值有什么意义？请计算 CCO 的 logP。', [3], 'design', [3], ['CCO']),
    ('计算 CCO 的 logP，假设用来初筛口服药，该怎么理解这个数？', [1], 'oral', [1], ['CCO']),
    ('比较 CCO 和 CCN 的分子量和 logP；如果用来初筛口服药，这些数怎么理解？',
     [1], 'oral', [1], ['CCO', 'CCN']),
    ('计算 CCO 的 logP。如果实验通过才需要这项计算，用于口服早筛。', [1], 'oral', [], []),
    ('计算 CCO 的 logP。实验通过才需要这项计算，用于口服早筛。', [1], 'oral', [], []),
    ('计算 CCO 的 logP。它和实验值有什么区别？', [1], 'origin', [2], []),
])
def test_interpretation_requires_independent_work_scope(web_handler, oral_review, query, ids, kind, confirmed, smiles):
    oral_review.update(calculation=ids, interpretations=[kind])
    web_handler.model.independent_work = confirmed
    from src.agent.planning.request_parsing import request_clauses
    if confirmed:
        roles = _one_question([i for i in range(1, len(request_clauses(query)) + 1) if i not in confirmed], kind)
        web_handler.model.calculation_scope = dict(prerequisites=[], discussion_roles=roles)
    answer, frames = run_web_turn(web_handler, query)
    result = result_of(frames)
    executions = web_handler.agent_system.state_store.get_tool_executions(result['trace_id'])
    assert [item['tool_name'] for item in executions] == ['property_calculator'] * bool(smiles), answer
    if smiles:
        assert result['status'] == 'completed', answer
        step, = result['tool_result_sequence']
        assert [row['smiles'] for row in step['data']] == smiles
    else:
        assert not result['tool_result_sequence']
    checks = [json.loads(m[-1]['content']) for m in web_handler.model.messages
              if 'review_descriptor_work' in m[0]['content']]
    check, = checks
    assert ''.join(check['clauses'].values()) == query
    assert 'calculation' not in check and 'interpretations' not in check


@pytest.mark.parametrize('tail,roles,accepted', [
    ('请再算一遍。', None, False),
    ('Run the calculation again.', {'2': 'work'}, False),
    ('请问这些数字来自哪里？', {'1': 'origin'}, False),
    ('请问这些数字来自哪里？', {'2': 'design'}, False),
    ('请问这些数字来自哪里？', {'2': 'origin'}, True),
    ('Were these figures obtained experimentally?', {'2': 'origin'}, True),
])
def test_origin_requires_independent_clause_binding(web_handler, tail, roles, accepted):
    query = '计算 CCN 的分子量。' + tail
    model = web_handler.model
    model.consultation = dict(intent='descriptor_concept', calculation=[1], interpretations=['origin'])
    model.independent_work = [1]
    if roles is not None:
        model.calculation_scope = dict(prerequisites=[], discussion_roles=roles)
    answer, frames = run_web_turn(web_handler, query)
    requests = [json.loads(m[-1]['content']) for m in model.messages
                if 'review_descriptor_work' in m[0]['content']]
    assert len(requests) == 1 and ''.join(requests[0]['clauses'].values()) == query
    assert not {'discussion_roles', 'calculation', 'interpretations'}.intersection(requests[0])
    runs = web_handler.agent_system.state_store.get_tool_executions(web_handler.web_turns[-1].trace_id)
    if accepted:
        assert answer['status'] == 'completed' and '45.08' in answer['content'] and '非实测' in answer['content']
        run, = runs
        assert run['tool_name'] == 'property_calculator'
        assert [row['smiles'] for row in run['output']['data']] == ['CCN']
    else:
        assert answer['status'] == 'rejected' and not runs
        assert not any(f.get('tool_result_sequence') for f in frames)


@pytest.mark.parametrize('quality,provenance', [
    ({'evidence_id': ''}, {}), ({'validated': False}, {}), ({'demo_mode': True}, {}),
    ({}, {'demo_mode': True}), ({}, {'fallback_used': True}), ({}, {'output_digest': 'wrong'}),
])
def test_pi_design_scope_requires_every_descriptor_receipt(quality, provenance):
    from dataclasses import replace
    from src.agent.contracts.result import AgentResult, RunOutcome
    from src.system.scientific_contracts import ToolProvenance, ToolResult
    from src.web.compound_descriptor_goal import interpret_descriptors

    receipt = ToolResult.success_result('property_calculator',
        data=[{'smiles': 'CCO', 'properties': {'molecular_weight': 46.07}}],
        quality={'validated': True, 'evidence_id': 'observation'},
        provenance=ToolProvenance('property_calculator', input_digest='input'))
    other = replace(receipt, quality={**receipt.quality, **quality},
                    provenance=replace(receipt.provenance, **provenance))
    result = AgentResult('trace', True, '', outcome=RunOutcome.COMPLETED, tool_results=[receipt, other])
    view = interpret_descriptors(result, {'final_answer': '既有结果'}, ('origin', 'design_scope'), None)
    assert view['status'] == 'partial'
    assert '既有结果' in view['final_answer'] and '未能核实' in view['final_answer']
    assert '非实测' not in view['final_answer'] and '位点' not in view['final_answer']


def test_reviewed_tool_exclusion_cannot_freeze_an_incomplete_multi_action_request(web_handler):
    _review_missing_subject(web_handler, dict(route='other'))
    web_handler.model.exclusion_reply = {'other_tools': [2]}
    _, frames = run_web_turn(web_handler, '只计算分子量和 logP，不要预测 ADMET。另查找靶点。')
    assert any('review_profile_exclusions' in m[0]['content'] for m in web_handler.model.messages)
    result = result_of(frames)
    assert not result['metadata'].get('continuation_id')
    assert not result['tool_result_sequence']
    assert not web_handler.agent_system.state_store.get_tool_executions(result['trace_id'])


def _water_table():
    from src.agent.candidate_evidence_followup import accepted_candidate_evidence
    from tests.agent.test_candidate_evidence_followup import observation
    rows = [dict(smiles=smiles, properties=dict(molecular_weight=mw, logp=logp))
            for smiles, mw, logp in [('CCN', 45.08, -0.035), ('CCO', 46.07, -0.001)]]
    ev = accepted_candidate_evidence(dict(trace_id='source', tool_result_sequence=[
        observation('property_calculator', rows, 'prop')]), '比较 CCN、CCO 的性质。', 'owner')
    return [dict(candidate_evidence=ev)]


_BATCH_PREDICTION = dict(route='new_work', tool='admet_predictor', group='all')


@pytest.mark.parametrize('question,subject,endpoint', [
    ('请预测这两个分子的水溶解度，并比较预测值。', '这两个分子', '水溶解度'),
    ('帮这俩跑一遍水溶解度模型，报出各自读数和赢家。', '这俩', '水溶解度'),
    ('Run an aqueous solubility prediction on both entries and compare the results.', 'both entries', 'aqueous solubility'),
    ('请用模型估算它们在水里能溶多少，给出比较。', '它们', '在水里能溶多少'),
])
def test_pi_batch_prediction_uses_original_order_once_and_preserves_the_request(
        admet_web_handler, question, subject, endpoint, monkeypatch):
    from tests.agent.test_result_readback import ReadModel
    backend = admet_web_handler.agent_system.tools['admet_predictor'].backend
    backend.endpoint_info = {'Solubility_AqSolDB': {}, 'HIA_Hou': {}}
    predict = backend.predict_batch
    def with_solubility(smiles, molecule_ids):
        rows = predict(smiles, molecule_ids)
        for i, row in enumerate(rows):
            row['admet']['endpoints']['Solubility_AqSolDB'] = dict(
                value=(-0.8, -1.2)[i], unit='log(mol/L)', task_type='regression',
                source='admet_ai_model', category='Absorption')
            row['admet']['units']['Solubility_AqSolDB'] = 'log(mol/L)'
            row['admet']['total_endpoints'] = 2
        return rows
    monkeypatch.setattr(backend, 'predict_batch', with_solubility)
    history = _water_table()
    class BatchModel(ReadModel):
        async def decide(self, messages, **kwargs):
            from src.agent.decision_transport import DecisionResponse
            if self.calls or 'Task: review_execution_scope.' in messages[0]['content']:
                return await super().decide(messages, **kwargs)
            self.calls.append(messages)
            choice = ToolDecision(version='1', action='tool', tool_name='read_displayed_result',
                                  purpose='审查新预测', arguments=_BATCH_PREDICTION)
            return DecisionResponse(choice, None, 'batch', {})

    count = 0 if subject == '它们' else 2
    model = BatchModel(dict(intent='predict', group_ref=subject, count=count,
                            endpoint_refs={'Solubility_AqSolDB': endpoint}),
                       dict(measurements=['admet'], count=count, endpoints=['Solubility_AqSolDB']))
    admet_web_handler.model.decide = model.decide
    complete, frames = run_web_turn(admet_web_handler, question, history, 'owner')
    assert [call[0] for call in backend.calls] == [['CCN', 'CCO']], complete
    assert len(model.calls) == 3 and all(question in call[-1]['content'] for call in model.calls[1:])
    assert admet_web_handler.web_turns[-1].scientific_plan.original_query == question
    assert [s['tool_name'] for s in result_of(frames)['tool_result_sequence']] == ['admet_predictor']
    assert complete['status'] == 'completed', complete
    assert all(x in complete['content'] for x in ('-1.2', '-0.8', 'log(mol/L)', 'CCN', '水溶解度更高', '预测'))
    assert 'HIA_Hou' not in complete['content']
    admet_web_handler.model.decide = ReadModel(dict(
        source='admet', field='value', positions=[2], endpoints=[], remaining='')).decide
    followup, frames = run_web_turn(admet_web_handler, '刚才第二个的水溶解度预测是多少？', history, 'owner')
    assert followup['status'] == 'completed' and '-1.2' in followup['content'], followup
    assert 'CCO' in followup['content'] and 'CCN' not in followup['content']
    assert len(backend.calls) == 1 and not any(f.get('phase') == 'running' for f in frames)


@pytest.mark.parametrize('scope', ['foreign', 'missing', 'stale', 'wrong_count'])
def test_batch_prediction_cannot_borrow_unavailable_inputs(admet_web_handler, scope):
    from tests.agent.test_result_readback import ReadModel
    backend = admet_web_handler.agent_system.tools['admet_predictor'].backend
    backend.endpoint_info = {'Solubility_AqSolDB': {}}
    history = _water_table()
    if scope == 'missing':
        history.clear()
    if scope == 'stale':
        history.append({'user': '换一个话题', 'agent_used': False})
    question = '请预测这两个分子的水溶解度，并比较预测值。'
    if scope == 'wrong_count':
        question = question.replace('这两个分子', '这三个分子')
    model = ReadModel(_BATCH_PREDICTION, dict(intent='predict', group_ref=question[3:8], count=0,
                      endpoint_refs={'Solubility_AqSolDB': '水溶解度'}),
                      dict(measurements=['admet'], count=0, endpoints=['Solubility_AqSolDB']))
    admet_web_handler.model.decide = model.decide
    reply, frames = run_web_turn(admet_web_handler, question, history, 'other' if scope == 'foreign' else 'owner')
    assert not backend.calls and not any(f.get('phase') == 'running' for f in frames)
    assert 'CCO' not in reply['content'] and 'CCN' not in reply['content']


@pytest.mark.parametrize('question,options,review', [
    ('只用现有结果，别跑预测。这俩谁的水溶解度高？', {}, {}),
    ('这俩的水溶解度都预测一下。', {'enable_tools': False}, {}),
    ('这俩的水溶解度都预测一下。', {}, {'intent':'read'}),
    ('这俩的水溶解度都预测一下。', {}, {'count': 3}),
    ('这俩的水溶解度都预测一下。', {}, {'group_ref': '另外两个'}),
    ('这俩的水溶解度都预测一下。', {}, {'endpoint_refs': {'DILI': '水溶解度'}}),
    ('这俩的水溶解度都预测一下。', {}, {'smiles': ['CCC']}),
    ('这俩只预测第一个的水溶解度。', {}, {}),
    ('这俩预测 pH 7.4 下的水溶解度。', {}, {}),
    ('这俩预测水溶解度和活性。', {}, {'measurements': ['admet', 'activity']}),
    ('这俩加上 CCC 一起预测水溶解度。', {}, {}),
    ('这俩预测水溶解度并保存。', {}, {}),
])
def test_unbound_batch_prediction_never_dispatches(admet_web_handler, question, options, review):
    from tests.agent.test_result_readback import ReadModel
    backend = admet_web_handler.agent_system.tools['admet_predictor'].backend
    backend.endpoint_info = {'Solubility_AqSolDB': {}, 'DILI': {}}
    proposal = dict(intent='predict', group_ref='这俩', count=2, endpoint_refs={'Solubility_AqSolDB': '水溶解度'})
    proposed = {**proposal, **review}
    check = dict(measurements=proposed.pop('measurements', ['admet']), endpoints=['Solubility_AqSolDB'], count=2)
    model = ReadModel(_BATCH_PREDICTION, proposed, check)
    admet_web_handler.model.decide = model.decide
    _, frames = run_web_turn(admet_web_handler, question, _water_table(), 'owner', **options)
    assert not backend.calls
    assert not any(f.get('phase') == 'running' for f in frames)


def test_whole_batch_cannot_drop_an_added_activity_request(admet_web_handler):
    from tests.agent.test_result_readback import ReadModel
    backend = admet_web_handler.agent_system.tools['admet_predictor'].backend
    backend.endpoint_info = {'Solubility_AqSolDB': {}}
    question = '请预测这两个分子的水溶解度，并比较预测值。再预测活性。'
    history = _water_table()
    model = ReadModel(_BATCH_PREDICTION,
                      dict(intent='predict', group_ref='这两个分子', count=2,
                           endpoint_refs={'Solubility_AqSolDB': '水溶解度'}),
                      dict(measurements=['admet', 'activity'], count=2, endpoints=['Solubility_AqSolDB']))
    admet_web_handler.model.decide = model.decide
    reply, frames = run_web_turn(admet_web_handler, question, history, 'owner')
    assert not backend.calls and reply['status'] != 'completed'
    assert not any(f.get('phase') == 'running' or f.get('tool_result_sequence') for f in frames)
    assert model.calls and question in model.calls[0][-1]['content']


def _selectivity_view(query, first='X', second='Y'):
    from src.web.activity_quantity import ActivityRequestReview
    review = ActivityRequestReview.for_query(query)
    view = review.accept(_assay_pair(first, second), query, can_revise=False)
    return view


def _assay_pair(first, second):
    from tests.agent.test_activity_quantity_chat import interpret
    return interpret(comparison=dict(operation='selectivity', first=first, second=second))
