"""Read requests resolved against a single accepted ADMET batch (synthetic values)."""
import asyncio
import json
from copy import deepcopy

import pytest

from src.agent.candidate_evidence_followup import accepted_candidate_evidence
from tests.agent.test_candidate_evidence_followup import observation
from tests.agent.test_web_decision_runtime import ActualSocket, actual_app, chat_decision, cookie_for


def test_chat_goal_publishes_its_verified_admet_batch_for_the_next_turn(tmp_path):
    from src.admet.predictor import ADMETPredictor
    from src.agent.contracts.decision import FinishDecision, ToolDecision
    from src.agent.persistence import SQLiteAgentStateStore
    from src.agent.tools import PropertyCalculator
    from src.web.result_readback import available_reads
    from src.web.web_business import WebTurnProjection
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_admet_ai_integration import FakeBackend
    from tests.agent.test_goal_planning import Model, finish, plan

    class Backend(FakeBackend):
        def predict_batch(self, smiles, molecule_ids):
            rows = super().predict_batch(smiles, molecule_ids)
            rows[1]['admet']['endpoints']['HIA_Hou']['value'] = 0.81234
            return rows

    batch = ['CCN', 'CCO']
    async def decide(request, _):
        if 'subjects' in request:
            return ToolDecision(version='1', action='tool', tool_name='plan_goal',
                                arguments={}, purpose='compare and predict both molecules')
        if 'observations' in request:
            seen = request['observations']
            if not seen:
                return plan(('property_calculator', {'smiles': batch}))
            if len(seen) == 1:
                return plan(('admet_predictor', {'smiles': batch}))
            return finish(*(record['id'] for record in seen))
        read = dict(source='admet', field='value', positions=[2], endpoints=['HIA_Hou'],
                    scope='existing', remaining='')
        return FinishDecision(version='1', action='finish', response_kind='chat',
                              text=json.dumps(read), evidence_ids=[])

    backend = Backend()
    handler = make_web_handler([PropertyCalculator(), ADMETPredictor(backend=backend)],
                               SQLiteAgentStateStore(tmp_path / 'goal.sqlite'), Model(decide))
    history = []
    try:
        first, frames = run_web_turn(handler, 'CCN、CCO，这两个谁在天平上更重？再看看它们进入人体后的去向。',
                                     history, 'owner')
        assert first['status'] == 'completed' and 'HIA_Hou' in first['content'], first
        assert [f['tool'] for f in frames if f.get('phase') == 'running'] == [
            'property_calculator', 'admet_predictor']
        question = '刚才第二个分子的 HIA_Hou 预测值是多少？'
        assert {'descriptors', 'admet'} <= available_reads(WebTurnProjection(question, 'owner', history)).keys()
        assert 'admet' not in available_reads(WebTurnProjection(question, 'other', history))
        evidence = history[-1]['candidate_evidence']
        assert evidence['trace_id'] == first['trace_id']
        assert [r['canonical_smiles'] for r in evidence['candidates']] == batch
        assert evidence['candidates'][1]['sources'] == [dict(tool_name='admet_predictor', evidence_id='r2')]
        answer, frames = run_web_turn(handler, question, history, 'owner')
        assert answer['status'] == 'completed' and 'CCO' in answer['content'], answer
        assert '0.81234' in answer['content'] and '0.91' not in answer['content']
        assert not any(f.get('tool_result_sequence') or f.get('phase') == 'running' for f in frames)
        named, frames = run_web_turn(handler, '读一下 OCC 的 HIA_Hou 预测值。', history, 'owner')
        assert named['status'] == 'completed' and 'CCO' in named['content'], named
        assert '0.81234' in named['content'] and '0.91' not in named['content']
        assert not any(f.get('tool_result_sequence') or f.get('phase') == 'running' for f in frames)
        assert history[-1]['candidate_evidence']['candidates'][1]['admet']['model_version'] == backend.version
        assert [smiles for smiles, _ in backend.calls] == [batch]
    finally:
        handler.agent_system.tool_registry.close()


def test_goal_readback_keeps_the_producing_receipt_when_reusing_a_prediction():
    from src.web.goal_admet import delivered_candidate_evidence
    from tests.agent.test_admet_ai_integration import FakeBackend

    rows = FakeBackend().predict_batch(['CCN'], ['molecule-001'])
    record = dict(tool_name='admet_predictor', facts=rows, id='p1', revision=0,
                  source_trace_id='original-run', source_evidence_id='r2')
    evidence = delivered_candidate_evidence({'prior-step': record}, '读取已有预测', 'owner')
    assert evidence['trace_id'] == 'original-run'
    assert evidence['candidates'][0]['sources'] == [dict(tool_name='admet_predictor', evidence_id='r2')]
    assert delivered_candidate_evidence({'one': record, 'two': dict(record, id='r3')}, '', 'owner') is None


def test_large_accepted_table_offers_a_field_catalog_for_an_outcome_question(evidence):
    from src.web.result_readback import available_reads
    from src.web.web_business import WebTurnProjection

    for row in evidence['candidates']:
        endpoints = row['admet']['endpoints']
        endpoints.update({f'additional_{i}': endpoints['DILI'] for i in range(12)})
    question = '这些水溶性数值能证明哪一个口服后效果会更好吗？'
    view = WebTurnProjection(question, 'owner', [{'candidate_evidence': evidence}])
    assert 'admet' in available_reads(view)
    assert 'admet' not in available_reads(WebTurnProjection(question, 'other', view.history))


def test_compact_outcome_proposal_reads_only_fields_grounded_in_the_question(evidence):
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_readback_binding import propose

    query = '这些水溶性数值能证明哪一个口服后效果会更好吗？'
    view = WebTurnProjection(query, 'owner', [{'candidate_evidence': evidence}])
    compact = dict(source='admet', field='assess_outcome', positions=[1, 2], endpoints=['Solubility_AqSolDB'])
    read = propose(query, compact, {'admet': {'rows': [], 'endpoints': ['Solubility_AqSolDB']}})
    assert read and read['scope'] == 'existing'
    answer = read_result(view, read, enable_tools=False)
    assert answer['status'] == 'completed' and all(s in answer['content'] for s in ('口服','不能','-1.234'))
    from_query = read_result(view, {**read, 'positions': [], 'endpoints': []}, enable_tools=False)
    assert from_query['status'] == 'completed'
    assert all(s in from_query['content'] for s in ('CCO', 'CCN', '-1.234', '口服'))
    assert read_result(view, {**read, 'endpoints':['DILI']}, enable_tools=False)['status'] == 'partial'


@pytest.fixture
def evidence():
    rows = []
    for smiles, dili in [('CCO', 0.40008), ('CCN', 0.40007)]:
        endpoints = {
            'DILI': dict(value=dili, unit='-', task_type='classification'),
            'Solubility_AqSolDB': dict(value=-1.234, unit='log(mol/L)', task_type='regression'),
            'Half_Life_Obach': dict(value=-1, unit='hr', task_type='regression', validity='out_of_range'),
        }
        for endpoint in endpoints.values():
            endpoint['source'] = 'admet_ai_model'
        rows.append(dict(smiles=smiles, admet=dict(endpoints=endpoints, model_version='v-fixture',
            risk_count=0, total_endpoints=1, risk_threshold=.5, risk_endpoint_ids=[])))
    return accepted_candidate_evidence(dict(trace_id='qa-trace',
        tool_result_sequence=[observation('admet_predictor', rows, 'accepted')]), 'predict ADMET', 'owner')


@pytest.mark.parametrize('query', [
    '刚才 CCO 的 DILI 分数是什么意思？',
    '解释一下刚才这个 DILI 分数，并告诉我产生这次预测的模型名称和版本。',
])
def test_explaining_previous_prediction_offers_its_owned_endpoint_table(evidence, query):
    from src.web.result_readback import available_reads
    from src.web.web_business import WebTurnProjection
    row = evidence['candidates'][0]['admet']['endpoints']
    row.update({f'Example_{i}': row['DILI'] for i in range(12)})
    evidence['query'] = '预测 CCO 的 ADMET，给出 DILI 的预测值。'
    projection = WebTurnProjection(query, 'owner', [{'candidate_evidence': evidence}])
    assert 'admet' in available_reads(projection)


def test_compare_read_keeps_requested_order_and_compares_recorded_precision(evidence):
    from src.agent.admet_readback import read_admet_evidence
    original = deepcopy(evidence)
    result = read_admet_evidence(evidence, 'owner', operation='compare', positions=[2, 1], endpoints=['DILI'])
    assert result['status'] == 'completed'
    content = result['content']
    assert content.index('CCN') < content.index('CCO')
    assert all(term in content for term in ('0.40007', '0.40008', '最高', 'CCO', '最低', 'CCN'))
    assert evidence == original


@pytest.mark.parametrize('direction,order', [('lower', [2, 4, 1, 3]), ('higher', [3, 1, 4, 2])])
def test_admet_sort_uses_all_raw_scores_with_original_numbers(evidence, direction, order):
    from src.agent.admet_readback import read_admet_evidence, valid_admet_read
    for smiles in ('CO', 'C'):
        evidence['candidates'].append(dict(deepcopy(evidence['candidates'][0]), canonical_smiles=smiles))
    for row, value in zip(evidence['candidates'], (.300000003, .1, .4, .300000002)):
        row['admet']['endpoints']['DILI']['value'] = value
    read = dict(source='admet', field='compare', positions=[], endpoints=['DILI'],
                directions=[direction], scope='existing', remaining='')
    assert valid_admet_read(read)
    answer = read_admet_evidence(evidence, 'owner', operation='compare', endpoints=['DILI'],
                                 positions=[], directions=[direction])
    assert answer['status'] == 'completed'
    ranking = answer['content']
    assert '排序' in ranking
    offsets = [ranking.index(f'候选 {i} ') for i in order]
    assert offsets == sorted(offsets)


