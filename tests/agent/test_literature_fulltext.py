import asyncio
import json

import pytest

from tests.agent.test_web_decision_runtime import actual_app

from src.literature.fulltext import (select_passages, validate_fulltext_claims, request_fulltext_analysis,
                                     kinetic_method_evidence, kinetic_pair_evidence)
from src.target_search.remote_clients import RemoteSourceError


def _payload(pmcid='PMC456'):
    return [{'documents': [{'id': pmcid, 'passages': [
        {'offset': 10, 'infons': {'section_type': 'RESULTS', 'type': 'title_2'}, 'text': 'Kinase measurements'},
        {'offset': 100, 'infons': {'section_type': 'RESULTS', 'type': 'paragraph'},
         'text': 'We estimated erlotinib inhibition constants by enzyme kinetics.'},
        {'offset': 200, 'infons': {'section_type': 'RESULTS', 'type': 'paragraph'},
         'text': 'The L858R/T790M mutant showed an estimated inhibition constant of 41 nM.'},
        {'offset': 300, 'infons': {'section_type': 'REF', 'type': 'paragraph'},
         'text': 'A cited article mentioned T790M.'},
    ]}]}]


def test_select_passages_binds_document_and_preserves_preceding_context():
    result = select_passages(_payload(), 'PMC456', '分析 EGFR T790M 对厄洛替尼的影响。')
    assert [item['offset'] for item in result] == [100, 200]
    assert all(item['section'] == 'RESULTS' and item['heading'] == 'Kinase measurements' for item in result)
    assert 'enzyme kinetics' in result[0]['text'] and '41 nM' in result[1]['text']


def test_pmcid_in_question_identifies_the_paper_and_preserves_its_passages():
    question = '总结 PMID 123 的全文'
    reference = select_passages(_payload(), 'PMC456', question)
    assert reference
    assert select_passages(_payload(), 'PMC456', question + ' (PMC456)') == reference
    assert select_passages(_payload(), 'PMC456', '总结 PMID#123 (PMC456) 的全文') == reference


def test_select_passages_rejects_document_mismatch_and_missing_identifier():
    with pytest.raises(RemoteSourceError):
        select_passages(_payload('PMC999'), 'PMC456', '分析 T790M。')
    assert select_passages(_payload(), 'PMC456', '分析 F999X。') == []


def test_summary_selects_bounded_body_evidence_across_sections():
    paragraphs = [
        (10, 'REF', 'Citation only.'), (20, 'METHODS', 'Assay conditions were held constant.'),
        (30, 'RESULTS', 'X' * 2501), (40, 'RESULTS', 'The first group responded.'),
        (50, 'RESULTS', 'The second group responded.'), (60, 'RESULTS', 'Response varied.'),
        (70, 'DISCUSS', 'Independent replication is needed.'),
    ]
    document = [{'documents': [{'id': 'PMC456', 'passages': [
        {'offset': offset, 'infons': {'section_type': section, 'type': 'paragraph'}, 'text': text}
        for offset, section, text in paragraphs]}]}]
    selected = select_passages(document, 'PMC456', '总结 PMID 123 的全文')
    assert [p['offset'] for p in selected] == [20, 40, 50, 70]


def test_lowercase_drug_name_selects_only_relevant_fulltext():
    document = _payload()
    document[0]['documents'][0]['passages'].append({
        'offset': 400, 'infons': {'section_type': 'RESULTS', 'type': 'paragraph'},
        'text': 'Pseudorerlotinib also affected the cells.'})
    assert [p['offset'] for p in select_passages(
        document, 'PMC456', '分析 PMID 123 的全文，说明 erlotinib 的实验结果')] == [100]
    assert select_passages(document, 'PMC456', '分析 PMID 123 的全文，说明 gefitinib 的实验结果') == []
    assert select_passages(document, 'PMC456', '分析 PMID 123 的全文，说明 erlotinib 对 F999X 的作用') == []


def test_drug_results_are_not_crowded_out_by_generic_words_or_methods():
    passages = [{'offset': i * 10, 'infons': {'section_type': 'METHODS', 'type': 'paragraph'},
                 'text': 'An erlotinib stock solution was prepared.'} for i in range(1, 6)]
    passages.extend([
        {'offset': 60, 'infons': {'section_type': 'RESULTS', 'type': 'paragraph'},
         'text': 'The experimental results in the control group were recorded.'},
        {'offset': 70, 'infons': {'section_type': 'RESULTS', 'type': 'paragraph'},
         'text': 'Erlotinib-treated cells showed a lower growth rate.'},
    ])
    document = [{'documents': [{'id': 'PMC456', 'passages': passages}]}]
    selected = select_passages(document, 'PMC456', '分析 PMID 123 的全文，说明 experimental results for erlotinib')
    assert len(selected) == 4
    assert 70 in [p['offset'] for p in selected]
    assert 60 not in [p['offset'] for p in selected]


