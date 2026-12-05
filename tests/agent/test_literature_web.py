import pytest

from src.web.web_business import WebTurnProjection
from tests.agent.test_web_decision_runtime import actual_app


def _review_response(messages, pmid_fields=('abstract',)):
    import json
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    data = json.loads(messages[-1]['content'])
    if 'named_paper' in data.get('catalog', {}):
        from src.agent.contracts.decision import ToolDecision
        decision = ToolDecision(version='1', action='tool', tool_name='read_displayed_result',
            arguments={'source': 'named_paper', 'pmid': data['catalog']['named_paper']['pmid'], 'fields': list(pmid_fields),
                       'scope': 'current', 'remaining': ''}, purpose='read the requested paper')
        return DecisionResponse(decision, None, 'paper-read', {})
    if 'candidates' not in data:
        return None
    value = {'assessments': [{'index': item['index'], 'category': 'direct'} for item in data['candidates']]}
    return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
        text=json.dumps(value), evidence_ids=[]), None, 'review', {})


def test_homepage_list_plan_preserves_query_order_and_skips_synthesis(monkeypatch, tmp_path):
    from src.agent.contracts.decision import ToolDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import make_web_handler, run_web_turn

    class Planner:
        def __init__(self):
            self.calls = []
            self.arguments = {}

        async def decide(self, messages, **kwargs):
            self.calls.append(messages[-1]['content'])
            decision = ToolDecision(version='1', action='tool', tool_name='search_literature',
                arguments=self.arguments, purpose='list the matching records')
            return DecisionResponse(decision, None, 'list-plan', {})

    requests = []
    def search(self, query, *, limit=5):
        requests.append((query, limit))
        return {'hit_count': 2, 'articles': [
            {'pmid': pmid, 'title': title, 'year': '2021', 'publication_types': ['Journal Article'],
             'url': f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/', 'abstract': abstract}
            for pmid, title, abstract in [('222', 'First result', None), ('101', 'Second result', 'A complete abstract.')]]}
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    planner = Planner()
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'list.sqlite'), model=planner)
    cases = [
        ('检索文献：PRISMA 2020', {'query_ref': 'PRISMA 2020'}, 'PRISMA 2020'),
        ('请用 PRISMA 2020 找论文，只列书目就够了。', {'query_ref': 'PRISMA 2020'}, 'PRISMA 2020'),
        ('咖啡因的论文给我一份书目，只要原始研究。', {'terms': ['caffeine'], 'title_terms': [], 'primary_ref': '原始研究'},
         '("caffeine") AND PUB_TYPE:research-article NOT PUB_TYPE:review'),
    ]
    for index, (question, arguments, _) in enumerate(cases, 1):
        history = []
        planner.arguments = {'delivery': 'list', **arguments}
        answer, _ = run_web_turn(handler, question, history, f'session-{index}')
        assert planner.calls == [case[0] for case in cases[:index]]
        assert requests == [(case[2], 5) for case in cases[:index]] and answer['status'] == 'completed'
        assert answer['content'].index('First result') < answer['content'].index('Second result')
        assert [r['pmid'] for r in history[-1]['literature_evidence']['articles']] == ['222', '101']


def run_keyword_list(tmp_path, query, keywords, history=None, owner='s', **options):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from tests.agent.pi_web_support import PublicationModel, make_web_handler, run_web_turn
    model = PublicationModel({'delivery': 'list', 'query_ref': keywords})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'list.sqlite'), model)
    result, _ = run_web_turn(handler, query, history if history is not None else [], owner, **options)
    return result


def test_explicit_literature_keywords_return_linked_records(monkeypatch, tmp_path):
    from src.literature.europe_pmc import EuropePMCClient
    monkeypatch.setattr(EuropePMCClient, 'search', lambda self, query, **kwargs: {'hit_count': 1, 'articles': [
        {'pmid': '18227510', 'title': 'ATP affinity', 'year': '2008', 'abstract': None,
         'publication_types': ['Journal Article'], 'url': 'https://pubmed.ncbi.nlm.nih.gov/18227510/'}]})
    result = run_keyword_list(tmp_path, '检索文献：EGFR T790M ATP', 'EGFR T790M ATP')
    assert 'ATP affinity' in result['content'] and 'https://pubmed.ncbi.nlm.nih.gov/18227510/' in result['content']
    assert '2008' in result['content'] and '不代表' in result['content']


def test_explicit_search_reports_local_query_limit(tmp_path):
    query = '检索文献：' + 'a' * 513
    result = run_keyword_list(tmp_path, query, 'a' * 513)
    assert result and result['status'] == 'not_calculated'
    assert '512' in result['content'] and '暂不可用' not in result['content']


def test_literature_search_respects_tool_permission_and_reports_failure(monkeypatch, tmp_path):
    from src.literature.europe_pmc import EuropePMCClient
    from src.target_search.remote_clients import RemoteSourceError
    def fail(self, query, **kwargs):
        raise RemoteSourceError('EuropePMC', 'timeout', retryable=True)
    monkeypatch.setattr(EuropePMCClient, 'search', fail)
    query = '检索文献：EGFR T790M ATP'
    disabled = run_keyword_list(tmp_path, query, 'EGFR T790M ATP', enable_tools=False)
    assert '未' in disabled['content'] and disabled['status'] != 'completed'
    failure = run_keyword_list(tmp_path, query, 'EGFR T790M ATP')
    assert '暂不可用' in failure['content'] and failure['status'] != 'completed'


def test_literature_title_that_looks_like_path_does_not_hide_all_results(monkeypatch, tmp_path):
    from src.literature.europe_pmc import EuropePMCClient
    from src.system.scientific_public_data import public_scientific_data
    monkeypatch.setattr(EuropePMCClient, 'search', lambda self, query, **kwargs: {'hit_count': 2, 'articles': [
        {'pmid': '123', 'title': 'EGFR /T790M/C797S inhibitors', 'year': '2026', 'abstract': None,
         'publication_types': ['Journal Article'], 'url': 'https://pubmed.ncbi.nlm.nih.gov/123/'},
        {'pmid': '456', 'title': 'Kinase affinity study', 'year': '2025', 'abstract': None,
         'publication_types': ['Journal Article'], 'url': 'https://pubmed.ncbi.nlm.nih.gov/456/'}]})
    content = run_keyword_list(tmp_path, '检索文献：EGFR T790M ATP', 'EGFR T790M ATP')['content']
    assert 'Kinase affinity study' in content and '123' in content
    assert not public_scientific_data(content)[1]


def test_open_ended_literature_request_offers_the_original_question_to_pi():
    query = '请给我支持 EGFR T790M 结论的论文来源。'
    from src.web.web_request import prepare_web_request
    assert WebTurnProjection(query, 's', []).followup(enable_tools=True) is None
    request = prepare_web_request({'message': query, 'enable_tools': True}, session_id='s', trace_id='open')
    assert request.request_kind == 'chat' and not request.required_tools and request.context.query == query