@pytest.mark.parametrize('operation', ['compare', 'value'])
def test_explicit_whole_table_and_sort_direction_override_incomplete_proposal(evidence, operation):
    from src.web.web_business import WebTurnProjection
    view = WebTurnProjection('把所有候选按 DILI 从低到高排列。', 'owner', [{'candidate_evidence': evidence}])
    result = view.read_admet(operation, ['DILI'], [1], directions=['higher'] if operation == 'compare' else None)
    assert result['status'] == 'completed' and '升序' in result['content']
    assert result['content'].index('候选 2') < result['content'].index('候选 1')


@pytest.mark.parametrize('query', ['现在按 DILI 从高到低列出全部候选，也保留原编号。',
                                   '现在所有候选按 DILI 降序排列，只列出数值，保留原编号。'])
def test_numeric_order_can_be_bound_when_read_model_abstains(evidence, query):
    from src.web.result_readback import propose_read
    from src.agent.admet_readback import admet_read_catalog
    from tests.agent.test_result_readback import ReadModel
    catalog = {'admet': admet_read_catalog(evidence, 'owner')}
    result = asyncio.run(propose_read(ReadModel({}), 'native', query, catalog, timeout_seconds=5,
                                      max_tokens=400, input_budget=None))
    assert result and result['field'] == 'compare' and result['directions'] == ['higher']


@pytest.mark.parametrize('query,status,expected', [
    ('读一下 OCC 的 DILI。', 'completed', '0.40008'),
    ('读一下第 2 个分子 OCC 的 DILI。', 'partial', '编号不一致'),
    ('读一下 COC 的 DILI。', 'not_calculated', '没有所指定的结构'),
])
def test_named_admet_read_binds_structure_independently_of_the_proposed_row(evidence, query, status, expected):
    from src.web.web_business import WebTurnProjection
    turn = WebTurnProjection(query, 'owner', [{'candidate_evidence': evidence}])
    reply = turn.read_admet('value', ['DILI'], [2])
    assert reply['status'] == status and expected in reply['content'], reply
    assert '0.40007' not in reply['content']


def test_recognizing_one_endpoint_does_not_discard_other_semantically_selected_columns(evidence):
    from src.web.web_business import WebTurnProjection
    for row, value in zip(evidence['candidates'], (.61, .32)):
        row['admet']['endpoints']['BBB_Martins'] = dict(value=value, unit='-', task_type='classification')
    turn = WebTurnProjection('想比较进入中枢的倾向和肝损伤风险。', 'owner', [{'candidate_evidence': evidence}])
    answer = turn.admet_read_result(dict(field='compare', endpoints=['BBB_Martins', 'DILI'], positions=[2, 1],
                                         endpoint_refs={'BBB_Martins': '进入中枢的倾向'}))
    assert answer['status'] == 'completed' and 'BBB_Martins' in answer['content'] and 'DILI' in answer['content']
    assert turn.entry['candidate_evidence']['read_focus']['endpoints'] == ['BBB_Martins', 'DILI']
    assert answer['content'].index('候选 2') < answer['content'].index('候选 1')


def test_unbound_extra_criteria_cannot_be_delivered_or_silently_removed(evidence):
    from src.web.web_business import WebTurnProjection
    turn = WebTurnProjection('只看这两项的 DILI。', 'owner', [{'candidate_evidence': evidence}])
    answer = turn.read_admet('compare', ['DILI', 'Solubility_AqSolDB'], [1, 2])
    assert answer['status'] == 'partial' and '核对' in answer['content'] and '-1.234' not in answer['content']
    assert '0.40007' in answer['content']


def test_an_explicitly_excluded_column_is_not_reintroduced_by_the_model(evidence):
    from src.web.web_business import WebTurnProjection
    turn = WebTurnProjection('比较水溶性，不要比较肝损伤风险。', 'owner', [{'candidate_evidence': evidence}])
    answer = turn.read_admet('compare', ['Solubility_AqSolDB', 'DILI'], [1, 2])
    assert answer['status'] == 'completed'
    assert 'Solubility_AqSolDB' in answer['content'] and 'DILI' not in answer['content']


def test_admet_sufficiency_answers_the_empirical_question_with_its_observed_basis(evidence):
    from src.agent.admet_readback import valid_admet_read
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    query = '只凭这批水溶性预测，能否判断口服给药后谁更有效？'
    read = dict(source='admet', field='assess_outcome', endpoints=['Solubility_AqSolDB'], positions=[1, 2],
                judgment='口服给药后谁更有效', scope='existing', remaining='')
    assert valid_admet_read(read)
    turn = WebTurnProjection(query, 'owner', [{'candidate_evidence': evidence}])
    answer = read_result(turn, read, enable_tools=False)
    assert answer['status'] == 'completed'
    assert all(s in answer['content'] for s in ('不能', '口服给药后谁更有效', '实测', '-1.234', 'CCO', 'CCN'))
    assert '最高为' not in answer['content']
    assert read_result(turn, {**read, 'judgment': '与用户无关的结论'}, enable_tools=False)['status'] == 'partial'
    unrelated = {**read, 'endpoints': ['Solubility_AqSolDB', 'HIA_Hou'],
                 'endpoint_refs': {'HIA_Hou': '口服给药'}}
    answer = read_result(turn, unrelated, enable_tools=False)
    assert answer['status'] == 'completed' and '不能' in answer['content'] and 'HIA_Hou' not in answer['content']


def test_priority_uses_endpoint_order_and_exposes_the_basis_for_a_provisional_ranking(evidence):
    from src.agent.admet_readback import valid_admet_read
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    for row, value in zip(evidence['candidates'], (.61, .32)):
        row['admet']['endpoints']['BBB_Martins'] = dict(value=value, unit='-', task_type='classification')
    turn = WebTurnProjection('按过脑倾向由高到低，再按肝损伤风险从低到高，能否定一个验证顺序？',
                             'owner', [{'candidate_evidence': evidence}])
    read = dict(source='admet', field='assess_priority', endpoints=['BBB_Martins', 'DILI'], positions=[2, 1],
                directions=['higher', 'lower'], endpoint_refs={'BBB_Martins': '过脑倾向'}, scope='existing', remaining='')
    assert valid_admet_read(read)
    answer = read_result(turn, read, enable_tools=False)
    assert answer['status'] == 'completed'
    assert '候选 1 CCO → 候选 2 CCN' in answer['content']
    assert answer['content'].index('BBB_Martins') < answer['content'].index('DILI')
    assert all(s in answer['content'] for s in ('初筛', '实测', '0.40008', '0.32'))
    del evidence['candidates'][1]['admet']['endpoints']['BBB_Martins']
    turn = WebTurnProjection(turn.query, 'owner', [{'candidate_evidence': evidence}])
    answer = read_result(turn, read, enable_tools=False)
    assert answer['status'] == 'partial' and '未返回' in answer['content'] and ' → ' not in answer['content']


def test_admet_priority_without_directions_identifies_the_missing_criterion(evidence):
    from src.web.web_business import WebTurnProjection
    turn = WebTurnProjection('这些已有性质能否定先后？', 'owner', [{'candidate_evidence': evidence}])
    answer = turn.admet_read_result(dict(field='assess_priority_basis', endpoints=['DILI'], positions=[1, 2]))
    assert answer['status'] == 'completed'
    assert all(s in answer['content'] for s in ('DILI', '方向', '实测')) and ' → ' not in answer['content']


@pytest.mark.parametrize('question', ['DILI 的预测值是多少？阈值是多少？', '照当时的 DILI 判定线，它算踩线了吗？'])
def test_home_uses_pi_for_recorded_endpoint_threshold(question, evidence, tmp_path):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    row = evidence['candidates'][1]
    row['admet'] = {'dili_risk': {'value': .61, 'threshold': .61, 'hit': True}}
    evidence['candidates'] = [row]
    read = dict(source='admet', field='threshold', endpoints=['DILI'], positions=[], scope='existing', remaining='')
    model = ReadModel(read)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'threshold.sqlite'), model)
    answer, frames = run_web_turn(handler, question, [{'candidate_evidence': evidence}], 'owner')
    assert answer['status'] == 'completed' and 'CCN' in answer['content']
    assert '0.61' in answer['content'] and '命中' in answer['content'] and '未命中' not in answer['content']
    assert len(model.calls) == 1 and not any(frame.get('tool_result_sequence') for frame in frames)


def test_threshold_followup_reuses_endpoint_with_each_rows_own_cutoff(evidence, tmp_path):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    for row, cutoff in zip(evidence['candidates'], (.4, .400070001)):
        detail = row['admet']['endpoints']['DILI']
        detail.update(threshold=cutoff, hit=detail['value'] >= cutoff)
    read = dict(source='admet', field='threshold', endpoints=['DILI'], positions=[2], scope='existing', remaining='')
    model = ReadModel(read, {**read, 'endpoints': [], 'positions': [1]})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'repeat.sqlite'), model)
    history = [{'candidate_evidence': evidence}]
    second, first_frames = run_web_turn(handler, '第二个的 DILI 有没有踩线？', history, 'owner')
    assert second['status'] == 'completed' and all(term in second['content'] for term in ('CCN', '0.400070001', '未命中'))
    assert history[-1]['candidate_evidence']['read_focus'] == {'positions': [2], 'endpoints': ['DILI'], 'field': 'threshold'}
    first, next_frames = run_web_turn(handler, '那第一项呢？', history, 'owner')
    assert first['status'] == 'completed' and all(term in first['content'] for term in ('CCO', '0.40008', '命中'))
    assert all(term not in first['content'] for term in ('CCN', '未命中', '0.400070001'))
    assert len(model.calls) == 2 and not any(frame.get('tool_result_sequence') for frame in first_frames + next_frames)


