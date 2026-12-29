"""Read-only follow-up over target-design candidate evidence."""

from copy import deepcopy

from src.agent.candidate_evidence_followup import accepted_candidate_evidence
import pytest

from tests.agent.pi_web_support import cleanup_web_handlers, make_web_handler, run_web_turn


SESSION = "candidate-evidence-session"
QUERY = (
    "请根据刚才两个候选的分子性质和已返回的 ADMET 结果重新排序，"
    "说明使用了哪些证据、哪些证据仍缺失；不要重新生成分子。"
)


def _read_property(view, operation='highest', field='logp', **options):
    from src.web.displayed_science import read_displayed
    read = dict(source='descriptors', operation=operation, positions=[], remaining='', scope='existing')
    if operation in ('lowest', 'highest'):
        read.update(field=field, include_values=True, reviewed_column=(operation, field))
    read.update(options)
    return read_displayed(view, read)


def test_hydrophobic_comparison_reuses_only_current_session_calculated_logp():
    from src.web.web_business import WebTurnProjection
    rows = [{'smiles': smiles, 'properties': {'molecular_weight': mw, 'logp': logp}}
            for smiles, mw, logp in [('CCO', 46.07, -0.001), ('CCN', 45.08, -0.035)]]
    evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('property_calculator', rows, 'p')]}, '比较 CCO 和 CCN 的性质。', SESSION)
    question = '这两个分子哪个更疏水？请基于刚才的计算结果说明原因。'
    answer = _read_property(WebTurnProjection(question, SESSION, [{'candidate_evidence': evidence}]), interpretation='lipophilicity')
    assert answer['status'] == 'completed'
    assert 'CCO' in answer['content'] and 'CCN' in answer['content']
    assert '-0.001' in answer['content'] and '-0.035' in answer['content']
    assert '亲脂' in answer['content'] and '溶解度' in answer['content']
    foreign = _read_property(WebTurnProjection(question, 'other', [{'candidate_evidence': evidence}]), interpretation='lipophilicity')
    assert foreign['status'] != 'completed' and 'CCO' not in foreign['content']
    assert WebTurnProjection(question + '再预测活性。', SESSION, [{'candidate_evidence': evidence}]).followup(enable_tools=True) is None
    equal = deepcopy(evidence)
    equal['candidates'][1]['properties']['logp'] = equal['candidates'][0]['properties']['logp']
    tied = _read_property(WebTurnProjection(question, SESSION, [{'candidate_evidence': equal}]), interpretation='lipophilicity')
    assert tied['status'] == 'partial' and '舍入精度不足' in tied['content']


def test_solubility_followup_preserves_prior_calculations_without_inventing_ranking():
    from src.web.web_business import WebTurnProjection
    rows = [{'smiles': smiles, 'properties': {'molecular_weight': mw, 'logp': logp, 'tpsa': tpsa}}
            for smiles, mw, logp, tpsa in [('CCO', 46.07, -0.001, 20.23), ('CCN', 45.08, -0.035, 26.02)]]
    evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('property_calculator', rows, 'p')]}, '比较 CCO 和 CCN 的 logP 和 TPSA。', SESSION)
    query = '根据刚才的结果，能判断哪个分子在水中的溶解度更高吗？为什么？'
    view = _read_property(WebTurnProjection(query, SESSION, [{'candidate_evidence': evidence}]), 'solubility_evidence')
    assert view['status'] == 'partial'
    assert all(value in view['content'] for value in ('CCO', 'CCN', '-0.001', '-0.035', '不能', 'pH', '实测'))
    assert '水溶解度更高' not in view['content']
    foreign = _read_property(WebTurnProjection(query, 'other', [{'candidate_evidence': evidence}]), 'solubility_evidence')
    assert foreign['status'] == 'not_calculated' and 'CCO' not in foreign['content']
    assert WebTurnProjection(query + '再预测 CCO 活性。', SESSION, [{'candidate_evidence': evidence}]).followup(enable_tools=True) is None


def test_solubility_prediction_comparison_requires_both_verified_endpoints():
    from src.agent.admet_readback import solubility_prediction_comparison
    def row(smiles, value):
        return {'smiles': smiles, 'admet': {'total_endpoints': 1, 'risk_count': 0,
            'risk_threshold': .5, 'risk_endpoint_ids': [], 'endpoints': {'Solubility_AqSolDB': {
                'value': value, 'unit': 'log(mol/L)', 'task_type': 'regression', 'source': 'admet_ai_model'}}}}
    raw = {'trace_id': 't', 'tool_result_sequence': [observation('admet_predictor',
        [row('CCO', -1.2), row('CCN', -0.8)], 'e')]}
    evidence = accepted_candidate_evidence(raw, '预测 CCO 和 CCN 的 ADMET。', SESSION)
    answer = solubility_prediction_comparison(evidence, SESSION, ['CCO', 'CCN'])
    assert answer['leading_positions'] == [2] and answer['status'] == 'completed'
    assert all(term in answer['content'] for term in ('CCN', '-0.8', '预测', '实测'))
    raw['tool_result_sequence'][0]['data'].append(row('CO', -0.8))
    larger = accepted_candidate_evidence(raw, '预测三者的水溶解度。', SESSION)
    tied = solubility_prediction_comparison(larger, SESSION, ['CCO', 'CCN', 'CO'])
    assert tied['status'] == 'partial' and not tied['leading_positions']
    assert '更高' not in tied['content']
    larger['candidates'][2]['admet']['endpoints']['Solubility_AqSolDB']['value'] = -0.5
    highest = solubility_prediction_comparison(larger, SESSION, ['CCO', 'CCN', 'CO'])
    assert highest['leading_positions'] == [3] and highest['status'] == 'completed'
    assert '`CO`' in highest['content'] and '最高' in highest['content']
    assert solubility_prediction_comparison(evidence, 'other', ['CCO', 'CCN']) is None
    assert solubility_prediction_comparison(evidence, SESSION, ['CCO', 'CCC']) is None
    evidence['candidates'][1]['admet']['endpoints']['Solubility_AqSolDB']['unit'] = 'mg/mL'
    assert solubility_prediction_comparison(evidence, SESSION, ['CCO', 'CCN']) is None


def _read_lead(view, *, prediction=False):
    from src.web.displayed_science import read_displayed
    return read_displayed(view, dict(source='candidate_review' if prediction else 'descriptors',
        operation='oral_lead', positions=[2] if prediction else [], remaining='', scope='existing'))


@pytest.mark.parametrize('question', [
    '所以能直接认定第二个分子更适合作为口服先导物吗？请基于刚才的结果说明还缺哪些证据，不要重新计算。',
    '根据上一轮结果，第二个分子就更适合口服先导吗？还缺哪些证据？',
])
def test_oral_lead_followup_reuses_verified_solubility(question):
    from src.web.web_business import WebTurnProjection
    rows = [{'smiles': s, 'admet': {'prediction_method': 'admet_ai', 'risk_endpoint_ids': [], 'endpoints': {
        'Solubility_AqSolDB': {'value': v, 'unit': 'log(mol/L)', 'task_type': 'regression',
                             'source': 'admet_ai_model'}}}} for s, v in [('CCO', -1.419), ('CCN', -1.172)]]
    evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('admet_predictor', rows, 'a')]}, '预测两者水溶解度', SESSION)
    view = WebTurnProjection(question, SESSION, [{'candidate_evidence': evidence}])
    from src.web.displayed_science import read_displayed
    answer = read_displayed(view, dict(source='candidate_review', operation='oral_lead',
                                      positions=[], remaining='', scope='existing'))
    assert view.entry['candidate_evidence']['read_focus']['endpoints'] == ['Solubility_AqSolDB']
    assert answer is not None
    assert all(t in answer['content'] for t in ('-1.419', '-1.172', 'log(mol/L)', '不能', '活性', '未重新'))
    assert 'logD' not in answer['content']
    assert answer['status'] == 'partial'
    foreign = _read_lead(WebTurnProjection(question, 'other', [{'candidate_evidence': evidence}]), prediction=True)
    assert '-1.419' not in foreign['content']
    from src.web.result_readback import additional_operation, available_reads
    for work in ('请预测 CCO 的活性。', '另请预测 CCN 的活性。'):
        query = question + work
        combined = WebTurnProjection(query, SESSION, [{'candidate_evidence': evidence}])
        assert additional_operation(query, for_review=True)
        assert 'admet' in available_reads(combined)
        assert combined.followup(enable_tools=True) is None


def test_oral_lead_followup_uses_only_same_session_accepted_property_evidence():
    from src.web.web_business import WebTurnProjection
    rows = [{'smiles': smiles, 'properties': {'molecular_weight': mw, 'logp': logp, 'tpsa': tpsa}}
            for smiles, mw, logp, tpsa in [('CCO', 46.07, -.001, 20.23), ('CCN', 45.08, -.035, 26.02)]]
    evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('property_calculator', rows, 'p')]}, '比较 CCO 和 CCN 的分子量、logP 和 TPSA。', SESSION)
    history = [{'candidate_evidence': evidence}]
    question = '根据刚才的计算，这两者哪个更适合作为口服先导物？请解释依据，并说明还缺少哪些关键数据。'
    answer = _read_lead(WebTurnProjection(question, SESSION, history))
    assert answer['status'] == 'partial'
    assert all(text in answer['content'] for text in ('CCO', 'CCN', '46.07', '45.08', 'TPSA', '活性', '溶解度'))
    assert '不足' in answer['content'] and '未重新' in answer['content']
    assert _read_lead(WebTurnProjection(question, 'foreign', history))['status'] != 'completed'
    assert WebTurnProjection(question + '请预测 CCO 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


def test_oral_followup_preserves_requested_hydrogen_bond_counts_only():
    from src.web.web_business import WebTurnProjection
    rows = [{'smiles': smiles, 'properties': {'molecular_weight': mw, 'logp': logp, 'hbd': hbd, 'hba': hba}}
            for smiles, mw, logp, hbd, hba in [('CCO', 46.07, -.001, 1, 1), ('CCN', 45.08, -.035, 1, 2)]]
    result = {'trace_id': 't', 'tool_result_sequence': [observation('property_calculator', rows, 'p')]}
    evidence = accepted_candidate_evidence(result, '比较 CCO 和 CCN 的分子量、logP、氢键供体和受体数。', SESSION)
    question = '根据刚才的计算，这两者哪个更适合作为口服先导物？请解释依据，并说明还缺少哪些关键数据。'
    answer = _read_lead(WebTurnProjection(question, SESSION, [{'candidate_evidence': evidence}]))
    assert 'HBD 1；HBA 1' in answer['content'] and 'HBD 1；HBA 2' in answer['content']
    unrequested = accepted_candidate_evidence(result, '比较 CCO 和 CCN 的分子量、logP。', SESSION)
    assert 'hbd' not in unrequested['candidates'][0]['properties']
    assert 'hba' not in unrequested['candidates'][0]['properties']
    limited_answer = _read_lead(WebTurnProjection(question, SESSION, [{'candidate_evidence': unrequested}]))
    assert '极性差异' not in limited_answer['content']


def test_oral_lead_followup_understands_natural_wording_without_hiding_new_actions():
    from src.web.web_business import WebTurnProjection
    rows = [{'smiles': smiles, 'properties': {'molecular_weight': mw, 'logp': logp}}
            for smiles, mw, logp in [('CCO', 46.07, -.001), ('CCN', 45.08, -.035)]]
    evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('property_calculator', rows, 'p')]}, '比较 CCO 和 CCN 的分子量和 logP。', SESSION)
    history = [{'candidate_evidence': evidence}]
    question = '结合这些性质，你推荐哪个优先作为口服先导？为什么？'
    result = _read_lead(WebTurnProjection(question, SESSION, history))
    assert result['status'] == 'partial' and 'CCO' in result['content'] and 'CCN' in result['content']
    assert '不足' in result['content']
    assert WebTurnProjection(question + '再预测 CCO 的 ADMET。', SESSION, history).followup(enable_tools=True) is None
    assert 'CCO' not in _read_lead(WebTurnProjection(question, 'other-session', history))['content']


def _read_origin(turn, operation='origin'):
    from src.web.result_readback import read_result
    return read_result(turn, dict(source='descriptors', operation=operation, scope='existing',
                                  positions=[1], remaining=''), enable_tools=True)


def test_property_origin_followup_requires_same_session_evidence():
    from src.web.web_business import WebTurnProjection
    question = '刚才的 LogP 是实验测得的吗？这两个数值是怎么得到的？'
    evidence = {'session_id': SESSION, 'trace_id': 't', 'evidence_id': 'e',
                'molecular_weight': 180.16, 'logp': 1.31}
    history = [{'agent_used': True, 'property_evidence': evidence}]
    assert '1.31' in _read_origin(WebTurnProjection(question, SESSION, history))['content']
    assert '1.31' not in _read_origin(WebTurnProjection(question, 'foreign', history))['content']
    assert '1.31' not in _read_origin(WebTurnProjection(question, SESSION, []))['content']
    assert WebTurnProjection(question + '再预测 CCO 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


def test_salt_followup_requires_same_session_and_actual_chloride():
    from src.web.web_business import WebTurnProjection
    question = '刚才的分子量包含氯离子吗？这个 LogP 能否直接作为游离碱的实验分配系数？'
    evidence = {'session_id': SESSION, 'trace_id': 't', 'evidence_id': 'e',
                'canonical_smiles': 'C[NH3+].[Cl-]', 'molecular_weight': 67.52, 'logp': -4.138}
    history = [{'agent_used': True, 'property_evidence': evidence}]
    assert '包含' in _read_origin(WebTurnProjection(question, SESSION, history), 'structure_scope')['content']
    assert _read_origin(WebTurnProjection(question, 'foreign', history), 'structure_scope')['status'] == 'partial'
    other = [{**history[0], 'property_evidence': {**evidence, 'canonical_smiles': 'CCO'}}]
    assert _read_origin(WebTurnProjection(question, SESSION, other), 'structure_scope')['status'] == 'partial'
    assert WebTurnProjection(question + '再预测 CCO 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


def _classification(view, key, mode, subject=''):
    # Pi chooses an operation, the projection owns the numbers and identities.
    assert view.followup(enable_tools=True) is None
    return view.admet_read_result(dict(field='screening', endpoints=[key], positions=[1],
                                       inference=mode, subject_ref=subject))


def test_dili_percentage_followup_uses_the_previous_model_result():
    from src.web.web_business import WebTurnProjection
    smiles = 'Cn1c(=O)c2c(ncn2C)n(C)c1=O'
    data = [{'smiles': smiles, 'admet': {'total_endpoints': 1, 'risk_count': 1, 'risk_threshold': .5,
             'risk_endpoint_ids': ['DILI'], 'endpoints': {'DILI': {'name': 'Drug Induced Liver Injury',
             'value': .8632, 'unit': '-', 'task_type': 'classification', 'category': 'Toxicity',
             'source': 'admet_ai_model'}}}}]
    evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('admet_predictor', data, 'a')]}, f'请预测咖啡因 SMILES: {smiles} 的 hERG 和 DILI。', SESSION)
    history = [{'candidate_evidence': evidence}]
    question = '所以咖啡因有 86% 的概率会引起人体肝损伤吗？'
    answer = _classification(WebTurnProjection(question, SESSION, history), 'DILI', 'probability', '咖啡因')
    assert all(text in answer['content'] for text in ('0.8632', '0.5', '模型', '不能', '人体'))
    assert '咖啡因' not in _classification(WebTurnProjection(question.replace('咖啡因', '阿司匹林'), SESSION, history), 'DILI', 'probability', '阿司匹林')['content']
    assert '0.8632' not in _classification(WebTurnProjection(question, 'foreign', history), 'DILI', 'probability', '咖啡因')['content']
    assert WebTurnProjection(question + '请预测 CCO 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


def test_dili_score_probability_question_uses_only_matching_previous_evidence():
    from src.web.web_business import WebTurnProjection
    data = [{'smiles': 'CCO', 'admet': {'total_endpoints': 1, 'risk_count': 1, 'risk_threshold': .5,
             'risk_endpoint_ids': ['DILI'], 'endpoints': {'DILI': {'value': .8548, 'unit': '-',
             'task_type': 'classification', 'category': 'Toxicity', 'source': 'admet_ai_model'}}}}]
    evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('admet_predictor', data, 'a')]}, '预测 CCO 的 ADMET。', SESSION)
    history = [{'candidate_evidence': evidence}]
    question = '刚才 DILI 的预测值 0.8548 是否意味着服用后有 85.48% 的概率发生药物性肝损伤？'
    answer = _classification(WebTurnProjection(question, SESSION, history), 'DILI', 'probability', '')
    assert answer['status'] == 'completed'
    assert all(term in answer['content'] for term in ('0.8548', '0.5', '不能', '概率', '校准'))
    assert '把握越高' not in answer['content']
    mismatch = _classification(WebTurnProjection(question.replace('0.8548', '0.9'), SESSION, history), 'DILI', 'probability', '')
    assert mismatch['status'] != 'completed' and '不一致' in mismatch['content']
    assert _classification(WebTurnProjection(question, 'foreign', history), 'DILI', 'probability', '')['status'] != 'completed'
    assert WebTurnProjection(question + '预测 CCN 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


def test_missing_activity_model_cannot_hide_a_separate_work_request():
    from src.agent.contracts.consultation_request import unbound_molecular_question
    from src.web.web_business import WebTurnProjection
    question = '没找到模型是否意味着这个分子对人 BuChE 没有抑制活性？'
    assert unbound_molecular_question(question)
    assert not unbound_molecular_question(question + '请预测 CCO 的 ADMET。')
    assert WebTurnProjection(question + '请预测 CCO 的 ADMET。', SESSION, []).followup(enable_tools=True) is None


def test_generated_candidate_does_not_prove_requested_target_activity():
    from src.agent.contracts.candidates import CandidateRecord, CandidateSet
    from src.agent.candidate_evidence_followup import accepted_generated_candidate_evidence
    from src.web.web_business import WebTurnProjection
    candidate = CandidateRecord.from_smiles(1, 1, 'CCO', 'CCO')
    data = CandidateSet(requested_count=1, candidates=(candidate,)).to_dict()
    item = observation('llm_molecular_generator', data, 'g')
    result = {'trace_id': 't', 'tool_result_sequence': [item]}
    original = '请仅生成 1 个潜在 BuChE 抑制剂候选分子并给出 SMILES，不要预测活性或 ADMET。'
    evidence = accepted_generated_candidate_evidence(result, original, SESSION)
    question = '这是否证明该分子能抑制 BuChE？'
    history = [{'generated_candidate_evidence': evidence}]
    from src.web.result_readback import explanation_context
    def offered(query, owner=SESSION, records=history):
        return explanation_context(WebTurnProjection(query, owner, records), {})
    context = offered(question)['prior_candidate_context']
    assert context == {'scope': 'generated_candidate', 'target': 'BCHE', 'selected_smiles': 'CCO'}
    assert not offered(question, 'foreign')
    assert not offered(question, records=history + [{}])
    assert not offered(question.replace('BuChE', 'EGFR'))
    assert not offered(question.replace('BuChE', 'EGFR 和 BuChE'))
    assert not offered(question + '请预测 CCO 的活性。')
    assert not offered('请分析 CCN 对 BuChE 的抑制活性。')
    assert not offered('生成候选时用的靶点是 UNKNOWN999 吗？')
    assert WebTurnProjection(question + '请预测 CCO 的活性。', SESSION, history).followup(enable_tools=True) is None
    result['tool_result_sequence'].append(observation('activity_predictor', [], 'a'))
    assert accepted_generated_candidate_evidence(result, original, SESSION) is None
    result['tool_result_sequence'].pop()
    item['quality']['validated'] = False
    assert accepted_generated_candidate_evidence(result, original, SESSION) is None
    item['quality']['validated'] = True
    second = CandidateRecord.from_smiles(2, 2, 'CCN', 'CCN')
    item['data'] = CandidateSet(requested_count=2, candidates=(candidate, second)).to_dict()
    assert accepted_generated_candidate_evidence(result, original, SESSION) is None


def _admet_read(field, *endpoints, positions=None):
    return dict(source='admet', field=field, positions=positions or [], endpoints=list(endpoints),
                scope='existing', remaining='')


@pytest.mark.parametrize(('value', 'validity', 'expected_status', 'expected_text'), [
    (-6.2, 'out_of_range', 'partial', '超出物理范围'),
    (3.2, None, 'completed', '3.2'),
    (None, None, 'not_calculated', '未返回'),
])
def test_half_life_followup_distinguishes_invalid_valid_and_missing(value, validity, expected_status, expected_text):
    from src.web.web_business import WebTurnProjection
    read = _admet_read('value', 'Half_Life_Obach')
    endpoint = {'value': value, 'unit': 'hr', 'task_type': 'regression',
                'category': 'Excretion', 'source': 'admet_ai_model'}
    if validity:
        endpoint['validity'] = validity
    endpoints = {'Half_Life_Obach': endpoint} if value is not None else {}
    data = [{'smiles': 'CCO', 'admet': {'total_endpoints': 0, 'risk_count': 0,
             'risk_threshold': .5, 'risk_endpoint_ids': [], 'endpoints': endpoints}}]
    evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('admet_predictor', data, 'a')]}, '预测 CCO 的 ADMET。', SESSION)
    history = [{'candidate_evidence': evidence}]
    query = '这个分子的预测半衰期是多少？'
    answer = WebTurnProjection(query, SESSION, history).admet_read_result(read)
    assert answer['status'] == expected_status
    assert expected_text in answer['content'] and 'CCO' in answer['content']
    assert '-6.2' not in answer['content']
    assert WebTurnProjection(query, 'foreign', history).admet_read_result(read)['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测 CCN 的活性。', SESSION, history).followup(enable_tools=True) is None