def test_literature_ordinal_uses_only_owned_search_results(monkeypatch, tmp_path):
    from src.literature.europe_pmc import EuropePMCClient
    monkeypatch.setattr(EuropePMCClient, 'search', lambda self, query, **kwargs: {'hit_count': 2, 'articles': [
        {'pmid': '123', 'title': 'First study', 'year': '2025', 'abstract': 'First abstract.',
         'publication_types': ['Review'], 'url': 'https://pubmed.ncbi.nlm.nih.gov/123/'},
        {'pmid': '456', 'title': 'Second study', 'year': '2024',
         'abstract': 'This study investigates kinase interactions in a cellular model.',
         'publication_types': ['Journal Article'], 'url': 'https://pubmed.ncbi.nlm.nih.gov/456/'}]})
    history = []
    result = run_keyword_list(tmp_path, '检索文献：EGFR kinase', 'EGFR kinase', history, 'session-a')
    assert '1.' in result['content'] and '2.' in result['content']
    query = '第二篇是什么类型的文章？它的摘要研究了什么？'
    answer = WebTurnProjection(query, 'session-a', history).read_paper(2, ['publication_types', 'abstract'])
    assert 'Second study' in answer['content'] and '456' in answer['content']
    assert 'Journal Article' in answer['content'] and 'This study investigates' in answer['content']
    assert '摘要原文摘录' in answer['content'] and '2024' in answer['content']
    assert answer['summary_source']['pmid'] == '456'
    assert answer['summary_source']['abstract'] == 'This study investigates kinase interactions in a cellular model.'
    assert 'First study' not in answer['content']
    foreign = WebTurnProjection(query, 'session-b', history).read_paper(2, ['publication_types', 'abstract'])
    assert '456' not in foreign['content'] and foreign['status'] == 'partial'
    assert WebTurnProjection(query + '请执行对接。', 'session-a', history).followup(enable_tools=True) is None


def test_research_pmid_followup_is_bound_to_the_owned_selected_abstract():
    from src.literature.summary_evidence import prepare_abstract
    source = prepare_abstract({'pmid': '456', 'url': 'https://pubmed.ncbi.nlm.nih.gov/456/',
                               'abstract': 'The study measured kinase binding in a biochemical assay.'})
    history = [{'literature_research': {'session_id': 'session-a',
        'attempts': [{'sources': [source]}]}}]
    query = '请概括 PMID 456 的摘要，说明是否测量 T790M 直接结合亲和力。'
    projection = WebTurnProjection(query, 'session-a', history)
    result = projection.read_named_paper('456', ['abstract'], 'current', True, query)
    assert result['research_summary_source'] == source
    assert '摘要中未出现 T790M' in result['content']
    assert '不能据此判断全文' in result['content']
    assert result['source_research_question'] == query
    assert projection.entry['literature_research'] == {
        **history[0]['literature_research'], 'last_read': {'reference': 'pmid', 'pmid': '456', 'fields': ['abstract']}}
    foreign = WebTurnProjection(query, 'session-b', history).read_named_paper('456', ['abstract'], 'existing', False, query)
    assert foreign['status'] == 'partial' and not foreign.get('research_summary_source')
    missing = WebTurnProjection(query, 'session-a', history).read_named_paper('789', ['abstract'], 'existing', False, query)
    assert missing['status'] == 'partial' and not missing.get('research_summary_source')
    assert WebTurnProjection(query + '请执行对接。', 'session-a', history).followup(enable_tools=True) is None
    mixed = '请概括 PMID 456 的摘要，并计算 CCO 的 LogP。'
    assert WebTurnProjection(mixed, 'session-a', history).followup(enable_tools=True) is None


def test_research_ordinal_followup_uses_visible_owned_candidate_order():
    from src.literature.summary_evidence import prepare_abstract
    first = prepare_abstract({'pmid': '123', 'url': 'https://pubmed.ncbi.nlm.nih.gov/123/',
                              'abstract': 'The first study examined a formulation.'})
    second = prepare_abstract({'pmid': '456', 'url': 'https://pubmed.ncbi.nlm.nih.gov/456/',
                               'abstract': 'The second study measured kinase binding.'})
    evidence = {'session_id': 'session-a', 'attempts': [{'sources': [first, second]}],
                'candidates': [{'pmid': '123', 'title': 'First', 'year': '2022'},
                               {'pmid': '456', 'title': 'Second', 'year': '2002'}]}
    history = [{'literature_research': evidence}]
    projection = WebTurnProjection('第二篇论文的摘要说了什么？', 'session-a', history)
    result = projection.read_paper(2)
    assert result['research_summary_source'] == second
    assert 'Second' in result['content'] and 'PMID 456' in result['content']
    assert projection.entry['literature_research'] == {**evidence, 'last_read': {'fields': ['abstract'], 'pmid': '456'}}
    foreign = WebTurnProjection('第二篇论文的摘要说了什么？', 'session-b', history).read_paper(2)
    assert not foreign.get('research_summary_source') and '缺少' in foreign['content']
    missing = WebTurnProjection('第三篇论文的摘要说了什么？', 'session-a', history).read_paper(3)
    assert not missing.get('research_summary_source') and '没有' in missing['content']


def test_research_pmid_followup_uses_configured_model_and_bound_question(tmp_path):
    import json
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.summary_evidence import prepare_abstract
    from pi_web_support import make_web_handler, run_web_turn
    source = prepare_abstract({'pmid': '456', 'url': 'https://pubmed.ncbi.nlm.nih.gov/456/',
                               'abstract': 'The study measured kinase binding in a biochemical assay.'})
    question = '请概括 PMID 456 的摘要，说明是否测量 T790M 直接结合亲和力。'
    class Model:
        async def decide(self, messages, **kwargs):
            review = _review_response(messages)
            if review: return review
            data = json.loads(messages[-1]['content'])
            assert data['question'] == question and data['sources'][0]['pmid'] == '456'
            value = {'claims': [{'pmid': '456', 'text': '研究测量结合。',
                                 'quote': 'study measured kinase binding'}]}
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(value, ensure_ascii=False), evidence_ids=[]), None, 'follow-up', {})
    history = [{'literature_research': {'session_id': 's', 'attempts': [{'sources': [source]}]}}]
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'research-followup.sqlite'), model=Model())
    complete, _ = run_web_turn(handler, question, history=history, session='s')
    assert 'pubmed.ncbi.nlm.nih.gov/456/' in complete['content']
    assert 'The study measured kinase binding in a biochemical assay.' in complete['content']
    assert '摘要中未出现 T790M' in complete['content']
    assert complete['status'] == 'partial'


def test_direct_pmid_search_retrieves_exact_record_and_uses_configured_model(monkeypatch, tmp_path):
    import json
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from pi_web_support import make_web_handler, run_web_turn
    query = '请概括 PMID 456 的摘要，说明是否测量 T790M 直接结合亲和力。'
    searches = []
    class Model:
        async def decide(self, messages, **kwargs):
            review = _review_response(messages)
            if review: return review
            data = json.loads(messages[-1]['content'])
            assert data['question'] == query and data['sources'][0]['pmid'] == '456'
            value = {'claims': [{'pmid': '456', 'text': '研究测量结合。',
                                 'quote': 'study measured kinase binding'}]}
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(value, ensure_ascii=False), evidence_ids=[]), None, 'follow-up', {})
    def search(self, search_query, **kwargs):
        searches.append(search_query)
        return {'hit_count': 1, 'articles': [{'pmid': '456', 'title': 'A study', 'year': '2022',
            'abstract': 'The study measured kinase binding in a biochemical assay.',
            'publication_types': ['Journal Article'], 'url': 'https://pubmed.ncbi.nlm.nih.gov/456/'}]}
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    history = []
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'direct-pmid.sqlite'), model=Model())
    complete, _ = run_web_turn(handler, query, history=history, session='s')
    assert searches == ['EXT_ID:456 AND SRC:MED']
    assert 'pubmed.ncbi.nlm.nih.gov/456/' in complete['content']
    assert 'A study' in complete['content'] and '2022' in complete['content']
    assert '摘要中未出现 T790M' in complete['content']
    assert history[-1]['literature_research']['attempts'][0]['sources'][0]['pmid'] == '456'
    assert complete['status'] == 'partial'