@pytest.mark.parametrize('cutoff,hit', [(None, True), (.6, False), (True, True), (.6, 1), (1.1, False)])
def test_threshold_read_rejects_incomplete_or_inconsistent_record(evidence, cutoff, hit):
    from src.agent.admet_readback import read_admet_evidence
    row = evidence['candidates'][0]
    row['admet']['endpoints']['DILI'].update(value=.7, threshold=cutoff, hit=hit)
    row['admet']['dili_risk'] = dict(value=.8, threshold=.5, hit=True)
    answer = read_admet_evidence(evidence, 'owner', operation='threshold', endpoints=['DILI'], positions=[1])
    assert answer['status'] == 'partial'
    assert '0.7' in answer['content'] and '无法判断' in answer['content']
    assert '0.5' not in answer['content'] and '0.8' not in answer['content']


def test_home_cannot_apply_threshold_read_to_another_sessions_report(evidence, tmp_path):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    read = dict(source='admet', field='threshold', endpoints=['DILI'], positions=[], scope='existing', remaining='')
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'foreign.sqlite'), ReadModel(read))
    answer, frames = run_web_turn(handler, 'DILI 的预测值是多少？阈值是多少？',
                                  [{'candidate_evidence': evidence}], 'other')
    assert answer['status'] != 'completed' and '核对' in answer['content']
    assert all(word not in answer['content'] for word in ('0.40008', 'threshold', 'CCO'))
    assert not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('score,expected', [('0.81', 'partial'), ('0.40007', 'completed')])
def test_home_checks_quoted_score_for_selected_candidate(evidence, tmp_path, score, expected):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    read = dict(source='admet', field='explain', positions=[2], endpoints=['DILI'],
                scope='existing', remaining='', number_refs=[dict(literal=score, position=2, endpoint='DILI')])
    model = ReadModel(read)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'quoted.sqlite'), model)
    result, frames = run_web_turn(handler, f'第二项 DILI 我记成 {score}，可以理解为有 81.0% 的人会出问题吗？',
                                  [{'candidate_evidence': evidence}], 'owner')
    assert result['status'] == expected
    assert all(s in result['content'] for s in ('CCN', '0.40007', '校准'))
    assert ('不一致' in result['content']) == (score == '0.81')
    assert 'CCO' not in result['content'] and '81.0%' not in result['content']
    assert len(model.calls) == 1 and not any(frame.get('tool_result_sequence') for frame in frames)


def test_home_reads_prior_dili_probability_question_with_pi(evidence, tmp_path):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    row = evidence['candidates'][1]
    row['admet']['endpoints']['DILI'].update(value=.85481, threshold=.5, hit=True)
    evidence['candidates'] = [row]
    read = dict(source='admet', field='threshold', positions=[1], endpoints=['DILI'], include_explanation=True,
                scope='existing', remaining='', number_refs=[dict(literal='0.8548', position=1, endpoint='DILI')])
    model = ReadModel(read)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'dili.sqlite'), model)
    question = '刚才 DILI 的预测值 0.8548 是否意味着服用后有 85.48% 的概率发生药物性肝损伤？'
    result, frames = run_web_turn(handler, question, [{'candidate_evidence': evidence}], 'owner')
    assert result['status'] == 'completed' and all(s in result['content'] for s in ('0.85481', '舍入', '0.5', '校准'))
    assert len(model.calls) == 1 and not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('refs', [
    [],
    [dict(literal='0.81', role='context'), dict(literal='0.8', position=2, endpoint='DILI')],
    [dict(literal='0.81', role='context'), dict(literal='81.5', position=2, endpoint='DILI')],
    [dict(literal='0.81', role='context'), dict(literal='2', position=2, endpoint='DILI')],
    [dict(literal='0.81', position=1, endpoint='DILI')],
    [dict(literal='0.81', position=2, endpoint='hERG')],
])
def test_score_reference_must_bind_to_whole_user_token_and_requested_cell(evidence, refs):
    from src.web.web_business import WebTurnProjection
    query = '第2项 DILI 我记成 0.81，可以说是人体发生率 81.5% 吗？'
    turn = WebTurnProjection(query, 'owner', [{'candidate_evidence': evidence}])
    answer = turn.admet_read_result(dict(field='explain', endpoints=['DILI'], positions=[2], number_refs=refs))
    assert answer['status'] == 'partial' and answer.get('awaiting_admet_clarification')


def test_distinguishes_hypothetical_cutoff_from_quoted_score(evidence):
    from src.web.web_business import WebTurnProjection
    query = '假设界线是 0.81，第二项 DILI 记作 4.0007e-1，这一项的模型数值是多少？'
    turn = WebTurnProjection(query, 'owner', [{'candidate_evidence': evidence}])
    answer = turn.admet_read_result(dict(field='value', endpoints=['DILI'], positions=[2], number_refs=[
        dict(literal='0.81', role='context'), dict(literal='4.0007e-1', endpoint='DILI', position=2)]))
    assert answer['status'] == 'completed' and '0.40007' in answer['content'] and '0.81' not in answer['content']


def test_swapped_quotes_are_checked_per_cell_in_display_order(evidence):
    from src.web.web_business import WebTurnProjection
    turn = WebTurnProjection('第二项 DILI 抄成 0.40008，第一项抄成 0.40007，请核对。',
                             'owner', [{'candidate_evidence': evidence}])
    answer = turn.admet_read_result(dict(field='value', endpoints=['DILI'], positions=[2, 1], number_refs=[
        dict(literal='0.40008', position=2, endpoint='DILI'), dict(literal='0.40007', position=1, endpoint='DILI')]))
    assert answer['status'] == 'partial' and answer['content'].count('不一致') == 2
    text = answer['content']
    assert text.index('CCN') < text.index('0.40007') < text.index('CCO') < text.index('0.40008')


def test_requested_order_is_partial_until_the_direction_is_bound(evidence):
    from src.web.web_business import WebTurnProjection
    turn = WebTurnProjection('请按 DILI 从低到高，给出验证的先后顺序。', 'owner', [{'candidate_evidence': evidence}])
    read = dict(field='assess_priority', endpoints=['DILI'], positions=[1, 2])
    for extra in ({}, {'directions': ['unspecified']}):
        answer = turn.admet_read_result({**read, **extra})
        assert answer['status'] == 'partial' and '0.40007' in answer['content'] and ' → ' not in answer['content']
    answer = turn.admet_read_result({**read, 'directions': ['lower']})
    assert answer['status'] == 'completed' and '候选 2 CCN → 候选 1 CCO' in answer['content']


@pytest.mark.parametrize('endpoint,question,limit', [
    ('BBB_Martins', '解释第二项的 BBB_Martins。这能告诉我实际通过屏障的比例吗？', '实测通透率'),
    ('Bioavailability_Ma', '第二项的 Bioavailability_Ma 能换成服药后吸收了百分之多少吗？', '百分比'),
])
def test_home_explains_classification_from_the_chosen_row(evidence, tmp_path, endpoint, question, limit):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel

    for row, value in zip(evidence['candidates'], (.811, .327)):
        row['admet']['endpoints'][endpoint] = dict(value=value, unit='-', task_type='classification',
                                                   source='admet_ai_model')
    read = dict(source='admet', field='explain', endpoints=[endpoint], scope='existing', remaining='')
    model = ReadModel(dict(read, positions=[2]), dict(read, positions=[1]))
    store = SQLiteAgentStateStore(tmp_path / 'classification.sqlite')
    handler = make_web_handler([], store, model)
    history = [{'candidate_evidence': evidence}]
    for query, smiles, value, excluded in [(question, 'CCN', '0.327', '0.811'),
            (f'换看第一个的 {endpoint}，这个分数该怎么理解？', 'CCO', '0.811', '0.327')]:
        answer, _ = run_web_turn(handler, query, history, 'owner')
        assert answer['status'] == 'completed' and all(term in answer['content'] for term in
            (smiles, value, '分类', limit)), answer
        assert excluded not in answer['content']
        assert not store.get_tool_executions(handler.web_turns[-1].trace_id)
    assert len(model.calls) == 2


def test_choosing_a_row_resumes_the_pending_score_explanation(evidence, tmp_path):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel

    for row, value in zip(evidence['candidates'], (.811, .327)):
        row['admet']['endpoints']['Bioavailability_Ma'] = dict(value=value, unit='-', task_type='classification')
    read = dict(source='admet', field='explain', endpoints=['Bioavailability_Ma'], positions=[2],
                scope='existing', remaining='')
    model = ReadModel(read, {**read, 'endpoints': []})
    store = SQLiteAgentStateStore(tmp_path / 'pending.sqlite')
    handler = make_web_handler([], store, model)
    history = [{'candidate_evidence': evidence}]
    first, _ = run_web_turn(handler, 'Bioavailability_Ma 的预测值具体是什么意思？能直接当作口服生物利用度百分比吗？',
                            history, 'owner')
    assert first['status'] == 'partial' and '哪个候选' in first['content'] and '0.327' not in first['content']
    second, _ = run_web_turn(handler, '第二个', history, 'owner')
    assert second['status'] == 'completed' and all(word in second['content'] for word in ('CCN', '0.327', '百分比'))
    table = json.loads(model.calls[1][-1]['content'])['catalog']['admet']
    assert table['previous_operation']['field'] == 'explain' and table['focus']['endpoints'] == ['Bioavailability_Ma']
    assert all(not store.get_tool_executions(turn.trace_id) for turn in handler.web_turns)


