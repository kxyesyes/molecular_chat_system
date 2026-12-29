"""Offline synthetic descriptor fixtures; real browser acceptance is separate."""
import pytest

from src.agent.tools.lead_optimization_verifier import LeadOptimizationVerifier
from tests.agent.test_lead_optimization_verifier import _payload


@pytest.mark.parametrize('query', [
    '这个分子的分子量是多少？另外预测活性',
    '这个分子的分子量和未知指标是多少？',
    '不要计算这个分子的分子量是多少？',
])
def test_contextual_property_request_does_not_discard_other_intent(query):
    from src.web.web_business import WebTurnProjection
    evidence = {'session_id': 's', 'trace_id': 't', 'evidence_id': 'e', 'canonical_smiles': 'CCO'}
    assert WebTurnProjection(query, 's', [{'agent_used': True, 'property_evidence': evidence}]).execution_query() == query


def test_contextual_property_request_rejects_foreign_session():
    from src.web.web_business import WebTurnProjection
    query = '这个分子的分子量是多少？'
    evidence = {'session_id': 'other', 'trace_id': 't', 'evidence_id': 'e', 'canonical_smiles': 'CCO'}
    assert WebTurnProjection(query, 's', [{'agent_used': True, 'property_evidence': evidence}]).execution_query() == query


@pytest.mark.parametrize('smiles', ['CCO', 'CC(=O)Oc1ccccc1C(=O)O'])
@pytest.mark.parametrize('query', [
    '根据刚才的结果，这个分子是否符合 Lipinski 五规则？如果还缺少指标，请先计算再判断。',
    '这个分子符合 Lipinski 五规则吗？',
    '它是否满足 Lipinski 规则？',
    '请判断该分子是否符合 Lipinski 五规则。',
])
def test_contextual_lipinski_is_not_authorized_by_phrasing_alone(smiles, query):
    from src.web.web_business import WebTurnProjection
    history = [_single(smiles)]
    assert WebTurnProjection(query, 's', history).execution_query() == query
    assert WebTurnProjection(query, 'other', history).execution_query() == query
    assert WebTurnProjection(query + '另外预测活性。', 's', history).execution_query() == query + '另外预测活性。'


def test_drug_likeness_result_preserves_only_verified_single_molecule():
    from copy import deepcopy
    from src.web.property_comparison import accepted_property_evidence
    observation = {
        'tool_name': 'drug_likeness_assessment', 'status': 'succeeded', 'success': True,
        'error': None, 'quality': {'validated': True, 'evidence_id': 'e'},
        'provenance': {'tool_name': 'drug_likeness_assessment', 'input_digest': 'digest',
                       'demo_mode': False, 'fallback_used': False},
        'data': [{'smiles': 'CCO', 'assessment': {'molecular_properties':
                  {'molecular_weight': 46.07, 'logp': -0.001}}}],
    }
    result = {'trace_id': 't', 'tool_result_sequence': [observation]}
    query = '评估 SMILES: CCO 的 Lipinski 规则。'
    evidence = accepted_property_evidence(result, query, 's')
    assert evidence['canonical_smiles'] == 'CCO' and evidence['session_id'] == 's'
    assert accepted_property_evidence(result, '评估 SMILES: CCN 的 Lipinski 规则。', 's') is None
    bad = deepcopy(result)
    bad['tool_result_sequence'][0]['quality']['validated'] = False
    assert accepted_property_evidence(bad, query, 's') is None