def test_passage_selection_prioritizes_relevant_headings_over_first_keyword_hits():
    paragraphs = [{'offset': i * 100, 'infons': {'section_type': 'RESULTS', 'type': 'paragraph'},
                   'text': 'EGFR variants were tested at several ATP concentrations.'} for i in range(1, 6)]
    paragraphs += [
        {'offset': 600, 'infons': {'section_type': 'RESULTS', 'type': 'title_2'},
         'text': 'ATP affinity explains inhibitor sensitivity'},
        {'offset': 700, 'infons': {'section_type': 'RESULTS', 'type': 'paragraph'},
         'text': 'EGFR variants with lower ATP affinity showed greater inhibitor sensitivity.'}]
    payload = [{'documents': [{'id': 'PMC456', 'passages': paragraphs}]}]
    result = select_passages(payload, 'PMC456', '说明 EGFR 变体的 ATP 亲和力与抑制剂敏感性的关系。')
    assert 700 in [item['offset'] for item in result]
    assert len(result) <= 4


def test_kinetic_method_evidence_requires_explicit_measurement_and_estimation():
    passage = {'offset': 100, 'section': 'RESULTS', 'heading': 'Kinetics',
        'text': ('We undertook steady state kinetic measurements of TKD activities to measure ATP constants '
                 'and inhibition constants (KI) for erlotinib using the Cheng–Prusoff equation.')}
    evidence = kinetic_method_evidence([passage])
    assert evidence['offset'] == 100 and evidence['quote'] in passage['text']
    assert 'Cheng–Prusoff equation' in evidence['quote']
    assert kinetic_method_evidence([{**passage, 'text': passage['text'].replace('kinetic measurements', 'crystal structures')}]) is None
    assert kinetic_method_evidence([{**passage, 'text': passage['text'].replace('using the Cheng–Prusoff equation', 'using direct binding')}]) is None


def test_kinetic_pair_evidence_requires_explicit_groups_values_and_order():
    passage = {'offset': 200, 'section': 'RESULTS', 'heading': 'Kinetics', 'text': (
        'Equivalent experiments with L858R- and L858R/T790M-mutated TKDs (Supplementary Fig. 3a, b) '
        'gave KI values of 4.7 ± 2.3 and 41 ± 14 nM respectively, indicating reduced affinity.')}
    result = kinetic_pair_evidence([passage], '分析 T790M。')
    assert result['offset'] == 200
    assert result['groups'] == [('L858R', '4.7 ± 2.3', 'nM'), ('L858R/T790M', '41 ± 14', 'nM')]
    assert kinetic_pair_evidence([{**passage, 'text': passage['text'].replace('respectively', 'approximately')}], '分析 T790M。') is None
    assert kinetic_pair_evidence([passage], '分析 F999X。') is None


def test_fulltext_claims_require_exact_passage_quote_and_supported_numbers():
    passages = select_passages(_payload(), 'PMC456', '分析 T790M。')
    claim = {'offset': 200, 'text': '该突变体的估算抑制常数为41 nM。',
             'quote': 'L858R/T790M mutant showed an estimated inhibition constant of 41 nM'}
    data = {'claims': [claim]}
    assert validate_fulltext_claims(json.dumps(data, ensure_ascii=False), passages, '分析 T790M。') == data['claims']
    claim['text'] = '该突变体的估算抑制常数为99 nM。'
    assert validate_fulltext_claims(json.dumps(data, ensure_ascii=False), passages, '分析 T790M。') is None
    claim['text'] = '该突变体的估算抑制常数为41 nM。'
    claim['quote'] = 'mutant showed an estimated inhibition constant of 41 nM'
    assert validate_fulltext_claims(json.dumps(data, ensure_ascii=False), passages, '分析 T790M。') is None
    claim['quote'] = 'L858R/T790M mutant showed an estimated inhibition constant of 41 nM'
    claim['offset'] = 100
    assert validate_fulltext_claims(json.dumps(data, ensure_ascii=False), passages, '分析 T790M。') is None


def test_fulltext_claims_preserve_verified_claims_and_original_whitespace():
    passages = [{'offset': 1, 'section': 'RESULTS', 'heading': 'Test',
                 'text': 'The measured inhibition constant was 4.7\u2009±\u20092.3 nM in this experiment.'}]
    valid = {'offset': 1, 'text': '抑制常数为4.7 ± 2.3 nM。',
             'quote': 'constant was 4.7 ± 2.3 nM in this experiment'}
    bad = {'offset': 1, 'text': '抑制常数为99 nM。', 'quote': 'constant was 4.7 ± 2.3 nM in this experiment'}
    actual = validate_fulltext_claims(json.dumps({'claims': [valid, bad]}, ensure_ascii=False), passages, '分析结果。')
    assert len(actual) == 1 and actual[0]['text'] == valid['text']
    assert actual[0]['quote'] in passages[0]['text'] and '\u2009' in actual[0]['quote']


def test_fulltext_quote_normalizes_dash_only_and_returns_source_characters():
    passages = [{'offset': 1, 'section': 'RESULTS', 'heading': 'Methods',
                 'text': 'Inhibition constants were estimated using the Cheng–Prusoff equation.'}]
    claim = {'offset': 1, 'text': '抑制常数通过酶动力学估算。',
             'quote': 'constants were estimated using the Cheng-Prusoff equation'}
    result = validate_fulltext_claims(json.dumps({'claims': [claim]}, ensure_ascii=False), passages, '论文中的 Ki 如何得到？')
    assert result and result[0]['quote'] in passages[0]['text']
    assert 'Cheng–Prusoff' in result[0]['quote']
    claim['quote'] = 'constants were measured directly using the Cheng-Prusoff equation'
    assert validate_fulltext_claims(json.dumps({'claims': [claim]}, ensure_ascii=False), passages, '论文中的 Ki 如何得到？') is None