@pytest.mark.parametrize('detail', [None, {'value': .327, 'unit': '%', 'task_type': 'classification'},
                                    {'value': .327, 'unit': '-', 'task_type': 'regression'},
                                    {'value': 1.327, 'unit': '-', 'task_type': 'classification'}])
def test_classification_explanation_never_borrows_another_rows_score(evidence, detail):
    from src.agent.admet_readback import read_admet_evidence
    endpoint = 'Bioavailability_Ma'
    first, second = evidence['candidates']
    first['admet']['endpoints'][endpoint] = dict(value=.811, unit='-', task_type='classification')
    if detail:
        second['admet']['endpoints'][endpoint] = detail
    view = read_admet_evidence(evidence, 'owner', operation='explain', endpoints=[endpoint], positions=[2])
    assert view['status'] == 'partial' and 'CCN' in view['content']
    assert all(term not in view['content'] for term in ('0.811', '0.327', '1.327', '百分比需要'))


def test_bbb_short_name_uses_the_returned_model_column_and_keeps_the_preference(evidence):
    from src.web.web_business import WebTurnProjection
    for row, value in zip(evidence['candidates'], (.61, .32)):
        row['admet']['endpoints']['BBB_Martins'] = dict(value=value, unit='-', task_type='classification')
    turn = WebTurnProjection('先按入脑倾向由高到低，再按 DILI 由低到高排序。', 'owner', [{'candidate_evidence': evidence}])
    answer = turn.admet_read_result(dict(field='assess_priority', positions=[1, 2], endpoints=['BBB', 'DILI'],
        directions=['higher', 'lower'], endpoint_refs={'BBB': '入脑倾向'}))
    assert answer['status'] == 'completed' and 'BBB_Martins' in answer['content']
    assert '0.61' in answer['content'] and '候选 1 CCO → 候选 2 CCN' in answer['content']


def test_home_delivers_a_judgment_from_owned_rows_without_new_predictions(evidence, tmp_path):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    model = ReadModel(dict(source='admet', field='assess_outcome', endpoints=['Solubility_AqSolDB'],
                           positions=[2, 1], judgment='实际暴露更高', scope='existing', remaining=''))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'assess.sqlite'), model)
    question = '按第二项、第一项看水溶性数据，能直接判断哪项实际暴露更高吗？'
    answer, frames = run_web_turn(handler, question, [{'candidate_evidence': evidence}], 'owner')
    assert answer['status'] == 'completed' and all(s in answer['content'] for s in ('不能', '实测', '实际暴露更高'))
    assert answer['content'].index('CCN') < answer['content'].index('CCO')
    assert len(model.calls) == 1 and not any(frame.get('tool_result_sequence') for frame in frames)


def test_signed_difference_operands_are_independent_of_display_order(evidence):
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    turn = WebTurnProjection('先列 CCN，再列 CCO。把前者作为起点，后者为终点；DILI 从起点到终点变化多少？',
                             'owner', [{'candidate_evidence': evidence}])
    read = dict(source='admet', field='subtract', endpoints=['DILI'], positions=[2, 1], scope='existing',
                remaining='', minuend=1, subtrahend=2)
    answer = read_result(turn, read, enable_tools=False)
    assert answer['status'] == 'completed'
    assert answer['content'].index('CCN') < answer['content'].index('CCO')
    assert '第 1 项 − 第 2 项） = 0.00001' in answer['content']
    focus = turn.entry['candidate_evidence']['read_focus']
    assert focus['positions'] == [2, 1] and (focus['minuend'], focus['subtrahend']) == (1, 2)


@pytest.mark.parametrize('field,roles,query,numeric', [
    ('subtract', {'minuend': 1, 'subtrahend': 2}, 'CCN 为起点、CCO 为终点，DILI 的终点减起点是多少？', '第 1 项 − 第 2 项） = 0.00001'),
    ('subtract', {'minuend': 2, 'subtrahend': 1}, '反过来，告诉我 DILI 的有符号变化。', '第 2 项 − 第 1 项） = -0.00001'),
    ('absolute_difference', {}, '这两者的 DILI 相差多少？', '绝对差 = 0.00001')])
def test_unique_pair_read_with_no_display_order_uses_original_table_order(evidence, field, roles, query, numeric):
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    turn = WebTurnProjection(query, 'owner', [{'candidate_evidence': evidence}])
    read = dict(source='admet', field=field, endpoints=['DILI'], positions=[], scope='existing', remaining='', **roles)
    answer = read_result(turn, read, enable_tools=False)
    assert answer['status'] == 'completed', answer
    assert numeric in answer['content']
    assert answer['content'].index('CCO') < answer['content'].index('CCN')
    assert turn.entry['candidate_evidence']['read_focus']['positions'] == [1, 2]


def test_unordered_pair_cannot_discard_an_explicit_conflicting_subject(evidence):
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    third = deepcopy(evidence['candidates'][0])
    third['canonical_smiles'] = 'CO'
    evidence['candidates'].append(third)
    read = dict(source='admet', field='subtract', endpoints=['DILI'], positions=[], scope='existing', remaining='',
                minuend=1, subtrahend=2)
    turn = WebTurnProjection('以 CO 为起点、CCN 为终点，DILI 有符号差是多少？', 'owner', [{'candidate_evidence': evidence}])
    assert read_result(turn, read, enable_tools=False)['status'] == 'partial'
    unspecified = WebTurnProjection('它们的 DILI 差多少？', 'owner', [{'candidate_evidence': evidence}])
    read = {key: value for key, value in read.items() if key not in ('minuend', 'subtrahend')}
    assert read_result(unspecified, {**read, 'field': 'absolute_difference'}, enable_tools=False)['status'] == 'partial'


def test_signed_difference_does_not_infer_direction_from_display_order(evidence):
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    turn = WebTurnProjection('对这两项算一下改变量。', 'owner', [{'candidate_evidence': evidence}])
    read = dict(source='admet', field='subtract', endpoints=['DILI'], positions=[2, 1], scope='existing', remaining='')
    for roles in ({}, {'minuend': 1, 'subtrahend': 1}, {'minuend': 1, 'subtrahend': 3},
                  {'minuend': True, 'subtrahend': 2}):
        answer = read_result(turn, {**read, **roles}, enable_tools=False)
        assert answer['status'] == 'partial'
        assert '0.400' not in answer['content']


def test_catalog_separates_referents_from_previous_arithmetic_when_ranking_is_requested(evidence):
    from src.web.result_readback import available_reads
    from src.web.web_business import WebTurnProjection
    evidence['read_focus'] = dict(positions=[2, 1], endpoints=['DILI'], field='subtract', minuend=1, subtrahend=2)
    turn = WebTurnProjection('按第二个、第一个的顺序比较，只问哪个分数更高。', 'owner', [{'candidate_evidence': evidence}])
    catalog = available_reads(turn)['admet']
    assert catalog['focus'] == {'positions': [2, 1], 'endpoints': ['DILI']}
    assert catalog['previous_operation'] == {'field': 'subtract', 'minuend': 1, 'subtrahend': 2}


@pytest.mark.parametrize('query,proposed_order,expected_order,expected_delta', [
    ('先列第2项，再列第1项。求第2项减第1项的 DILI。', [1, 2], ['CCN', 'CCO'], '-0.00001'),
    ('先列出 CCO、CCN 的 DILI，再用第2项减第1项。', [1, 2], ['CCO', 'CCN'], '-0.00001'),
    ('List CCN and CCO; calculate DILI for row 1 minus row 2.', [2, 1], ['CCN', 'CCO'], '0.00001'),
    ('按第2项、第1项展示 DILI，再给出第1项 − 第2项。', [2, 1], ['CCN', 'CCO'], '0.00001')])
def test_literal_row_expression_binds_operands_separately_from_display(evidence, query, proposed_order,
                                                                       expected_order, expected_delta):
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    proposed_roles = [1, 2] if expected_delta.startswith('-') else [2, 1]
    read = dict(source='admet', field='subtract', endpoints=['DILI'], positions=proposed_order, scope='existing',
                remaining='', minuend=proposed_roles[0], subtrahend=proposed_roles[1])
    answer = read_result(WebTurnProjection(query, 'owner', [{'candidate_evidence': evidence}]), read, enable_tools=False)
    assert answer['status'] == 'completed'
    assert answer['content'].index(expected_order[0]) < answer['content'].index(expected_order[1])
    assert f'= {expected_delta}。' in answer['content']


def test_unresolved_read_reports_additional_operation_and_carries_current_table(evidence, tmp_path):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    read = dict(source='admet', field='subtract', endpoints=['DILI'], positions=[2, 1], scope='existing', remaining='')
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'mixed-delta.sqlite'), ReadModel(read))
    history = [{'candidate_evidence': evidence}]
    question = '这两项 DILI 的有符号差？接着计算 CO 的分子量。'
    result, frames = run_web_turn(handler, question, history, 'owner')
    assert result['status'] == 'partial' and '尚未执行' in result['content'] and '减' in result['content']
    assert not any(frame.get('tool_result_sequence') for frame in frames)
    assert history[-1]['candidate_evidence']['trace_id'] == evidence['trace_id']