def test_composite_pmid_question_keeps_metadata_and_summary_obligations(monkeypatch, tmp_path):
    import json
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from pi_web_support import make_web_handler, run_web_turn
    query = ('请查询 PMID 456 的论文题目、DOI 和摘要，并概括摘要对 EGFR 与拉帕替尼结合的主要发现；'
             '没有核验的信息请明确说明。')
    searches = []
    def search(self, value, **kwargs):
        searches.append(value)
        return {'hit_count': 1, 'articles': [{'pmid': '456', 'title': 'EGFR binding study', 'year': '2022',
            'doi': '10.1000/example.1', 'abstract': 'The study measured EGFR binding in a biochemical assay.',
            'publication_types': ['Journal Article'], 'url': 'https://pubmed.ncbi.nlm.nih.gov/456/'}]}
    class Model:
        async def decide(self, messages, **kwargs):
            review = _review_response(messages, ('title', 'doi', 'abstract'))
            if review:
                return review
            data = json.loads(messages[-1]['content'])
            assert data['question'] == query and data['sources'][0]['pmid'] == '456'
            value = {'claims': [{'pmid': '456', 'text': '研究测量结合。',
                                 'quote': 'study measured EGFR binding'}]}
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(value, ensure_ascii=False), evidence_ids=[]), None, 'follow-up', {})
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'composite-pmid.sqlite'), model=Model())
    complete, _ = run_web_turn(handler, query)
    assert searches == ['EXT_ID:456 AND SRC:MED']
    assert 'EGFR binding study' in complete['content'] and '10.1000/example.1' in complete['content']
    assert 'pubmed.ncbi.nlm.nih.gov/456/' in complete['content']
    assert complete['status'] == 'partial'
    assert not (WebTurnProjection(query + '预测 CCO 的活性。', 's', []).followup(enable_tools=True) or {}).get('research_lookup_pmid')


def test_composite_pmid_reports_missing_abstract_and_doi_without_losing_title(monkeypatch, tmp_path):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from pi_web_support import make_web_handler, run_web_turn
    monkeypatch.setattr(EuropePMCClient, 'search', lambda self, *args, **kwargs: {
        'hit_count': 1, 'articles': [{'pmid': '456', 'title': 'A study', 'year': '2022',
            'doi': None, 'abstract': None, 'publication_types': [], 'url': 'https://pubmed.ncbi.nlm.nih.gov/456/'}]})
    from tests.agent.test_result_readback import ReadModel
    request = dict(source='named_paper', fields=['title', 'doi', 'abstract'], position=1, scope='current', remaining='')
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'composite-missing.sqlite'), model=ReadModel(request, request))
    query = '请查询 PMID 456 的论文题目、DOI 和摘要，并概括摘要对 EGFR 的主要发现。'
    complete, _ = run_web_turn(handler, query)
    assert complete['status'] == 'partial'
    assert 'A study' in complete['content'] and '未找到' in complete['content'] and 'DOI' in complete['content']


def test_direct_pmid_search_respects_tool_permission_and_rejects_other_pmid(monkeypatch, tmp_path):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from pi_web_support import make_web_handler, run_web_turn
    searches = []
    def search(self, search_query, **kwargs):
        searches.append(search_query)
        return {'hit_count': 1, 'articles': [{'pmid': '789', 'title': 'Another study', 'year': '2022',
            'abstract': 'This is an unrelated scientific abstract.', 'publication_types': ['Journal Article'],
            'url': 'https://pubmed.ncbi.nlm.nih.gov/789/'}]}
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    from tests.agent.test_result_readback import ReadModel
    request = dict(source='named_paper', fields=['abstract'], position=1, scope='current', remaining='')
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'direct-pmid-mismatch.sqlite'), model=ReadModel(request, request))
    query = '请概括 PMID 456 的摘要。'
    disabled, _ = run_web_turn(handler, query, enable_tools=False)
    assert not searches and '未启用' in disabled['content']
    result, _ = run_web_turn(handler, query)
    assert len(searches) == 1 and '789' not in result['content']
    assert result['status'] == 'partial' and '未找到' in result['content']


def test_direct_pmid_search_reports_remote_failure(monkeypatch, tmp_path):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from src.target_search.remote_clients import RemoteSourceError
    from pi_web_support import make_web_handler, run_web_turn
    def fail(self, query, **kwargs):
        raise RemoteSourceError('EuropePMC', 'timeout', retryable=True)
    monkeypatch.setattr(EuropePMCClient, 'search', fail)
    from tests.agent.test_result_readback import ReadModel
    request = dict(source='named_paper', fields=['abstract'], position=1, scope='current', remaining='')
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'direct-pmid-failure.sqlite'), model=ReadModel(request, request))
    result, _ = run_web_turn(handler, '请概括 PMID 456 的摘要。')
    assert result['status'] == 'partial' and '暂不可用' in result['content']
    assert 'pubmed.ncbi.nlm.nih.gov/456/' not in result['content']


def test_web_runtime_uses_configured_model_for_selected_abstract(monkeypatch, tmp_path):
    import json
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from pi_web_support import make_web_handler, run_web_turn
    class Model:
        def __init__(self): self.calls = []
        async def decide(self, messages, **kwargs):
            self.calls.append(messages)
            if messages[-1]['content'] == '检索文献：EGFR kinase':
                from tests.agent.pi_web_support import publication_proposal
                return publication_proposal({'delivery': 'list', 'query_ref': 'EGFR kinase'})
            if 'previously displayed result' in messages[0]['content']:
                return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                    text=json.dumps({'source': 'papers', 'fields': ['publication_types', 'abstract'],
                        'position': 1, 'scope': 'existing', 'remaining': ''}), evidence_ids=[]),
                    None, 'paper-read', {})
            text = json.dumps({'claims': [{'text': '研究考察了激酶相互作用。',
                'quote': 'This study investigates kinase interactions'}]}, ensure_ascii=False)
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=text, evidence_ids=[]), None, 'literature-1', {})
    monkeypatch.setattr(EuropePMCClient, 'search', lambda self, query, **kwargs: {'hit_count': 1, 'articles': [
        {'pmid': '456', 'title': 'A kinase study', 'year': '2024',
         'abstract': 'This study investigates kinase interactions in a cellular model.',
         'publication_types': ['Journal Article'], 'url': 'https://pubmed.ncbi.nlm.nih.gov/456/'}]})
    model = Model()
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'literature.sqlite'), model=model)
    history = []
    run_web_turn(handler, '检索文献：EGFR kinase', history=history, session='s')
    complete, _ = run_web_turn(handler, '第一篇是什么类型的文章？它的摘要研究了什么？',
                               history=history, session='s')
    assert len(model.calls) == 3 and 'Journal Article' in complete['content']
    assert '研究考察了激酶相互作用' in complete['content'] and 'pubmed.ncbi.nlm.nih.gov/456/' in complete['content']
    assert '核对' in complete['content']