def test_batch_lipinski_followup_uses_verified_previous_result():
    from src.web.property_comparison import accepted_batch_property_evidence
    query = '比较 CCO 和 CCN 的分子量、LogP、HBA 和 HBD。'
    result = _generation_result()
    result['tool_result_sequence'] = [result['tool_result_sequence'][1]]
    rows = result['tool_result_sequence'][0]['data']
    rows[0]['properties'].update(hba=1, hbd=1)
    rows[1]['properties'].update(hba=1, hbd=1)
    evidence = accepted_batch_property_evidence(result, query, 's')
    history = [{'agent_used': True, 'batch_property_evidence': evidence}]
    followup = '根据刚才的结果，分别判断这两个分子是否符合 Lipinski 五规则。'
    view, _ = _batch_view(followup, history, 's')
    assert view['status'] == 'completed'
    assert 'CCO' in view['content'] and 'CCN' in view['content']
    assert '未超过' in view['content'] and '生物利用度' in view['content']
    foreign, entry = _batch_view(followup, history, 'other')
    assert foreign['status'] == 'partial' and 'CCO' not in foreign['content'] and 'descriptor_carry' not in entry
    evidence['rows'].append(dict(evidence['rows'][0], smiles='CCC'))
    mismatch, entry = _batch_view(followup, history, 's', row_scope='pair')
    assert mismatch['status'] == 'partial' and 'SMILES' in mismatch['content']
    assert entry['descriptor_carry']['batch_property_evidence'] == evidence
    reply, selected = _batch_view('第二个的 logP 多少？', history, 's', 'values', positions=[2], fields=['logp'])
    assert reply['status'] == 'completed'
    assert 'pending_descriptor_read' in _batch_view(followup, [selected], 's', row_scope='pair')[1]
    assert 'pending_descriptor_read' not in _batch_view(followup, [selected], 'foreign', row_scope='pair')[1]


def test_descriptor_reference_matches_the_rendered_table_when_tool_rows_are_reordered():
    from types import SimpleNamespace
    from src.web.decision_chat import scientific_display_answer
    from src.web.property_comparison import accepted_batch_property_evidence

    result = _generation_result()
    observation = result['tool_result_sequence'][1]
    result['tool_result_sequence'] = [observation]
    rows = observation['data']
    for row in rows:
        row['properties'].update(hba=1, hbd=1)
    rendered = scientific_display_answer([SimpleNamespace(tool_name='property_calculator',
        status=SimpleNamespace(value='succeeded'), data=rows)], concise=True, metrics=['mw'])
    assert rendered.index('CCN') < rendered.index('CCO')
    record = accepted_batch_property_evidence(result, '比较 CCO 和 CCN 的分子量。', 's')
    reply, selected = _batch_view('帮我看一下第一行。', [{'batch_property_evidence': record,
        'descriptor_metric': 'molecular_weight'}], 's', 'values', positions=[1], fields=['molecular_weight'])
    assert reply['status'] == 'completed' and selected['property_evidence']['canonical_smiles'] == 'CCN'


@pytest.mark.parametrize('has_raw', [True, False])
def test_batch_property_followup_reuses_evidence_after_lipinski(has_raw):
    from src.web.web_business import WebTurnProjection
    evidence = {'session_id': 's', 'trace_id': 't', 'evidence_id': 'e',
                'rows': [{'smiles': 'CCO', 'molecular_weight': 46.07, 'logp': 1.31, 'hba': 1, 'hbd': 1},
                         {'smiles': 'CCN', 'molecular_weight': 45.08, 'logp': 3.073, 'hba': 1, 'hbd': 1}]}
    prior = [{'agent_used': True, 'batch_property_evidence': evidence}]
    if has_raw:
        for row, value in zip(evidence['rows'], [1.3101, 3.0734]):
            row['raw_properties'] = {'logp': value}
    turn = WebTurnProjection('根据刚才的结果，分别判断这两个分子是否符合 Lipinski 五规则。', 's', prior)
    assert turn.followup(enable_tools=True)['status'] == 'completed'
    query = '刚才比较的两个分子，哪个 LogP 更高？差值是多少？'
    followup = WebTurnProjection(query, 's', [turn.entry]).followup(enable_tools=True)
    expected_status, expected_text = ('completed', '1.7633') if has_raw else ('partial', '缺少计算差值所需的原始 logP')
    assert followup['status'] == expected_status
    assert all(value in followup['content'] for value in ('CCO', 'CCN', expected_text))
    assert WebTurnProjection(query, 'other', [turn.entry]).followup(enable_tools=True)['status'] == 'not_calculated'
    assert WebTurnProjection(query + '再预测活性。', 's', [turn.entry]).followup(enable_tools=True) is None
    new_calculation = query + '再计算 CCC 的分子量。'
    assert WebTurnProjection(new_calculation, 's', [turn.entry]).followup(enable_tools=True) is None
    natural = '刚才这两个分子哪个 LogP 更高，差值是多少？仅根据刚才的计算回答。'
    answer = WebTurnProjection(natural, 's', [turn.entry]).followup(enable_tools=True)
    assert answer['status'] == expected_status
    assert all(value in answer['content'] for value in ('CCO', 'CCN', expected_text))
    assert WebTurnProjection(natural + '再预测活性。', 's', [turn.entry]).followup(enable_tools=True) is None