def test_half_life_followup_does_not_guess_between_molecules_or_trust_unmarked_negative():
    from src.web.web_business import WebTurnProjection
    read = _admet_read('value', 'Half_Life_Obach')
    endpoint = {'value': -2, 'unit': 'hr', 'task_type': 'regression', 'source': 'admet_ai_model'}
    def row(smiles):
        return {'smiles': smiles, 'admet': {'total_endpoints': 0, 'risk_count': 0,
                'risk_threshold': .5, 'risk_endpoint_ids': [], 'endpoints': {'Half_Life_Obach': endpoint}}}
    def history(rows):
        evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
            observation('admet_predictor', rows, 'a')]}, '预测 ADMET', SESSION)
        return [{'candidate_evidence': evidence}]
    query = '这个分子的预测半衰期是多少？'
    for rows in ([row('CCO')], [row('CCO'), row('CCN')]):
        answer = WebTurnProjection(query, SESSION, history(rows)).admet_read_result(read)
        assert answer['status'] == ('partial' if len(rows) > 1 else 'not_calculated')
        assert '-2' not in answer['content']
        if len(rows) > 1:
            assert '哪个候选' in answer['content']


@pytest.mark.parametrize('missing', [False, True])
def test_endpoint_explanation_followup_uses_prior_validated_prediction(missing):
    from src.web.web_business import WebTurnProjection
    read = _admet_read('explain', 'hERG', 'DILI')
    endpoints = {name: {'value': value, 'unit': '-', 'task_type': 'classification',
                        'category': 'Toxicity', 'source': 'admet_ai_model'}
                 for name, value in [('hERG', .12), ('DILI', .34)] if not (missing and name == 'DILI')}
    data = [{'smiles': 'CCO', 'admet': {'total_endpoints': len(endpoints), 'risk_count': 0,
             'risk_threshold': .5, 'risk_endpoint_ids': [], 'endpoints': endpoints}}]
    evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('admet_predictor', data, 'a')]}, '预测 CCO 的 ADMET。', SESSION)
    history = [{'candidate_evidence': evidence}]
    query = '刚才的 hERG 和 DILI 数值分别代表什么？可以直接当作人体发生心脏毒性和肝损伤的概率吗？'
    view = WebTurnProjection(query, SESSION, history).admet_read_result(read)
    assert view['status'] == ('partial' if missing else 'completed')
    assert all(value in view['content'] for value in ('CCO', 'hERG', '0.12', '不能', '人体'))
    assert ('未返回' in view['content']) is missing
    assert WebTurnProjection(query, 'foreign', history).admet_read_result(read)['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测 CCN 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


def _priority_request():
    return dict(source='candidate_review', operation='experiment_priority', positions=[], remaining='', scope='existing')


def _read_priority(view):
    from src.web.displayed_science import read_displayed
    return read_displayed(view, _priority_request())


@pytest.mark.parametrize('question,accepted', [
    ('根据刚才的结果，哪一个候选值得优先做 EGFR 实验？请比较依据和不确定性，不要把预测当作实验结果。', True),
    ('要送 EGFR 复核的话，手头哪条证据最有说服力？', True),
    ('How solid is the case to prioritise one compound for EGFR testing?', True),
    ('这两条用来安排 KRAS 实验，先看哪条？', False),
    ('谁更值得先拿去做 EGFR 和 KRAS 的实验？', False),
])
def test_pi_reads_experiment_priority_from_the_verified_batch(tmp_path, question, accepted):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from tests.agent.test_result_readback import ReadModel
    from src.web.web_business import WebTurnProjection
    history = [{'candidate_evidence': _egfr_candidates()}]
    before = deepcopy(history[0])
    assert WebTurnProjection(question, SESSION, history).followup(enable_tools=True) is None
    model = ReadModel(_priority_request())
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'review.sqlite'), model)
    result, frames = run_web_turn(handler, question, history, SESSION)
    assert len(model.calls) == 1 and 'experiment_priority' in model.calls[0][0]['content']
    assert history[0] == before
    assert result['status'] == ('partial' if accepted else 'not_calculated'), result
    assert all((token in result['content']) == accepted for token in ('CCO', 'CCN', '46.07', '45.08'))
    if accepted:
        assert history[-1]['candidate_evidence'] == before['candidate_evidence']
        assert result['content'].index('CCO') < result['content'].index('CCN')
    assert not any(frame.get('tool_result_sequence') for frame in frames)


def test_experiment_priority_cannot_swallow_a_second_operation():
    import asyncio
    from src.web.result_readback import available_reads, propose_read
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_result_readback import ReadModel
    query = '安排 EGFR 实验有没有优先顺序？再计算 CCC 的分子量。'
    view = WebTurnProjection(query, SESSION, [{'candidate_evidence': _egfr_candidates()}])
    catalog = available_reads(view)
    for suffix in ('', '再计算 CCC 的分子量。'):
        proposal = _priority_request()
        if suffix:
            proposal.update(remaining=suffix, remaining_kind='work')
        read = asyncio.run(propose_read(ReadModel(proposal), 'native', query, catalog,
            timeout_seconds=3, max_tokens=300, input_budget={'max_chars': 20000}))
        if suffix:
            assert read == proposal
        else:
            assert read is None


def test_priority_cannot_use_foreign_or_incomplete_property_receipts():
    from src.web.web_business import WebTurnProjection
    from src.web.displayed_science import catalog, valid
    evidence = _egfr_candidates()
    query = '拿哪个去做 EGFR 实验更有把握？'
    history = [{'candidate_evidence': evidence}]
    offered = catalog(WebTurnProjection(query, SESSION, history))['candidate_review']
    assert not valid(dict(_priority_request(), target='KRAS'), offered)
    assert not valid(dict(_priority_request(), positions=[1]), offered)
    assert 'candidate_review' not in catalog(WebTurnProjection(query, 'foreign', history))
    assert 'candidate_review' not in catalog(WebTurnProjection(query, SESSION, history + [{}]))
    evidence['candidates'][1]['properties'].pop('logp')
    result = _read_priority(WebTurnProjection(query, SESSION, history))
    assert result['status'] == 'not_calculated' and '46.07' not in result['content']


def test_experiment_priority_followup_compares_available_candidate_evidence_without_rerun():
    from src.web.web_business import WebTurnProjection
    rows = [{'smiles': smiles, 'properties': {'molecular_weight': mw, 'logp': logp}}
            for smiles, mw, logp in [('CCO', 46.07, -.001), ('CCN', 45.08, -.035)]]
    endpoints = {'DILI': {'value': .2, 'unit': '-', 'task_type': 'classification',
                          'source': 'admet_ai_model'},
                 'hERG': {'value': .3, 'unit': '-', 'task_type': 'classification',
                          'source': 'admet_ai_model'}}
    admet = [{'smiles': r['smiles'], 'admet': {'total_endpoints': 2, 'risk_count': 0,
             'risk_threshold': .5, 'risk_endpoint_ids': [], 'endpoints': endpoints}} for r in rows]
    result = {'trace_id': 't', 'tool_result_sequence': [observation('property_calculator', rows, 'p'),
              observation('admet_predictor', admet, 'a')]}
    evidence = accepted_candidate_evidence(result, '请为 BuChE 设计候选分子并计算性质。', SESSION)
    evidence['generation_scope_verified'] = True
    history = [{'candidate_evidence': evidence}]
    query = '根据刚才的结果，哪一个候选值得优先做 BuChE 实验？请比较依据和不确定性，不要把预测当作实验结果。'
    answer = _read_priority(WebTurnProjection(query, SESSION, history))
    assert answer['status'] == 'partial'
    assert all(part in answer['content'] for part in ('CCO', 'CCN', '46.07', '45.08', 'DILI', 'hERG', '活性', '实验'))
    assert _read_priority(WebTurnProjection(query, 'foreign', history))['status'] == 'not_calculated'
    assert _read_priority(WebTurnProjection(query.replace('BuChE', 'PDE5A'), SESSION, history))['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测 CCO 的活性。', SESSION, history).followup(enable_tools=True) is None


def _egfr_candidates():
    rows = [{'smiles': s, 'properties': {'molecular_weight': mw, 'logp': logp}}
            for s, mw, logp in [('CCO', 46.07, -.001), ('CCN', 45.08, -.035)]]
    endpoints = {name: {'value': value, 'unit': '-', 'task_type': 'classification',
                        'source': 'admet_ai_model', 'category': 'Toxicity'}
                 for name, value in [('DILI', .2), ('hERG', .3)]}
    admet = [{'smiles': row['smiles'], 'admet': {'total_endpoints': 2, 'risk_count': 0,
             'risk_threshold': .5, 'risk_endpoint_ids': [], 'endpoints': endpoints}} for row in rows]
    evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('property_calculator', rows, 'p'), observation('admet_predictor', admet, 'a')]},
        '请针对人源 EGFR 设计 2 个候选小分子，给出 SMILES，计算分子量和 LogP，并预测 ADMET。', SESSION)
    evidence['generation_scope_verified'] = True
    return evidence


def test_experiment_priority_matches_general_target_not_only_activity_family():
    from src.web.web_business import WebTurnProjection
    history = [{'candidate_evidence': _egfr_candidates()}]
    query = '根据刚才的结果，哪一个候选值得优先做 EGFR 实验？请比较依据和不确定性，不要把预测当作实验结果。'
    answer = _read_priority(WebTurnProjection(query, SESSION, history))
    assert answer['status'] == 'partial'
    assert all(part in answer['content'] for part in ('CCO', 'CCN', 'DILI', 'hERG', '活性', '实验'))
    assert _read_priority(WebTurnProjection(query.replace('EGFR', 'KRAS'), SESSION, history))['status'] == 'not_calculated'


def test_experiment_priority_includes_aligned_partial_activity_without_hiding_disagreement():
    from src.agent.evidence_followup import accepted_generated_activity_evidence
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_browser_evidence_followup import accepted_result, prediction
    query = '请为 BuChE 设计候选分子并计算性质。'
    rows = [{'smiles': s, 'properties': {'molecular_weight': m, 'logp': l}}
            for s, m, l in [('CCO', 46.07, -.001), ('CCN', 45.08, -.035)]]
    raw = accepted_result([prediction('CCO', 4.3), prediction('CCN', 6.7, consistent=False)])
    raw['tool_result_sequence'][0].update(status='partial', success=False)
    result = {'trace_id': raw['trace_id'], 'tool_result_sequence': [observation('property_calculator', rows, 'p')]}
    candidates = accepted_candidate_evidence(result, query, SESSION)
    candidates['generation_scope_verified'] = True
    candidates['generated_activity_evidence'] = accepted_generated_activity_evidence(raw, candidates, query, SESSION)
    assert candidates['generated_activity_evidence'] is not None
    question = '根据刚才的结果，哪一个候选值得优先做 BuChE 实验？请比较依据和不确定性，不要把预测当作实验结果。'
    answer = _read_priority(WebTurnProjection(question, SESSION, [{'candidate_evidence': candidates}]))
    assert answer['status'] == 'partial'
    assert all(part in answer['content'] for part in ('CCO', 'CCN', '4.3', '6.7', '不一致', '实验'))
    assert '未复核上一轮活性预测' not in answer['content']
    for field in ('session_id', 'trace_id'):
        mismatched = deepcopy(candidates)
        mismatched['generated_activity_evidence'][field] = 'other'
        other = _read_priority(WebTurnProjection(question, SESSION, [{'candidate_evidence': mismatched}]))
        assert '未复核上一轮活性预测' in other['content']
        assert '6.7' not in other['content'] and '4.3' not in other['content']


def _panel_read(query, history, operation, owner=SESSION):
    from src.web.web_business import WebTurnProjection
    from src.agent.admet_readback import valid_admet_read
    view = WebTurnProjection(query, owner, history)
    read = dict(source='admet', field=operation, endpoints=['DILI', 'hERG'], positions=[],
                scope='existing', remaining='')
    if operation == 'assess_joint':
        read['directions'] = ['lower', 'lower']
    assert valid_admet_read(read)
    return view.admet_read_result(read)