def test_fulltext_recovers_comparison_excerpt_only_from_original_sentence():
    text = ('Equivalent experiments with L858R- and L858R/T790M-mutated TKDs gave KI values of '
            '4.7 ± 2.3 and 41 ± 14 nM respectively, indicating reduced drug binding affinity in the mutant '
            'in this particular biochemical measurement under the reported experimental conditions.')
    passage = {'offset': 1, 'section': 'RESULTS', 'heading': 'Kinetics', 'text': text}
    claim = {'offset': 1, 'text': 'L858R 为4.7 ± 2.3 nM，L858R/T790M 为41 ± 14 nM。',
             'quote': 'The model changed and extended the original quote so it is not an exact contiguous '
                      'quotation and it is far longer than twenty five words, which should not be displayed.'}
    result = validate_fulltext_claims(json.dumps({'claims': [claim]}, ensure_ascii=False), [passage], '分析 T790M。')
    assert len(result) == 1
    excerpt = result[0]['quote']
    assert text.startswith(excerpt) and len(excerpt.split()) <= 25
    assert all(value in excerpt for value in ('L858R-', 'T790M', '4.7', '2.3', '41', '14', 'respectively'))
    assert excerpt.endswith('respectively,')


def test_fulltext_analysis_returns_source_bound_model_interpretation():
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    passages = select_passages(_payload(), 'PMC456', '分析 T790M。')
    class Model:
        def __init__(self): self.calls = 0
        async def decide(self, messages, **kwargs):
            self.calls += 1
            data = json.loads(messages[-1]['content'])
            if 'claims' in data:
                assert data['passages'][1]['offset'] == 200
                value = {'assessments': [{'index': 0, 'category': 'direct'}]}
            else:
                assert 'exactly one' in messages[0]['content']
                value = {'claims': [{'offset': 200, 'text': '该突变体的估算抑制常数为41 nM。',
                                     'quote': 'L858R/T790M mutant showed an estimated inhibition constant of 41 nM'}]}
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(value, ensure_ascii=False), evidence_ids=[]), None, 'fulltext', {})
    model = Model()
    answer = asyncio.run(request_fulltext_analysis(model, 'native', '分析 T790M。', 'PMC456', passages))
    assert model.calls == 2 and '41 nM' in answer
    assert 'https://pmc.ncbi.nlm.nih.gov/articles/PMC456/' in answer
    assert '模型' in answer and '核对' in answer


@pytest.mark.parametrize('repaired', [True, False])
def test_fulltext_extraction_repairs_schema_once_with_same_sources(repaired):
    from src.agent.contracts import AgentErrorCode, AgentExecutionError
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    passages = select_passages(_payload(), 'PMC456', '分析 T790M。')
    class Model:
        def __init__(self): self.calls = []
        async def decide(self, messages, **kwargs):
            self.calls.append((messages, kwargs))
            data = json.loads(messages[-1]['content'])
            assert data['passages'] == passages
            if len(self.calls) == 1 or not repaired:
                return DecisionResponse(None, AgentExecutionError(AgentErrorCode.INVALID_OUTPUT, 'rejected',
                    {'reason': 'invalid_decision_schema', 'schema_issues': [
                        {'path': 'decision.finish.evidence_ids', 'type': 'missing'}]}), None, {})
            if 'claims' in data:
                value = {'assessments': [{'index': 0, 'category': 'direct'}]}
            else:
                assert 'invalid_decision_schema' in messages[0]['content']
                assert kwargs['timeout_seconds'] <= self.calls[0][1]['timeout_seconds']
                value = {'claims': [{'offset': 200, 'text': '该突变体的估算抑制常数为41 nM。',
                         'quote': 'L858R/T790M mutant showed an estimated inhibition constant of 41 nM'}]}
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(value, ensure_ascii=False), evidence_ids=[]), None, 'fulltext', {})
    model = Model()
    answer = asyncio.run(request_fulltext_analysis(model, 'native', '分析 T790M。', 'PMC456', passages))
    assert len(model.calls) == (3 if repaired else 2)
    assert ('41 nM' in answer) if repaired else answer is None


def test_fulltext_analysis_does_not_display_model_misattributed_numeric_claim():
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    passages = [{'offset': 1, 'section': 'RESULTS', 'heading': 'Enzyme kinetics',
                 'text': 'L858R and L858R/T790M enzymes gave KI values of 4.7 and 41 nM respectively.'}]
    incorrect = 'L858R/T790M has both KI values of 4.7 and 41 nM.'
    class Model:
        async def decide(self, messages, **kwargs):
            data = json.loads(messages[-1]['content'])
            value = ({'assessments': [{'index': 0, 'category': 'direct'}]} if 'claims' in data else
                     {'claims': [{'offset': 1, 'text': incorrect,
                                  'quote': 'L858R and L858R/T790M enzymes gave KI values of 4.7 and 41 nM respectively'}]})
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(value, ensure_ascii=False), evidence_ids=[]), None, 'fulltext', {})
    answer = asyncio.run(request_fulltext_analysis(Model(), 'native', '分析 T790M。', 'PMC456', passages))
    assert incorrect not in answer
    assert 'L858R and L858R/T790M enzymes gave KI values' in answer
    assert '模型' in answer and '原文片段' in answer
    assert 'respectively…' in answer