def test_compare_entire_batch_after_courtesy_without_changing_row_order():
    rows = [{'smiles': s, 'logp': p} for s, p in [('CCC', 1.4163), ('CCN', -0.03499), ('CCO', -0.0014)]]
    batch = {'session_id': 'owner', 'trace_id': 'batch', 'evidence_id': 'e', 'rows': rows}
    previous = [{'descriptor_carry': {'batch_property_evidence': batch, 'batch_property_evidence_reused': True}}]
    query = '这批分子，哪个 logP 最低？'
    proposed = dict(field='logp', row_scope='all', include_values=True)
    unverified, _ = _batch_view(query, previous, 'owner', 'lowest', **proposed)
    assert unverified['status'] == 'partial' and unverified['awaiting_read_clarification']
    answer, update = _batch_view(query, previous, 'owner', 'lowest', **proposed,
                                 reviewed_column=('lowest', 'logp'))
    assert answer['status'] == 'completed' and '最低（按显示值）：第 2 项 CCN' in answer['content']
    assert answer['content'].index('CCC') < answer['content'].index('CCN') < answer['content'].index('CCO')
    assert update['descriptor_carry']['batch_property_evidence'] == batch
    assert 'batch_property_evidence_reused' not in update['descriptor_carry']
    assert previous[0]['descriptor_carry']['batch_property_evidence_reused'] is True
    foreign, _ = _batch_view(query, previous, 'other', 'lowest', **proposed,
                             reviewed_column=('lowest', 'logp'))
    assert foreign['status'] == 'not_calculated' and 'CCN' not in foreign['content']


def test_batch_ordinals_cover_all_supported_rows_and_reject_missing_row():
    rows = [{'smiles': 'C' * i, 'logp': i / 10} for i in range(1, 17)]
    batch = {'session_id': 's', 'trace_id': 't', 'evidence_id': 'e', 'rows': rows}
    history = [{'agent_used': True, 'batch_property_evidence': batch, 'descriptor_metric': 'logp'}]
    _, chosen = _key_reply('那第十六个呢？', history)
    assert chosen['property_evidence']['canonical_smiles'] == rows[-1]['smiles']
    _, corrected = _key_reply('不好意思，其实我想看的是第一行。', [chosen])
    assert corrected['property_evidence']['canonical_smiles'] == rows[0]['smiles']
    for reply, pos in [('下一行', 2), ('最后一行', 16), ('上一行', 15), ('看第8行', 8)]:
        _, corrected = _key_reply(reply, [corrected])
        assert corrected['property_evidence']['canonical_smiles'] == rows[pos - 1]['smiles']
    assert _key_reply('看第8行，再算 CCC', history)[0] is None
    invalid, entry = _key_reply('那第17个呢？', [chosen])
    assert invalid['status'] == 'not_calculated'
    assert entry['descriptor_carry']['property_evidence'] == chosen['property_evidence']


def test_other_descriptor_row_requires_a_unique_alternative_in_this_session(tmp_path):
    rows = [{'smiles': 'CCO', 'logp': -0.001}, {'smiles': 'CCC', 'logp': 1.416}]
    batch = {'session_id': 's', 'trace_id': 't', 'evidence_id': 'e', 'rows': rows}
    history = [{'batch_property_evidence': batch, 'descriptor_metric': 'logp'}]
    query = '那另一个呢？'
    assert _key_reply(query, history)[0]['status'] == 'not_calculated'
    _, selected = _key_reply('第二行', history)
    for phrase in (query, '刚才那两个里，另一个呢？', '另一个的情况呢？', '剩下那个呢？'):
        answer, _ = _key_reply(phrase, [selected])
        assert answer['status'] == 'completed' and 'CCO' in answer['content']
        assert 'CCC' not in answer['content']
    read = dict(source='descriptors', operation='values', fields=['logp'], positions=[1], remaining='', row_ref='另一个')
    review = dict(intent='read', position=1, row_ref='另一个', remaining='')
    answer, calls, _ = _run_read(tmp_path, [selected], '另一个分子的 logP 多少？', read, review)
    assert answer['status'] == 'completed' and 'CCO' in answer['content'] and 'CCC' not in answer['content']
    assert not calls
    assert _key_reply(query, [selected], 'foreign')[0] is None
    assert _key_reply('另一个呢？另外预测活性。', [selected])[0] is None
    for size in (1, 3):
        available = (rows + [{'smiles': 'CCN', 'logp': -0.035}])[:size]
        history = [{'batch_property_evidence': {**batch, 'rows': available}, 'descriptor_metric': 'logp'}]
        _, selected = _key_reply('第一行', history)
        unclear, entry = _key_reply(query, [selected])
        assert unclear['status'] == 'not_calculated' and '序号' in unclear['content']
        assert entry['descriptor_carry']['property_evidence'] == selected['property_evidence']