@pytest.mark.parametrize(('scores', 'expected'), [
    (((.1, .1), (.2, .2)), 'CCO 在两项预测值上均不高于其他候选'),
    (((.1, .3), (.2, .2)), '存在权衡'),
    (((.1, .1), (.1, .1)), '并列'),
    (((.1, .1), (.2, None)), '未返回'),
])
def test_two_endpoint_screen_uses_pareto_comparison_and_reports_missing(scores, expected):
    from src.web.web_business import WebTurnProjection
    op = 'assess_joint'
    data = []
    for smiles, (dili, herg) in zip(('CCO', 'CCN'), scores):
        endpoints = {name: {'value': value, 'unit': '-', 'task_type': 'classification',
                            'category': 'Toxicity', 'source': 'admet_ai_model'}
                     for name, value in [('DILI', dili), ('hERG', herg)] if value is not None}
        data.append({'smiles': smiles, 'admet': {'model_version': 'v1', 'total_endpoints': len(endpoints), 'risk_count': 0,
                     'risk_threshold': .5, 'risk_endpoint_ids': [], 'endpoints': endpoints}})
    result = {'trace_id': 't', 'tool_result_sequence': [observation('admet_predictor', data, 'a')]}
    evidence = accepted_candidate_evidence(result, '比较 CCO 和 CCN 的 ADMET。', SESSION)
    history = [{'candidate_evidence': evidence}]
    query = '根据上一轮结果，只按 DILI 和 hERG 两项预测值都较低来筛选，哪个候选更优先？不要把预测当作人体安全性结论。'
    answer = _panel_read(query, history, op)
    assert expected in answer['content'] and all(s in answer['content'] for s in ('CCO', 'CCN', '实验'))
    assert answer['status'] == ('partial' if scores[1][1] is None else 'completed')
    assert _panel_read(query, history, op, 'foreign')['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测 CCC 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


@pytest.mark.parametrize('missing', [False, True])
def test_safety_followup_uses_prior_predictions_without_human_safety_claim(missing):
    from src.web.web_business import WebTurnProjection
    op = 'assess_safety'
    data = []
    for index, smiles in enumerate(('CCO', 'CCN')):
        endpoints = {name: {'value': value, 'unit': '-', 'task_type': 'classification',
                            'category': 'Toxicity', 'source': 'admet_ai_model'}
                     for name, value in [('DILI', .1 + index * .1), ('hERG', .3 - index * .1)]
                     if not (missing and index == 1 and name == 'hERG')}
        data.append({'smiles': smiles, 'admet': {'model_version': 'v1', 'total_endpoints': len(endpoints), 'risk_count': 0,
                     'risk_threshold': .5, 'risk_endpoint_ids': [], 'endpoints': endpoints}})
    evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('admet_predictor', data, 'a')]}, '比较 CCO 和 CCN 的 ADMET。', SESSION)
    history = [{'candidate_evidence': evidence}]
    query = '根据刚才的结果，哪个分子更安全，可以优先用于人体吗？'
    answer = _panel_read(query, history, op)
    assert answer['status'] == 'partial'
    assert all(term in answer['content'] for term in ('CCO', 'CCN', 'DILI', 'hERG', '不能', '人体'))
    assert ('未返回' in answer['content']) is missing
    assert _panel_read(query, history, op, 'foreign')['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测 CCC 的 ADMET。', SESSION, history).followup(enable_tools=True) is None
    natural = '根据刚才的 hERG 和 DILI 预测，哪个分子更安全？能直接据此选择临床用药吗？'
    answer = _panel_read(natural, history, op)
    assert answer['status'] == 'partial'
    assert all(term in answer['content'] for term in ('CCO', 'CCN', 'DILI', 'hERG', '不能', '人体'))
    assert ('未返回' in answer['content']) is missing
    if not missing:
        assert '权衡' in answer['content']
    assert _panel_read(natural, history, op, 'foreign')['status'] == 'not_calculated'
    assert WebTurnProjection(natural + '再预测 CCC 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


@pytest.mark.parametrize('missing', [False, True])
def test_experiment_priority_followup_preserves_admet_tradeoff(missing):
    from src.web.web_business import WebTurnProjection
    op = 'assess_experiment'
    data = []
    for index, smiles in enumerate(('CCO', 'CCN')):
        endpoints = {name: {'value': value, 'unit': '-', 'task_type': 'classification',
                            'category': 'Toxicity', 'source': 'admet_ai_model'}
                     for name, value in [('DILI', .1 - index * .05), ('hERG', .01 + index * .06)]
                     if not (missing and index == 1 and name == 'hERG')}
        data.append({'smiles': smiles, 'admet': {'model_version': 'v1', 'total_endpoints': len(endpoints), 'risk_count': 0,
                     'risk_threshold': .5, 'risk_endpoint_ids': [], 'endpoints': endpoints}})
    evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('admet_predictor', data, 'a')]}, '比较 CCO 和 CCN 的 ADMET。', SESSION)
    history = [{'user': '请预测 CCO 和 CCN 的 ADMET，比较它们的 hERG 和 DILI 风险。',
                'candidate_evidence': evidence}]
    query = '根据刚才的预测，哪个更值得优先做实验？为什么，还需要哪些实验？'
    answer = _panel_read(query, history, op)
    assert answer['status'] == 'partial'
    assert all(term in answer['content'] for term in ('CCO', 'CCN', 'DILI', 'hERG', '实验', '不能'))
    assert ('未返回' in answer['content']) is missing
    assert _panel_read(query, history, op, 'foreign')['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测 CCC 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


@pytest.mark.parametrize('query', [
    '对 CCO 做反向寻靶，列出排名第一的候选靶点',
    'Reverse target prediction for CCO and show rank 1 target, show top five',
    '只保留通过一致性检查的候选，按活性证据排序；解释另外的候选为何没有参与排序，不要改动原始预测。',
    '比较 CCO 和 CCN 的性质、ADMET 和 BuChE 活性，按可用证据排序',
])
def test_candidate_review_does_not_intercept_other_scientific_domains(query):
    from src.web.web_business import WebTurnProjection
    from src.web.result_readback import available_reads
    assert 'candidate_review' not in available_reads(WebTurnProjection(query, SESSION, []))


def observation(tool_name, data, evidence_id):
    return {
        "tool_name": tool_name,
        "status": "succeeded",
        "success": True,
        "data": data,
        "error": None,
        "quality": {"validated": True, "evidence_id": evidence_id,
                    "demo_mode": False, "fallback_used": False},
        "provenance": {"tool_name": tool_name, "input_digest": evidence_id,
                       "demo_mode": False, "fallback_used": False},
    }


@pytest.mark.parametrize('targets', ['BuChE 和 AChE', 'AChE 和 BuChE'])
def test_selectivity_request_explains_missing_ache_without_inventing_prediction(tmp_path, targets):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.test_activity_quantity_chat import QuantityModel, interpret
    from src.web.web_business import WebTurnProjection
    query = f'预测 CCO 对 {targets} 的抑制活性，并比较两者的选择性。'
    assert WebTurnProjection(query, SESSION, []).followup(enable_tools=True) is None
    model = QuantityModel([interpret(targets=targets.split(' 和 '))])
    store = SQLiteAgentStateStore(tmp_path / 'selectivity.sqlite')
    handler = make_web_handler([], store, model)
    answer, _ = run_web_turn(handler, query, [], SESSION)
    assert len(model.intent_calls) == 1
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)
    assert answer['status'] == 'rejected'
    assert all(word in answer['content'] for word in ('AChE', 'BuChE', '选择性', '未', '实验'))
    assert WebTurnProjection(query + '再计算 CCN 的 logP。', SESSION, []).followup(enable_tools=True) is None
    assert WebTurnProjection('预测 CCO 对 BuChE 的抑制活性。', SESSION, []).followup(enable_tools=True) is None


def _assert_no_early_answer(query):
    from src.web.web_business import WebTurnProjection
    assert WebTurnProjection(query, SESSION, []).followup(enable_tools=True) is None


@pytest.fixture
def convert_on_home(tmp_path):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.test_activity_quantity_chat import QuantityModel, interpret

    def convert(query, reading, output='pIC50'):
        quantity = 'IC50' if output == 'pIC50' else 'pIC50'
        model = QuantityModel([interpret(measurement=dict(quantity=quantity, reading=reading, output=output))])
        store = SQLiteAgentStateStore(tmp_path / 'conversion.sqlite')
        handler = make_web_handler([], store, model)
        answer, _ = run_web_turn(handler, query, [], SESSION)
        assert len(model.intent_calls) == 1
        assert not store.get_tool_executions(handler.web_turns[-1].trace_id)
        return answer

    return convert


@pytest.mark.parametrize(('value', 'expected'), [
    ('25 nM', '7.6021'), ('0.025 µM', '7.6021'), ('2.5e-8 M', '7.6021'),
])
def test_given_ic50_conversion_needs_no_molecule_or_tool(convert_on_home, value, expected):
    query = f'已知某实验测得 IC50 为 {value}，请计算对应的 pIC50 并给出换算公式。'
    answer = convert_on_home(query, value)
    assert answer['status'] == 'completed'
    assert expected in answer['content'] and 'log' in answer['content'] and '提供' in answer['content']
    _assert_no_early_answer(query + '再预测 CCO 的活性。')


@pytest.mark.parametrize('value', ['0 nM', '-1 nM'])
def test_given_ic50_conversion_rejects_nonpositive_value(convert_on_home, value):
    query = f'已知某实验测得 IC50 为 {value}，请计算对应的 pIC50 并给出换算公式。'
    answer = convert_on_home(query, value)
    assert answer['status'] == 'rejected' and '大于零' in answer['content']


@pytest.mark.parametrize(('relation', 'expected'), [
    ('大于', '<'), ('>', '<'), ('小于', '>'), ('<', '>'),
    ('大于等于', '≤'), ('>=', '≤'), ('小于等于', '≥'), ('<=', '≥'),
])
def test_ic50_limit_conversion_reverses_inequality_without_claiming_exact_value(convert_on_home, relation, expected):
    query = f'已知某实验测得 IC50 {relation} 25 nM，请计算对应的 pIC50 并给出换算公式。'
    answer = convert_on_home(query, relation + ' 25 nM')
    assert answer['status'] == 'completed'
    assert f'pIC50 {expected} −log' in answer['content']
    assert '7.6021' in answer['content'] and '限值' in answer['content']
    assert 'pIC50 = 7.6021' not in answer['content']
    _assert_no_early_answer(query + '再预测 CCO 的活性。')


def test_natural_ic50_limit_question_preserves_inequality(convert_on_home):
    query = '已知 IC50 大于 20 nM，对应的 pIC50 应该是多少？请说明不等号方向。'
    answer = convert_on_home(query, '大于 20 nM')
    assert answer['status'] == 'completed'
    assert 'pIC50 <' in answer['content'] and '7.6990' in answer['content']
    assert '限值' in answer['content'] and '精确测量值' in answer['content']
    _assert_no_early_answer(query + '再预测 CCO 的活性。')


@pytest.mark.parametrize(('unit', 'expected'), [('nM', '100'), ('µM', '0.1'), ('M', '1e-07')])
def test_given_pic50_converts_to_requested_concentration_without_structure(convert_on_home, unit, expected):
    query = f'已知实验测得 pIC50 为 7，请计算对应的 IC50（{unit}）并给出换算公式。'
    answer = convert_on_home(query, '7', unit)
    assert answer['status'] == 'completed'
    assert expected in answer['content'] and unit in answer['content'] and '提供' in answer['content']
    _assert_no_early_answer(query + '再预测 CCO 的活性。')


@pytest.mark.parametrize(('relation', 'inverse'), [('大于', '<'), ('小于等于', '≥'), ('>=', '≤')])
def test_given_pic50_limit_preserves_inequality(convert_on_home, relation, inverse):
    query = f'已知实验测得 pIC50 {relation} 7，请计算对应的 IC50（nM）并给出换算公式。'
    answer = convert_on_home(query, relation + ' 7', 'nM')
    assert answer['status'] == 'completed' and f'IC50 {inverse}' in answer['content']
    assert '限值' in answer['content'] and '100' in answer['content']


def test_given_pic50_extreme_value_is_not_rendered_as_zero_or_infinity(convert_on_home):
    query = '已知实验测得 pIC50 为 1000，请计算对应的 IC50（nM）并给出换算公式。'
    answer = convert_on_home(query, '1000', 'nM')
    assert answer['status'] == 'partial' and '范围' in answer['content']
    assert 'IC50 = 0' not in answer['content']


def test_logp_logd_followup_preserves_single_molecule_and_does_not_guess():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'property-trace', 'tool_result_sequence': [
        observation('property_calculator', [{'smiles': 'CCN', 'properties': {
            'molecular_weight': 45.08, 'logp': -0.035}}], 'properties')]}
    evidence = accepted_candidate_evidence(result, '计算 CCN 的 logP。', SESSION)
    query = '刚才的 logP 能直接当作这个分子在 pH 7.4 下的 logD 吗？为什么？'
    history = [{'candidate_evidence': evidence}]
    answer = _read_property(WebTurnProjection(query, SESSION, history), 'logd_evidence')
    assert answer['status'] == 'completed'
    assert all(word in answer['content'] for word in ('CCN', '-0.035', '不能', '离子', '未计算'))
    foreign = _read_property(WebTurnProjection(query, 'foreign', history), 'logd_evidence')
    assert foreign['status'] == 'not_calculated' and '-0.035' not in foreign['content']
    multiple = deepcopy(evidence)
    multiple['candidates'].append({'canonical_smiles': 'CCO', 'properties': {'logp': 1.2},
                                    'sources': [{'tool_name': 'property_calculator', 'evidence_id': 'other'}]})
    ambiguous = _read_property(WebTurnProjection(query, SESSION, [{'candidate_evidence': multiple}]), 'logd_evidence')
    assert ambiguous['status'] == 'partial' and '序号' in ambiguous['content'] and '-0.035' not in ambiguous['content']
    assert WebTurnProjection(query + '再计算 CCO 的 logP。', SESSION, history).followup(enable_tools=True) is None


def test_named_endpoint_followup_selects_matching_molecule_in_composite_evidence():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'composite', 'tool_result_sequence': [
        observation('admet_predictor', [{'smiles': 'CCO', 'admet': {
            'total_endpoints': 1, 'risk_count': 0, 'risk_threshold': 0.5,
            'risk_endpoint_ids': [], 'endpoints': {'hERG': {
                'value': 0.01059, 'unit': '-', 'task_type': 'classification',
                'category': 'Toxicity', 'source': 'admet_ai_model'}}}}], 'admet'),
        observation('property_calculator', [{'smiles': 'CCN', 'properties': {
            'molecular_weight': 45.08, 'logp': -0.035}}], 'properties')]}
    evidence = accepted_candidate_evidence(result, 'composite query', SESSION)
    history = [{'candidate_evidence': evidence}]
    answer = WebTurnProjection('刚才 CCO 的 hERG 预测值是多少？', SESSION, history).read_admet('value', ['hERG'], [2])
    assert answer['status'] == 'completed'
    assert 'CCO' in answer['content'] and '0.01059' in answer['content']
    missing = WebTurnProjection('刚才 CCN 的 hERG 预测值是多少？', SESSION, history).read_admet('value', ['hERG'], [2])
    assert missing['status'] == 'not_calculated' and '0.01059' not in missing['content']
    foreign = WebTurnProjection('刚才 CCO 的 hERG 预测值是多少？', 'foreign', history).read_admet('value', ['hERG'], [2])
    assert foreign['status'] == 'not_calculated' and '0.01059' not in foreign['content']
    extra = WebTurnProjection('刚才 CCO 的 hERG 预测值是多少？再预测 CCN 的 ADMET。', SESSION, history).followup(enable_tools=True)
    assert extra is None


def test_bbb_explanation_uses_only_previous_same_session_prediction():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'bbb-trace', 'tool_result_sequence': [
        observation('admet_predictor', [{'smiles': 'CCO', 'admet': {
            'total_endpoints': 1, 'risk_count': 0, 'risk_threshold': 0.5,
            'risk_endpoint_ids': [], 'endpoints': {'BBB_Martins': {
                'value': 0.811, 'unit': '-', 'task_type': 'classification',
                'source': 'admet_ai_model'}}}}], 'admet')]}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的血脑屏障通透性', SESSION)
    query = '刚才的血脑屏障预测分数是什么意思？能否说明该结果的局限？'
    history = [{'candidate_evidence': evidence}]
    projection = WebTurnProjection(query, SESSION, history)
    assert projection.followup(enable_tools=True) is None
    read = dict(field='explain', endpoints=['BBB_Martins'], positions=[])
    answer = projection.admet_read_result(read)
    assert answer['status'] == 'completed'
    assert all(word in answer['content'] for word in ('CCO', '0.811', '分类', '实测', '适用域', '实验'))
    assert projection.entry['candidate_evidence']['candidates'] == evidence['candidates']
    assert projection.entry['candidate_evidence']['read_focus'] == {'endpoints': ['BBB_Martins'], 'positions': [1]}
    foreign = WebTurnProjection(query, 'foreign', history).admet_read_result(read)
    assert foreign['status'] == 'not_calculated' and '0.811' not in foreign['content']
    missing = WebTurnProjection(query, SESSION, []).admet_read_result(read)
    assert missing['status'] == 'not_calculated' and '0.811' not in missing['content']
    multiple = deepcopy(evidence)
    multiple['candidates'].append(deepcopy(multiple['candidates'][0]))
    ambiguous = WebTurnProjection(query, SESSION, [{'candidate_evidence': multiple}]).admet_read_result(read)
    assert ambiguous['status'] == 'partial' and ambiguous['awaiting_admet_clarification']
    assert '0.811' not in ambiguous['content']
    assert WebTurnProjection(query + '再计算 CCN 的 logP。', SESSION, history).followup(enable_tools=True) is None