@pytest.mark.parametrize('initial_question,tools_enabled', [
    ('只用刚才列出的那些，哪篇最早？', False),
    ('只用已有数据库记录，别做模型推断，哪篇发表最早？', True),
])
def test_published_list_selector_can_search_new_subject_or_compare_recorded_years(
        tmp_path, monkeypatch, initial_question, tools_enabled):
    from src.agent.contracts.decision import ToolDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import make_web_handler, run_web_turn

    class Planner:
        def __init__(self):
            self.calls = []
            self.tool = 'read_displayed_result'
            self.arguments = {}

        async def decide(self, messages, **kwargs):
            self.calls.append(messages[-1]['content'])
            decision = ToolDecision(version='1', action='tool', tool_name=self.tool,
                                    arguments=self.arguments, purpose='resolve the requested work')
            return DecisionResponse(decision, None, 'paper-plan', {})

    requests = []
    def search(self, query, *, limit):
        requests.append((query, limit))
        if limit == 10:
            return {'hit_count': 0, 'articles': []}
        return {'hit_count': 1, 'articles': [{'pmid': '505', 'title': 'New result', 'year': '2023',
                'url': 'https://pubmed.ncbi.nlm.nih.gov/505/', 'publication_types': [], 'abstract': None}]}

    monkeypatch.setattr(EuropePMCClient, 'search', search)
    history = [{'literature_evidence': {'session_id': 'owner', 'articles': [
        {'pmid': pmid, 'title': title, 'year': year}
        for pmid, title, year in [('101', 'First listed', '2024'), ('202', 'Early A', '2009'),
                                  ('303', 'Early B', '2009'), ('404', 'Undated', '年份未返回')]]}}]
    planner = Planner()
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'discover.sqlite'), model=planner)
    planner.arguments = {'source':'papers', 'field':'year', 'operation':'lowest', 'scope':'existing', 'remaining':''}
    result, _ = run_web_turn(handler, initial_question, history, 'owner', enable_tools=tools_enabled)
    assert '2009' in result['content'] and all(pmid in result['content'] for pmid in ('202','303'))
    assert '第 4 篇' in result['content'] and result['status'] == 'partial'
    assert len(planner.calls) == 1 and not requests
    planner.tool = 'search_literature'
    planner.arguments = {'delivery':'list', 'query_ref':'CONSORT 2010'}
    result, _ = run_web_turn(handler, '另一个问题，帮我找 CONSORT 2010 的出处，给我书目。', history, 'owner')
    assert result['status'] == 'completed' and 'New result' in result['content']
    assert len(planner.calls) == 2 and requests == [('CONSORT 2010', 5)]
    assert [row['pmid'] for row in history[-1]['literature_evidence']['articles']] == ['505']
    for question, enabled in [('只用已有记录，别联网再查 CONSORT 2010。', True),
                              ('只用刚才那份，CONSORT 2010 是哪年的？', True),
                              ('重新去找 CONSORT 2010 的出处。', False),
                              ('换个话题，去查 PRISMA 2020 的出处。', True)]:
        result, _ = run_web_turn(handler, question, history, 'owner', enable_tools=enabled)
        assert requests == [('CONSORT 2010', 5)] and result['status'] != 'completed'
    planner.tool = 'read_displayed_result'
    planner.arguments = {'source': 'papers', 'field': 'year', 'operation': 'highest', 'scope': 'existing', 'remaining': ''}
    result, _ = run_web_turn(handler, '看手头这份，最近的是哪篇？', history, 'owner')
    assert result['status'] == 'completed' and '2023' in result['content'] and '505' in result['content']
    assert len(requests) == 1

    planner.tool = 'search_literature'
    planner.arguments = {'delivery': 'evidence', 'terms': ['caffeine'], 'title_terms': []}
    result, _ = run_web_turn(handler, '换个话题，查查咖啡因的证据并解释。', history, 'owner')
    assert result['status'] == 'partial' and 'Europe PMC' in result['content'] and '0 条匹配记录' in result['content']
    assert requests[1:] == [('"caffeine"', 10), ('TITLE_ABS:"caffeine" sort_cited:y', 10)]


def test_table_cannot_authorize_partial_publication_search(tmp_path, monkeypatch):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import PublicationModel, make_web_handler, run_web_turn

    monkeypatch.setattr(EuropePMCClient, 'search', lambda *a, **kw: pytest.fail('partial external lookup'))
    history = [{'literature_evidence': {'session_id': 'owner', 'articles': [
        {'pmid': '101', 'title': 'Earlier publication', 'year': '2021'}]}}]
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'mixed.sqlite'),
                               PublicationModel({'delivery': 'list', 'terms': ['EGFR', 'CCO'], 'title_terms': []}))
    result, _ = run_web_turn(handler, '给我 EGFR 的论文来源，还要 CCO 的分子量。', history, 'owner')
    assert result['status'] != 'completed'


def test_first_turn_does_not_run_half_of_a_publication_and_property_request(tmp_path, monkeypatch):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.agent.tools.property_calculator import PropertyCalculator
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import make_web_handler, run_web_turn

    tool = PropertyCalculator()
    monkeypatch.setattr(tool, 'execute', lambda *a, **kw: pytest.fail('partial property calculation'))
    monkeypatch.setattr(EuropePMCClient, 'search', lambda *a, **kw: pytest.fail('partial publication search'))
    handler = make_web_handler([tool], SQLiteAgentStateStore(tmp_path / 'joint-request.sqlite'))
    result, frames = run_web_turn(handler, '给我 EGFR 的论文来源，还要 CCO 的分子量。', session='owner')
    assert result['status'] != 'completed' and not any(f.get('tool_result_sequence') for f in frames)


def test_new_source_question_after_molecular_table_uses_one_pi_decision(tmp_path, monkeypatch):
    from src.agent.contracts.decision import ToolDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_result_readback import descriptor_history

    calls, searches = [], []
    class Planner:
        async def decide(self, messages, **options):
            calls.append(messages)
            decision = ToolDecision(version='1', action='tool', tool_name='search_literature',
                arguments={'delivery': 'list', 'query_ref': 'PRISMA 2020'}, purpose='find original publication')
            return DecisionResponse(decision, None, 'lookup', {})

    def search(self, query, *, limit):
        searches.append(query)
        return {'hit_count': 0, 'articles': []}

    monkeypatch.setattr(EuropePMCClient, 'search', search)
    history = descriptor_history()
    history[0]['property_evidence']['tool_version'] = '1'
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'switch.sqlite'), model=Planner())
    result, _ = run_web_turn(handler, '另一个问题，PRISMA 2020 是谁发表的？给我出处。', history, 'owner')
    assert result['status'] == 'completed' and searches == ['PRISMA 2020']
    assert len(calls) == 1 and 'search_literature' in calls[0][0]['content']
    assert history[-1]['literature_evidence'] == {'session_id': 'owner', 'articles': []}


def test_publication_year_ties_clear_old_focus_and_unique_winner_is_available_next_turn():
    from src.web.result_readback import available_reads
    from src.web.web_business import WebTurnProjection

    rows = [{'pmid': '101', 'title': 'A', 'year': '2012'},
            {'pmid': '202', 'title': 'B', 'year': '2012'},
            {'pmid': '303', 'title': 'C', 'year': '2020'}]
    old = {'literature_research': {'session_id': 's', 'candidates': rows, 'attempts': [],
           'last_read': {'pmid': '303', 'reference': 'pmid', 'fields': ['abstract']}}}
    view = WebTurnProjection('哪篇最早？', 's', [old])
    assert view.compare_publication_years('lowest')['status'] == 'completed'
    tied = available_reads(WebTurnProjection('它的摘要呢？', 's', [view.entry]))
    assert 'named_paper' not in tied and 'last_read' not in tied['papers']
    view = WebTurnProjection('最晚的是？', 's', [view.entry])
    assert view.compare_publication_years('highest')['status'] == 'completed'
    current = available_reads(WebTurnProjection('它的摘要呢？', 's', [view.entry]))
    assert current['papers']['selected_pmid'] == '303'
    assert not available_reads(WebTurnProjection('它的摘要呢？', 'elsewhere', [view.entry]))