@pytest.mark.parametrize('query,offset,quote', [
    ('请分析 PMID 123 的全文，说明 T790M 对抑制常数的影响。', 200,
     'L858R/T790M mutant showed an estimated inhibition constant of 41 nM'),
    ('总结 PMID 123 的全文', 100, 'estimated erlotinib inhibition constants by enzyme kinetics'),
    ('分析 PMID 123 的全文，说明 erlotinib 的实验结果', 100,
     'estimated erlotinib inhibition constants by enzyme kinetics'),
])
def test_web_fulltext_request_retrieves_open_article_and_uses_configured_model(monkeypatch, tmp_path, query, offset, quote):
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from src.target_search.remote_clients import BoundedJsonClient
    from pi_web_support import make_web_handler, run_web_turn
    monkeypatch.setattr(EuropePMCClient, 'search', lambda self, value, **kwargs: {'hit_count': 1, 'articles': [
        {'pmid': '123', 'pmcid': 'PMC456', 'open_access': True, 'title': 'Study', 'year': '2022'}]})
    def request(self, source, method, url, **kwargs):
        assert source == 'PMC_BioC' and url.endswith('/PMC456/unicode')
        return _payload()
    monkeypatch.setattr(BoundedJsonClient, 'request_json', request)
    class Model:
        async def decide(self, messages, **kwargs):
            data = json.loads(messages[-1]['content'])
            assert data['question'] == query
            if 'catalog' in data:
                return _paper_read(data)
            value = ({'assessments': [{'index': 0, 'category': 'direct'}]} if 'claims' in data else
                     {'claims': [{'offset': offset, 'text': '论文报告了估算的抑制常数。', 'quote': quote}]})
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(value, ensure_ascii=False), evidence_ids=[]), None, 'fulltext', {})
    history = []
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'fulltext.sqlite'), model=Model())
    result, _ = run_web_turn(handler, query, history=history, session='s')
    assert result['status'] == 'partial' and quote in result['content']
    assert 'https://pmc.ncbi.nlm.nih.gov/articles/PMC456/' in result['content']
    assert history[-1]['literature_fulltext']['pmcid'] == 'PMC456'


class FulltextPlanner:
    async def decide(self, messages, **options):
        from src.agent.contracts.decision import FinishDecision
        from src.agent.decision_transport import DecisionResponse
        data = json.loads(messages[-1]['content'])
        if 'catalog' in data:
            return _paper_read(data)
        return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
            text='{"claims":[]}', evidence_ids=[]), None, 'fulltext', {})


def test_web_fulltext_respects_tool_permission_and_unavailable_open_access(monkeypatch, tmp_path):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from pi_web_support import make_web_handler, run_web_turn
    calls = []
    def search(self, query, **kwargs):
        calls.append(query)
        return {'hit_count': 1, 'articles': [{'pmid': '123', 'pmcid': None, 'open_access': False}]}
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'not-open.sqlite'), model=FulltextPlanner())
    query = '请分析 PMID 123 的全文，说明 T790M 的实验结果。'
    disabled, _ = run_web_turn(handler, query, enable_tools=False)
    assert '未启用' in disabled['content'] and not calls
    unavailable, _ = run_web_turn(handler, query)
    assert len(calls) == 1 and '开放全文' in unavailable['content']
    assert unavailable['status'] == 'partial'


@pytest.mark.parametrize('question', [
    '请获取 PMID 27379394 的开放全文，核对其中 hERG 阳性样本的 IC50 标准。如果全文不可用，请明确说明未核实，不要根据摘要推断阈值。',
    '查阅 PMID 27379394 的全文；我想知道论文中的 hERG 标签依据什么实验标准。不要重新预测。',
    '请检索 PMID 27379394 的论文全文，解释其中的实验方法？',
])
def test_natural_fulltext_request_is_not_activity_prediction(question):
    from src.web.web_business import WebTurnProjection
    from src.web.result_readback import available_reads, read_result
    view = WebTurnProjection(question, 'owner', [])
    assert available_reads(view)['fulltext']['pmid'] == '27379394'
    read = {'source': 'fulltext', 'pmid': '27379394', 'field': 'passages'}
    answer = read_result(view, read, enable_tools=True)
    assert answer['fulltext_pmid'] == '27379394'
    assert answer['fulltext_question'] == question
    disabled = read_result(view, read, enable_tools=False)
    assert '未启用' in disabled['content'] and 'fulltext_pmid' not in disabled


@pytest.mark.parametrize('extra', ['再预测 CCO 的活性。', '然后计算 CCO 的分子量。', '执行分子对接。',
                                  '请帮我预测 CCO 的活性。', '并比较PMID 123 的结果。'])