def test_named_herg_safety_followup_uses_immediately_preceding_endpoint():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'composite', 'tool_result_sequence': [
        observation('admet_predictor', [{'smiles': 'CCO', 'admet': {
            'total_endpoints': 1, 'risk_count': 0, 'risk_threshold': 0.5,
            'risk_endpoint_ids': [], 'endpoints': {'hERG': {
                'value': 0.01059, 'unit': '-', 'task_type': 'classification',
                'category': 'Toxicity', 'source': 'admet_ai_model'}}}}], 'admet'),
        observation('property_calculator', [{'smiles': 'CCN', 'properties': {
            'molecular_weight': 45.08, 'logp': -0.035}}], 'properties')]}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET 并计算 CCN 的 LogP', SESSION)
    query = '这个数值意味着 CCO 一定没有心脏毒性吗？还需要什么实验验证？'
    for prior in ('刚才 CCO 的 hERG 预测值是多少？', '报一下第一行 hERG 那栏。'):
        first = WebTurnProjection(prior, SESSION, [{'candidate_evidence': evidence}])
        assert first.read_admet('value', ['hERG'], [1])['status'] == 'completed'
        history = [first.entry]
        answer = _classification(WebTurnProjection(query, SESSION, history), 'hERG', 'validation')
        assert answer['status'] == 'completed'
        assert all(part in answer['content'] for part in ('CCO', '0.01059', '0.5', '不能', '实验'))
        wrong = _classification(WebTurnProjection(query.replace('CCO', 'CCN'), SESSION, history), 'hERG', 'validation')
        assert wrong['status'] != 'completed' and '0.01059' not in wrong['content']
        foreign = _classification(WebTurnProjection(query, 'foreign', history), 'hERG', 'validation')
        assert foreign['status'] != 'completed' and '0.01059' not in foreign['content']
        assert WebTurnProjection(query + '再预测 CCN 的 ADMET。', SESSION, history).followup(enable_tools=True) is None
    other = dict(evidence, read_focus=dict(positions=[1], endpoints=['AMES']))
    stale = _classification(WebTurnProjection(query, SESSION, [{'candidate_evidence': other}]), 'hERG', 'validation')
    assert stale['status'] != 'completed' and '0.01059' not in stale['content']


def test_previous_two_molecules_can_be_compared_by_verified_logp():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'compare-trace', 'tool_result_sequence': [
        observation('property_calculator', [
            {'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': -0.001}},
            {'smiles': 'CCN', 'properties': {'molecular_weight': 45.08, 'logp': -0.035}},
        ], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, 'compare CCO and CCN', SESSION)
    projection = WebTurnProjection('刚才两个分子中哪个 LogP 更高？', SESSION, [{'candidate_evidence': evidence}])
    answer = _read_property(projection)
    assert answer['status'] == 'completed'
    assert 'CCO' in answer['content'] and '-0.001' in answer['content'] and '-0.035' in answer['content']


def test_single_molecule_optimization_followup_uses_current_session_evidence():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'single-trace', 'tool_result_sequence': [
        observation('property_calculator', [{'smiles': 'CCO', 'properties': {
            'molecular_weight': 46.07, 'logp': -0.001, 'tpsa': 20.23}}], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, '计算 CCO 的性质', SESSION)
    history = [{'candidate_evidence': evidence}]
    query = '基于刚才的结果，这个分子在后续优化中应优先关注哪些性质？请说明依据和还需要哪些实验数据。'
    answer = _read_property(WebTurnProjection(query, SESSION, history), 'optimization_evidence')
    assert answer['status'] == 'partial'
    assert all(text in answer['content'] for text in ('CCO', '-0.001', '46.07', '靶点', '实验'))
    foreign = _read_property(WebTurnProjection(query, 'foreign', history), 'optimization_evidence')
    assert foreign['status'] != 'completed' and 'CCO' not in foreign['content']
    assert WebTurnProjection(query + '再预测 CCN 的活性。', SESSION, history).followup(enable_tools=True) is None
    result['tool_result_sequence'][0]['data'].append(
        {'smiles': 'CCN', 'properties': {'molecular_weight': 45.08, 'logp': -0.035}})
    multiple = accepted_candidate_evidence(result, '比较 CCO 和 CCN', SESSION)
    ambiguous = _read_property(WebTurnProjection(query, SESSION, [{'candidate_evidence': multiple}]), 'optimization_evidence')
    assert ambiguous['status'] == 'partial' and '序号' in ambiguous['content']
    assert 'CCO' not in ambiguous['content'] and 'CCN' not in ambiguous['content']


def test_lipophilicity_followup_uses_prior_calculated_logp():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'compare-trace', 'tool_result_sequence': [
        observation('property_calculator', [
            {'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': -0.001}},
            {'smiles': 'CCN', 'properties': {'molecular_weight': 45.08, 'logp': -0.035}},
        ], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, 'compare CCO and CCN', SESSION)
    answer = _read_property(WebTurnProjection('刚才哪个分子的亲脂性更高？依据是什么？', SESSION,
                               [{'candidate_evidence': evidence}]))
    assert answer['status'] == 'completed'
    assert 'CCO' in answer['content'] and '-0.001' in answer['content'] and '-0.035' in answer['content']
    assert 'LogP' in answer['content'] and '计算' in answer['content']


def test_two_candidate_lipophilicity_question_uses_prior_evidence():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'compare-trace', 'tool_result_sequence': [
        observation('property_calculator', [
            {'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': -0.001}},
            {'smiles': 'CCN', 'properties': {'molecular_weight': 45.08, 'logp': -0.035}},
        ], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, 'compare', SESSION)
    query = '这两个候选哪个更亲脂？各是多少？'
    comparison = WebTurnProjection(query, SESSION, [{'candidate_evidence': evidence}])
    answer = _read_property(comparison)
    assert answer['status'] == 'completed'
    assert all(value in answer['content'] for value in ('CCO', 'CCN', '-0.001', '-0.035'))
    assert '`CCO` 的计算LogP更高' in answer['content']
    assert WebTurnProjection(query + '再预测 CCO 的活性。', SESSION,
                             [{'candidate_evidence': evidence}]).followup(enable_tools=True) is None
    followup = _read_property(WebTurnProjection('这是否意味着它一定比另一个分子更容易口服吸收？', SESSION,
                                                  [comparison.entry]), 'oral_evidence')
    assert followup['status'] == 'completed' and '不能' in followup['content'] and 'CCO' in followup['content']


def test_candidate_lipophilicity_and_absorption_question_preserves_both_obligations():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'compare-trace', 'tool_result_sequence': [
        observation('property_calculator', [
            {'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': -0.001}},
            {'smiles': 'CCN', 'properties': {'molecular_weight': 45.08, 'logp': -0.035}},
        ], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, '生成两个候选并计算性质', SESSION)
    query = '刚才两个候选分子哪个更亲脂？这能证明它的口服吸收更好吗？'
    history = [{'candidate_evidence': evidence}]
    answer = _read_property(WebTurnProjection(query, SESSION, history), interpretation='oral_evidence')
    assert answer['status'] == 'completed'
    assert all(value in answer['content'] for value in ('CCO', 'CCN', '-0.001', '-0.035', '不能', '口服吸收', '溶解'))
    missing = _read_property(WebTurnProjection(query, 'foreign', history), interpretation='oral_evidence')
    assert missing['status'] == 'not_calculated' and '-0.001' not in missing['content']
    assert WebTurnProjection(query + '再预测 CCO 的活性。', SESSION, history).followup(enable_tools=True) is None


def _screen_request(criteria):
    return dict(source='candidate_review', operation='screen', criteria=criteria,
                positions=[], remaining='', scope='existing')


def _screen(view, criteria):
    from src.web.displayed_science import read_displayed
    return read_displayed(view, _screen_request(criteria))


def test_pi_screens_generated_candidates_with_current_design_and_last_criteria(tmp_path):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    import json
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_result_readback import ReadModel
    batch = _egfr_candidates()
    batch['query'] += '分子量 < 46 Da 且 logP < 1。'
    history = [{'candidate_evidence': batch}]
    before = deepcopy(batch)
    model = ReadModel(*[_screen_request(source) for source in ('design', 'current', 'last', 'design')])
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'screen.sqlite'), model)
    for index, (question, selected) in enumerate([
        ('照设计时给的分子量和 logP 两道门槛过一遍，逐项说明。', 'CCN'),
        ('Who passes both constraints? MW > 46 Da and logP < 1?', 'CCO'),
        ('刚那次筛下来谁留住了？', 'CCO'),
        ('还是按照最初的限制来，谁留下？', 'CCN'),
    ], 1):
        assert WebTurnProjection(question, SESSION, history).followup(enable_tools=True) is None
        answer, frames = run_web_turn(handler, question, history, SESSION)
        assert answer['status'] == 'completed', answer
        hits = [line for line in answer['content'].splitlines() if '；满足' in line]
        assert len(hits) == 1 and selected in hits[0], answer
        assert len(model.calls) == index and '"screen"' in model.calls[-1][0]['content']
        offered = json.loads(model.calls[-1][-1]['content'])['catalog']['candidate_review']
        assert offered['has_last_screen'] is (index > 1)
        assert '46.07' in answer['content'] and '45.08' in answer['content']
        assert not any(frame.get('tool_result_sequence') for frame in frames)
    assert before == batch


def test_screen_never_reuses_changed_inputs_or_unverified_thresholds():
    from src.web.web_business import WebTurnProjection
    from src.web.displayed_science import valid, catalog
    batch = _egfr_candidates()
    batch['query'] += '分子量 < 46 Da 且 logP < 1。'
    history = [{'candidate_evidence': batch}]
    view = WebTurnProjection('分子量 > 46 Da 且 logP < 1？', SESSION, history)
    assert not valid(dict(_screen_request('current'), threshold=40), catalog(view)['candidate_review'])
    assert _screen(view, 'design')['status'] == 'not_calculated'
    assert _screen(view, 'current')['status'] == 'completed'
    for change in ({'trace_id': 'other'}, {'session_id': 'foreign'}, {'generation_scope_verified': False}):
        swapped = {**view.entry, 'candidate_evidence': {**batch, **change}}
        result = _screen(WebTurnProjection('刚才筛选后呢？', SESSION, [swapped]), 'last')
        assert result['status'] == 'not_calculated' and '46.07' not in result['content']
    malformed = WebTurnProjection('分子量 > 46 kg 且 logP < 1？', SESSION, history)
    assert _screen(malformed, 'current')['status'] == 'not_calculated'


def test_screen_order_and_boundary_use_the_published_batch_and_unrounded_measurements():
    from src.web.web_business import WebTurnProjection
    batch = _egfr_candidates()
    batch['generated_order'] = ['CCN', 'CCO']
    batch['candidates'][0].update(properties={'molecular_weight': 46.07, 'logp': 1.0},
                                  raw_properties={'molecular_weight': 46.069998, 'logp': 1.0})
    question = '分子量 < 46.069999 Da 且 logP < 2？'
    view = WebTurnProjection(question, SESSION, [{'candidate_evidence': batch}])
    answer = _screen(view, 'current')
    assert answer['status'] == 'completed'
    assert '46.069999' in answer['content'] and '46.069998' in answer['content']
    assert answer['content'].index('CCN') < answer['content'].index('CCO')
    assert answer['content'].count('；满足') == 2
    view.entry['candidate_evidence']['generated_order'].reverse()
    repeat = _screen(WebTurnProjection('筛选完的有谁？', SESSION, [view.entry]), 'last')
    assert repeat['status'] == 'not_calculated'


def test_screen_rejects_disjunction_and_absent_conditions():
    from src.web.web_business import WebTurnProjection
    history = [{'candidate_evidence': _egfr_candidates()}]
    for query in ('MW < 46 Da, or logP > 1?', '分子量小于 46，或 logP 大于 1？', '哪些通过筛选？'):
        answer = _screen(WebTurnProjection(query, SESSION, history), 'current')
        assert answer['status'] == 'not_calculated'