def test_batch_lipinski_does_not_trust_incomplete_or_rounded_evidence():
    from copy import deepcopy
    from src.web.property_comparison import accepted_batch_property_evidence
    query = '比较 CCO 和 CCN 的分子量、LogP、HBA 和 HBD。'
    result = _generation_result()
    result['tool_result_sequence'] = [result['tool_result_sequence'][1]]
    rows = result['tool_result_sequence'][0]['data']
    rows[0]['properties'].update(molecular_weight=500.0, hba=1, hbd=1)
    rows[1]['properties'].update(hba=1, hbd=1)
    evidence = accepted_batch_property_evidence(result, query, 's')
    view, _ = _batch_view('根据刚才的结果，分别判断这两个分子是否符合 Lipinski 五规则。',
                                   [{'agent_used': True, 'batch_property_evidence': evidence}], 's')
    assert view['status'] == 'partial' and '舍入' in view['content']
    bad = deepcopy(result)
    bad['tool_result_sequence'][0]['data'].pop()
    assert accepted_batch_property_evidence(bad, query, 's') is None
    bad = deepcopy(result)
    bad['tool_result_sequence'][0]['quality']['validated'] = False
    assert accepted_batch_property_evidence(bad, query, 's') is None


def test_lipinski_clarification_does_not_use_foreign_or_out_of_range_selection():
    from src.web.displayed_science import resume_descriptor_read
    from src.web.web_business import WebTurnProjection
    pending = {'session_id': 's', 'trace_id': 't', 'evidence_id': 'e',
               'rows': [{'smiles': value, 'molecular_weight': 46.0, 'logp': 1.0, 'hba': 1, 'hbd': 1}
                        for value in ('CCO', 'CCN', 'CCC')]}
    history = _pending_pair(pending)
    assert resume_descriptor_read(WebTurnProjection('前两个。', 'other', history)) is None
    for reply in ('第一个和第四个。', '第 1、1 项。', '第 1、3、1 项。', '第 3、4 项。', 'CCO 和 CCF。'):
        view = WebTurnProjection(reply, 's', history)
        assert resume_descriptor_read(view)['status'] == 'partial'
        assert view.entry['pending_descriptor_read'] == history[0]['pending_descriptor_read']
    for reply in ('除了第2项', '前两个，另外预测活性。', 'CCO 和 CCC，另外预测活性。'):
        assert resume_descriptor_read(WebTurnProjection(reply, 's', history)) is None


def test_batch_lipinski_raw_precision_is_checked_per_descriptor():
    from src.web.property_comparison import accepted_batch_property_evidence
    from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment

    result = _generation_result()
    result['tool_result_sequence'] = [result['tool_result_sequence'][1]]
    rows = result['tool_result_sequence'][0]['data']
    for row in rows:
        row['properties'].update(molecular_weight=500, logp=5, hba=10, hbd=5)
        row['raw_properties'] = dict(molecular_weight=500)
        if row['smiles'] == 'CCN':
            row['raw_properties']['logp'] = 5.0001
    evidence = accepted_batch_property_evidence(result, '比较 CCO 和 CCN 的性质。', 's')
    followup = '分别判断这两个分子是否符合 Lipinski 五规则。'
    readback, _ = _batch_view(followup, [dict(agent_used=True, batch_property_evidence=evidence)], 's')
    assert readback['status'] == 'partial'
    assert '舍入' in next(line for line in readback['content'].splitlines() if 'CCO' in line)
    assert '超过 1 项阈值' in next(line for line in readback['content'].splitlines() if 'CCN' in line)
    assessment = DrugLikenessAssessment()._assess_lipinski_violations(500, 5.0001, 10, 5)
    assert assessment['violations'] == ['logp'] and assessment['compliance']