def test_fulltext_request_does_not_swallow_new_scientific_operation(extra):
    from src.web.web_business import WebTurnProjection
    question = '请获取 PMID 27379394 的开放全文，核对其中 hERG 的 IC50 标准。' + extra
    from src.web.result_readback import read_result
    view = WebTurnProjection(question, 'owner', [])
    result = read_result(view, {'source': 'fulltext', 'pmid':'27379394', 'field':'passages'}, enable_tools=True)
    assert 'fulltext_pmid' not in result


@pytest.mark.parametrize('failure', [False, True])
def test_fulltext_lookup_distinguishes_missing_access_and_service_failure(monkeypatch, tmp_path, failure):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from src.target_search.remote_clients import RemoteSourceError
    from pi_web_support import make_web_handler, run_web_turn
    calls = []
    def search(self, query, **kwargs):
        calls.append(query)
        if failure:
            raise RemoteSourceError('EuropePMC', 'timeout', retryable=True)
        return {'hit_count': 1, 'articles': [{'pmid': '27379394', 'pmcid': None, 'open_access': False}]}
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'fulltext-status.sqlite'), model=FulltextPlanner())
    history = []
    result, _ = run_web_turn(handler,
        '请获取 PMID 27379394 的开放全文，核对其中 hERG 阳性样本的 IC50 标准。'
        '如果全文不可用，请明确说明未核实，不要根据摘要推断阈值。', history=history, session='s')
    assert calls == ['EXT_ID:27379394 AND SRC:MED']
    assert result['status'] == 'partial' and '未核实' in result['content']
    assert ('暂不可用' in result['content']) == failure
    assert ('未提供' in result['content']) != failure
    lookup = history[-1]['literature_fulltext_lookup']
    assert lookup['status'] == ('retrieval_failed' if failure else 'no_open_fulltext')
    assert lookup['session_id'] == 's' and lookup['pmid'] == '27379394'
    assert 'literature_fulltext' not in history[-1]


def test_web_fulltext_rejects_mismatched_bioc_document(monkeypatch, tmp_path):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from src.target_search.remote_clients import BoundedJsonClient
    from pi_web_support import make_web_handler, run_web_turn
    monkeypatch.setattr(EuropePMCClient, 'search', lambda self, query, **kwargs: {'hit_count': 1, 'articles': [
        {'pmid': '123', 'pmcid': 'PMC456', 'open_access': True}]})
    monkeypatch.setattr(BoundedJsonClient, 'request_json', lambda self, *args, **kwargs: _payload('PMC999'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'wrong-document.sqlite'), model=FulltextPlanner())
    result, _ = run_web_turn(handler, '请分析 PMID 123 的全文，说明 T790M 的实验结果。')
    assert result['status'] == 'partial' and '未核对正文' in result['content']
    assert '41 nM' not in result['content'] and 'PMC999' not in result['content']


def _paper_read(data, field='passages'):
    from src.agent.contracts.decision import ToolDecision
    from src.agent.decision_transport import DecisionResponse
    source = data['catalog']['fulltext']
    decision = ToolDecision(version='1', action='tool', tool_name='read_displayed_result',
        arguments={'source': 'fulltext', 'pmid': source['pmid'], 'field': field}, purpose='verify the displayed paper')
    return DecisionResponse(decision, None, 'fulltext-read', {})


def test_fulltext_followup_reuses_owned_context_and_checks_source_hashes(monkeypatch, tmp_path):
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from src.target_search.remote_clients import BoundedJsonClient
    from pi_web_support import make_web_handler, run_web_turn
    question = '请分析 PMID 123 的全文，说明 T790M 对抑制常数的影响。'
    followup = '这两个数值分别对应哪个突变？论文中的 Ki 是直接测量的 Kd 吗？'
    monkeypatch.setattr(EuropePMCClient, 'search', lambda self, value, **kwargs: {'hit_count': 1, 'articles': [
        {'pmid': '123', 'pmcid': 'PMC456', 'open_access': True}]})
    state = {'changed': False}
    def request(self, source, method, url, **kwargs):
        payload = _payload()
        if state['changed']:
            payload[0]['documents'][0]['passages'][2]['text'] += ' Updated.'
        return payload
    monkeypatch.setattr(BoundedJsonClient, 'request_json', request)
    class Model:
        def __init__(self): self.calls = []
        async def decide(self, messages, **kwargs):
            data = json.loads(messages[-1]['content'])
            self.calls.append(data)
            if 'catalog' in data:
                return _paper_read(data)
            value = ({'assessments': [{'index': 0, 'category': 'direct'}]} if 'claims' in data else
                     {'claims': [{'offset': 200, 'text': '估算抑制常数为41 nM。',
                                  'quote': 'L858R/T790M mutant showed an estimated inhibition constant of 41 nM'}]})
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(value, ensure_ascii=False), evidence_ids=[]), None, 'fulltext', {})
    model = Model()
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'followup-fulltext.sqlite'), model=model)
    history = []
    first, _ = run_web_turn(handler, question, history=history, session='s')
    assert '41 nM' in first['content']
    second, _ = run_web_turn(handler, followup, history=history, session='s')
    assert second['status'] == 'partial' and 'PMC456' in second['content']
    assert question in model.calls[-2]['question'] and followup in model.calls[-2]['question']
    assert 'SMILES' not in second['content']
    before = len(model.calls)
    state['changed'] = True
    changed, _ = run_web_turn(handler, followup, history=history, session='s')
    assert '正文已变化' in changed['content'] and len(model.calls) == before + 1