@pytest.mark.parametrize('first_question, title', [
    ('PRISMA 2020 是谁报道的？给我出处。', 'PRISMA 2020'), ('查找：PRISMA 2020', 'PRISMA 2020'),
    ('find PRISMA 2020', 'PRISMA 2020'),
    ('给我可以核对 PRISMA 2020 的来源。', 'PRISMA 2020'),
    ('Could you give me a source for PRISMA 2020?', 'PRISMA 2020'),
    ('请在PubMed数据库查 PRISMA 2020。', 'PRISMA 2020'),
    ('查找：PRISMA 2020 explanation and elaboration', 'PRISMA 2020 explanation and elaboration'),
])
def test_first_homepage_turn_can_find_sources_without_topic_keywords(tmp_path, monkeypatch, first_question, title):
    from src.agent.contracts.decision import FinishDecision, ToolDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import make_web_handler, run_web_turn

    questions = (first_question, '先说说该怎么查 PRISMA 2020，暂时别查。', '这套指南一般怎么用？')
    class Planner:
        def __init__(self):
            self.calls = []
        async def decide(self, messages, **options):
            question = messages[-1]['content']
            self.calls.append(question)
            if question == questions[0]:
                assert '"name":"search_literature"' in messages[0]['content'].replace(' ', '')
                decision = ToolDecision(version='1', action='tool', tool_name='search_literature',
                    arguments={'delivery': 'list', 'query_ref': title}, purpose='find the requested sources')
            else:
                decision = FinishDecision(version='1', action='finish', response_kind='chat', evidence_ids=[],
                                          text='可以先按名称搜索，再核对发表年份和文章标题。')
            return DecisionResponse(decision, None, 'source-first', {})

    planner, requests = Planner(), []
    def search(self, query, *, limit):
        requests.append((query, limit))
        return {'hit_count': 1, 'articles': [{'pmid': '123', 'title': 'Verified publication', 'year': '2021',
                'url': 'https://pubmed.ncbi.nlm.nih.gov/123/', 'publication_types': [], 'abstract': None}]}
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'source.sqlite'), model=planner)
    for index, question in enumerate(questions):
        history = []
        result, _ = run_web_turn(handler, question, history, f'session-{index}')
        assert result['status'] == 'completed', result['content']
        if index == 0:
            assert 'Verified publication' in result['content'] and 'https://pubmed.ncbi.nlm.nih.gov/123/' in result['content']
            assert history[-1]['literature_evidence']['articles'][0]['pmid'] == '123'
        else:
            assert '核对发表年份' in result['content'] and 'literature_evidence' not in history[-1]
        assert requests == [(title, 5)] and planner.calls == list(questions[:index+1])

@pytest.mark.parametrize('wire_mode', ['native', 'json'])
def test_pi_publication_decision_uses_the_provider_wire_protocol(tmp_path, monkeypatch, wire_mode):
    import asyncio
    import json
    import httpx
    from src.agent.openai_compatible_model import OpenAICompatibleModel
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_decision_transport_boundaries import wire

    question = '检索文献：PRISMA 2020'
    requests, searches = [], []
    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        return httpx.Response(200, json=wire(wire_mode, {'version': '1', 'action': 'tool', 'tool_name': 'search_literature',
            'arguments': {'delivery': 'list', 'query_ref': 'PRISMA 2020'}, 'purpose': 'retrieve sources'}))

    def search(self, query, *, limit):
        searches.append(query)
        return {'hit_count': 0, 'articles': []}
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        model = OpenAICompatibleModel('test-key', 'test-model', 'https://example.invalid/v1', client=client)
        handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'wire.sqlite'), model)
        handler.decision_runtime.wire_mode = wire_mode
        result, _ = run_web_turn(handler, question)
        assert result['status'] == 'completed' and searches == ['PRISMA 2020'], (result, [list(b.keys()) for b in requests])
        assert [body['messages'][-1]['content'] for body in requests] == [question]
        assert ('tools' in requests[0]) == (wire_mode == 'native')
        assert any('search_literature' in str(m['content']) for m in requests[0]['messages'] if m['role'] == 'system')
    finally:
        asyncio.run(client.aclose())


@pytest.mark.parametrize('rag_enabled,tools_enabled', [(True, True), (True, False), (False, True)])
def test_explicit_local_corpus_owns_paper_search(tmp_path, monkeypatch, rag_enabled, tools_enabled):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.agent.tools.rag_search_tool import RAGSearchTool
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_rag_tool_contract import InjectedService, record

    def public_search(*args, **kwargs):
        pytest.fail('local-only subject reached Europe PMC')
    monkeypatch.setattr(EuropePMCClient, 'search', public_search)
    service = InjectedService([record()])
    handler = make_web_handler([RAGSearchTool(service)], SQLiteAgentStateStore(tmp_path / 'local.sqlite'))
    question = '只查本地知识库里的论文，主题是 PRISMA 2020。'
    result, frames = run_web_turn(handler, question, session='owner', enable_rag=rag_enabled, enable_tools=tools_enabled)
    assert service.calls == ([(question, 5)] if rag_enabled else [])
    assert len(handler.model.messages) == 1
    if rag_enabled:
        assert result['status'] == 'completed'
        receipt = next(f for f in frames if f['type'] == 'agent_result')
        assert [r['tool_name'] for r in receipt['tool_result_sequence']] == ['rag_search']
    else:
        assert result['status'] != 'completed' and 'RAG' in result['content']


@pytest.mark.parametrize('question,allowed', [
    ('只在 PubMed 查 PRISMA 2020 的论文，不要查本地知识库。', True),
    ('在 PubMed 数据库查 PRISMA 2020。', True),
    ('Search the Europe PMC database for PRISMA 2020.', True),
    ('只在内部数据库查 PRISMA 2020 的论文。', False),
    ('Search our database for papers about PRISMA 2020.', False),
    ('在内部数据库查 PRISMA 2020。PubMed 只是对照。', False),
    ('只在 PubMed 查 PRISMA 2020 的论文，不要查本地知识库，也别联网。', False),
    ('只查本地知识库里的 PRISMA 2020 论文，不要再查 PubMed。', False),
    ('PRISMA 2020 的论文只看已有记录。', False),
    ('Find papers on PRISMA 2020 and run a simulation', False),
    ('Search for PRISMA 2020 papers; explain what the research found.', True),
    ('查询人 EGFR 的实验结构并检索相关论文。', False),
    ('检索 EGFR 的论文并保存模型。', False),
    ('查找 EGFR 耐药相关论文并概括摘要中的主要结论。', True),
])
def test_publication_permission_covers_the_requested_source_and_whole_operation(question, allowed):
    from src.agent.contracts.retrieval_scope import publication_search_in_scope
    assert publication_search_in_scope(question) is allowed