def test_conflicting_endpoint_directions_require_separate_comparisons(evidence):
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    query = 'DILI 用第2项减第1项，水溶性用第1项减第2项。'
    read = dict(source='admet', field='subtract', endpoints=['DILI', 'Solubility_AqSolDB'], positions=[2, 1],
                scope='existing', remaining='', minuend=2, subtrahend=1)
    answer = read_result(WebTurnProjection(query, 'owner', [{'candidate_evidence': evidence}]), read, enable_tools=False)
    assert answer['status'] == 'partial' and '方向' in answer['content']
    assert '记录值差' not in answer['content']


def test_read_request_can_deliver_a_gap_a_winner_and_what_the_estimates_mean(evidence):
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    evidence['candidates'][1]['admet']['endpoints']['Solubility_AqSolDB']['value'] = -2.500
    turn = WebTurnProjection('两者水溶性预测相差多远，哪一个更高，凭这个结果能知道成因吗？',
                             'owner', [{'candidate_evidence': evidence}])
    read = dict(source='admet', field='absolute_difference', endpoints=['Solubility_AqSolDB'],
                positions=[1, 2], include_explanation=True, scope='existing', remaining='')
    answer = read_result(turn, read, enable_tools=False)
    assert answer['status'] == 'completed'
    assert all(term in answer['content'] for term in ('1.266 log(mol/L)', '最高为 CCO', '回归值', '单凭', '成因'))
    plain = read_result(turn, {**read, 'include_explanation': False}, enable_tools=False)
    assert '单凭' not in plain['content'] and '回归值' not in plain['content']


def test_unrecognized_admet_read_preserves_table_for_corrected_question(evidence, tmp_path):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    read = dict(source='admet', endpoints=['DILI'], positions=[2, 1], scope='existing', remaining='')
    model = ReadModel({**read, 'field': 'unknown_read'}, {**read, 'field': 'compare'})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'repair.sqlite'), model)
    history = [{'candidate_evidence': evidence}]
    for question, status in [('按第二个、第一个看 DILI，哪个更高？', 'partial'), ('那就比较第二个和第一个的 DILI。', 'completed')]:
        result, frames = run_web_turn(handler, question, history, 'owner')
        assert result['status'] == status
        assert not any(frame.get('tool_result_sequence') for frame in frames)
        assert history[-1]['candidate_evidence']['trace_id'] == evidence['trace_id']
    assert '最高为 CCO' in result['content'] and len(model.calls) == 2


@pytest.mark.parametrize('operation,positions,expected', [
    ('subtract', [2, 1], '-0.00001'), ('subtract', [1, 2], '0.00001'),
    ('absolute_difference', [2, 1], '0.00001')])
def test_admet_difference_uses_order_and_recorded_scores(evidence, operation, positions, expected):
    from src.agent.admet_readback import read_admet_evidence
    roles = {'minuend': positions[0], 'subtrahend': positions[1]} if operation == 'subtract' else {}
    view = read_admet_evidence(evidence, 'owner', operation=operation, positions=positions, endpoints=['DILI'], **roles)
    assert view['status'] == 'completed'
    line = next(line for line in view['content'].splitlines() if '差' in line)
    assert f'= {expected}。' in line
    assert ('第 2 项 − 第 1 项' in line) == (operation == 'subtract' and positions == [2, 1])
    assert '最高为 CCO' in view['content']


def test_readback_delivers_each_requested_endpoint_difference_and_keeps_its_unit(evidence, tmp_path):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    evidence['candidates'][1]['admet']['endpoints']['Solubility_AqSolDB']['value'] = -2.7891234567
    model = ReadModel(dict(source='admet', field='subtract', endpoints=['DILI', 'Solubility_AqSolDB'],
                           positions=[2, 1], minuend=2, subtrahend=1, scope='existing', remaining=''))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'delta.sqlite'), model)
    history = [{'candidate_evidence': evidence}]
    result, frames = run_web_turn(handler, '对 DILI 和水溶解度，分别给出第二个减第一个的差，以及谁更高。', history, 'owner')
    assert result['status'] == 'completed', result
    for expected in ('-0.00001', '-1.5551235 log(mol/L)', '最高为 CCO'):
        assert expected in result['content']
    assert len(model.calls) == 1 and not any(frame.get('tool_result_sequence') for frame in frames)
    assert history[-1]['candidate_evidence']['read_focus']['field'] == 'subtract'


def test_difference_requires_two_known_compatible_operands(evidence):
    from src.agent.admet_readback import read_admet_evidence
    for positions in ([], [1], [1, 1], [1, 3]):
        assert read_admet_evidence(evidence, 'owner', operation='subtract', positions=positions,
                                   endpoints=['DILI'])['status'] == 'needs_clarification'
    evidence['candidates'][0]['admet'].pop('model_version')
    result = read_admet_evidence(evidence, 'owner', operation='subtract', positions=[1, 2], endpoints=['DILI'],
                                 minuend=1, subtrahend=2)
    assert result['status'] == 'partial' and '模型版本' in result['content'] and '0.00001' not in result['content']


def test_legacy_summary_without_numeric_endpoint_cannot_supply_a_difference(evidence):
    from src.agent.admet_readback import read_admet_evidence
    prior = evidence['candidates'][0]['admet']
    del prior['endpoints']['DILI']
    prior['dili_risk'] = {'value': 0.40, 'threshold': .5, 'hit': False}
    result = read_admet_evidence(evidence, 'owner', operation='absolute_difference', positions=[1, 2],
                                 endpoints=['DILI', 'Solubility_AqSolDB'])
    assert result['status'] == 'partial'
    assert 'DILI 未返回' in result['content'] and 'DILI 记录值的绝对差' not in result['content']
    assert 'Solubility_AqSolDB 记录值的绝对差 = 0 log(mol/L)' in result['content']


def test_differences_of_close_values_use_recorded_precision_and_never_render_negative_zero(evidence):
    from src.agent.admet_readback import read_admet_evidence
    values = [row['admet']['endpoints']['Solubility_AqSolDB'] for row in evidence['candidates']]
    values[0]['value'], values[1]['value'] = -1.234567891, -1.234567892
    def difference():
        return read_admet_evidence(evidence, 'owner', operation='subtract', positions=[2, 1],
                                   endpoints=['Solubility_AqSolDB'], minuend=2, subtrahend=1)['content']
    assert '-1e-9 log(mol/l)' in difference().lower()
    values[0]['value'], values[1]['value'] = 0.0, -0.0
    assert '= 0 log(mol/L)' in difference()


def test_numeric_difference_without_winner_still_answers_the_requested_operation(evidence):
    from src.web.web_business import WebTurnProjection
    turn = WebTurnProjection('只给数值：第2个减第1个 DILI 是多少，不用比较谁高。',
                             'owner', [{'candidate_evidence': evidence}])
    result = turn.read_admet('subtract', ['DILI'], [2, 1], minuend=2, subtrahend=1)
    assert result['status'] == 'completed'
    assert '= -0.00001。' in result['content']
    assert '最高' not in result['content'] and '最低' not in result['content']


def test_disputed_quoted_operand_cannot_support_a_difference_or_ranking(evidence):
    from src.agent.admet_readback import read_admet_evidence
    result = read_admet_evidence(evidence, 'owner', operation='subtract', positions=[2, 1],
                                 endpoints=['DILI'], minuend=2, subtrahend=1, quoted_values={(2, 'DILI'): 0.8})
    assert result['status'] == 'partial' and '引用数值' in result['content']
    assert '记录值差' not in result['content'] and '最高' not in result['content']