def test_filter_result_followup_keeps_same_session_evidence():
    from src.web.web_business import WebTurnProjection
    original = '生成 2 个候选小分子，要求分子量小于 300 Da、logP 小于 3。'
    result = {'trace_id': 'filter-trace', 'tool_result_sequence': [
        observation('property_calculator', [
            {'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': 1.699}},
            {'smiles': 'CCN', 'properties': {'molecular_weight': 45.08, 'logp': 3.021}},
        ], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, original, SESSION)
    evidence['generation_scope_verified'] = True
    previous = '只保留满足我刚才分子量和 logP 条件的候选，并列出筛选结果。'
    first = WebTurnProjection(previous, SESSION, [{'candidate_evidence': evidence}])
    assert _screen(first, 'design')['status'] == 'completed'
    history = [first.entry]
    query = '筛选结果中满足条件的是哪个候选？'
    answer = _screen(WebTurnProjection(query, SESSION, history), 'last')
    assert answer['status'] == 'completed' and 'CCO' in answer['content']
    assert 'CCN' in answer['content'] and '不满足' in answer['content']
    assert _screen(WebTurnProjection(query, 'foreign', history), 'last')['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测 CCO 的活性。', SESSION, history).followup(enable_tools=True) is None


def test_filter_scope_requires_complete_identity_matched_generation():
    from src.web.property_constraints import generation_scope_matches
    from test_plain_design_constraints import _accepted_result
    result = _accepted_result()
    for row in result['tool_result_sequence'][1]['data']:
        row['properties']['logp'] = 1.0
    evidence = accepted_candidate_evidence(result, '生成两个候选，分子量小于300，logP小于3', SESSION)
    assert generation_scope_matches(result, evidence)
    result['tool_result_sequence'][1]['data'].pop()
    assert not generation_scope_matches(result, evidence)
    result = _accepted_result()
    result['tool_result_sequence'][0]['data']['candidates'][1]['canonical_smiles'] = 'CCC'
    assert not generation_scope_matches(result, evidence)


def test_prior_candidate_filter_uses_original_bounds_and_validated_properties():
    from src.web.web_business import WebTurnProjection
    original = '请生成 2 个候选小分子，要求分子量小于 300 Da、logP 小于 3。'
    result = {'trace_id': 'filter-trace', 'tool_result_sequence': [
        observation('property_calculator', [
            {'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': 1.699}},
            {'smiles': 'CCN', 'properties': {'molecular_weight': 45.08, 'logp': 3.021}},
        ], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, original, SESSION)
    evidence['generation_scope_verified'] = True
    query = '只保留满足我刚才分子量和 logP 条件的候选，并列出筛选结果。'
    history = [{'candidate_evidence': evidence}]
    answer = _screen(WebTurnProjection(query, SESSION, history), 'design')
    assert answer['status'] == 'completed'
    assert all(value in answer['content'] for value in ('CCO', 'CCN', '1.699', '3.021', '满足', '不满足'))
    assert _screen(WebTurnProjection(query, 'foreign', history), 'design')['status'] == 'not_calculated'
    near = deepcopy(evidence)
    near['candidates'][1]['properties']['logp'] = 3.0
    uncertain = _screen(WebTurnProjection(query, SESSION, [{'candidate_evidence': near}]), 'design')
    assert uncertain['status'] == 'partial' and '未验证' in uncertain['content']
    assert WebTurnProjection(query + '再预测 CCO 的活性。', SESSION, history).followup(enable_tools=True) is None


def test_new_threshold_filter_reuses_complete_candidate_evidence():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'filter-trace', 'tool_result_sequence': [
        observation('property_calculator', [
            {'smiles': 'CCO', 'properties': {'molecular_weight': 282.37, 'logp': 1.297}},
            {'smiles': 'CCN', 'properties': {'molecular_weight': 222.14, 'logp': 2.631}},
        ], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, '生成 2 个候选分子，计算分子量和 logP。', SESSION)
    evidence['generation_scope_verified'] = True
    history = [{'candidate_evidence': evidence}]
    query = '这两个候选里，哪些分子量低于 250 Da 且 LogP 低于 2.5？请列出各自数值和判断。'
    answer = _screen(WebTurnProjection(query, SESSION, history), 'current')
    assert answer['status'] == 'completed'
    assert all(value in answer['content'] for value in ('CCO', 'CCN', '282.37', '222.14', '1.297', '2.631', '没有候选'))
    assert answer['content'].count('不满足') == 2
    assert _screen(WebTurnProjection(query, 'foreign', history), 'current')['status'] == 'not_calculated'
    near = deepcopy(evidence)
    near['candidates'][0]['properties']['molecular_weight'] = 250.0
    near['candidates'][0]['properties']['logp'] = 2.0
    result = _screen(WebTurnProjection(query, SESSION, [{'candidate_evidence': near}]), 'current')
    assert result['status'] == 'partial' and '未验证' in result['content'] and '没有候选' not in result['content']
    assert WebTurnProjection(query + '再预测 CCO 活性。', SESSION, history).followup(enable_tools=True) is None


def test_optimization_choice_explains_limits_using_current_session_descriptors():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'choice-trace', 'tool_result_sequence': [
        observation('property_calculator', [
            {'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': -0.001, 'tpsa': 20.23}},
            {'smiles': 'CCN', 'properties': {'molecular_weight': 45.08, 'logp': -0.035, 'tpsa': 26.02}},
        ], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, '比较 CCO 和 CCN 的分子量、logP 和 TPSA。', SESSION)
    query = '根据刚才的性质，哪个分子更适合继续优化？还需要哪些证据？'
    answer = _read_property(WebTurnProjection(query, SESSION, [{'candidate_evidence': evidence}]),
                            'optimization_evidence', row_scope='all')
    assert answer['status'] == 'partial'
    assert all(value in answer['content'] for value in ('CCO', 'CCN', '46.07', '45.08', '-0.001', '-0.035', '20.23', '26.02'))
    assert all(value in answer['content'] for value in ('不能', '靶点', '活性', '实验'))
    assert _read_property(WebTurnProjection(query, 'other', [{'candidate_evidence': evidence}]),
                          'optimization_evidence', row_scope='all')['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测 CCO 的活性。', SESSION,
                             [{'candidate_evidence': evidence}]).followup(enable_tools=True) is None


def test_oral_absorption_followup_keeps_prior_comparison_context():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'compare-trace', 'tool_result_sequence': [
        observation('property_calculator', [
            {'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': -.001}},
            {'smiles': 'C1CC1', 'properties': {'molecular_weight': 42.08, 'logp': 1.17}},
        ], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, 'compare CCO and C1CC1', SESSION)
    query = '这是否意味着它一定比另一个分子更容易口服吸收？'
    prior = WebTurnProjection('哪一个更偏向油相？', SESSION, [{'candidate_evidence': evidence}])
    assert _read_property(prior)['status'] == 'completed'
    history = [prior.entry]
    answer = _read_property(WebTurnProjection(query, SESSION, history), 'oral_evidence')
    assert answer['status'] == 'completed'
    assert '不能' in answer['content'] and 'LogP' in answer['content'] and '吸收' in answer['content']
    assert 'C1CC1' in answer['content'] and '溶解' in answer['content']
    assert _read_property(WebTurnProjection(query, SESSION, []), 'oral_evidence')['status'] == 'not_calculated'
    assert _read_property(WebTurnProjection(query, 'foreign-session', history), 'oral_evidence')['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测 CCN 的活性。', SESSION, history).followup(enable_tools=True) is None


def _missing_turn(tmp_path, question, history, *proposals, enabled=True):
    from tests.agent.test_result_readback import MixedModel
    from src.agent.persistence import SQLiteAgentStateStore
    from src.agent.tools.admet_predictor import ADMETPredictor
    from tests.agent.test_admet_ai_integration import FakeBackend
    from tests.agent.test_browser_s02_context import RecordingProperties
    model = MixedModel(*proposals)
    props, backend = RecordingProperties(), FakeBackend()
    handler = make_web_handler([props, ADMETPredictor(backend=backend)],
                              SQLiteAgentStateStore(tmp_path / 'missing.sqlite'), model)
    try:
        result, frames = run_web_turn(handler, question, history, SESSION, enable_tools=enabled)
        return result, props.calls, [c[0] for c in backend.calls], model.calls
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize('question,source', [
    ('翻翻上回的单子，TPSA 最小的那位是谁？', 'descriptors'),
    ('Which entry had the lowest logP earlier?', 'descriptors'),
    ('单凭那次 DILI 打分，就能断言一定伤肝吗？', 'admet'),
    ('回看上次 ADMET 评估中的 BBB 分数。', 'admet'),
    ('第二个候选的 ADMET 评估里，hERG 是多少？', 'admet'),
    ('刚才两个分子中哪个 LogP 更高？', 'descriptors'),
    ('这说明这个分子一定没有肝毒性吗？', 'admet'),
])
def test_pi_identifies_a_missing_report_using_the_whole_request(tmp_path, question, source):
    import json
    previous = {'property_evidence': dict(session_id='other', canonical_smiles='CCN',
                                         trace_id='private-trace', evidence_id='e', logp=-.035)}
    result, props, predictions, calls = _missing_turn(tmp_path, question, [previous],
        dict(missing=source, remaining=''))
    assert len(calls) == 1 and 'unavailable' in calls[0][0]['content']
    payload = json.loads(calls[0][-1]['content'])
    assert payload['question'] == question and source in payload['unavailable']
    assert 'private-trace' not in str(calls) and 'CCN' not in result['content']
    assert '无法确认' in result['content'] and not props and not predictions, result
    assert result['status'] == ('partial' if source == 'admet' else 'not_calculated')


@pytest.mark.parametrize('question', [
    '哪个模型的准确率更高？',
    '请按分辨率列出最好的三个结构，哪个分辨率最高？',
    'Which option has the lowest cost?',
    '阿司匹林和布洛芬哪个口服生物利用度更高？再计算 CCO 的分子量。',
    'What is diligence?',
    'CCO 和 CCN 哪个 logP 更低？',
    '请预测 CCO 的 DILI。',
])
def test_new_inputs_and_unrelated_rankings_do_not_offer_a_missing_report(question):
    from src.web.result_readback import unavailable_sources
    from src.web.web_business import WebTurnProjection
    assert unavailable_sources(WebTurnProjection(question, SESSION, [])) == []


@pytest.mark.parametrize('question', [
    '请预测乙醇的 ADMET，重点查看 hERG 和肝毒性。',
    '请评估 BBB 穿透和 ADMET 风险',
    '请评估 hERG 和 ADMET 风险',
])
def test_unbound_admet_question_allows_pi_to_decline_a_missing_report(question):
    import asyncio
    from src.web.result_readback import review_unavailable, unavailable_sources
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_result_readback import ReadModel

    missing = unavailable_sources(WebTurnProjection(question, SESSION, []))
    assert missing == ['admet']
    model = ReadModel(dict(route='other'))
    assert asyncio.run(review_unavailable(model, 'native', question, missing, timeout_seconds=3,
                                         max_tokens=300, input_budget={'max_chars': 20000})) is None
    assert len(model.calls) == 1


def test_owned_read_cannot_supply_metrics_to_an_independent_new_calculation(tmp_path):
    rows = [dict(smiles='CCN', properties=dict(molecular_weight=45.08, logp=-.035)),
            dict(smiles='CO', properties=dict(molecular_weight=32.04, logp=-.391))]
    evidence = accepted_candidate_evidence(dict(trace_id='compare',
        tool_result_sequence=[observation('property_calculator', rows, 'p')]), 'compare', SESSION)
    work = '另算 CCO 的分子量。'
    read = dict(source='descriptors', operation='highest', field='logp', include_values=True,
                positions=[], scope='existing', remaining=work, remaining_kind='work')
    history = [{'candidate_evidence': evidence}]
    result, props, predictions, calls = _missing_turn(tmp_path, '刚才两个分子中哪个 LogP 更高？' + work,
        history, read,
        dict(extrema=[dict(clause=0, field='logp', order='max')]),
        dict(intent='work', read_ref='刚才两个分子中哪个 LogP 更高？', remaining=work, row_ref='', position=0))
    assert 'CCN' in result['content'] and 'CCO' in result['content'], result
    assert props == ['CCO'] and not predictions
    assert history[-1]['property_evidence']['requested_metrics'] == ['mw']
    assert 'unavailable' not in calls[0][-1]['content']


@pytest.mark.parametrize('prefix,source,work,expected', [
    ('我记不清了，哪位入选者的 TPSA 最低？', 'descriptors', '另算 CCO 的分子量。', (['CCO'], [])),
    ('单凭那次 DILI 打分能断定伤肝吗？', 'admet', '计算 CCO 的分子量。', (['CCO'], [])),
    ('刚才两个分子中哪个分子量更大？', 'descriptors', '再预测 CCO 的 ADMET。', ([], [['CCO']])),
])
def test_unavailable_reference_keeps_only_independently_confirmed_work(tmp_path, prefix, source, work, expected):
    history = []
    result, props, predictions, calls = _missing_turn(tmp_path, prefix + work, history,
        dict(missing=source, remaining=work), dict(intent='work', read_ref=prefix, remaining=work, row_ref='', position=0))
    assert len(calls) == 2 and 'review_read_request' in calls[1][0]['content'], result
    assert result['status'] == 'partial' and '无法确认' in result['content'] and 'CCO' in result['content'], result
    assert (props, predictions) == expected
    if props:
        assert history[-1]['property_evidence']['requested_metrics'] == ['mw']


@pytest.mark.parametrize('tail,proposal,review,enabled', [
    ('计算 CCO 的分子量。', '计算 CCN 的分子量。', 'work', True),
    ('计算 CCO 的分子量。', '计算 CCO 的分子量。', 'clarify', True),
    ('不要计算 CCO 的分子量。', '计算 CCO 的分子量。', 'work', True),
    ('如果是第一项，计算 CCO 的分子量。', '计算 CCO 的分子量。', 'work', True),
    ('计算 CCO 的分子量。', '计算 CCO 的分子量。', 'work', False),
    ('预测它的 ADMET。', '预测它的 ADMET。', 'work', True),
])
def test_missing_report_does_not_grant_permission_for_a_rewritten_or_dependent_action(
        tmp_path, tail, proposal, review, enabled):
    question = '刚才两个分子中哪个分子量更大？' + tail
    result, props, predictions, calls = _missing_turn(tmp_path, question, [],
        dict(missing='descriptors', remaining=proposal),
        dict(intent=review, remaining=proposal, row_ref='', position=0), enabled=enabled)
    assert calls and result['status'] != 'completed' and not props and not predictions, result


@pytest.mark.parametrize('query', [
    '刚才两个分子中哪个 LogP 更高？',
    '刚才这两个分子中哪个的分子量更高？各是多少？',
])
@pytest.mark.parametrize('history', [[], [{'candidate_evidence': {'session_id': 'foreign', 'candidates': []}}]])
def test_previous_comparison_never_uses_foreign_or_missing_evidence(tmp_path, query, history):
    result, props, predictions, calls = _missing_turn(tmp_path, query, history, dict(missing='descriptors', remaining=''))
    assert result['status'] == 'not_calculated' and not props and not predictions and len(calls) == 1


def test_oral_absorption_followup_uses_verified_single_candidate():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'property-trace', 'tool_result_sequence': [
        observation('property_calculator', [
            {'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': -0.001}},
        ], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, '计算 CCO 的性质', SESSION)
    query = '根据刚才的结果，能否断定这个分子口服吸收良好？还需要哪些实验来验证？'
    projection = WebTurnProjection(query, SESSION, [{'candidate_evidence': evidence}])
    answer = _read_property(projection, 'oral_evidence')
    assert answer['status'] == 'completed'
    assert 'CCO' in answer['content'] and '不能' in answer['content']
    assert '溶解度' in answer['content'] and '渗透' in answer['content']
    assert projection.entry['candidate_evidence'] == evidence


def test_oral_absorption_natural_followup_uses_verified_single_candidate():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'property-trace', 'tool_result_sequence': [
        observation('property_calculator', [
            {'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': -0.001}},
        ], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, '计算 CCO 的性质', SESSION)
    query = '这些数值能保证这个分子口服吸收好吗？为什么？'
    answer = _read_property(WebTurnProjection(query, SESSION, [{'candidate_evidence': evidence}]), 'oral_evidence')
    assert answer['status'] == 'completed'
    assert 'CCO' in answer['content'] and '不能' in answer['content']
    assert '溶解度' in answer['content'] and '渗透' in answer['content']
    assert WebTurnProjection(query + '再预测 CCN 的活性。', SESSION, []).followup(enable_tools=True) is None
    assert _read_property(WebTurnProjection(query, 'other', [{'candidate_evidence': evidence}]), 'oral_evidence')['status'] == 'not_calculated'


def test_oral_absorption_followup_does_not_reuse_missing_foreign_or_multiple_candidates():
    from src.web.web_business import WebTurnProjection
    query = '根据刚才的结果，能否断定这个分子口服吸收良好？还需要哪些实验来验证？'
    for history in ([], [{'candidate_evidence': {'session_id': 'foreign', 'candidates': []}}],
                    [{'candidate_evidence': {'session_id': SESSION, 'candidates': [{}, {}]}}]):
        answer = _read_property(WebTurnProjection(query, SESSION, history), 'oral_evidence')
        assert answer['status'] == 'not_calculated'
    mixed = query + '再预测 CCN 的活性。'
    assert WebTurnProjection(mixed, SESSION, []).followup(enable_tools=True) is None


def test_bioavailability_followup_distinguishes_classification_from_percentage():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'admet-trace', 'tool_result_sequence': [observation('admet_predictor', [{
        'smiles': 'CCO', 'admet': {'total_endpoints': 0, 'risk_count': 0,
            'risk_endpoint_ids': [], 'endpoints': {'Bioavailability_Ma': {
                'value': .8729, 'unit': '-', 'task_type': 'classification',
                'category': 'Absorption', 'source': 'admet_ai_model'}}}}], 'admet-evidence')]}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET', SESSION)
    query = 'Bioavailability_Ma 的预测值具体是什么意思？能直接当作口服生物利用度百分比吗？'
    projection = WebTurnProjection(query, SESSION, [{'candidate_evidence': evidence}])
    assert projection.followup(enable_tools=True) is None
    read = dict(field='explain', endpoints=['Bioavailability_Ma'], positions=[])
    answer = projection.admet_read_result(read)
    assert answer['status'] == 'completed'
    assert '0.8729' in answer['content'] and '分类' in answer['content']
    assert '不能' in answer['content'] and '百分比' in answer['content']
    assert WebTurnProjection(query, SESSION, []).admet_read_result(read)['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测 CCN 的活性。', SESSION, []).followup(enable_tools=True) is None


def test_dili_followup_reuses_endpoint_value_and_recorded_threshold():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'admet-trace', 'tool_result_sequence': [
        observation('admet_predictor', [{
            'smiles': 'CCO', 'admet': {'total_endpoints': 27, 'risk_count': 1,
                'risk_threshold': 0.5, 'risk_endpoint_ids': ['DILI'],
                'endpoints': {'DILI': {'name': 'Drug Induced Liver Injury', 'value': 0.72,
                    'task_type': 'classification', 'category': 'Toxicity', 'source': 'admet_ai_model'}}},
        }], 'admet-evidence')]}
    evidence = accepted_candidate_evidence(result, '预测乙醇（SMILES: CCO）的 ADMET。', SESSION)
    query = '刚才肝损伤风险提示的预测值和判定阈值分别是多少？这能证明乙醇会导致肝损伤吗？'
    answer = _classification(WebTurnProjection(query, SESSION, [{'candidate_evidence': evidence}]), 'DILI', 'outcome', '乙醇')
    assert answer['status'] == 'completed'
    assert '0.72' in answer['content'] and '0.5' in answer['content']
    assert '不能证明' in answer['content'] and '预测' in answer['content']
    wrong = query.replace('乙醇', '阿司匹林')
    assert _classification(WebTurnProjection(wrong, SESSION, [{'candidate_evidence': evidence}]), 'DILI', 'outcome', '阿司匹林')['status'] != 'completed'
    result['tool_result_sequence'][0]['data'][0]['admet'].pop('risk_threshold')
    missing = accepted_candidate_evidence(result, '预测乙醇（SMILES: CCO）的 ADMET。', SESSION)
    assert _classification(WebTurnProjection(query, SESSION, [{'candidate_evidence': missing}]), 'DILI', 'outcome', '乙醇')['status'] != 'completed'


def test_dili_score_question_uses_matching_prior_prediction():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'admet-trace', 'tool_result_sequence': [observation('admet_predictor', [{
        'smiles': 'CCO', 'admet': {'total_endpoints': 1, 'risk_count': 1, 'risk_threshold': 0.5,
            'risk_endpoint_ids': ['DILI'], 'endpoints': {'DILI': {
                'name': 'Drug Induced Liver Injury', 'value': 0.8548, 'unit': '-',
                'task_type': 'classification', 'category': 'Toxicity', 'source': 'admet_ai_model'}}}}], 'e1')]}
    evidence = accepted_candidate_evidence(result, '预测乙醇（CCO）的 ADMET。', SESSION)
    history = [{'candidate_evidence': evidence}]
    query = 'DILI 的 0.8548 是不是说明乙醇一定会导致肝损伤？'
    answer = _classification(WebTurnProjection(query, SESSION, history), 'DILI', 'outcome', '乙醇')
    assert answer['status'] == 'completed'
    assert all(term in answer['content'] for term in ('0.8548', '0.5', '分类', '不能证明'))
    assert '概率' not in answer['content'] and '罕见' not in answer['content']
    for wrong in (query.replace('乙醇', '阿司匹林'), query.replace('0.8548', '0.2')):
        assert _classification(WebTurnProjection(wrong, SESSION, history), 'DILI', 'outcome', '阿司匹林' if '阿司匹林' in wrong else '乙醇')['status'] == 'partial'
    assert _classification(WebTurnProjection(query, SESSION, []), 'DILI', 'outcome', '乙醇')['status'] == 'partial'
    assert WebTurnProjection(query + '再预测 CCN 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


def test_dili_followup_does_not_claim_certain_human_harm():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'admet-trace', 'tool_result_sequence': [observation('admet_predictor', [{
        'smiles': 'CCO', 'admet': {'total_endpoints': 1, 'risk_count': 1, 'risk_threshold': 0.5,
            'risk_endpoint_ids': ['DILI'], 'endpoints': {'DILI': {
                'name': 'Drug Induced Liver Injury', 'value': 0.8548, 'unit': '-',
                'task_type': 'classification', 'category': 'Toxicity', 'source': 'admet_ai_model'}}}}], 'e1')]}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET。', SESSION)
    query = '刚才的 DILI 分数是否意味着这个分子一定会导致人体肝损伤？还需要哪些实验来验证？'
    answer = _classification(WebTurnProjection(query, SESSION, [{'candidate_evidence': evidence}]), 'DILI', 'validation', '')
    assert answer['status'] == 'completed'
    assert all(term in answer['content'] for term in ('0.8548', '0.5', '不能', '实验'))
    assert not answer['content'].startswith('不会')
    foreign = _classification(WebTurnProjection(query, 'foreign', [{'candidate_evidence': evidence}]), 'DILI', 'validation', '')
    assert foreign['status'] != 'completed' and '0.8548' not in foreign['content']
    assert WebTurnProjection(query + '再预测 CCN 的 ADMET。', SESSION, []).followup(enable_tools=True) is None