@pytest.mark.parametrize("mass,status", [(449.9, "supported"), (450.0, "unverified"),
                                         (500.0, "evaluated_not_improved"), (None, "unverified")])
def test_optimization_cannot_ignore_explicit_molecular_weight_bound(mass, status):
    payload = _payload("降低 logP，仍保留分子量小于 450 的约束。")
    payload["outputs"]["candidate_properties"][0]["properties"]["molecular_weight"] = mass
    result = LeadOptimizationVerifier().execute(payload)
    candidate = result["data"]["candidates"][0]
    assert candidate["status"] == status
    assert candidate["constraint_checks"][0]["value"] == mass
    assert "molecular_weight" in result["formatted"]
    assert "2.0" in result["formatted"] and "1.5" in result["formatted"]


@pytest.mark.parametrize("query,value,passed", [
    ("logP 小于 3", 3.0, False), ("logP 不超过 3", 3.0, True),
    ("MW <= 450 Da", 450.0, True), ("分子量低于450", 449.0, True),
    ("logP > -1.5", -1.0, True), ("logP >= 0", 0.0, True),
])
def test_supported_descriptor_bound_operators(query, value, passed):
    from src.agent.property_constraints import requested_property_bounds, check_property_bounds
    bounds, unknown = requested_property_bounds(query)
    assert not unknown and len(bounds) == 1
    checks = check_property_bounds(bounds, {bounds[0]["metric"]: value})
    assert checks[0]["satisfied"] is passed


@pytest.mark.parametrize('query,properties', [
    ('MW <= 45.08 Da', {'molecular_weight': 45.08}),
    ('logP < -0.001', {'logp': -0.001}),
    ('TPSA >= 20.23', {'tpsa': 20.23}),
    ('QED <= 0.407', {'qed': 0.407}),
])
def test_rounded_tool_values_at_a_bound_are_unverified(query, properties):
    from src.agent.property_constraints import requested_property_bounds, check_property_bounds
    bounds, unknown = requested_property_bounds(query)
    assert not unknown
    assert check_property_bounds(bounds, properties, rounded=True)[0]['satisfied'] is None


def test_generated_candidates_do_not_claim_rounded_boundary_is_satisfied():
    from src.web.property_constraints import generation_constraint_report
    report = generation_constraint_report(_generation_result(), '设计两个候选，分子量不大于45.08 Da')
    assert '候选 2 `CCN` | 分子量 <= 45.08 Da | 45.08 | 未验证' in report


def test_optimization_does_not_claim_rounded_boundary_is_satisfied():
    payload = _payload('降低 logP，仍保留分子量不大于 450 的约束。')
    payload['outputs']['candidate_properties'][0]['properties']['molecular_weight'] = 450.0
    result = LeadOptimizationVerifier().execute(payload)
    assert result['data']['candidates'][0]['status'] == 'unverified'
    assert result['data']['candidates'][0]['constraint_checks'][0]['satisfied'] is None


@pytest.mark.parametrize("query", ["MW < NaN", "MW < 450kDa", "MW < 450.2.3", "logP < 1e999",
                                    "不要限制 MW < 450", "0 < logP < 3", "MW < -450"])
def test_ambiguous_or_invalid_bounds_are_unverified(query):
    from src.agent.property_constraints import requested_property_bounds
    _, unknown = requested_property_bounds(query)
    assert unknown


@pytest.mark.parametrize("value", [True, "450", float("inf"), float("nan"), None, 10**1000])
def test_non_numeric_descriptor_does_not_pass(value):
    from src.agent.property_constraints import requested_property_bounds, check_property_bounds
    bounds, _ = requested_property_bounds("MW < 450")
    assert check_property_bounds(bounds, {"molecular_weight": value})[0]["satisfied"] is None