def test_restored_admet_pair_subtraction_uses_operand_order_and_no_tools(actual_app, evidence):
    async def run():
        async def respond(payload):
            proposal = dict(source='admet', field='subtract', endpoints=['DILI'], positions=[1, 2],
                            minuend=2, subtrahend=1, scope='existing', remaining='')
            return chat_decision(json.dumps(proposal))

        async with actual_app(mode='pi', ordinary_policy='medchat-web-v1', respond=respond) as bundle:
            cookie = await cookie_for(bundle.app)
            owner = bundle.app.app.state.agent_session_store.resolve_and_touch(cookie)
            evidence['session_id'] = owner
            pointer = bundle.app.agent_state_store.save_research_readback(owner, {'candidate_evidence': evidence})
            restore = {'type': 'restore_research_context', 'pointer': pointer}
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as foreign:
                await foreign.ready()
                await foreign.send(restore)
                assert (await foreign.receive())['available'] is False
            async with ActualSocket(bundle.app, cookie) as socket:
                await socket.ready()
                await socket.send(restore)
                assert (await socket.receive())['available'] is True
                frames = await socket.turn({'message': '按第一项、第二项列出 DILI 分数，计算从前者到后者的改变量。谁高？',
                                            'enable_tools': True, 'enable_rag': False})
                assert frames[-1]['status'] == 'completed'
                assert all(term in frames[-1]['content'] for term in ('第 2 项 − 第 1 项', '-0.00001', '最高为 CCO'))
                assert frames[-1]['content'].index('CCO') < frames[-1]['content'].index('CCN')
                assert not any(frame.get('tool_result_sequence') or frame.get('event', {}).get('event') == 'tool_started'
                               for frame in frames)
                assert len(bundle.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize('refs,budget,complete', [
    ({'BBB_Martins': '穿过脑部屏障的倾向'}, 2, True),
    ({'BBB_Martins': '问题中没有的依据'}, 2, False),
    ({'Solubility_AqSolDB': '穿过脑部屏障的倾向'}, 2, False),
    ({'BBB_Martins': '穿过脑部屏障的倾向'}, 1, False),
])
def test_home_repairs_only_missing_admet_endpoint_references(actual_app, evidence, refs, budget, complete):
    for row, value in zip(evidence['candidates'], (.61, .32)):
        endpoints = row['admet']['endpoints']
        endpoints['BBB_Martins'] = {**endpoints['DILI'], 'value': value}
        endpoints.update({f'additional_{i}': endpoints['DILI'] for i in range(45)})
    question = '用这批预测安排验证顺序。先看穿过脑部屏障的倾向，越高越靠前，再看肝损伤风险，越低越靠前。'
    first = dict(source='admet', field='assess_priority', positions=[1, 2], endpoints=['BBB_Martins', 'DILI'],
                 directions=['higher', 'lower'], scope='existing', remaining='')
    proposals = iter([first, {'endpoint_refs': refs}])

    async def run():
        async def respond(payload):
            return chat_decision(json.dumps(next(proposals), ensure_ascii=False))

        async with actual_app(mode='pi', ordinary_policy='medchat-web-v1', respond=respond) as bundle:
            bundle.app.decision_runtime.max_model_requests = budget
            cookie = await cookie_for(bundle.app)
            owner = bundle.app.app.state.agent_session_store.resolve_and_touch(cookie)
            evidence['session_id'] = owner
            pointer = bundle.app.agent_state_store.save_research_readback(owner, {'candidate_evidence': evidence})
            async with ActualSocket(bundle.app, cookie) as socket:
                await socket.ready()
                await socket.send({'type': 'restore_research_context', 'pointer': pointer})
                assert (await socket.receive())['available']
                frames = await socket.turn({'message': question, 'enable_tools': True, 'enable_rag': False})
            answer = frames[-1]
            assert len(bundle.calls) == budget
            assert not any(frame.get('tool_result_sequence') or frame.get('event', {}).get('event') == 'tool_started'
                           for frame in frames)
            assert all(term in answer['content'] for term in ('DILI', '0.40007', '0.40008'))
            if complete:
                assert answer['status'] == 'completed'
                for term in ('BBB', '0.61', '0.32', '候选 1 CCO → 候选 2 CCN'):
                    assert term in answer['content'], answer['content']
            else:
                assert answer['status'] == 'partial' and ' → ' not in answer['content']

    asyncio.run(run())


def test_read_interpretation_uses_classification_and_regression_with_recorded_units(evidence):
    from src.agent.admet_readback import read_admet_evidence
    result = read_admet_evidence(evidence, 'owner', operation='explain', positions=[2],
                                 endpoints=['DILI', 'Solubility_AqSolDB'])
    assert result['status'] == 'completed'
    content = result['content']
    assert all(term in content for term in ('CCN', '分类', '校准', '概率', '回归', 'log(mol/L)', '实验'))
    assert 'CCO' not in content


def test_missing_out_of_range_and_unverified_row_are_never_filled(evidence):
    from src.agent.admet_readback import admet_read_catalog, read_admet_evidence
    del evidence['candidates'][1]['admet']['endpoints']['DILI']
    result = read_admet_evidence(evidence, 'owner', operation='value', positions=[2],
                                 endpoints=['DILI', 'Half_Life_Obach', 'Solubility_AqSolDB'])
    assert result['status'] == 'partial'
    assert all(term in result['content'] for term in ('未返回', '超出物理范围', '-1.234'))
    assert '0.40008' not in result['content']
    evidence['candidates'][0]['sources'] = []
    catalog = admet_read_catalog(evidence, 'owner')
    assert catalog['rows'] == [{'position': 1, 'smiles': 'CCO'}, {'position': 2, 'smiles': 'CCN'}]
    result = read_admet_evidence(evidence, 'owner', operation='compare', positions=[2, 1], endpoints=['DILI'])
    assert result['status'] == 'partial'
    assert '最高' not in result['content'] and '0.40008' not in result['content']


@pytest.mark.parametrize('owner,positions', [('foreign', [1]), ('owner', [0]), ('owner', [3]), ('owner', [True])])
def test_reads_reject_foreign_and_invalid_positions(evidence, owner, positions):
    from src.agent.admet_readback import read_admet_evidence
    result = read_admet_evidence(evidence, owner, operation='value', positions=positions, endpoints=['DILI'])
    assert result['status'] != 'completed' and '0.400' not in result['content']


def test_no_implicit_singleton_in_batch(evidence):
    from src.agent.admet_readback import read_admet_evidence
    result = read_admet_evidence(evidence, 'owner', operation='value', positions=[], endpoints=['DILI'])
    assert result['status'] == 'needs_clarification'
    assert '0.400' not in result['content']


@pytest.mark.parametrize('question', [
    '上一轮结果中溶解度、肝毒性和 hERG 分别是多少？哪些指标缺失？不要重新预测。',
    '请从现有表里读出水溶解度、DILI 和 hERG，把空缺也列出来。',
])
def test_model_reads_requested_columns_including_missing_ones(evidence, tmp_path, question):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel

    evidence['candidates'] = evidence['candidates'][:1]
    del evidence['candidates'][0]['admet']['endpoints']['DILI']
    read = dict(source='admet', field='value', endpoints=['hERG', 'DILI', 'Solubility_AqSolDB'],
                positions=[], scope='existing', remaining='')
    model = ReadModel(read)
    store = SQLiteAgentStateStore(tmp_path / 'columns.sqlite')
    handler = make_web_handler([], store, model)
    result, _ = run_web_turn(handler, question, [{'candidate_evidence': evidence}], 'owner')
    assert len(model.calls) == 1
    assert result['status'] == 'partial'
    assert all(value in result['content'] for value in ('CCO', '-1.234', 'log(mol/L)', 'DILI', 'hERG', '未返回'))
    assert result['content'].index('-1.234') < result['content'].index('DILI') < result['content'].index('hERG')
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


@pytest.mark.parametrize('reply,columns', [
    ('请读第二个候选的 DILI。', ['DILI']),
    ('第二个', []),
])
def test_home_model_read_clarifies_with_the_original_table_for_a_followup_selection(evidence, tmp_path, reply, columns):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    read = dict(source='admet', field='value', endpoints=['DILI'], positions=[2], scope='existing', remaining='')
    model = ReadModel(read, {**read, 'endpoints': columns})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'short-read.sqlite'), model)
    history = [{'candidate_evidence': evidence}]
    first, _ = run_web_turn(handler, '上一轮结果中溶解度、肝毒性分别是多少？哪些指标缺失？', history, 'owner')
    assert first['status'] == 'partial' and '哪个候选' in first['content']
    second, frames = run_web_turn(handler, reply, history, 'owner')
    assert second['status'] == 'completed' and '0.40007' in second['content']
    assert len(model.calls) == 2 and '0.40008' not in second['content']
    assert ('-1.234' in second['content']) is (not columns)
    assert not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('question', ['刚才 OCC 的 DILI 预测值是多少？', '帮我看一下 OCC 在 DILI 那列的读数。'])
def test_named_home_read_checks_the_record_before_reporting_a_model_score(evidence, tmp_path, question):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel

    evidence['candidates'][0]['admet']['endpoints']['DILI']['value'] = 1.317
    model = ReadModel(dict(source='admet', field='value', endpoints=['DILI'], positions=[2],
                           scope='existing', remaining=''))
    store = SQLiteAgentStateStore(tmp_path / 'named-read.sqlite')
    handler = make_web_handler([], store, model)
    result, _ = run_web_turn(handler, question, [{'candidate_evidence': evidence}], 'owner')
    assert result['status'] != 'completed', result['content']
    assert '1.317' not in result['content'] and '0.40007' not in result['content']
    assert len(model.calls) == 1
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_home_value_read_skips_out_of_range_legacy_classification(evidence):
    from src.web.web_business import WebTurnProjection
    evidence['candidates'] = evidence['candidates'][:1]
    evidence['candidates'][0]['admet']['endpoints']['DILI']['value'] = 1.317
    question = '上一轮结果中溶解度、肝毒性分别是多少？哪些指标缺失？'
    result = WebTurnProjection(question, 'owner', [{'candidate_evidence': evidence}]).read_admet(
        'value', ['Solubility_AqSolDB', 'DILI'], [])
    assert result['status'] == 'partial'
    assert '-1.234' in result['content'] and '1.317' not in result['content']


@pytest.mark.parametrize('question,selector,quote,expected', [
    ('把每一行的 DILI 都读出来', 'all', '每一行', ['0.40008', '0.40007']),
    ('读一下排头那条的 DILI', 'first', '排头那条', ['0.40008']),
    ('读一下中间那条的 DILI', 'middle', '中间那条', []),
    ('告诉我 DILI 的读数', 'last', '列表最后一条', []),
    ('告诉我 DILI 的读数', 'last', 'DILI', []),
])
def test_model_row_selection_binds_to_the_question_and_table(evidence, question, selector, quote, expected):
    from src.web.result_readback import available_reads, read_result
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_readback_binding import propose

    view = WebTurnProjection(question, 'owner', [{'candidate_evidence': evidence}])
    catalog = available_reads(view, separate_action=True)
    read = propose(question, dict(source='admet', field='value', endpoints=['DILI'], positions=[2],
                                  row_ref=dict(selector=selector, quote=quote)), catalog)
    answer = read_result(view, read, enable_tools=False)
    assert answer['status'] == ('completed' if expected else 'partial')
    assert [v for v in ('0.40008', '0.40007') if v in answer['content']] == expected