def test_prior_solubility_and_dili_explanation_uses_validated_evidence():
    from src.web.web_business import WebTurnProjection
    read = _admet_read('explain', 'Solubility_AqSolDB', 'DILI')
    endpoints = {
        'Solubility_AqSolDB': {'value': -1.4192, 'unit': 'log(mol/L)', 'task_type': 'regression', 'source': 'admet_ai_model'},
        'DILI': {'value': .85481, 'unit': '-', 'task_type': 'classification', 'category': 'Toxicity', 'source': 'admet_ai_model'},
    }
    result = {'trace_id': 'admet-trace', 'tool_result_sequence': [observation('admet_predictor', [{
        'smiles': 'CCO', 'admet': {'total_endpoints': 2, 'risk_count': 1, 'risk_threshold': .5,
            'risk_endpoint_ids': ['DILI'], 'endpoints': endpoints}}], 'e1')]}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET。', SESSION)
    query = '刚才的水溶解度 -1.419 log(mol/L) 和肝毒性 0.8548 分别代表什么？能否将它们当作实验值或人体发生肝损伤的概率？'
    history = [{'candidate_evidence': evidence}]
    answer = WebTurnProjection(query, SESSION, history).admet_read_result(read)
    assert answer['status'] == 'completed'
    assert all(term in answer['content'] for term in ('-1.419', 'log(mol/L)', '0.8548', '分类', '实验', '概率', '不能'))
    natural = '刚才的水溶解度和肝毒性分别代表什么？这些能当作实验值或人体发生肝损伤的概率吗？'
    assert WebTurnProjection(natural, SESSION, history).admet_read_result(read)['status'] == 'completed'
    mismatch = WebTurnProjection(query.replace('0.8548', '0.2'), SESSION, history).admet_read_result(read)
    assert mismatch['status'] == 'partial' and '不一致' in mismatch['content']
    foreign = WebTurnProjection(query, 'foreign', history).admet_read_result(read)
    assert foreign['status'] == 'not_calculated' and '0.8548' not in foreign['content']
    assert WebTurnProjection(query + '再预测 CCN 的 ADMET。', SESSION, history).followup(enable_tools=True) is None
    endpoints.pop('DILI')
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET。', SESSION)
    missing = WebTurnProjection(query, SESSION, [{'candidate_evidence': evidence}]).admet_read_result(read)
    assert missing['status'] == 'partial' and 'DILI' in missing['content'] and '未返回' in missing['content']


def test_prior_admet_endpoint_list_reports_missing_without_reprediction():
    from src.web.web_business import WebTurnProjection
    endpoints = {
        'Solubility_AqSolDB': {'value': -1.42, 'unit': 'log(mol/L)', 'task_type': 'regression', 'source': 'admet_ai_model'},
        'DILI': {'value': .85, 'unit': '-', 'task_type': 'classification', 'category': 'Toxicity', 'source': 'admet_ai_model'},
    }
    result = {'trace_id': 'admet-trace', 'tool_result_sequence': [observation('admet_predictor', [{
        'smiles': 'CCO', 'admet': {'total_endpoints': 2, 'risk_count': 1, 'risk_threshold': .5,
            'risk_endpoint_ids': ['DILI'], 'endpoints': endpoints}}], 'e1')]}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET。', SESSION)
    question = '上一轮结果中溶解度、肝毒性和 hERG 分别是多少？哪些指标缺失？不要重新预测。'
    history = [{'candidate_evidence': evidence}]
    answer = WebTurnProjection(question, SESSION, history).read_admet('value', [], [])
    assert answer['status'] == 'partial'
    assert all(value in answer['content'] for value in ('CCO', '-1.42', 'log(mol/L)', '0.85', 'hERG', '未返回'))
    water_question = question.replace('溶解度', '水溶解度')
    water_answer = WebTurnProjection(water_question, SESSION, history).read_admet('value', [], [])
    assert water_answer['status'] == 'partial' and '-1.42' in water_answer['content']
    endpoints['hERG'] = {'value': .003, 'unit': '-', 'task_type': 'classification',
                         'category': 'Toxicity', 'source': 'admet_ai_model'}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET。', SESSION)
    complete = WebTurnProjection(question, SESSION, [{'candidate_evidence': evidence}]).read_admet('value', [], [])
    assert complete['status'] == 'completed' and '均已返回' in complete['content']
    assert WebTurnProjection(question, 'foreign', history).read_admet('value', [], [])['status'] == 'not_calculated'
    assert WebTurnProjection(question + '再预测 CCN 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


@pytest.mark.parametrize('query,columns,field', [
    ('刚才的 hERG 和 DILI 预测值分别是多少？这些结果能证明该分子对人体安全吗？',
     ['hERG', 'DILI'], 'screening'),
    ('能说对人体安全吗？把刚才 DILI、hERG 两栏的读数也摆出来。',
     ['DILI', 'hERG'], 'assess_outcome'),
    ('刚才的 hERG 和 AMES 预测值分别是多少？这些结果能证明该分子对人体安全吗？',
     ['hERG', 'AMES'], 'screening'),
])
def test_multiple_endpoint_safety_followup_uses_only_prior_model_records(tmp_path, query, columns, field):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    from src.web.web_business import WebTurnProjection
    endpoints = {name: {'name': name, 'value': value, 'unit': '-', 'task_type': 'classification',
                        'category': 'Toxicity', 'source': 'admet_ai_model'}
                 for name, value in [('hERG', .003373), ('DILI', .8548)]}
    result = {'trace_id': 'admet-trace', 'tool_result_sequence': [observation('admet_predictor', [{
        'smiles': 'CCO', 'admet': {'total_endpoints': 2, 'risk_count': 1, 'risk_threshold': .5,
            'risk_endpoint_ids': ['DILI'], 'endpoints': endpoints}}], 'e1')]}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET。', SESSION)
    history = [{'candidate_evidence': evidence}]
    # A provider can list known columns in table order instead of request order.
    read = dict(source='admet', field=field, positions=[1], endpoints=columns[::-1], scope='existing', remaining='')
    if field == 'screening':
        read.update(inference='outcome', subject_ref='')
    else:
        read['judgment'] = '对人体安全'
    model = ReadModel(read)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'safety.sqlite'), model)
    try:
        answer, frames = run_web_turn(handler, query, history, SESSION)
        assert len(model.calls) == 1 and 'read_displayed_result' in model.calls[0][0]['content']
        assert not any(f.get('tool_result_sequence') or f.get('phase') == 'running' for f in frames)
    finally:
        handler.agent_system.tool_registry.close()
    body = answer['content']
    assert all(term in body for term in ('CCO', 'hERG', '0.003373', '不能')), answer
    assert body.index(columns[0]) < body.index(columns[1])
    assert '候选间' not in body
    if 'AMES' in columns:
        assert answer['status'] == 'partial' and 'AMES 未返回可核对的预测值' in body, answer
        assert '0.8548' not in body
    else:
        assert answer['status'] == 'completed' and 'DILI' in body and '0.8548' in body
    foreign = WebTurnProjection(query, 'foreign', history).admet_read_result(read)
    assert foreign['status'] == 'not_calculated' and '0.8548' not in foreign['content']
    assert WebTurnProjection(query + '再预测 CCN 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


@pytest.mark.parametrize('proposal', [['DILI'], ['hERG', 'DILI']])
def test_published_schema_identifies_missing_columns_without_replacing_evidence(monkeypatch, proposal):
    from src.web.web_business import WebTurnProjection
    from src.admet import backend
    monkeypatch.setattr(backend, 'prediction_endpoint_ids', lambda _: ['AMES', 'DILI', 'hERG', 'Other'])
    endpoints = {key: dict(value=value, source='admet_ai_model', task_type='classification',
                           category='Toxicity', unit='-') for key, value in [('DILI', .82), ('hERG', .37)]}
    record = {'smiles': 'CCO', 'admet': {'total_endpoints': 2, 'endpoints': endpoints, 'risk_count': 1,
                                         'risk_endpoint_ids': ['DILI'], 'risk_threshold': .5}}
    result = dict(trace_id='read', tool_result_sequence=[observation('admet_predictor', [record], 'e1')])
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET。', SESSION)
    question = '这份记录里 AMES、DILI 各打了多少分？足以说明没有人体风险了吗？'
    view = WebTurnProjection(question, SESSION, [{'candidate_evidence': evidence}])
    answer = view.admet_read_result(dict(field='assess_outcome', positions=[1], endpoints=proposal,
                                         judgment='没有人体风险'))
    assert answer['status'] == 'partial' and 'AMES 未返回' in answer['content'], answer
    assert answer['content'].index('AMES') < answer['content'].index('DILI')
    assert '0.82' in answer['content'] and '0.37' not in answer['content']
    assert 'Other' not in answer['content']


@pytest.mark.parametrize('value,hit,expected', [(0.72, True, '命中'), (0.2, False, '未命中')])
def test_dili_short_question_uses_matching_session_endpoint(value, hit, expected):
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'admet-trace', 'tool_result_sequence': [
        observation('admet_predictor', [{'smiles': 'CCO', 'admet': {
            'total_endpoints': 27, 'risk_count': int(hit), 'risk_threshold': 0.5,
            'risk_endpoint_ids': ['DILI'] if hit else [],
            'endpoints': {'DILI': {'name': 'Drug Induced Liver Injury', 'value': value,
                'task_type': 'classification', 'category': 'Toxicity', 'source': 'admet_ai_model'}}}}], 'e1')]}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET。', SESSION)
    query = 'DILI 的预测值是多少？阈值是多少？'
    assert 'dili_risk' not in evidence['candidates'][0]['admet']
    def check(history):
        return WebTurnProjection(query, SESSION, history).read_admet('screening', ['DILI'], [])
    answer = check([{'candidate_evidence': evidence}])
    assert answer['status'] == 'completed' and str(value) in answer['content']
    assert '0.5' in answer['content'] and expected in answer['content']
    assert check([])['status'] != 'completed'
    assert WebTurnProjection(query + '再预测 CCN 的 ADMET。', SESSION,
                             [{'candidate_evidence': evidence}]).followup(enable_tools=True) is None
    result['tool_result_sequence'][0]['data'][0]['admet']['risk_endpoint_ids'] = [] if hit else ['DILI']
    inconsistent = accepted_candidate_evidence(result, '预测 CCO 的 ADMET。', SESSION)
    assert check([{'candidate_evidence': inconsistent}])['status'] == 'partial'


def test_admet_endpoint_followup_uses_endpoint_specific_semantics():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'admet-trace', 'tool_result_sequence': [
        observation('admet_predictor', [{'smiles': 'CCO', 'admet': {
            'total_endpoints': 1, 'risk_count': 0, 'risk_threshold': 0.5, 'risk_endpoint_ids': [],
            'endpoints': {
                'AMES': {'name': 'AMES', 'value': 0.12, 'unit': '-', 'task_type': 'classification',
                         'category': 'Toxicity', 'source': 'admet_ai_model'},
                'BBB_Martins': {'name': 'BBB', 'value': 0.81, 'unit': '-', 'task_type': 'classification',
                                'category': 'Distribution', 'source': 'admet_ai_model'},
                'Solubility': {'name': 'Solubility', 'value': -2.3, 'unit': 'log mol/L', 'task_type': 'regression',
                               'category': 'Physicochemical', 'source': 'admet_ai_model'},
            }}}], 'e1')]}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET。', SESSION)
    history = [{'candidate_evidence': evidence}]
    def ask(endpoint):
        return WebTurnProjection(f'{endpoint} 的预测值是多少？阈值是多少？', SESSION, history).read_admet(
            'screening', [endpoint], [])
    ames = ask('AMES')
    assert ames['status'] == 'completed' and '0.12' in ames['content'] and '0.5' in ames['content']
    assert '未命中' in ames['content']
    for endpoint in ('BBB_Martins', 'Solubility'):
        answer = ask(endpoint)
        assert answer['status'] == 'partial' and '阈值' in answer['content']
        assert '0.5' not in answer['content'] and '无法判断' in answer['content']
    assert ask('UNKNOWN')['status'] == 'partial'
    assert WebTurnProjection('AMES 的预测值是多少？阈值是多少？', SESSION, []).read_admet('screening', ['AMES'], [])['status'] != 'completed'
    assert WebTurnProjection('AMES 的预测值是多少？阈值是多少？再预测 CCN 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


def test_two_molecule_herg_followup_reuses_session_values_without_claiming_human_safety():
    from src.web.web_business import WebTurnProjection
    rows = []
    for smiles, value in [('CCO', 0.01059), ('CCN', 0.07479)]:
        rows.append({'smiles': smiles, 'admet': {
            'model_version': 'v-test', 'total_endpoints': 1, 'risk_count': 0, 'risk_threshold': 0.5, 'risk_endpoint_ids': [],
            'endpoints': {'hERG': {'value': value, 'unit': '-', 'task_type': 'classification',
                                    'category': 'Toxicity', 'source': 'admet_ai_model'}}}})
    result = {'trace_id': 'batch', 'tool_result_sequence': [observation('admet_predictor', rows, 'e1')]}
    evidence = accepted_candidate_evidence(result, '比较 CCO 和 CCN 的 hERG。', SESSION)
    query = '根据刚才的结果，这两个分子的 hERG 预测有何差异？这些数值能否说明哪一个在人体中更安全？'
    history = [{'candidate_evidence': evidence}]
    short_query = '刚才这两个分子哪个 hERG 预测值更高？'
    for field, direction, winner, other, claim in (
            ('highest', '高', 'CCN', 'CCO', '更不安全'), ('lowest', '低', 'CCO', 'CCN', '更安全')):
        projection = WebTurnProjection(short_query.replace('更高', '更' + direction), SESSION, history)
        assert projection.followup(enable_tools=True) is None
        answer = projection.read_admet(field, ['hERG'], [])
        assert answer['status'] == 'completed'
        assert all(part in answer['content'] for part in ('CCO', 'CCN', '0.01059', '0.07479', '最' + direction + '为 ' + winner))
        follow = WebTurnProjection(f'那是不是说明它在人体中{claim}？', SESSION, [projection.entry])
        assert follow.followup(enable_tools=True) is None
        safety = follow.read_admet('assess_outcome', [], [], judgment=claim)
        assert safety['status'] == 'completed' and '不能' in safety['content']
        assert winner in safety['content'] and other not in safety['content']
    assert WebTurnProjection(short_query + '再预测 CCC 的 ADMET。', SESSION, history).followup(enable_tools=True) is None

    def comparison(owner):
        view = WebTurnProjection(query, owner, history)
        assert view.followup(enable_tools=True) is None
        return view.read_admet('compare', ['hERG'], [1, 2], judgment='在人体中更安全')
    answer = comparison(SESSION)
    assert answer['status'] == 'completed'
    assert all(part in answer['content'] for part in ('CCO', 'CCN', '0.01059', '0.07479', '不能', '人体', '最高为 CCN'))
    assert comparison('other-session')['status'] != 'completed'
    assert WebTurnProjection(query + '再预测 CCC 的 ADMET。', SESSION, history).followup(enable_tools=True) is None
    evidence['candidates'][1]['admet']['endpoints'].pop('hERG')
    assert comparison(SESSION)['status'] != 'completed'


@pytest.mark.parametrize('value,hit', [(0.2, False), (0.7, True)])
@pytest.mark.parametrize('query', [
    '这个 hERG 预测值是否说明该分子一定没有心脏毒性？',
    '这个结果是不是说明它对心脏是安全的？',
])
def test_herg_safety_question_uses_verified_current_session_evidence(value, hit, query):
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'herg-trace', 'tool_result_sequence': [
        observation('admet_predictor', [{'smiles': 'CCO', 'admet': {
            'total_endpoints': 1, 'risk_count': int(hit), 'risk_threshold': .5,
            'risk_endpoint_ids': ['hERG'] if hit else [],
            'endpoints': {'hERG': {'value': value, 'unit': '-', 'task_type': 'classification',
                                   'category': 'Toxicity', 'source': 'admet_ai_model'}}}}], 'herg-evidence')]}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 hERG 毒性。', SESSION)
    history = [{'candidate_evidence': evidence}]
    answer = _classification(WebTurnProjection(query, SESSION, history), 'hERG', 'outcome', '')
    assert answer['status'] == 'completed'
    assert all(part in answer['content'] for part in ('CCO', str(value), '0.5', '不能', '心脏毒性', '实验'))
    assert ('命中' if hit else '未命中') in answer['content']
    assert _classification(WebTurnProjection(query, 'foreign', history), 'hERG', 'outcome', '')['status'] != 'completed'
    missing = _classification(WebTurnProjection(query, SESSION, []), 'hERG', 'outcome', '')
    assert missing is None or missing['status'] != 'completed'
    assert WebTurnProjection(query + '再预测 CCN 的 ADMET。', SESSION, history).followup(enable_tools=True) is None
    if 'hERG' not in query:
        ambiguous = {**evidence, 'query': '预测 CCO 的 ADMET。'}
        assert _classification(WebTurnProjection(query, SESSION, [{'candidate_evidence': ambiguous}]), 'hERG', 'outcome', '')['status'] != 'completed'