def test_fulltext_followup_rejects_foreign_session_and_disabled_tools():
    from src.web.web_business import WebTurnProjection
    history = [{'user': '请分析 PMID 123 的全文，说明 T790M 的实验结果。',
                'literature_fulltext': {'session_id': 'a', 'pmid': '123', 'pmcid': 'PMC456', 'passages': [
                    {'offset': 1, 'section': 'RESULTS', 'heading': '', 'sha256': 'a' * 64}]}}]
    query = '这两个数值分别对应哪个突变？论文中的 Ki 是直接测量的 Kd 吗？'
    from src.web.result_readback import available_reads, read_result
    read = {'source': 'fulltext', 'field': 'passages', 'pmid': '123', 'remaining': ''}
    foreign_view = WebTurnProjection(query, 'b', history)
    assert 'fulltext' not in available_reads(foreign_view)
    foreign = read_result(foreign_view, read, enable_tools=True)
    assert foreign['status'] == 'partial' and not foreign.get('fulltext_pmid')
    disabled_view = WebTurnProjection(query, 'a', history)
    disabled = read_result(disabled_view, read, enable_tools=False)
    assert disabled_view.entry['literature_fulltext']['source_question'] == history[0]['user']
    assert '未启用' in disabled['content'] and not disabled.get('fulltext_pmid')
    assert WebTurnProjection(query + '请执行对接。', 'a', history).followup(enable_tools=True) is None
    for mixed in (query + '然后导出结果。', '请阅读 PMID 123 的全文，然后导出结果。'):
        assert WebTurnProjection(mixed, 'a', history).followup(enable_tools=True) is None
        result = read_result(WebTurnProjection(mixed, 'a', history), read, enable_tools=True)
        assert result['status'] == 'partial' and not result.get('fulltext_pmid')



def test_generic_number_followup_without_paper_context_is_not_intercepted():
    from src.web.web_business import WebTurnProjection
    assert WebTurnProjection('这两个数值分别是多少？', 'a', []).followup(enable_tools=True) is None


@pytest.mark.parametrize('question,field,include_values', [
    ('这两个数值分别对应哪个突变？论文中的 Ki 是直接测量的 Kd 吗？', 'kinetic_method_and_values', True),
    ('这是直接量到的，还是从别的读数推出来的？请把两组各自的结果也列出来。',
     'kinetic_method_and_values', True),
    ('这是直接量到的，还是从别的读数推出来的？', 'kinetic_method', False),
])
def test_fulltext_followup_reports_source_backed_ki_method(monkeypatch, tmp_path, question, field, include_values):
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from src.target_search.remote_clients import BoundedJsonClient
    from pi_web_support import make_web_handler, run_web_turn
    monkeypatch.setattr(EuropePMCClient, 'search', lambda self, query, **kwargs: {'hit_count': 1, 'articles': [
        {'pmid': '123', 'pmcid': 'PMC456', 'open_access': True}]})
    def request(self, source, method, url, **kwargs):
        payload = _payload()
        payload[0]['documents'][0]['passages'][1]['text'] = (
            'We undertook steady state kinetic measurements of TKD activities to measure ATP constants '
            'and inhibition constants (KI) for erlotinib using the Cheng–Prusoff equation.')
        payload[0]['documents'][0]['passages'][2]['text'] = (
            'Equivalent experiments with L858R- and L858R/T790M-mutated TKDs gave KI values of '
            '4.7 ± 2.3 and 41 ± 14 nM respectively, indicating reduced affinity.')
        return payload
    monkeypatch.setattr(BoundedJsonClient, 'request_json', request)
    class Model:
        def __init__(self): self.calls = 0
        async def decide(self, messages, **kwargs):
            self.calls += 1
            data = json.loads(messages[-1]['content'])
            if 'catalog' in data:
                return _paper_read(data, field if 'pmcid' in data['catalog']['fulltext'] else 'passages')
            value = ({'assessments': [{'index': 0, 'category': 'direct'}]} if 'claims' in data else
                     {'claims': [{'offset': 200, 'text': '估算抑制常数为41 nM。',
                                  'quote': 'L858R- and L858R/T790M-mutated TKDs gave KI values of 4.7 ± 2.3 and 41 ± 14 nM respectively'}]})
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(value, ensure_ascii=False), evidence_ids=[]), None, 'fulltext', {})
    model = Model()
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'method-followup.sqlite'), model=model)
    history = []
    run_web_turn(handler, '请分析 PMID 123 的全文，说明 T790M 的实验结果。', history=history, session='s')
    before = model.calls
    result, _ = run_web_turn(handler, question, history=history, session='s')
    assert '稳态酶动力学' in result['content'] and 'Cheng–Prusoff' in result['content']
    assert '不应当作直接测得的 Kd' in result['content']
    assert ('L858R：4.7 ± 2.3 nM' in result['content']) is include_values
    assert ('L858R/T790M：41 ± 14 nM' in result['content']) is include_values
    assert 'https://pmc.ncbi.nlm.nih.gov/articles/PMC456/' in result['content']
    assert model.calls == before + 1 and result['status'] == 'partial'