def test_switching_between_public_and_local_sources_uses_the_same_subject(tmp_path, monkeypatch):
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.agent.tools.rag_search_tool import RAGSearchTool
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import PlannedWebModel, make_web_handler, publication_proposal, run_web_turn
    from tests.agent.test_rag_tool_contract import InjectedService, record

    subject = 'PRISMA 2020'
    public_question = '只在 PubMed 查 PRISMA 2020 的论文，不要查本地知识库。'
    local_question = '只用RAG查 PRISMA 2020 的论文。'
    class Model(PlannedWebModel):
        async def decide(self, messages, **options):
            if 'previously displayed result' in messages[0]['content']:
                return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                    text='{"route":"new_work"}', evidence_ids=[]), None, 'change-source', {})
            if messages[-1]['content'] == public_question:
                return publication_proposal({'delivery': 'list', 'query_ref': subject})
            return await super().decide(messages, **options)

    public_calls = []
    def search(self, query, *, limit):
        public_calls.append(query)
        return {'hit_count': 1, 'articles': [{'pmid': '222', 'title': 'Verified public paper', 'year': '2021',
            'url': 'https://pubmed.ncbi.nlm.nih.gov/222/', 'publication_types': [], 'abstract': None}]}

    monkeypatch.setattr(EuropePMCClient, 'search', search)
    local = InjectedService([record()])
    handler = make_web_handler([RAGSearchTool(local)], SQLiteAgentStateStore(tmp_path / 'sources.sqlite'), Model())
    history = []
    published, _ = run_web_turn(handler, public_question, history, 'owner', enable_rag=True)
    assert 'Verified public paper' in published['content'] and public_calls == [subject] and not local.calls
    fetched, frames = run_web_turn(handler, local_question, history, 'owner', enable_rag=True)
    assert fetched['status'] == 'completed' and 'Verified public paper' not in fetched['content']
    receipt = next(frame for frame in frames if frame['type'] == 'agent_result')
    assert [row['tool_name'] for row in receipt['tool_result_sequence']] == ['rag_search']
    assert local.calls == [(local_question, 5)] and public_calls == [subject]


@pytest.mark.parametrize('question', [
    'PRISMA 2020 的论文提纲怎么写？', '同行评审这四个字是什么意思？',
    '“引用”和“转述”有什么区别？', '怎么给这一段加上来源栏？',
    'What is the difference between source and citation?',
    'What does resource mean?', '怎么向读者区分常识解释和模型推断？',
    '请给我写一句报告模板，把数据库中的原始记录与模型推断分开。',
    '教我如何把数据库记录和模型推断分开写。', 'How should I label a database record versus a hypothesis?',
    '请解释 EGFR 抑制剂设计中常见的 hinge binder 是什么，并区分数据库检索结果、常识解释和模型推断。',
])
def test_editorial_question_can_finish_in_one_ordinary_decision(tmp_path, monkeypatch, question):
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.agent.tools.rag_search_tool import RAGSearchTool
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_rag_tool_contract import InjectedService, record

    class Model:
        calls = 0
        async def decide(self, messages, **options):
            self.calls += 1
            assert messages[-1]["content"] == question
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text='可以从研究问题、实验方法和结果三部分起草。', evidence_ids=[]), None, 'advice', {})

    monkeypatch.setattr(EuropePMCClient, 'search', lambda *a, **kw: pytest.fail('unrequested search'))
    model = Model()
    local = InjectedService([record()])
    handler = make_web_handler([RAGSearchTool(local)], SQLiteAgentStateStore(tmp_path / 'advice.sqlite'), model)
    result, _ = run_web_turn(handler, question, session='owner', enable_rag=True)
    assert result['status'] == 'completed' and '实验方法' in result['content'] and model.calls == 1
    assert local.calls == []


@pytest.mark.parametrize('rag_enabled', [True, False])
@pytest.mark.parametrize('question', ['界面上的“本地知识库”五个字应该怎么翻译？', '只解释什么是 RAG。',
                                      '把在本地知识库里查 CCO 这句话译成英文。'])
def test_local_corpus_mention_can_finish_without_retrieval(tmp_path, monkeypatch, rag_enabled, question):
    from src.agent.contracts.decision import FinishDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.agent.tools.rag_search_tool import RAGSearchTool
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_rag_tool_contract import InjectedService, record

    class Model:
        calls = 0

        async def decide(self, messages, **options):
            self.calls += 1
            assert messages[-1]['content'] == question
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text='这里指本地知识库。', evidence_ids=[]), None, 'definition', {})

    monkeypatch.setattr(EuropePMCClient, 'search', lambda *a, **kw: pytest.fail('unexpected public search'))
    model = Model()
    service = InjectedService([record()])
    handler = make_web_handler([RAGSearchTool(service)], SQLiteAgentStateStore(tmp_path / 'definition.sqlite'), model)
    result, frames = run_web_turn(handler, question, session='owner', enable_rag=rag_enabled)
    assert service.calls == []
    assert result['status'] == 'completed' and result['content'] == '这里指本地知识库。'
    assert model.calls == 1
    assert not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('wire_mode', ['native', 'json'])
def test_local_lookup_uses_current_question_after_an_ordinary_turn(tmp_path, wire_mode):
    import asyncio
    import json
    import httpx
    from src.agent.openai_compatible_model import OpenAICompatibleModel
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.agent.tools.rag_search_tool import RAGSearchTool
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_decision_transport_boundaries import wire
    from tests.agent.test_rag_tool_contract import InjectedService, record

    first = '界面上的“本地知识库”五个字应该怎么翻译？'
    second = '那就在本地知识库里找一下 PRISMA 2020。'
    questions = []
    def respond(request):
        messages = json.loads(request.content)['messages']
        query = messages[-1]['content']
        questions.append(query)
        if query == first:
            decision = dict(version='1', action='finish', response_kind='chat',
                            text='可以写作 Local Knowledge Base。', evidence_ids=[])
        else:
            assert query == second
            assert any(m['role'] == 'assistant' and 'Local Knowledge Base' in m['content'] for m in messages)
            decision = dict(version='1', action='tool', tool_name='rag_search',
                            arguments={'step_ref': 'rag_search'}, purpose='retrieve the local records')
        return httpx.Response(200, json=wire(wire_mode, decision))

    service = InjectedService([record()])
    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        model = OpenAICompatibleModel('test-key', 'test-model', 'https://example.invalid/v1', client=client)
        handler = make_web_handler([RAGSearchTool(service)], SQLiteAgentStateStore(tmp_path / 'wire.sqlite'), model)
        handler.decision_runtime.wire_mode = wire_mode
        history = []
        explained, _ = run_web_turn(handler, first, history, 'owner', enable_rag=False)
        assert explained['status'] == 'completed' and not service.calls
        retrieved, frames = run_web_turn(handler, second, history, 'owner', enable_rag=True, rag_count=2)
        assert retrieved['status'] == 'completed' and questions == [first, second]
        assert service.calls == [(second, 2)]
        receipt = next(frame for frame in frames if frame['type'] == 'agent_result')
        assert [row['tool_name'] for row in receipt['tool_result_sequence']] == ['rag_search']
    finally:
        asyncio.run(client.aclose())


@pytest.mark.parametrize('question,tool,args', [
    ('请查本地知识库。', 'search_literature', {'query_ref': 'PRISMA'}),
    ('请查本地知识库。', 'rag_search', {'query': 'another subject'}),
    ('请查本地知识库。', 'rag_search', {'step_ref': 'unrelated'}),
    ('本地知识库是什么？只看已有记录。', 'rag_search', {'step_ref': 'rag_search'}),
])
def test_local_source_cannot_dispatch_another_action(tmp_path, monkeypatch, question, tool, args):
    from src.agent.contracts.decision import ToolDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.agent.tools.rag_search_tool import RAGSearchTool
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_rag_tool_contract import InjectedService, record

    class Model:
        async def decide(self, messages, **options):
            return DecisionResponse(ToolDecision(version='1', action='tool', tool_name=tool, arguments=args,
                                                 purpose='lookup'), None, 'proposal', {})
    monkeypatch.setattr(EuropePMCClient, 'search', lambda *a, **kw: pytest.fail('unexpected public search'))
    service = InjectedService([record()])
    handler = make_web_handler([RAGSearchTool(service)], SQLiteAgentStateStore(tmp_path / 'scope.sqlite'), Model())
    result, _ = run_web_turn(handler, question, session='owner', enable_rag=True)
    assert result['status'] != 'completed' and service.calls == []