def test_why_keeps_the_previous_endpoint_and_candidate_only_in_this_batch(evidence):
    from src.web.web_business import WebTurnProjection
    projection = WebTurnProjection('第二个的肝毒性打分读一下', 'owner', [{'candidate_evidence': evidence}])
    view = projection.read_admet('value', ['DILI'], [2])
    assert '0.40007' in view['content'] and '0.40008' not in view['content']
    next_turn = WebTurnProjection('为什么？', 'owner', [projection.entry])
    view = next_turn.read_admet('explain', [], [])
    assert all(term in view['content'] for term in ('CCN', 'DILI', '校准'))
    assert 'ADMET-AI' not in view['content'] and 'v-fixture' not in view['content']
    assert 'CCO' not in view['content']
    assert 'read_focus' not in evidence
    replacement = WebTurnProjection('为什么？', 'owner', [{'candidate_evidence': evidence}])
    assert replacement.read_admet('explain', [], [])['status'] == 'partial'


@pytest.mark.parametrize('query,source_ref,visible', [
    ('第二项的 DILI 分数是什么意思？', None, False),
    ('第二项的 DILI 模型分数是什么意思？', '模型分数', False),
    ('解释第二项的 DILI 分数，并告诉我模型版本。', '告诉我模型版本', True),
    ('解释第二项的 DILI 分数，不要告诉我模型版本。', '告诉我模型版本', False),
])
def test_admet_explanation_displays_provenance_only_on_request(evidence, query, source_ref, visible):
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_readback_binding import propose
    view = WebTurnProjection(query, 'owner', [{'candidate_evidence': evidence}])
    read = dict(source='admet', field='value', positions=[2], endpoints=['DILI'], include_explanation=True)
    if source_ref:
        read['model_source_ref'] = source_ref
    bound = propose(query, read, {'admet': {'endpoints': ['DILI'], 'rows': ['CCO', 'CCN']}})
    assert bound and bound['field'] == 'value'
    answer = read_result(view, bound, enable_tools=False)
    assert answer['status'] == 'completed' and '校准' in answer['content']
    assert ('v-fixture' in answer['content']) is visible
    assert ('ADMET-AI' in answer['content']) is visible
    assert view.entry['candidate_evidence']['candidates'][1]['admet']['model_version'] == 'v-fixture'


def test_acknowledgement_carries_admet_focus_only_for_its_owner(evidence):
    from src.web.web_business import WebTurnProjection
    selected = WebTurnProjection('候选二的 DILI 分数', 'owner', [{'candidate_evidence': evidence}])
    selected.read_admet('value', ['DILI'], [2])
    social = WebTurnProjection.readback_facts([selected.entry], 'owner')
    resumed = WebTurnProjection('那个分数说明什么？', 'owner', [social])
    answer = resumed.read_admet('explain', [], [])
    assert answer['status'] == 'completed' and '0.40007' in answer['content']
    assert 'candidate_evidence' not in WebTurnProjection.readback_facts([selected.entry], 'other')


def test_explicit_ordinal_wins_over_incorrect_model_row_and_honors_full_precision(evidence):
    from src.web.web_business import WebTurnProjection
    evidence['candidates'][1]['admet']['endpoints']['DILI']['value'] = .4000712345678912
    turn = WebTurnProjection('第二个的 DILI 是多少？保留完整精度。', 'owner', [{'candidate_evidence': evidence}])
    answer = turn.read_admet('value', ['DILI'], [1])
    assert '.4000712345678912' in answer['content'] and 'CCO' not in answer['content']


def test_legacy_probability_unit_is_retained_without_claiming_calibration(evidence):
    from src.agent.admet_readback import read_admet_evidence
    evidence['candidates'][0]['admet']['endpoints']['DILI']['unit'] = 'probability'
    answer = read_admet_evidence(evidence, 'owner', operation='explain', endpoints=['DILI'], positions=[1])
    assert answer['status'] == 'completed'
    assert all(term in answer['content'] for term in ('probability', '0.40008', '未提供概率校准'))


def test_supplied_calibration_remains_sample_scoped_with_admet_already_in_session(evidence):
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_supplied_calibration import QUESTION
    history = [{'candidate_evidence': evidence}]
    report = WebTurnProjection(QUESTION, 'owner', history).followup(enable_tools=True)
    assert report['supplied_calibration'] and report['status'] == 'completed'
    assert all(term in report['content'] for term in ('0.04', '0.25', '样本'))
    assert 'DILI' not in report['content']
    history[-1]['assistant'] = report['content']
    turn = WebTurnProjection('那第二个候选的肝毒性分数有临床校准吗？', 'owner', history)
    answer = turn.read_admet('explain', ['DILI'], [2])
    assert '该端点记录未提供概率校准' in answer['content']
    assert not any(term in answer['content'] for term in ('0.04', '0.25', 'Brier'))


def test_explicit_structure_endpoint_and_new_execution_take_precedence_over_wrong_proposal(evidence):
    from src.web.web_business import WebTurnProjection
    history = [{'candidate_evidence': evidence}]
    requested = WebTurnProjection('告诉我 CCN 的 DILI 数值。', 'owner', history)
    answer = requested.read_admet('value', ['Solubility_AqSolDB'], [1])
    assert 'CCN' in answer['content'] and '0.40007' in answer['content']
    assert 'CCO' not in answer['content'] and 'Solubility' not in answer['content']
    for query in ('换成 CCF，重新预测肝毒性。', '不要读旧结果，重新预测 CCN 的 DILI。', '那 CCF 的 DILI 呢？'):
        rejected = WebTurnProjection(query, 'owner', history).read_admet('value', ['DILI'], [1])
        assert rejected['status'] != 'completed' and '0.400' not in rejected['content']


def test_missing_model_version_cannot_authorize_a_cross_candidate_ordering(evidence):
    from src.agent.admet_readback import read_admet_evidence
    for row in evidence['candidates']:
        del row['admet']['model_version']
    result = read_admet_evidence(evidence, 'owner', operation='compare', endpoints=['DILI'], positions=[2, 1])
    assert result['status'] == 'partial' and '最高' not in result['content']


def test_admet_row_comparison_from_existing_batch_avoids_generated_card_resolver(evidence, tmp_path):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    model = ReadModel(dict(source='admet', field='value', endpoints=['Solubility_AqSolDB'], positions=[2, 1],
                           scope='existing', remaining=''))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'compare.sqlite'), model)
    query = '按照第二个、第一个的顺序，把它们的水溶性估计摆在一起，哪个数字大？'
    answer, frames = run_web_turn(handler, query, [{'candidate_evidence': evidence}], 'owner')
    assert answer['status'] == 'completed' and '记录值相同' in answer['content']
    assert len(model.calls) == 1 and not any(frame.get('tool_result_sequence') for frame in frames)


def test_explicit_values_only_format_omits_comparison(evidence):
    from src.web.web_business import WebTurnProjection
    turn = WebTurnProjection('按第二个、第一个的顺序，只列 DILI 数值，不要比较。', 'owner',
                             [{'candidate_evidence': evidence}])
    answer = turn.read_admet('compare', ['DILI'], [2, 1])
    assert all(term in answer['content'] for term in ('0.40007', '0.40008'))
    assert not any(term in answer['content'] for term in ('最高', '最低'))


@pytest.mark.parametrize('direction,labels', [('升序', [2, 1]), ('降序', [1, 2])])
def test_values_only_keeps_explicit_endpoint_sort(evidence, direction, labels):
    from src.web.web_business import WebTurnProjection
    turn = WebTurnProjection(f'所有候选按 DILI {direction}排列，只列出数值。', 'owner',
                             [{'candidate_evidence': evidence}])
    answer = turn.read_admet('compare', ['DILI'], [1, 2], directions=['lower' if direction == '升序' else 'higher'])
    assert answer['status'] == 'completed'
    assert answer['content'].index(f'候选 {labels[0]}') < answer['content'].index(f'候选 {labels[1]}')
    assert direction in answer['content'] and not any(term in answer['content'] for term in ('最高', '最低'))


def test_explicit_previous_batch_reads_previous_admet_without_replacing_current(evidence):
    from src.web.result_readback import available_reads, prior_catalog_projection, read_result
    from src.web.web_business import WebTurnProjection
    current = deepcopy(evidence)
    current.update(trace_id='later', candidates=[current['candidates'][1]])
    history = [{'candidate_evidence': evidence}, {'candidate_evidence': current}]
    turn = WebTurnProjection('回看上一批第一个候选的 DILI。', 'owner', history)
    past = prior_catalog_projection(turn, history)
    assert 'admet' in available_reads(past)
    read = dict(source='admet', field='value', endpoints=['DILI'], positions=[1], remaining='')
    assert '0.40008' in read_result(past, read, enable_tools=False)['content']
    assert current['trace_id'] == 'later' and 'read_focus' not in current


def test_home_first_report_includes_both_identifiers_and_translated_endpoint_names():
    from src.web.decision_chat import _requested_admet_endpoints
    query = '请预测 CCO 和 CCN 的 ADMET，重点关注 DILI、hERG 和水溶解度。'
    assert _requested_admet_endpoints(query) == ('DILI', 'hERG', 'Solubility_AqSolDB')


def test_comparison_does_not_sort_predictions_with_different_units_or_versions(evidence):
    from src.agent.admet_readback import read_admet_evidence
    evidence['candidates'][0]['admet']['model_version'] = 'older-fixture'
    view = read_admet_evidence(evidence, 'owner', operation='compare', positions=[], endpoints=['DILI'])
    assert view['status'] == 'partial' and '模型版本' in view['content'] and '最高' not in view['content']