@pytest.mark.parametrize('wire,question,field,scope,expected_reads', [
    ('json', '该论文中比较组接受了什么处理？', 'passages', None, 1),
    ('native', '作者让对照组接受了什么处理？', 'passages', 'current', 1),
    ('json', '核对 pmc456 里作者给对照组做的处理。', 'passages', None, 1),
    ('native', '该论文中比较组这个词能换个写法吗？', None, None, 0),
    ('json', '只用已有记录，谈谈作者给对照组做的处理。', 'passages', 'current', 0),
    ('native', '手头留着的线索就够了，能说说他们的做法吗？', 'passages', 'existing', 0),
    ('native', '核对 PMC999 中的对照组。', 'passages', None, 0),
])
def test_mounted_homepage_binds_fulltext_reads(actual_app, monkeypatch, wire, question, field, scope, expected_reads):
    from src.literature.europe_pmc import EuropePMCClient
    from src.target_search.remote_clients import BoundedJsonClient
    from tests.agent.test_web_decision_runtime import ActualSocket, cookie_for, result_of

    # The real mounted route runs both model wire formats. Replace only the external services.
    searches, documents, decisions = [], [], []
    def search(self, query, *, limit):
        searches.append(query)
        return {'hit_count': 1, 'articles': [{'pmid': '123', 'pmcid': 'PMC456', 'open_access': True}]}
    def fetch(self, source, method, url, **opts):
        documents.append(url)
        return _payload()
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    monkeypatch.setattr(BoundedJsonClient, 'request_json', fetch)
    async def respond(payload):
        raw = payload['messages'][-1]['content']
        if raw == question:
            value = '可以写作“对照组”。'
        else:
            data = json.loads(raw)
            if 'catalog' in data:
                source = data['catalog']['fulltext']
                if 'pmcid' not in source:
                    assert source['pmid'] == '123' and data['question'] != question
                    return dict(version='1', action='tool', tool_name='read_displayed_result',
                        arguments={'source':'fulltext', 'pmid':'123', 'field':'passages'}, purpose='read paper')
                decisions.append((data['question'], source['pmid'], source['pmcid']))
                if field:
                    args = {'source': 'fulltext', 'pmid': source['pmid'], 'field': field}
                    if scope:
                        args.update(scope=scope, remaining='')
                    return dict(version='1', action='tool', tool_name='read_displayed_result',
                        arguments=args, purpose='verify paper')
                value = '{"route":"new_work"}'
            elif 'claims' in data:
                value = json.dumps({'assessments': [{'index': 0, 'category': 'direct'}]})
            else:
                value = json.dumps({'claims': [{'offset': 200, 'text': '估算抑制常数为41 nM。',
                    'quote': 'L858R/T790M mutant showed an estimated inhibition constant of 41 nM'}]})
        return dict(version='1', action='finish', response_kind='chat', evidence_ids=[], text=value)

    async def run():
        async with actual_app(ordinary_policy=None, wire=wire, respond=respond) as app:
            owner = await cookie_for(app.app)
            async with ActualSocket(app.app, owner) as socket:
                await socket.ready()
                first = await socket.turn({'message': '请分析 PMID 123 的全文，说明 T790M 的实验结果。',
                                           'result_format': 'summary_details_v1'})
                assert len(searches) == len(documents) == 1
                if wire == 'native':
                    frames = await socket.turn({'message': question})
            if wire == 'json':
                restore = {'type': 'restore_research_context', 'pointer': first[-1]['metadata']['research_context']}
                async with ActualSocket(app.app, await cookie_for(app.app)) as foreign:
                    await foreign.ready()
                    await foreign.send(restore)
                    assert (await foreign.receive())['available'] is False
                async with ActualSocket(app.app, owner) as socket:
                    await socket.ready()
                    await socket.send(restore)
                    assert '文献' in (await socket.receive())['scopes']
                    frames = await socket.turn({'message': question})
            answer = result_of(frames)
            assert decisions == [(question, '123', 'PMC456')]
            assert searches == ['EXT_ID:123 AND SRC:MED'] * (1 + expected_reads)
            assert len(documents) == 1 + expected_reads and all('PMC456' in url for url in documents)
            if expected_reads:
                assert 'PMC456' in answer['final_answer']
            elif not field:
                assert '对照组' in answer['final_answer']
            elif scope == 'existing':
                assert '未重新检索全文' in answer['final_answer']
    asyncio.run(run())


def test_clarifying_a_paper_reference_keeps_the_original_fulltext_and_subject():
    from src.agent.contracts.decision import ToolDecision
    from src.agent.decision_transport import DecisionResponse
    from src.web.result_readback import available_reads, propose_read, read_result
    from src.web.web_business import WebTurnProjection

    class Model:
        async def decide(self, messages, **kwargs):
            args = {'route': 'clarify'}
            return DecisionResponse(ToolDecision(version='1', action='tool', tool_name='read_displayed_result',
                arguments=args, purpose='resolve the reference'), None, 'clarify', {})

    origin = '请分析 PMID 123 的全文。'
    history = [{'user': origin, 'literature_fulltext': {'session_id': 's', 'pmid': '123', 'pmcid': 'PMC456',
        'passages': [{'offset': 1, 'section': 'METHODS', 'heading': '', 'sha256': 'a' * 64}]}}]
    view = WebTurnProjection('这里指的是什么？', 's', history)
    read = asyncio.run(propose_read(Model(), 'native', view.query, available_reads(view),
        timeout_seconds=10, max_tokens=200, input_budget=None))
    assert read and read['source'] == 'unresolved_read'
    assert read_result(view, read, enable_tools=True)['awaiting_read_clarification']
    next_view = WebTurnProjection('作者让对照组接受了什么处理？', 's', [view.entry])
    assert available_reads(next_view)['fulltext']['pmid'] == '123'
    result = read_result(next_view, {'source': 'fulltext', 'pmid': '123', 'field': 'passages'}, enable_tools=True)
    assert result['fulltext_source_question'] == origin