@pytest.mark.parametrize('value,hit', [(0.2, False), (0.7, True)])
def test_named_herg_low_score_does_not_imply_cardiac_safety(value, hit):
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'herg-trace', 'tool_result_sequence': [
        observation('admet_predictor', [{'smiles': 'CCO', 'admet': {
            'total_endpoints': 1, 'risk_count': int(hit), 'risk_threshold': .5,
            'risk_endpoint_ids': ['hERG'] if hit else [],
            'endpoints': {'hERG': {'value': value, 'unit': '-', 'task_type': 'classification',
                                   'category': 'Toxicity', 'source': 'admet_ai_model'}}}}], 'herg-evidence')]}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET，列出 hERG。', SESSION)
    history = [{'candidate_evidence': evidence}]
    query = '这个 hERG 预测值很低，是不是说明 CCO 对人体心脏安全？'
    answer = _classification(WebTurnProjection(query, SESSION, history), 'hERG', 'outcome', '')
    assert answer['status'] == 'completed'
    assert all(term in answer['content'] for term in ('CCO', str(value), '0.5', '不能', '实验'))
    assert ('命中' if hit else '未命中') in answer['content']
    assert _classification(WebTurnProjection(query.replace('CCO', 'CCN'), SESSION, history), 'hERG', 'outcome', '')['status'] == 'not_calculated'
    assert _classification(WebTurnProjection(query, 'foreign', history), 'hERG', 'outcome', '')['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测 CCN 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


def test_herg_probability_followup_checks_recorded_score_and_structure():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'herg-trace', 'tool_result_sequence': [
        observation('admet_predictor', [{'smiles': 'CCO', 'admet': {
            'total_endpoints': 1, 'risk_count': 0, 'risk_threshold': .5,
            'risk_endpoint_ids': [], 'endpoints': {'hERG': {'value': .01059,
            'unit': '-', 'task_type': 'classification', 'category': 'Toxicity',
            'source': 'admet_ai_model'}}}}], 'herg-evidence')]}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET，列出 hERG。', SESSION)
    history = [{'candidate_evidence': evidence}]
    query = 'hERG 预测值 0.01059 是否意味着 CCO 有 1.059% 的概率出现心脏毒性？'
    answer = _classification(WebTurnProjection(query, SESSION, history), 'hERG', 'probability', '')
    assert answer['status'] == 'completed'
    assert all(term in answer['content'] for term in ('CCO', '0.01059', '分类', '不能', '概率'))
    assert '1.059%' not in answer['content']
    assert _classification(WebTurnProjection(query.replace('0.01059', '0.5'), SESSION, history), 'hERG', 'probability', '')['status'] == 'not_calculated'
    assert _classification(WebTurnProjection(query.replace('CCO', 'CCN'), SESSION, history), 'hERG', 'probability', '')['status'] == 'not_calculated'
    assert _classification(WebTurnProjection(query, 'foreign', history), 'hERG', 'probability', '')['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测 CCN 的 ADMET。', SESSION, history).followup(enable_tools=True) is None


def test_logp_followup_does_not_swallow_an_additional_request():
    from src.web.web_business import WebTurnProjection
    query = '刚才两个分子中哪个 LogP 更高？再预测 CCO 的 ADMET。'
    assert WebTurnProjection(query, SESSION, []).followup(enable_tools=True) is None


def _risk_read(name=''):
    return dict(source='admet', field='risk_flags', positions=[], endpoints=[], subject_ref=name,
                scope='existing', remaining='')


@pytest.mark.parametrize('original_query', [
    '预测阿司匹林（SMILES: CC(=O)Oc1ccccc1C(=O)O）的 ADMET。',
    '预测阿司匹林（CC(=O)Oc1ccccc1C(=O)O）的 ADMET。',
])
def test_liver_risk_followup_uses_previous_model_evidence_not_clinical_claims(original_query):
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'admet-trace', 'tool_result_sequence': [
        observation('admet_predictor', [{
            'smiles': 'CC(=O)Oc1ccccc1C(=O)O',
            'admet': {'total_endpoints': 27, 'risk_count': 1,
                      'risk_endpoint_ids': ['DILI'],
                      'endpoints': {'DILI': {'name': 'Drug Induced Liver Injury'}}},
        }], 'admet-evidence')]}
    evidence = accepted_candidate_evidence(result, original_query, SESSION)
    query = '这是否意味着阿司匹林一定会导致肝损伤？'
    answer = WebTurnProjection(query, SESSION, [{'candidate_evidence': evidence}]).admet_read_result(_risk_read('阿司匹林'))
    assert answer['status'] == 'completed'
    assert 'Drug Induced Liver Injury' in answer['content'] and '不能证明' in answer['content']
    deictic = WebTurnProjection('这是否意味着这个分子一定会导致肝损伤？', SESSION,
                                [{'candidate_evidence': evidence}]).admet_read_result(_risk_read())
    assert deictic['status'] == 'completed' and '不能证明' in deictic['content']
    ambiguous = {**evidence, 'candidates': evidence['candidates'] * 2}
    assert WebTurnProjection('这是否意味着这个分子一定会导致肝损伤？', SESSION,
                             [{'candidate_evidence': ambiguous}]).admet_read_result(_risk_read())['status'] == 'partial'
    assert '剂量' not in answer['content'] and '发生率' not in answer['content']
    wrong = WebTurnProjection('这是否意味着布洛芬一定会导致肝损伤？', SESSION,
                              [{'candidate_evidence': evidence}]).admet_read_result(_risk_read('布洛芬'))
    assert wrong['status'] == 'partial' and '无法确认' in wrong['content']
    detached = {**evidence, 'query': '预测阿司匹林（仅供参考）并分析 CC(=O)Oc1ccccc1C(=O)O 的 ADMET。'}
    unbound = WebTurnProjection(query, SESSION, [{'candidate_evidence': detached}]).admet_read_result(_risk_read('阿司匹林'))
    assert unbound['status'] == 'partial' and '无法确认' in unbound['content']
    extra = WebTurnProjection(query + '再预测 CCO 的 ADMET。', SESSION,
                              [{'candidate_evidence': evidence}]).followup(enable_tools=True)
    assert extra is None


def test_named_liver_followup_retains_unverified_name_warning_for_input_structure():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'identity-risk', 'tool_result_sequence': [
        observation('admet_predictor', [{'smiles': 'CCO', 'admet': {
            'total_endpoints': 1, 'risk_count': 0, 'risk_endpoint_ids': [],
            'endpoints': {'DILI': {'name': 'Drug Induced Liver Injury'}}}}], 'admet')]}
    evidence = accepted_candidate_evidence(result, '预测阿司匹林（SMILES: CCO）的 ADMET。', SESSION)
    history = [{'candidate_evidence': evidence}]
    answer = WebTurnProjection('这是否意味着阿司匹林一定会导致肝损伤？', SESSION, history).admet_read_result(_risk_read('阿司匹林'))
    assert answer['status'] == 'completed'
    assert all(term in answer['content'] for term in ('CCO', '未核验', '不能证明'))
    other = WebTurnProjection('这是否意味着布洛芬一定会导致肝损伤？', SESSION, history).admet_read_result(_risk_read('布洛芬'))
    assert other['status'] == 'partial' and '无法确认' in other['content']
    deictic = WebTurnProjection('这是否意味着这个分子一定会导致肝损伤？', SESSION, history).admet_read_result(_risk_read())
    assert deictic['status'] == 'completed' and '未核验' not in deictic['content']


@pytest.mark.parametrize('history', [
    [], [{'candidate_evidence': {'session_id': 'foreign', 'candidates': []}}],
    [{'candidate_evidence': {'session_id': SESSION, 'trace_id': 'only-property',
                              'candidates': [{'canonical_smiles': 'CCO', 'properties': {'logP': 0.1}}]}}],
])
def test_liver_risk_followup_without_same_session_evidence_does_not_guess(tmp_path, history):
    result, props, predictions, calls = _missing_turn(tmp_path, '这是否意味着阿司匹林一定会导致肝损伤？',
                                                     history, dict(missing='admet', remaining=''))
    assert result['status'] == 'partial' and '无法确认' in result['content'], result
    assert not props and not predictions and len(calls) == 1


def test_negative_liver_risk_followup_does_not_treat_no_hits_as_proof_of_safety():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'negative-trace', 'tool_result_sequence': [
        observation('admet_predictor', [{
            'smiles': 'CCO',
            'admet': {'total_endpoints': 27, 'risk_count': 0,
                      'risk_endpoint_ids': [], 'endpoints': {'DILI': {'name': 'Drug Induced Liver Injury'}}},
        }], 'admet-evidence')]}
    evidence = accepted_candidate_evidence(result, '预测 CCO 的 ADMET。', SESSION)
    answer = WebTurnProjection('这说明这个分子一定没有肝毒性吗？', SESSION,
                               [{'candidate_evidence': evidence}]).admet_read_result(_risk_read())
    assert answer['status'] == 'completed'
    assert '风险筛查分类端点的阈值命中：无' in answer['content']
    assert '不能证明' in answer['content'] and '没有' in answer['content']


@pytest.mark.parametrize('question,subject', [
    ('刚才的 ADMET 结果里有哪些风险提示？', ''),
    ('旧报告标记过哪几项？只读原来的记录。', ''),
    ('这是否意味着阿司匹林一定会导致肝损伤？', '阿司匹林'),
    ('这说明这个分子一定没有肝毒性吗？', ''),
    ('Were any warning flags raised in that assessment?', ''),
])
def test_risk_summary_is_a_verified_pi_read_even_without_raw_scores(tmp_path, question, subject):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    result = {'trace_id': 'admet-trace', 'tool_result_sequence': [
        observation('admet_predictor', [{
            'smiles': 'CC(=O)Oc1ccccc1C(=O)O',
            'admet': {'total_endpoints': 27, 'risk_count': 1,
                      'risk_endpoint_ids': ['DILI'],
                      'endpoints': {'DILI': {'name': 'Drug Induced Liver Injury'}}},
        }], 'admet-evidence')]}
    evidence = accepted_candidate_evidence(result, '预测阿司匹林（CC(=O)Oc1ccccc1C(=O)O）的 ADMET。', SESSION)
    model = ReadModel(_risk_read(subject))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'risk.sqlite'), model)
    try:
        history = [{'candidate_evidence': evidence}]
        reply, frames = run_web_turn(handler, question, history, SESSION)
        assert len(model.calls) == 1 and reply['status'] == 'completed', reply
        assert 'Drug Induced Liver Injury' in reply['content'] and '不能证明' in reply['content']
        assert ('未核验' in reply['content']) is bool(subject)
        assert '0.5' not in reply['content']
        assert not any(f.get('tool_result_sequence') or f.get('phase') == 'running' for f in frames)
        assert history[-1]['candidate_evidence']['candidates'] == evidence['candidates']
    finally:
        handler.agent_system.tool_registry.close()


def test_mixed_liver_followup_preserves_risk_question_and_new_prediction(tmp_path):
    from src.agent.persistence import SQLiteAgentStateStore
    from src.agent.tools.admet_predictor import ADMETPredictor
    from tests.agent.test_admet_ai_integration import FakeBackend
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import MixedModel
    data = [{'smiles': 'CC(=O)Oc1ccccc1C(=O)O', 'admet': {
        'total_endpoints': 27, 'risk_count': 1, 'risk_endpoint_ids': ['DILI'],
        'endpoints': {'DILI': {'name': 'Drug Induced Liver Injury'}}}}]
    evidence = accepted_candidate_evidence(dict(trace_id='previous',
        tool_result_sequence=[observation('admet_predictor', data, 'e')]),
        '预测阿司匹林（CC(=O)Oc1ccccc1C(=O)O）的 ADMET。', SESSION)
    tail = '再预测 CCO 的 ADMET。'
    query = '这是否意味着阿司匹林一定会导致肝损伤？' + tail
    from tests.agent.test_result_readback import work_review
    model = MixedModel(dict(_risk_read('阿司匹林'), remaining=tail, remaining_kind='work'),
                       work_review(query.removesuffix(tail), tail))
    backend = FakeBackend()
    handler = make_web_handler([ADMETPredictor(backend=backend)], SQLiteAgentStateStore(tmp_path / 'mixed.sqlite'), model)
    try:
        result, frames = run_web_turn(handler, query, [{'candidate_evidence': evidence}], SESSION)
        assert result['status'] == 'completed' and 'Drug Induced Liver Injury' in result['content'], result
        assert '不能证明' in result['content'] and 'CCO' in result['content']
        assert [call[0] for call in backend.calls] == [['CCO']]
        assert len(model.calls) == 2 and 'review_read_request' in model.calls[1][0]['content']
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize('query', [
    '这是否意味着阿司匹林一定会导致肝损伤？再预测 CCO 的 ADMET。',
    '这说明这个分子一定没有肝毒性吗？再预测 CCO 的 ADMET。',
])
def test_mixed_liver_followup_without_history_is_partial(tmp_path, query):
    work = '再预测 CCO 的 ADMET。'
    result, props, predictions, calls = _missing_turn(tmp_path, query, [], dict(missing='admet', remaining=work),
        dict(intent='work', read_ref=query.removesuffix(work), remaining=work, row_ref='', position=0))
    assert result['status'] == 'partial' and '无法确认' in result['content'] and 'CCO' in result['content']
    assert not props and predictions == [['CCO']] and len(calls) == 2


@pytest.mark.parametrize('smiles,success', [('CCO', True), ('C1CC', False)])
def test_mixed_followup_preserves_both_history_and_new_request(tmp_path, smiles, success):
    from src.agent.persistence import SQLiteAgentStateStore
    from src.agent.tools.admet_predictor import ADMETPredictor
    from tests.agent.test_admet_ai_integration import FakeBackend
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import MixedModel
    rows = [dict(smiles='CCO', properties=dict(molecular_weight=46.07, logp=-.001)),
            dict(smiles='CCN', properties=dict(molecular_weight=45.08, logp=-.035))]
    evidence = accepted_candidate_evidence(dict(trace_id='compare',
        tool_result_sequence=[observation('property_calculator', rows, 'p')]), 'compare', SESSION)
    tail = f'再预测 {smiles} 的 ADMET。'
    query = '刚才两个分子中哪个分子量更大？' + tail
    model = MixedModel(dict(source='descriptors', operation='highest', field='molecular_weight',
        include_values=True, positions=[], scope='existing', remaining=tail, remaining_kind='work'),
        dict(extrema=[dict(clause=0, field='molecular_weight', order='max')]),
        dict(intent='work', read_ref=query.removesuffix(tail), remaining=tail, row_ref='', position=0))
    backend = FakeBackend()
    handler = make_web_handler([ADMETPredictor(backend=backend)], SQLiteAgentStateStore(tmp_path / 'mixed.sqlite'), model)
    try:
        result, frames = run_web_turn(handler, query, [{'candidate_evidence': evidence}], SESSION)
        assert result['status'] == ('completed' if success else 'rejected'), result
        assert 'CCO' in result['content'] and '46.07' in result['content']
        assert [call[0] for call in backend.calls] == ([['CCO']] if success else [])
        assert len(model.calls) == 3 and 'review_read_request' in model.calls[2][0]['content']
    finally:
        handler.agent_system.tool_registry.close()


@pytest.mark.parametrize('proposal', [
    dict(missing='admet', remaining=''),
    dict(missing='descriptors', remaining='', answer='CCO'),
    dict(missing='descriptors', remaining=123),
    dict(route='clarify'),
])
def test_pi_cannot_invent_an_unavailable_source_or_a_missing_answer(tmp_path, proposal):
    query = '刚才这两个分子中哪个的分子量更高？各是多少？'
    result, props, predictions, _ = _missing_turn(tmp_path, query, [], proposal)
    assert result['status'] == 'partial' and 'CCO' not in result['content']
    assert not props and not predictions


@pytest.mark.parametrize(('query', 'expected'), [
    ('刚才两个分子中哪个分子量更大？', 'CCO'),
    ('上一轮两个分子中哪个分子量更小？', 'CCN'),
    ('刚才两个分子中哪个 LogP 更低？', 'CCN'),
])
def test_property_followup_compares_requested_metric_and_direction(query, expected):
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'compare-trace', 'tool_result_sequence': [
        observation('property_calculator', [
            {'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': -0.001}},
            {'smiles': 'CCN', 'properties': {'molecular_weight': 45.08, 'logp': -0.035}},
        ], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, 'compare', SESSION)
    answer = _read_property(WebTurnProjection(query, SESSION, [{'candidate_evidence': evidence}]), 'highest' if expected == 'CCO' else 'lowest', 'molecular_weight' if '分子量' in query else 'logp')
    assert answer['status'] == 'completed'
    assert f'`{expected}` 的计算' in answer['content']
    if '分子量' in query:
        assert '46.07 Da' in answer['content'] and '45.08 Da' in answer['content']


