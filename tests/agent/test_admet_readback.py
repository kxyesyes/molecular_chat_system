"""Read requests resolved against a single accepted ADMET batch (synthetic values)."""
from copy import deepcopy

import pytest

from src.agent.candidate_evidence_followup import accepted_candidate_evidence
from tests.agent.test_candidate_evidence_followup import observation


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


def test_compare_read_keeps_requested_order_and_compares_recorded_precision(evidence):
    from src.agent.admet_readback import read_admet_evidence
    original = deepcopy(evidence)
    result = read_admet_evidence(evidence, 'owner', operation='compare', positions=[2, 1], endpoints=['DILI'])
    assert result['status'] == 'completed'
    content = result['content']
    assert content.index('CCN') < content.index('CCO')
    assert all(term in content for term in ('0.40007', '0.40008', '最高', 'CCO', '最低', 'CCN'))
    assert evidence == original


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


def test_home_value_read_skips_out_of_range_legacy_classification(evidence):
    from src.web.web_business import WebTurnProjection
    evidence['candidates'] = evidence['candidates'][:1]
    evidence['candidates'][0]['admet']['endpoints']['DILI']['value'] = 1.317
    question = '上一轮结果中溶解度、肝毒性分别是多少？哪些指标缺失？'
    result = WebTurnProjection(question, 'owner', [{'candidate_evidence': evidence}]).followup(enable_tools=True)
    assert result['status'] == 'partial'
    assert '-1.234' in result['content'] and '1.317' not in result['content']


def test_why_keeps_the_previous_endpoint_and_candidate_only_in_this_batch(evidence):
    from src.web.web_business import WebTurnProjection
    projection = WebTurnProjection('第二个的肝毒性打分读一下', 'owner', [{'candidate_evidence': evidence}])
    view = projection.read_admet('value', ['DILI'], [2])
    assert '0.40007' in view['content'] and '0.40008' not in view['content']
    next_turn = WebTurnProjection('为什么？', 'owner', [projection.entry])
    view = next_turn.read_admet('explain', [], [])
    assert all(term in view['content'] for term in ('CCN', 'DILI', '校准', 'ADMET-AI', 'v-fixture'))
    assert 'CCO' not in view['content']
    assert 'read_focus' not in evidence
    replacement = WebTurnProjection('为什么？', 'owner', [{'candidate_evidence': evidence}])
    assert replacement.read_admet('explain', [], [])['status'] == 'needs_clarification'


def test_explicit_ordinal_wins_over_incorrect_model_row_and_honors_full_precision(evidence):
    from src.web.web_business import WebTurnProjection
    evidence['candidates'][1]['admet']['endpoints']['DILI']['value'] = .4000712345678912
    turn = WebTurnProjection('第二个的 DILI 是多少？保留完整精度。', 'owner', [{'candidate_evidence': evidence}])
    answer = turn.read_admet('value', ['DILI'], [1])
    assert '.4000712345678912' in answer['content'] and 'CCO' not in answer['content']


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
    model = ReadModel(proposal('value', ['DILI'], [2]), proposal('explain', [], []),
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