@pytest.mark.parametrize('question,choose_paper,expected', [
    ('阅读 PMID 123 的全文，这句按钮文案能短一点吗？', False, 0),
    ('PMID 123，我想核对原文里作者怎样选样本。', True, 1),
    ('只用已有记录，谈谈 PMID 123 的样本。', True, 0),
    ('PMID 123 的入组标准是什么？然后导出结果。', True, 0),
])
def test_first_named_paper_fulltext_is_chosen_by_pi(actual_app, monkeypatch, question, choose_paper, expected):
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.test_web_decision_runtime import ActualSocket, cookie_for, result_of
    calls, catalogs = [], []
    def search(self, query, *, limit):
        calls.append((query, limit))
        return {'hit_count': 1, 'articles': [{'pmid': '123', 'pmcid': None, 'open_access': False}]}
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    async def decide(payload):
        raw = payload['messages'][-1]['content']
        if raw == question:
            reply = '可以写“读原文”。'
        else:
            data = json.loads(raw)
            catalog = data['catalog']
            catalogs.append(catalog)
            if choose_paper:
                return dict(version='1', action='tool', tool_name='read_displayed_result',
                    arguments={'source':'fulltext', 'pmid':'123', 'field':'passages'}, purpose='read primary paper')
            reply = '{"route":"new_work"}'
        return dict(version='1', action='finish', response_kind='chat', text=reply, evidence_ids=[])

    async def run():
        async with actual_app(ordinary_policy=None, respond=decide) as app:
            async with ActualSocket(app.app, await cookie_for(app.app)) as socket:
                await socket.ready()
                result = result_of(await socket.turn({'message': question}))
                assert len(catalogs) == 1 and catalogs[0]['fulltext']['pmid'] == '123', catalogs
                assert calls == [('EXT_ID:123 AND SRC:MED', 2)] * expected
                if expected:
                    assert result['status'] == 'partial' and '未提供' in result['final_answer']
                if not choose_paper:
                    assert '读原文' in result['final_answer']
    asyncio.run(run())


def test_fresh_named_paper_uses_new_subject_without_carrying_old_claims():
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    origin = '请核对 PMID 123 关于 T790M 的结果。'
    history = [{'user': origin, 'literature_fulltext': {'session_id': 's', 'pmid': '123', 'pmcid': 'PMC456',
        'source_question': origin, 'passages': [{'offset': 10, 'sha256': 'a' * 64, 'heading': '', 'section': 'METHODS'}]}}]
    read = {'source': 'fulltext', 'pmid': '123', 'field': 'passages', 'scope': 'refresh'}
    question = 'PMID 123，这次另查 gefitinib 的部分。'
    fresh = read_result(WebTurnProjection(question, 's', history), read, enable_tools=True)
    assert fresh['fulltext_question'] == question and 'fulltext_previous' not in fresh
    follow = read_result(WebTurnProjection('请重新核对刚才引用的部分。', 's', history),
                         read, enable_tools=True)
    assert follow['fulltext_previous'] == history[0]['literature_fulltext']
    assert follow['fulltext_source_question'] == origin


@pytest.mark.parametrize('pmcid,expected_documents', [('PMC456', 1), ('PMC999', 0)])
def test_first_named_paper_checks_pmcid_before_reading_the_document(monkeypatch, tmp_path, pmcid, expected_documents):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from src.target_search.remote_clients import BoundedJsonClient
    from pi_web_support import make_web_handler, run_web_turn
    records, docs = [], []
    def search(self, query, *, limit):
        records.append((query, limit))
        return {'hit_count': 1, 'articles': [{'pmid': '123', 'pmcid': 'PMC456', 'open_access': True}]}
    def fetch(self, source, method, url, **opts):
        docs.append(url)
        return _payload()
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    monkeypatch.setattr(BoundedJsonClient, 'request_json', fetch)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'paper.sqlite'), model=FulltextPlanner())
    history = []
    result, _ = run_web_turn(handler, f'PMID 123，对应 {pmcid}。我想看看原文的纳入标准。', history=history, session='s')
    assert records == [('EXT_ID:123 AND SRC:MED', 2)]
    assert len(docs) == expected_documents and all('PMC456' in url for url in docs)
    if expected_documents:
        saved = history[-1]['literature_fulltext']
        assert (saved['session_id'], saved['pmid'], saved['pmcid']) == ('s', '123', 'PMC456')
        assert saved['passages']
    else:
        assert '不对应' in result['content']
        assert 'literature_fulltext' not in history[-1]