def _generation_result():
    def observation(name, data):
        return {"tool_name": name, "success": True, "status": "succeeded", "error": None,
                "provenance": {"tool_name": name, "demo_mode": False, "fallback_used": False,
                               "input_digest": "fixture-digest"},
                "quality": {"validated": True, "evidence_id": "fixture-" + name}, "data": data}
    return {"trace_id": "fixture-run", "tool_result_sequence": [
        observation("llm_molecular_generator", {"candidates": [
            {"candidate_id": "candidate-1", "canonical_smiles": "CCO"},
            {"candidate_id": "candidate-2", "canonical_smiles": "CCN"}]}),
        observation("property_calculator", [
            {"candidate_id": "candidate-2", "smiles": "CCN", "properties": {"molecular_weight": 45.08, "logp": 3.1}},
            {"candidate_id": "candidate-1", "smiles": "CCO", "properties": {"molecular_weight": 46.07, "logp": -0.001}}]),
    ]}


def test_generation_constraint_table_matches_identity_not_position():
    from src.web.property_constraints import generation_constraint_report
    report = generation_constraint_report(_generation_result(), "设计两个候选，要求分子量小于450、logP小于3")
    assert "候选 1 `CCO` | 分子量 < 450.0 Da | 46.07 | 满足" in report
    assert "候选 2 `CCN` | logP < 3.0 | 3.1 | 不满足" in report
    assert "fixture-property_calculator" not in report and "fixture-run" not in report


@pytest.mark.parametrize("defect", ["unvalidated", "fallback", "identity", "duplicate", "missing"])
def test_generation_constraint_table_never_rescues_invalid_property_evidence(defect):
    from src.web.property_constraints import generation_constraint_report
    result = _generation_result()
    item = result["tool_result_sequence"][1]
    if defect == "unvalidated":
        item["quality"]["validated"] = False
    elif defect == "fallback":
        item["provenance"]["fallback_used"] = True
    elif defect == "identity":
        item["data"][0]["smiles"] = "CCO"
    elif defect == "duplicate":
        item["data"].append(item["data"][0])
    else:
        item["data"] = []
    report = generation_constraint_report(result, "设计两个候选，分子量小于450")
    assert "未验证" in report and "| 满足 |" not in report


def test_drug_likeness_tpsa_report_uses_square_angstrom_not_corrupt_unit():
    from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment
    report = DrugLikenessAssessment().execute("CCO")["formatted"]
    assert "Å²" in report and "Ų" not in report


@pytest.mark.parametrize("tail", [" (kDa)", "千道尔顿", "±5", "+5", " DaEGFR"])
def test_unrecognized_threshold_suffix_cannot_claim_support(tail):
    payload = _payload("降低 logP，MW > 450" + tail)
    payload["outputs"]["candidate_properties"][0]["properties"]["molecular_weight"] = 500
    result = LeadOptimizationVerifier().execute(payload)
    assert result["data"]["status"] == "unverified"


@pytest.mark.parametrize("defect", ["foreign_id", "failed", "error", "status"])
def test_numeric_verifier_rejects_foreign_or_failed_property_rows(defect):
    payload = _payload("降低 logP，MW < 450")
    row = payload["outputs"]["candidate_properties"][0]
    row["properties"]["molecular_weight"] = 400
    row.update({"foreign_id": {"candidate_id": "foreign"}, "failed": {"success": False},
                "error": {"error": {"code": "failed"}}, "status": {"status": "failed"}}[defect])
    result = LeadOptimizationVerifier().execute(payload)
    assert result["data"]["status"] == "unverified"
    assert result["data"]["candidates"][0]["constraint_checks"][0]["satisfied"] is None


@pytest.mark.parametrize("defect", ["trace", "digest", "failed", "error", "status"])
def test_generation_constraints_require_accepted_source_and_rows(defect):
    from src.web.property_constraints import generation_constraint_report
    result = _generation_result()
    item = result["tool_result_sequence"][1]
    if defect == "trace":
        result.pop("trace_id")
    elif defect == "digest":
        item["provenance"]["input_digest"] = {"bad": "type"}
    else:
        item["data"][0].update({"failed": {"success": False}, "error": {"error": {"code": "failed"}},
                                "status": {"status": "failed"}}[defect])
    report = generation_constraint_report(result, "MW < 450")
    assert "未验证" in report and "| 满足 |" not in report