@pytest.mark.parametrize('question', [
    '检索内部数据库中的类似分子。', 'Search our database for similar molecules.',
    '检索数据库 ChEMBL 中的类似分子。', 'Search the database ChEMBL for similar molecules.',
    '检索数据库中类似分子，并查询内部数据库里的相似分子。',
    '请查询本地知识库和内部数据库中的分子记录。',
])
def test_unknown_molecular_database_can_clarify_without_querying_another_source(tmp_path, monkeypatch, question):
    from src.agent.contracts.decision import ClarifyDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.agent.tools.rag_search_tool import RAGSearchTool
    from src.literature.europe_pmc import EuropePMCClient
    from src.web.web_request import prepare_web_request
    from tests.agent.pi_web_support import make_web_handler, run_web_turn
    from tests.agent.test_rag_tool_contract import InjectedService, record

    prepared = prepare_web_request({'message': question, 'enable_tools': True, 'enable_rag': True},
                                   session_id='owner', trace_id='check-source')
    assert prepared.request_kind == 'chat' and not prepared.allowed_tools

    clarification = '你指的是哪一个数据库？可以提供库名或已有记录。'
    class Model:
        calls = 0
        async def decide(self, messages, **kwargs):
            self.calls += 1
            assert messages[-1]['content'] == question
            assert 'search_literature' not in messages[0]['content']
            decision = ClarifyDecision(version='1', action='clarify', question=clarification, missing_fields=['source'])
            return DecisionResponse(decision, None, 'choose-source', {})

    monkeypatch.setattr(EuropePMCClient, 'search', lambda *a, **kw: pytest.fail('unexpected public search'))
    service, model = InjectedService([record()]), Model()
    handler = make_web_handler([RAGSearchTool(service)], SQLiteAgentStateStore(tmp_path / 'clarify.sqlite'), model)
    result, frames = run_web_turn(handler, question, session='owner', enable_rag=True)
    assert clarification in result['content'] and model.calls == 1
    assert not service.calls and not any(f.get('tool_result_sequence') for f in frames)


def test_first_turn_publication_proposal_respects_permissions_and_query_binding(tmp_path, monkeypatch):
    from src.agent.contracts.decision import ToolDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import make_web_handler, run_web_turn

    class Planner:
        async def decide(self, messages, **options):
            decision = ToolDecision(version='1', action='tool', tool_name='search_literature',
                arguments={'delivery': 'list', 'query_ref': 'PRISMA 2020'}, purpose='retrieve sources')
            return DecisionResponse(decision, None, 'request', {})

    def unexpected(*args, **kwargs):
        pytest.fail('A disabled or unbound publication request reached the database')

    monkeypatch.setattr(EuropePMCClient, 'search', unexpected)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'denied.sqlite'), model=Planner())
    for index, (question, enabled) in enumerate([
            ('PRISMA 2020 是谁报道的？给我出处。', False),
            ('先说说 PRISMA 2020 该怎么查，别联网。', True),
            ('先说说 PRISMA 2020 的论文该怎么查，暂时别查。', True),
            ('检索文献：PRISMA 2020，然后导出结果。', True),
            ('find PRISMA 2020 and calculate the logP of CCO', True),
            ('查找：PRISMA 2020', False),
            ('只在内部数据库查 PRISMA 2020 的论文。', True),
            ('CONSORT 2010 是谁报道的？给我出处。', True)]):
        history = []
        result, _ = run_web_turn(handler, question, history, str(index), enable_tools=enabled)
        assert result['status'] != 'completed' and 'literature_evidence' not in history[-1]

def test_first_turn_evidence_uses_only_source_results_within_the_model_budget(tmp_path, monkeypatch):
    from src.agent.contracts.decision import ToolDecision
    from src.agent.decision_transport import DecisionResponse
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.pi_web_support import make_web_handler, run_web_turn

    class Planner:
        calls = 0
        async def decide(self, messages, **options):
            self.calls += 1
            decision = ToolDecision(version='1', action='tool', tool_name='search_literature',
                arguments={'delivery': 'evidence', 'terms': ['caffeine'], 'title_terms': []},
                purpose='look for supporting evidence')
            return DecisionResponse(decision, None, 'evidence-first', {})

    calls = []
    def search(self, query, *, limit):
        calls.append((query, limit))
        return {'hit_count': 1, 'articles': [{'pmid': '123', 'title': 'Verified publication', 'year': '2021',
                'url': 'https://pubmed.ncbi.nlm.nih.gov/123/', 'publication_types': ['Journal Article'],
                'abstract': 'The researchers studied caffeine consumption in a cohort.'}]}
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    model = Planner()
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'budget.sqlite'), model=model)
    handler.decision_runtime.max_model_requests = 1
    history = []
    result, _ = run_web_turn(handler, '关于咖啡因，有谁做过实验？给我出处，顺带讲讲发现。', history, 's',
                             result_format='summary_details_v1')
    assert result['status'] == 'partial' and model.calls == 1
    assert len(calls) == 2 and all(limit == 10 for _, limit in calls)
    audit = handler.decision_runtime.store.get_run(result['trace_id'])['metadata']
    assert audit['decision_loop']['publication_search_requests'] == 2
    assert 'search_literature' in audit['decision_loop']['allowed_tools']
    assert history[-1]['literature_research']['candidates'][0]['pmid'] == '123'
    assert 'pubmed.ncbi.nlm.nih.gov/123/' in result['content'] and '尚无可核验的摘要解读' in result['content']


@pytest.mark.parametrize('reconnect,topic,decision,should_search', [
    (False, 'PRISMA 2020', 'tool', True),
    (True, 'ADMET 与药代动力学综述', 'tool', True),
    (False, '预测模型的校准', 'tool', True),
    (False, 'PRISMA 2020，然后计算 CCO 的分子量', 'tool', False),
    (False, '先不用查了', 'finish', False),
    (True, '换成 PubMed 查 PRISMA 2020', 'tool', False),
    (False, 'PRISMA 2020，并把结果导出到文件', 'tool', False),
    (False, '只看已有记录，不要检索', 'tool', False),
])
def test_local_retrieval_clarification_uses_supplied_topic(actual_app, reconnect, topic, decision, should_search):
    import asyncio
    from src.agent.tooling.factory import build_tool_registry
    from src.agent.tools.rag_search_tool import RAGSearchTool
    from tests.agent.test_rag_tool_contract import InjectedService, record
    from tests.agent.test_web_decision_runtime import ActualSocket, cookie_for, result_of

    question = '请在本地知识库找一下资料，保留原始记录。'
    requests = []
    async def respond(payload):
        query = payload['messages'][-1]['content']
        requests.append(query)
        if query == question:
            return dict(version='1', action='clarify', question='想在本地资料里查什么主题？',
                        missing_fields=['local_search_topic'])
        if decision == 'finish':
            return dict(version='1', action='finish', response_kind='chat', text='好的。', evidence_ids=[])
        return dict(version='1', action='tool', tool_name='rag_search',
                    arguments={'step_ref': 'rag_search'}, purpose='retrieve the clarified topic')

    async def exercise():
        service = InjectedService([record()])
        async with actual_app(ordinary_policy=None, respond=respond) as app:
            tool = build_tool_registry([RAGSearchTool(service)]).resolve('rag_search')
            app.app.agent_tool_registry.register(tool)
            cookie = await cookie_for(app.app)
            async with ActualSocket(app.app, cookie) as socket:
                await socket.ready()
                pending = result_of(await socket.turn(dict(type='chat', message=question, enable_tools=False,
                                                           enable_rag=True, rag_count=2)))
                assert pending['metadata'].get('waiting_for_input') and not service.calls, pending
                resume = dict(type='resume', trace_id=pending['trace_id'],
                              continuation_id=pending['metadata']['continuation_id'], message=topic)
                if not reconnect:
                    result = result_of(await socket.turn(resume))
            if reconnect:
                async with ActualSocket(app.app, await cookie_for(app.app)) as foreign:
                    await foreign.ready()
                    await foreign.send(resume)
                    assert (await foreign.receive())['code'] == 'continuation_unavailable'
                async with ActualSocket(app.app, cookie) as socket:
                    await socket.ready()
                    result = result_of(await socket.turn(resume))
                    await socket.send(resume)
                    assert (await socket.receive())['code'] == 'continuation_unavailable'
            assert requests == [question, topic]
            if not should_search:
                assert not service.calls and not result.get('tool_result_sequence')
                if decision == 'finish':
                    assert result['metadata']['stop_reason'] == 'local_search_not_performed'
                return
            assert result['status'] == 'completed', (result['status'], result['metadata'].get('stop_reason'))
            assert [r['tool_name'] for r in result['tool_result_sequence']] == ['rag_search']
            assert service.calls == [(question + '\n' + topic, 2)]
    asyncio.run(exercise())