def test_property_followup_reports_equal_values_without_a_winner():
    from src.web.web_business import WebTurnProjection
    result = {'trace_id': 'tie-trace', 'tool_result_sequence': [
        observation('property_calculator', [
            {'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': 1.0}},
            {'smiles': 'CCN', 'properties': {'molecular_weight': 45.08, 'logp': 1.0}},
        ], 'property-evidence')]}
    evidence = accepted_candidate_evidence(result, 'compare', SESSION)
    answer = _read_property(WebTurnProjection('刚才两个分子中哪个 LogP 更高？', SESSION,
                               [{'candidate_evidence': evidence}]))
    assert answer['status'] == 'partial'
    assert '显示的计算LogP相同' in answer['content'] and '舍入精度不足' in answer['content']


def _supplemented_design():
    design = {
        "trace_id": "design-trace",
        "tool_result_sequence": [
            observation("property_calculator", [
                {"smiles": "CCO", "properties": {"molecular_weight": 46.07, "logp": -0.001}},
                {"smiles": "CCN", "properties": {"molecular_weight": 45.08, "logp": -0.035}},
            ], "property-evidence"),
            observation("candidate_ranker", {"ranked_candidates": [
                {"rank": 1, "canonical_smiles": "CCO", "score": 0.45},
                {"rank": 2, "canonical_smiles": "CCN", "score": 0.44},
            ]}, "ranking-evidence"),
        ],
    }
    selected_admet = {
        "trace_id": "admet-trace",
        "tool_result_sequence": [observation("admet_predictor", [{
            "smiles": "CCN",
            "admet": {"total_endpoints": 49, "risk_count": 3},
        }], "admet-evidence")]}
    first = accepted_candidate_evidence(design, "target design", SESSION)
    second = accepted_candidate_evidence(selected_admet, "selected candidate ADMET", SESSION)

    return [{"candidate_evidence": first}, {"candidate_evidence": second}]


def _review(history, owner=SESSION):
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    view = WebTurnProjection(QUERY, owner, history[-1:])
    if len(history) > 1 and history[-1].get('candidate_evidence'):
        prior = WebTurnProjection('补充 ADMET', owner, history[-2:-1])
        prior._store_candidate_evidence(deepcopy(history[-1]['candidate_evidence']))
        view = WebTurnProjection(QUERY, owner, [prior.entry])
    return read_displayed(view, dict(source='candidate_review', operation='evidence_gaps',
                                    positions=[], scope='existing', remaining=''))


def test_candidate_followup_reuses_evidence_and_reports_missing_admet_without_recalculation():
    first, second = _supplemented_design()
    old = _ranked_evidence()
    old['candidates'][0]['canonical_smiles'] = 'CCC'
    answer = _review([{'candidate_evidence': old}, first, second])
    assert answer['status'] == 'partial'
    assert all(term in answer['content'] for term in ('CCO', 'CCN', 'ADMET', '缺失', '未重新生成', '风险筛查命中 3 项', '筛查分类端点 49 项'))
    assert 'CCC' not in answer['content']
    assert 'CCO' not in _review([first, second], 'other')['content']
    for key, value in [('canonical_smiles', 'CCC'), ('sources', [])]:
        other = deepcopy(second)
        other['candidate_evidence']['candidates'][0][key] = value
        assert 'CCO' not in _review([first, other])['content']
    assert 'CCO' not in _review([first, {}, second])['content']


def test_ranking_review_keeps_card_numbers_and_does_not_carry_risk_between_batches():
    first, second = _supplemented_design()
    current = {'candidate_evidence': _ranked_evidence()}
    answer = _review([first, second, current])
    assert '候选 1 `CCO`' in answer['content'] and '候选 2 `CCN`' in answer['content']
    assert '风险筛查命中 3 项' not in answer['content'] and '未重新生成' in answer['content']
    assert '风险筛查命中 3 项' in _review([current, second])['content']


def test_repeated_review_preserves_the_generated_numbers_and_both_supplements():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    _, supplement = _supplemented_design()
    previous = {'candidate_evidence': _ranked_evidence()}
    for _ in range(2):
        turn = WebTurnProjection(QUERY, SESSION, [previous])
        reply = read_displayed(turn, dict(source='candidate_review', operation='evidence_gaps',
                                          positions=[], scope='existing', remaining=''))
        assert '候选 1 `CCO`' in reply['content'] and '候选 2 `CCN`' in reply['content']
        previous = turn.entry
    for smiles in ('CCN', 'CCO'):
        turn = WebTurnProjection('补充预测', SESSION, [previous])
        current = deepcopy(supplement['candidate_evidence'])
        current['candidates'][0]['canonical_smiles'] = smiles
        current['trace_id'] = smiles
        turn._store_candidate_evidence(current)
        previous = turn.entry
    answer = _review([previous])
    assert answer['content'].count('风险筛查命中 3 项') == 2
    assert '权重' in answer['content'] and '保留原排名' in answer['content']
    assert answer['status'] == 'partial'


def _ranked_evidence():
    generated = [{'candidate_id': 'a', 'canonical_smiles': 'CCO'},
                 {'candidate_id': 'b', 'canonical_smiles': 'CCN'}]
    properties = [{'candidate_id': c['candidate_id'], 'smiles': c['canonical_smiles'],
                   'properties': {'molecular_weight': 46, 'logp': 1}} for c in generated]
    def ranking(candidate, rank, score, prop, admet, activity):
        return {'candidate_id': candidate['candidate_id'], 'canonical_smiles': candidate['canonical_smiles'],
                'rank': rank, 'score': score, 'ranking_evidence': {
                    'property_score': prop, 'admet_score': admet, 'activity_score': activity,
                    'weights_used': {'properties': .5, 'admet': .25, 'activity': .25},
                    'missing_evidence': []}}
    result = {'trace_id': 'rank-trace', 'tool_result_sequence': [
        observation('llm_molecular_generator', {'candidates': generated}, 'g'),
        observation('property_calculator', properties, 'p'),
        observation('candidate_ranker', {'ranked_candidates': [
            ranking(generated[1], 1, .75, .8, .8, .6),
            ranking(generated[0], 2, .65, .6, .8, .6)]}, 'r')]}
    evidence = accepted_candidate_evidence(result, '为 BuChE 设计两个候选', SESSION)
    evidence['generation_scope_verified'] = True
    return evidence


def _ranking_view(query, evidence, positions, *, owner=SESSION, op='explain'):
    from src.web.web_business import WebTurnProjection
    from src.web.displayed_science import read_displayed
    view = WebTurnProjection(query, owner, [{'candidate_evidence': evidence}])
    answer = read_displayed(view, dict(source='candidate_ranking', operation=op, positions=positions,
                                       remaining='', scope='existing'))
    return answer, view.entry


@pytest.mark.parametrize('query', [
    '为什么候选 2 排在候选 1 之前？请分别说明性质、ADMET 和活性对排序的影响。',
    '为什么候选2比候选1排名高？',
    '请解释候选2和候选1的排序依据。',
    '第二个和第一个，到底是哪一项把总分拉开了？',
    'What tipped the balance between candidate 2 and candidate 1?',
])
def test_ranking_explanation_uses_generation_order_and_recorded_weighted_scores(query):
    evidence = _ranked_evidence()
    answer, entry = _ranking_view(query, evidence, [2, 1])
    assert answer['status'] == 'completed'
    assert all(part in answer['content'] for part in ('CCN', 'CCO', '0.75', '0.65', '性质', 'ADMET', '活性', '0.4', '0.3'))
    reverse, _ = _ranking_view('第一个和第二个相比，真的是第一个排前面吗？', entry['candidate_evidence'], [1, 2])
    assert '并未排在前面' in reverse['content']
    for positions in ([1, 2], [2, 2], [1], [2, 3]):
        bad, _ = _ranking_view(query, evidence, positions)
        assert bad['status'] != 'completed' and '0.75' not in bad['content']
    other, _ = _ranking_view(query, evidence, [2, 1], owner='other-session')
    assert other['status'] == 'not_calculated'
    evidence.pop('generation_scope_verified')
    assert _ranking_view(query, evidence, [2, 1])[0]['status'] == 'not_calculated'


def test_incomplete_or_inconsistent_rank_never_creates_a_new_explanation():
    query = '请解释候选2和候选1的排序依据。'
    for change in ({'ranking_evidence': None}, {'baseline_score': .99}):
        evidence = _ranked_evidence()
        evidence['candidates'][0].update(change)
        response, entry = _ranking_view(query, evidence, [2, 1])
        assert response['status'] == 'partial' and '缺少' in response['content']
        assert _ranking_view(query, entry['candidate_evidence'], [2, 1])[0]['status'] == 'partial'


@pytest.mark.parametrize('query, mismatch', [
    ('候选2的 ADMET 得分是 0.8，这是否说明它完全安全？', False),
    ('候选2的 ADMET 得分是 1，这是否说明它完全安全？', True),
    ('第二个分子的 ADMET 那一项，能当成人体安全的概率吗？', False),
])
def test_ranking_score_limits_use_only_the_original_admet_component(query, mismatch):
    evidence = _ranked_evidence()
    answer, entry = _ranking_view(query, evidence, [2], op='admet_score')
    assert answer['status'] == 'completed'
    assert all(term in answer['content'] for term in ('CCN', '0.8', '不能', '安全', '预测', '实验'))
    assert ('不一致' in answer['content']) is mismatch
    assert _ranking_view('候选2和候选1的排序依据？', entry['candidate_evidence'], [2, 1])[0]['status'] == 'completed'
    assert _ranking_view(query, evidence, [2], owner='other', op='admet_score')[0]['status'] == 'not_calculated'


def test_unavailable_admet_followup_reuses_only_matching_session_evidence():
    from src.web.web_business import WebTurnProjection
    read = _admet_read('invalid_endpoints')
    def row(smiles, invalid):
        endpoints = {name: {'validity': 'out_of_range', 'source': 'admet_ai_model'} for name in invalid}
        return {'smiles': smiles, 'admet': {'total_endpoints': len(endpoints), 'risk_count': 0,
                'risk_threshold': .5, 'risk_endpoint_ids': [], 'endpoints': endpoints}}
    records = [row('CCO', ['Clearance_Microsome_AZ']), row('CCN', ['PPBR_AZ', 'Clearance_Hepatocyte_AZ'])]
    evidence = accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('admet_predictor', records, 'a')]}, '比较 CCO 和 CCN 的 ADMET', SESSION)
    history = [{'candidate_evidence': evidence}]
    query = '基于刚才的结果，哪些预测不可用？请分别列出 CCO 和 CCN 的端点，不要补造数值。'
    answer = WebTurnProjection(query, SESSION, history).admet_read_result(read)
    assert answer['status'] == 'completed'
    assert all(value in answer['content'] for value in ('CCO', 'CCN', 'Clearance_Microsome_AZ', 'PPBR_AZ', 'Clearance_Hepatocyte_AZ'))
    assert WebTurnProjection(query, 'foreign', history).admet_read_result(read)['status'] == 'not_calculated'
    assert WebTurnProjection(query.replace('CCN', 'CCC'), SESSION, history).admet_read_result(read)['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测毒性。', SESSION, history).followup(enable_tools=True) is None


@pytest.mark.parametrize('question,read,required,forbidden,status', [
    ('这个分子的预测半衰期是多少？', _admet_read('value', 'Half_Life_Obach'),
     ('3.2', 'hr', '预测'), ('0.8548',), 'completed'),
    ('上份报告里预计多久浓度减到一半？', _admet_read('value', 'Half_Life_Obach'),
     ('3.2', 'hr'), ('0.8548',), 'completed'),
    ('刚才的 hERG 和 DILI 数值分别代表什么？可以直接当作人体发生心脏毒性和肝损伤的概率吗？',
     _admet_read('explain', 'hERG', 'DILI'), ('0.12', '0.8548', '不能', '人体', '概率'), ('3.2',), 'completed'),
    ('刚才的水溶解度 -1.419 log(mol/L) 和肝毒性 0.8548 分别代表什么？能否将它们当作实验值或人体发生肝损伤的概率？',
     _admet_read('explain', 'Solubility_AqSolDB', 'DILI'), ('-1.419', 'log(mol/L)', '0.8548', '实验', '概率'), ('不一致',), 'completed'),
    ('DILI 0.2，水溶解度 -1.419 log(mol/L)，这两个数各是什么意思？有一个是临床概率吗？',
     _admet_read('explain', 'Solubility_AqSolDB', 'DILI'), ('DILI', '不一致', '-1.419'), ('3.2',), 'partial'),
    ('这份报告哪些指标越出了物理范围？', _admet_read('invalid_endpoints'),
     ('PPBR_AZ', '超出物理范围'), ('0.8548', '3.2', '-7.5'), 'completed'),
    ('Which predictions were invalid?', _admet_read('invalid_endpoints'),
     ('PPBR_AZ',), ('0.8548', '-7.5'), 'completed'),
])
def test_pi_reads_the_selected_admet_fields_without_rerunning(tmp_path, question, read, required, forbidden, status):
    from src.agent.persistence import SQLiteAgentStateStore
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import ReadModel
    endpoints = {
        'Half_Life_Obach': dict(value=3.2, task_type='regression', unit='hr'),
        'Solubility_AqSolDB': dict(value=-1.4192, task_type='regression', unit='log(mol/L)'),
        'DILI': dict(value=.85481, task_type='classification', unit='-', category='Toxicity'),
        'hERG': dict(value=.12, task_type='classification', unit='-', category='Toxicity'),
        'PPBR_AZ': dict(value=-7.5, validity='out_of_range'),
    }
    for endpoint in endpoints.values():
        endpoint['source'] = 'admet_ai_model'
    data = [dict(smiles='CCO', admet=dict(total_endpoints=len(endpoints), risk_count=1,
            risk_threshold=.5, risk_endpoint_ids=['DILI'], endpoints=endpoints))]
    evidence = accepted_candidate_evidence(dict(trace_id='previous',
        tool_result_sequence=[observation('admet_predictor', data, 'a')]), '预测 CCO 的 ADMET。', SESSION)
    model = ReadModel(read)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'admet.sqlite'), model)
    try:
        history = [{'candidate_evidence': evidence}]
        reply, frames = run_web_turn(handler, question, history, SESSION)
        assert len(model.calls) == 1 and reply['status'] == status, reply
        assert all(term in reply['content'] for term in required), reply['content']
        assert not any(term in reply['content'] for term in forbidden)
        assert history[-1]['candidate_evidence']['trace_id'] == 'previous'
        assert not any(f.get('tool_result_sequence') or f.get('phase') == 'running' for f in frames)
    finally:
        handler.agent_system.tool_registry.close()


def test_missing_read_never_consumes_an_added_activity_request(tmp_path):
    from src.web.web_business import WebTurnProjection
    question = '刚才这两个分子中哪个的分子量更高？各是多少？再预测 CCO 的活性。'
    assert WebTurnProjection(question, SESSION, []).followup(enable_tools=True) is None
    result, props, predictions, calls = _missing_turn(tmp_path, question, [],
        dict(missing='descriptors', remaining='再预测 CCO 的活性。'),
        dict(intent='work', remaining='再预测 CCN 的活性。', row_ref='', position=0))
    assert calls and question in calls[0][-1]['content']
    assert not props and not predictions and result['status'] != 'completed'


def test_reviewed_history_survives_rejected_work():
    # The socket test also proves that a failed new input never reaches the backend.
    from src.agent.contracts import AgentContext, AgentResult, RunOutcome
    from src.web.web_business import WebTurnProjection
    rows = [dict(smiles='CCO', properties=dict(molecular_weight=46.07, logp=-.001)),
            dict(smiles='CCN', properties=dict(molecular_weight=45.08, logp=-.035))]
    evidence = accepted_candidate_evidence(dict(trace_id='compare',
        tool_result_sequence=[observation('property_calculator', rows, 'p')]), 'compare', SESSION)
    question = '刚才两个分子中哪个分子量更大？'
    history = [{'candidate_evidence': evidence}]
    read = _read_property(WebTurnProjection(question, SESSION, history), field='molecular_weight')
    assert read['status'] == 'completed' and '46.07' in read['content']
    work = '再预测 C1CC 的 ADMET。'
    projection = WebTurnProjection(question + work, SESSION, history)
    assert projection.followup(enable_tools=True) is None
    projection.mixed_history_view = read
    rejected = AgentResult('new', False, '无效结构', final_answer='无效结构',
                           outcome=RunOutcome.REJECTED, metadata={'binding_profile': 'medchat-web-v1'})
    view = projection.capture(rejected, context=AgentContext(work, 'new'))
    assert view['mixed_history_failure'] is True
    assert view['status'] == 'rejected' and '46.07' in view['summary_answer']


def test_missing_history_never_masks_independent_work():
    from src.web.web_business import WebTurnProjection
    query = '刚才两个分子中哪个分子量更大？再预测 CCO 的 ADMET。'
    assert WebTurnProjection(query, SESSION, []).followup(enable_tools=True) is None