@pytest.mark.parametrize("failure", [{"success": False}, {"status": "failed"}, {"error": {"code": "failed"}}])
def test_failed_baseline_does_not_support_relative_improvement(failure):
    payload = _payload("降低 logP，MW < 450")
    payload["outputs"]["candidate_properties"][0]["properties"]["molecular_weight"] = 400
    payload["outputs"]["baseline"][0].update(failure)
    result = LeadOptimizationVerifier().execute(payload)
    assert result["data"]["status"] == "unverified"


def _single(smiles='CCO', owner='s'):
    from src.agent.tools.property_calculator import PropertyCalculator
    values = PropertyCalculator().calculate_properties(smiles)
    return {'agent_used': True, 'property_evidence': {
        'session_id': owner, 'trace_id': 't', 'evidence_id': 'e', 'canonical_smiles': smiles,
        'molecular_weight': values['molecular_weight'], 'logp': values['logp']}}


def _run_read(tmp_path, history, question, *reads, owner='s', enabled=True):
    from tests.agent.test_result_readback import ReadModel
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment
    from tests.agent.test_browser_s02_context import RecordingProperties

    model = ReadModel(*reads)
    props = RecordingProperties()
    handler = make_web_handler([props, DrugLikenessAssessment()], SQLiteAgentStateStore(tmp_path / 'rule.sqlite'), model)
    result, frames = run_web_turn(handler, question, history, owner, enable_tools=enabled)
    calls = [item for frame in frames for item in frame.get('tool_result_sequence', [])]
    assert props.calls == [item['data'][0]['smiles'] for item in calls if item['tool_name'] == 'property_calculator']
    return result, calls, model


def _batch_view(query, history, owner, operation='lipinski', **options):
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    view = WebTurnProjection(query, owner, history)
    read = dict(source='descriptors', scope='existing', operation=operation, positions=options.pop('positions', []), remaining='', **options)
    return read_displayed(view, read), view.entry


def _pending_pair(batch):
    reply, entry = _batch_view('请用表里的数据判断这两个分子的五规则。',
                               [dict(agent_used=True, batch_property_evidence=batch)], 's', row_scope='pair')
    assert reply['status'] == 'partial' and 'pending_descriptor_read' in entry
    return [entry]


def _key_reply(query, history, owner='s'):
    from src.web.displayed_science import resume_descriptor_read
    from src.web.web_business import WebTurnProjection
    view = WebTurnProjection(query, owner, history)
    return resume_descriptor_read(view, allow_previous_field=True), view.entry


def _rule_read(question=None, position=1):
    read = dict(source='descriptors', operation='lipinski', positions=[position], remaining='')
    if question:
        read['fill_ref'] = question
    return read


@pytest.mark.parametrize('question', [
    '根据刚才的结果，这个分子是否符合 Lipinski 五规则？如果还缺少指标，请先计算再判断。',
    '漏的那几栏请补齐，再看它过不过五规则。',
    'Would this one break the rule of five? Fill in the gaps as needed.',
    '你能给它过一遍口服药那四关吗？缺项就补算。',
])
def test_pi_completes_missing_lipinski_once_and_reuses_the_verified_values(tmp_path, question):
    import json
    history = [_single()]
    result, calls, model = _run_read(tmp_path, history, question, _rule_read(question),
                                      dict(scope='fill', operation='lipinski'))
    assert result['status'] == 'completed', result['content']
    assert len(model.calls) == 2
    options = json.loads(model.calls[0][-1]['content'])['complete_descriptor']
    assert options.pop('position') == 1
    assert 'lipinski' in options.get('operations', [options.get('operation')])
    assert json.loads(model.calls[1][-1]['content']) == {
        'review_missing_descriptors': question, 'available_completion': options,
        'work_clauses': json.loads(model.calls[0][-1]['content'])['work_clauses']}
    assert [item['tool_name'] for item in calls] == ['drug_likeness_assessment']
    assert calls[0]['data'][0]['smiles'] == 'CCO'
    again, calls, _ = _run_read(tmp_path, history, question, _rule_read(question))
    assert not calls and again['status'] == 'completed', (again, history)
    assert '四项均未超过阈值' in again['content'] and 'CCO' in again['content']