def test_ordinary_local_corpus_clarification_stays_tool_free_after_reconnect(actual_app):
    import asyncio
    from tests.agent.test_web_decision_runtime import ActualSocket, cookie_for, result_of

    question = '界面上的“本地知识库”如何命名更合适？'
    requests = []
    async def respond(payload):
        query = payload['messages'][-1]['content']
        requests.append(query)
        if query == question:
            return dict(version='1', action='clarify', question='这个名称给谁看？', missing_fields=['audience'])
        return dict(version='1', action='finish', response_kind='chat', text='可以写作“本地资料库”。', evidence_ids=[])

    async def exercise():
        async with actual_app(ordinary_policy=None, respond=respond) as app:
            cookie = await cookie_for(app.app)
            async with ActualSocket(app.app, cookie) as first:
                await first.ready()
                pending = result_of(await first.turn(dict(type='chat', message=question, enable_rag=False)))
                assert pending['metadata']['waiting_for_input']
            async with ActualSocket(app.app, cookie) as second:
                await second.ready()
                result = result_of(await second.turn(dict(type='resume', trace_id=pending['trace_id'],
                    continuation_id=pending['metadata']['continuation_id'], message='给本科生看。')))
                assert result['status'] == 'completed' and '本地资料库' in result['final_answer']
                assert not result.get('tool_result_sequence') and requests == [question, '给本科生看。']
    asyncio.run(exercise())


@pytest.mark.parametrize('reconnect,field,topic,expected', [
    (False, 'publication_topic', '关于咖啡因', '"caffeine"'),
    (True, 'publication_topic', 'PRISMA 2020', 'PRISMA 2020'),
    (False, 'audience', '关于咖啡因', None),
    (False, 'publication_topic', '只用已有记录，不要检索', None),
    (True, 'publication_topic', '改在本地知识库找 PRISMA 2020', None),
])
def test_publication_clarification_retains_only_requested_source(actual_app, monkeypatch, reconnect, field, topic, expected):
    import asyncio
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.test_web_decision_runtime import ActualSocket, cookie_for, result_of

    question = '帮我找几篇公开论文，只要原始研究。' if field == 'publication_topic' else '论文清单的界面文案怎么写更合适？'
    queries, searches = [], []
    async def decide(payload):
        query = payload['messages'][-1]['content']
        queries.append(query)
        if query == question:
            return dict(version='1', action='clarify', question='请说一下主题或受众。', missing_fields=[field])
        if field == 'audience':
            return dict(version='1', action='finish', response_kind='chat', evidence_ids=[], text='可以用“论文索引”。')
        args = {'query_ref': 'PRISMA 2020'} if 'PRISMA' in topic else {'terms': ['caffeine'], 'title_terms': []}
        return dict(version='1', action='tool', tool_name='search_literature',
                    arguments={'delivery': 'list', 'primary_ref': '原始研究', **args}, purpose='list sources')

    def search(self, query, *, limit):
        searches.append((query, limit))
        return {'hit_count': 1, 'articles': [{'pmid': '123', 'title': 'Example publication', 'year': '2020',
            'url': 'https://pubmed.ncbi.nlm.nih.gov/123/', 'publication_types': [], 'abstract': None}]}
    monkeypatch.setattr(EuropePMCClient, 'search', search)

    async def exercise():
        async with actual_app(ordinary_policy=None, respond=decide) as app:
            cookie = await cookie_for(app.app)
            async with ActualSocket(app.app, cookie) as sock:
                await sock.ready()
                pending = result_of(await sock.turn(dict(type='chat', message=question, enable_tools=True)))
                assert pending['metadata'].get('waiting_for_input') and not searches, pending
                resume = dict(type='resume', trace_id=pending['trace_id'],
                              continuation_id=pending['metadata']['continuation_id'], message=topic)
                if not reconnect:
                    result = result_of(await sock.turn(resume))
            if reconnect:
                async with ActualSocket(app.app, await cookie_for(app.app)) as foreign:
                    await foreign.ready()
                    await foreign.send(resume)
                    assert (await foreign.receive())['code'] == 'continuation_unavailable'
                async with ActualSocket(app.app, cookie) as sock:
                    await sock.ready()
                    result = result_of(await sock.turn(resume))
                    await sock.send(resume)
                    assert (await sock.receive())['code'] == 'continuation_unavailable'
            if expected:
                assert result['status'] == 'completed', (result['status'], result['metadata'].get('stop_reason'))
                assert 'Example publication' in result['final_answer']
                assert searches == [(f'({expected}) AND PUB_TYPE:research-article NOT PUB_TYPE:review', 5)]
            else:
                assert not searches
                if field == 'audience':
                    assert result['status'] == 'completed' and '论文索引' in result['final_answer']
            assert queries == [question, topic]
    asyncio.run(exercise())


def test_editorial_clarification_cannot_acquire_paper_search_by_relabeling_its_next_question(actual_app, monkeypatch):
    import asyncio
    from src.literature.europe_pmc import EuropePMCClient
    from tests.agent.test_web_decision_runtime import ActualSocket, cookie_for, result_of

    question = '帮我给公开论文清单起个标题。'
    audience = '给本科生。'
    topic = 'PRISMA 2020'
    requests = []
    async def decide(payload):
        text = payload['messages'][-1]['content']
        requests.append(text)
        if text != topic:
            return dict(version='1', action='clarify', question='给谁看？' if text == question else '清单谈什么？',
                        missing_fields=['audience' if text == question else 'publication_topic'])
        return dict(version='1', action='tool', tool_name='search_literature',
                    arguments={'delivery': 'list', 'query_ref': topic}, purpose='retrieve papers')
    searches = []
    def search(self, query, *, limit):
        searches.append(query)
        return {'hit_count': 0, 'articles': []}
    monkeypatch.setattr(EuropePMCClient, 'search', search)

    async def exercise():
        async with actual_app(ordinary_policy=None, respond=decide) as app:
            cookie = await cookie_for(app.app)
            async with ActualSocket(app.app, cookie) as sock:
                await sock.ready()
                result = result_of(await sock.turn(dict(type='chat', message=question, enable_tools=True)))
                for reply in (audience, topic):
                    assert result['metadata'].get('waiting_for_input'), result
                    result = result_of(await sock.turn(dict(type='resume', message=reply, trace_id=result['trace_id'],
                        continuation_id=result['metadata']['continuation_id'])))
                assert requests == [question, audience, topic]
                assert not searches and result['metadata']['stop_reason'] == 'tool_not_authorized'
    asyncio.run(exercise())