def test_all_requested_endpoint_meanings_and_ties(evidence):
    from src.agent.admet_readback import read_admet_evidence
    evidence['candidates'][0]['admet']['endpoints']['hERG'] = {'value': .023, 'unit': '-', 'task_type': 'classification'}
    view = read_admet_evidence(evidence, 'owner', operation='explain', positions=[1], endpoints=['DILI', 'hERG'])
    assert all(term in view['content'] for term in ('药物性肝损伤', '通道阻断'))
    tie = read_admet_evidence(evidence, 'owner', operation='compare', positions=[], endpoints=['Solubility_AqSolDB'])
    assert '记录值相同' in tie['content']


def test_home_semantic_read_and_ellipsis_share_candidate_and_endpoint(evidence, tmp_path):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel

    def proposal(field, endpoints, positions):
        return dict(source='admet', field=field, positions=positions, endpoints=endpoints, scope='existing', remaining='')
    model = ReadModel({**proposal('value', ['DILI'], [1]), 'row_ref': {'quote': '列表后面那个', 'selector': 'last'}},
                      proposal('explain', [], []),
                      proposal('compare', ['DILI'], [2, 1]))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'reads.sqlite'), model)
    history = [{'candidate_evidence': evidence}]
    for question, expected in [('列表后面那个，肝损伤一项给了几分？', ['CCN', '0.40007']),
                               ('这个数字什么意思？', ['CCN', '药物性肝损伤', '校准']),
                               ('顺序反过来并排看看刚才这个指标。', ['CCN', 'CCO', '最高'])]:
        answer, frames = run_web_turn(handler, question, history, 'owner')
        assert answer['status'] == 'completed', answer
        assert all(term in answer['content'] for term in expected)
        assert not any(frame.get('tool_result_sequence') for frame in frames)
    assert len(model.calls) == 3


def test_home_reads_unavailable_endpoints_from_each_selected_row(evidence, tmp_path):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel

    rows = evidence['candidates']
    rows[1]['admet']['invalid_endpoints'] = []
    rows.append(dict(deepcopy(rows[1]), canonical_smiles='CO'))
    del rows[2]['admet']['invalid_endpoints']  # Older receipt without a validity inventory.
    evidence['read_focus'] = {'positions': [2], 'endpoints': ['DILI']}
    read = dict(source='admet', field='unavailable', positions=[], endpoints=[], scope='existing', remaining='')
    model = ReadModel({**read, 'row_ref': {'quote': '每个候选', 'selector': 'all'}}, read)
    store = SQLiteAgentStateStore(tmp_path / 'availability.sqlite')
    handler = make_web_handler([], store, model)
    history = [{'candidate_evidence': evidence}]
    try:
        result, _ = run_web_turn(handler, '把每个候选没法采用的那几项分别说说。', history, 'owner')
        assert result['status'] == 'partial', result
        blocks = result['content'].split('候选 ')[1:]
        assert len(blocks) == 3
        assert 'CCO' in blocks[0] and 'Half_Life_Obach' in blocks[0] and '超出物理范围' in blocks[0]
        assert 'CCN' in blocks[1] and '未记录' in blocks[1] and 'Half_Life_Obach' not in blocks[1]
        assert 'CO' in blocks[2] and '缺少' in blocks[2]
        assert not store.get_tool_executions(handler.web_turns[-1].trace_id)
        result, _ = run_web_turn(handler, '基于刚才的结果，哪些预测不可用？请分别列出 CCN 和 CCO 的端点，不要补造数值。', history, 'owner')
        assert result['status'] == 'completed' and result['content'].index('CCN') < result['content'].index('CCO')
        assert len(model.calls) == 2
        assert not store.get_tool_executions(handler.web_turns[-1].trace_id)
    finally:
        handler.agent_system.tool_registry.close()


def test_unavailable_distinguishes_rejected_outputs_from_missing_measurements():
    from src.agent.admet_readback import admet_read_catalog, read_admet_evidence
    raw = dict(smiles='CCO', admet=dict(total_endpoints=2, risk_count=0, risk_endpoint_ids=[], endpoints={
        'DILI': dict(source='admet_ai_model', value=None, task_type='classification', unit='-'),
        'Half_Life_Obach': dict(source='admet_ai_model', validity='out_of_range')}))
    evidence = accepted_candidate_evidence(dict(trace_id='t', tool_result_sequence=[
        observation('admet_predictor', [raw], 'a')]), 'ADMET', 'owner')
    assert set(admet_read_catalog(evidence, 'owner')['endpoints']) == {'DILI', 'Half_Life_Obach'}
    def read(columns, owner='owner'):
        return read_admet_evidence(evidence, owner, operation='unavailable', positions=[1], endpoints=columns)
    assert 'DILI' in read([])['content'] and 'Half_Life_Obach' in read([])['content']
    assert '未返回' in read(['DILI'])['content'] and '超出物理范围' not in read(['DILI'])['content']
    assert '超出物理范围' in read(['Half_Life_Obach'])['content']
    assert read([], 'another')['status'] == 'not_calculated'


def test_availability_uses_only_the_latest_batch_and_its_recorded_inventory(evidence):
    from src.agent.admet_readback import admet_read_catalog
    from src.web.web_business import WebTurnProjection

    latest = deepcopy(evidence)
    latest['trace_id'] = 'new-batch'
    latest['candidates'] = [latest['candidates'][1]]
    row = latest['candidates'][0]
    row['admet'] = {'endpoints': {}, 'invalid_endpoints': []}
    read = dict(source='admet', field='unavailable', endpoints=[], positions=[], scope='existing', remaining='')
    history = [{'candidate_evidence': record} for record in (evidence, latest)]
    view = WebTurnProjection('这次有哪些结果要跳过？', 'owner', history)
    assert admet_read_catalog(latest, 'owner')['endpoints'] == []
    answer = view.admet_read_result(read)
    assert answer['status'] == 'completed'
    assert 'CCN' in answer['content'] and '未记录' in answer['content'] and 'Half_Life_Obach' not in answer['content']
    row['admet'] = {'missing_endpoints': ['DILI']}
    view = WebTurnProjection(view.query, 'owner', history)
    projected = view.model_candidate_context(implicit=True)['candidates'][0]['admet']
    assert projected['missing_endpoints'] == ['DILI'] and 'invalid_endpoints' not in projected
    row['sources'] = []
    assert WebTurnProjection(view.query, 'owner', history).admet_read_result(read)['status'] == 'not_calculated'


@pytest.mark.parametrize(('question', 'field', 'columns', 'expected'), [
    ('这个分子的预测半衰期是多少？', 'value', ['Half_Life_Obach'], ('3.25', 'hr')),
    ('它在体内大约多久剩一半？', 'value', ['Half_Life_Obach'], ('3.25', 'hr')),
    ('刚才的 hERG 和 DILI 数值分别代表什么？可以直接当作人体发生心脏毒性和肝损伤的概率吗？',
     'explain', ['hERG', 'DILI'], ('0.125', '0.40008', '通道阻断', '肝损伤', '校准')),
    ('这两栏，一个跟肝有关，另一个跟心脏离子通道有关，能据此说人会出问题吗？',
     'explain', ['DILI', 'hERG'], ('0.40008', '0.125', '肝损伤', '通道阻断', '校准')),
])
def test_home_reads_endpoint_questions_through_pi(evidence, tmp_path, question, field, columns, expected):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel

    evidence['candidates'] = evidence['candidates'][:1]
    prediction = evidence['candidates'][0]['admet']
    prediction['invalid_endpoints'] = []
    prediction['endpoints'].update(Half_Life_Obach=dict(value=3.25, unit='hr', task_type='regression'),
                                   hERG=dict(value=.125, unit='-', task_type='classification'))
    read = dict(source='admet', field=field, endpoints=columns, positions=[], scope='existing', remaining='')
    model = ReadModel(read)
    store = SQLiteAgentStateStore(tmp_path / 'endpoint.sqlite')
    handler = make_web_handler([], store, model)
    try:
        answer, _ = run_web_turn(handler, question, [{'candidate_evidence': evidence}], 'owner')
        assert answer['status'] == 'completed' and all(term in answer['content'] for term in ('CCO', *expected)), answer
        assert len(model.calls) == 1
        assert not store.get_tool_executions(handler.web_turns[-1].trace_id)
    finally:
        handler.agent_system.tool_registry.close()


def test_explaining_two_columns_does_not_select_a_molecule(evidence):
    from src.web.web_business import WebTurnProjection
    read = dict(source='admet', field='explain', endpoints=['DILI', 'hERG'], positions=[2], scope='existing', remaining='')
    history = [{'candidate_evidence': evidence}]
    question = '这个分子的 DILI 和 hERG 怎么理解？'
    reply = WebTurnProjection(question, 'owner', history).admet_read_result(read)
    assert reply.get('awaiting_admet_clarification') and '0.40007' not in reply['content']
    evidence['read_focus'] = {'positions': [1], 'endpoints': ['DILI']}
    focused = WebTurnProjection(question, 'owner', history).admet_read_result(read)
    assert 'CCO' in focused['content'] and 'CCN' not in focused['content']


def test_summary_only_receipt_cannot_establish_whether_a_prediction_was_calculated(evidence):
    from src.agent.admet_readback import read_admet_evidence
    evidence['candidates'][1]['admet'] = {'risk_count': 1, 'risk_names': ['saved marker']}
    answer = read_admet_evidence(evidence, 'owner', operation='value', endpoints=['DILI'], positions=[2])
    assert answer['status'] == 'partial' and 'DILI 未返回可核对的预测值' in answer['content']
    assert '0.40008' not in answer['content']
