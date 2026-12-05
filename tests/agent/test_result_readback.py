"""Follow the real homepage routing path with only the model decision scripted."""
import json

import pytest

from src.agent.contracts.decision import FinishDecision
from src.agent.decision_transport import DecisionResponse
from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
from tests.agent.pi_web_support import make_web_handler, publication_proposal, run_web_turn


class ReadModel:
    def __init__(self, *proposals):
        self.proposals = iter(proposals)
        self.calls = []

    async def decide(self, messages, **kwargs):
        self.calls.append(messages)
        proposal = next(self.proposals)
        if isinstance(proposal, DecisionResponse):
            return proposal
        decision = FinishDecision(version='1', action='finish', response_kind='chat',
            text=json.dumps(proposal, ensure_ascii=False), evidence_ids=[])
        return DecisionResponse(decision, None, 'read-' + str(len(self.calls)), {})


def read(source, field, position=1, remaining=''):
    return dict(source=source, field=field, position=position, scope='current', remaining=remaining)


def descriptor_history():
    return [{'agent_used': True, 'property_evidence': {'session_id': 'owner', 'trace_id': 'source',
        'evidence_id': 'mw-logp', 'canonical_smiles': 'CCO', 'molecular_weight': 46.069, 'logp': -0.0014}}]


@pytest.mark.parametrize('question', ['上面那个 logP 是算的还是测的？', '这两个数的来源是什么？'])
def test_paraphrased_property_origin_reads_verified_values_without_execution(tmp_path, question):
    model = ReadModel(read('properties', 'origin'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'read.sqlite'), model)
    history = descriptor_history()
    complete, frames = run_web_turn(handler, question, history, 'owner')
    assert complete['status'] == 'completed' and 'RDKit' in complete['content']
    assert len(model.calls) == 1 and history[-1].get('property_evidence', {}).get('evidence_id') == 'mw-logp'
    assert not any(frame.get('tool_result_sequence') for frame in frames)
    again, _ = run_web_turn(handler, '刚才的 LogP 是实验测得的吗？这两个数值是怎么得到的？', history, 'owner')
    assert again['status'] == 'completed' and len(model.calls) == 1


def test_paraphrased_paper_reference_uses_display_order_without_search(tmp_path):
    from src.literature.summary_evidence import prepare_abstract
    papers = [prepare_abstract({'pmid': pmid, 'url': f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/',
        'abstract': 'The present study examined a hypothesis about this compound.'}) for pmid in ('101', '202')]
    history = [{'literature_research': {'session_id': 'owner', 'attempts': [{'sources': papers}],
        'candidates': [{'pmid': '202', 'title': 'First displayed'}, {'pmid': '101', 'title': 'Second displayed'}]}}]
    model = ReadModel(read('papers', 'abstract', 2), {})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'paper.sqlite'), model)
    result, frames = run_web_turn(handler, '把列表里排第二的论文摘要给我讲讲。', history, 'owner')
    assert 'Second displayed' in result['content'] and '101' in result['content'] and '202' not in result['content']
    assert 'The present study examined' in result['content']
    assert not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('question', [
    '第二篇论文的摘要说了什么？',
    '先别联网，列表里排第二的那篇，作者在摘要里到底考察了啥？',
])
@pytest.mark.parametrize('enable_tools', [True, False])
def test_homepage_uses_native_paper_read_for_cached_abstract(tmp_path, question, enable_tools, monkeypatch):
    from src.agent.contracts.decision import ToolDecision
    from src.literature.europe_pmc import EuropePMCClient
    from src.literature.summary_evidence import prepare_abstract

    class Reader(ReadModel):
        async def decide(self, messages, **kwargs):
            if 'previously displayed result' not in messages[0]['content']:
                return await super().decide(messages, **kwargs)
            self.calls.append(messages)
            decision = ToolDecision(version='1', action='tool', tool_name='read_displayed_result',
                arguments=read('papers', 'abstract', 2), purpose='read the second displayed abstract')
            return DecisionResponse(decision, None, 'paper-read', {})

    def unexpected_search(*args, **kwargs):
        pytest.fail('Reading a cached abstract started another search')

    monkeypatch.setattr(EuropePMCClient, 'search', unexpected_search)
    source = prepare_abstract({'pmid': '101', 'url': 'https://pubmed.ncbi.nlm.nih.gov/101/',
        'abstract': 'The authors compared two published estimates.'})
    papers = {'session_id': 'owner', 'attempts': [{'sources': [source]}],
              'candidates': [{'pmid': '202', 'title': 'First listed'}, {'pmid': '101', 'title': 'Second listed'}]}
    model = Reader({})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'paper.sqlite'), model)
    history = [{'literature_research': papers}]
    result, frames = run_web_turn(handler, question, history, 'owner', enable_tools=enable_tools)
    reads = [json.loads(messages[-1]['content']) for messages in model.calls
             if 'previously displayed result' in messages[0]['content']]
    assert len(reads) == 1 and reads[0]['catalog']['papers']['pmids'] == ['202', '101']
    assert 'Second listed' in result['content'] and 'PMID 101' in result['content']
    assert 'The authors compared' in result['content'] and '202' not in result['content']
    assert not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('history', [[], [{'literature_research': {
    'session_id': 'someone-else', 'attempts': [], 'candidates': [{'pmid': '919', 'title': 'Other session'}]}}]])
def test_numbered_abstract_without_owned_list_does_not_start_search(tmp_path, history):
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'paper.sqlite'), ReadModel({}))
    result, frames = run_web_turn(handler, '第二篇论文的摘要说了什么？', history, 'owner')
    assert '缺少本会话' in result['content'] and '919' not in result['content']
    assert not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('query,fields', [
    ('第二篇是什么类型的文章？它的摘要研究了什么？', ['publication_types', 'abstract']),
    ('看清单里的第二条，只念一下数据库给它归的类。', ['publication_types']),
    ('按第二条的分类标签和内容提要，分别给我看看。', ['publication_types', 'abstract']),
])
@pytest.mark.parametrize('type_record', [{'types': 'Journal Article'}, {}])
def test_paper_fields_come_from_same_displayed_row(tmp_path, monkeypatch, query, fields, type_record):
    from src.agent.contracts.decision import ToolDecision
    from src.literature.europe_pmc import EuropePMCClient
    from src.literature.summary_evidence import prepare_abstract

    class Reader(ReadModel):
        async def decide(self, messages, **kwargs):
            if 'previously displayed result' not in messages[0]['content']:
                return await super().decide(messages, **kwargs)
            self.calls.append(messages)
            proposal = {'source': 'papers', 'fields': fields, 'position': 2, 'scope': 'existing', 'remaining': ''}
            decision = ToolDecision(version='1', action='tool', tool_name='read_displayed_result',
                arguments=proposal, purpose='read the requested fields of the listed paper')
            return DecisionResponse(decision, None, 'paper-fields', {})

    monkeypatch.setattr(EuropePMCClient, 'search', lambda *a, **kw: pytest.fail('unexpected retrieval'))
    source = prepare_abstract({'pmid': '101', 'url': 'https://pubmed.ncbi.nlm.nih.gov/101/',
        'abstract': 'The authors compared two published estimates.'})
    history = [{'literature_research': {'session_id': 'owner', 'attempts': [{'sources': [source]}],
        'candidates': [{'pmid': '202', 'title': 'First paper', 'types': 'Review'},
                       {'pmid': '101', 'title': 'Second paper', 'year': '2020', **type_record}]}}]
    model = Reader({})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'paper_fields.sqlite'), model)
    result, _ = run_web_turn(handler, query, history, 'owner', enable_tools=False)
    message = result['content']
    assert 'PMID 101' in message and 'Review' not in message
    assert ('Journal Article' if type_record else '类型未返回') in message
    assert ('The authors compared' in message) == ('abstract' in fields)
    assert len(model.calls) == (2 if 'abstract' in fields else 1)


def test_out_of_range_paper_type_read_keeps_list_for_correction(tmp_path):
    papers = {'session_id': 'owner', 'attempts': [], 'candidates': [
        {'pmid': '200', 'title': 'First', 'types': 'Review'},
        {'pmid': '101', 'title': 'Second', 'types': 'Journal Article'}]}
    model = ReadModel(read('papers', 'publication_types', 3), read('papers', 'publication_types', 2))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'correct_row.sqlite'), model)
    history = [{'literature_research': papers}]
    first, _ = run_web_turn(handler, '只读第三篇的发表类型。', history, 'owner')
    assert '没有对应序号' in first['content'] and 'Journal Article' not in first['content']
    second, _ = run_web_turn(handler, '我指的是第二篇。', history, 'owner')
    assert 'PMID 101' in second['content'] and 'Journal Article' in second['content']
    assert len(model.calls) == 2
    catalog = json.loads(model.calls[1][-1]['content'])['catalog']['papers']
    assert catalog['last_read'] == {'fields': ['publication_types']}
    from src.web.result_readback import available_reads
    from src.web.web_business import WebTurnProjection
    question = '那它的摘要呢？'
    current = available_reads(WebTurnProjection(question, 'owner', history))
    assert current['papers']['last_read'] == {'pmid': '101', 'fields': ['publication_types']}
    assert 'papers' not in available_reads(WebTurnProjection(question, 'other', history))
    fresh = {'literature_research': {**papers, 'candidates': list(reversed(papers['candidates']))}}
    assert 'last_read' not in available_reads(WebTurnProjection(question, 'owner', [*history, fresh]))['papers']


def test_named_pmid_reads_reuse_record_and_refresh_only_when_requested(tmp_path, monkeypatch):
    from src.literature.europe_pmc import EuropePMCClient
    requests = []
    def lookup(self, query, **kwargs):
        requests.append(query)
        return {'articles': [{'pmid': '456', 'title': 'Test paper', 'year': '2024',
            'url': 'https://pubmed.ncbi.nlm.nih.gov/456/', 'doi': f'10.1000/v{len(requests)}',
            'abstract': 'The authors compared two estimates.', 'publication_types': ['Journal Article']}]}
    monkeypatch.setattr(EuropePMCClient, 'search', lookup)
    def decision(fields, scope):
        return dict(source='named_paper', fields=fields, position=1, scope=scope, remaining='')
    model = ReadModel(decision(['title', 'doi'], 'current'), decision(['doi'], 'current'),
                      decision(['abstract'], 'existing'), {}, decision(['doi'], 'refresh'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'named.sqlite'), model)
    history = []
    first, _ = run_web_turn(handler, '替我对一下 PMID 456 这条的题名和 DOI。', history, 'owner')
    assert 'Test paper' in first['content'] and '10.1000/v1' in first['content']
    again, _ = run_web_turn(handler, '那 DOI 单独给我就好。', history, 'owner')
    assert '10.1000/v1' in again['content'] and 'Test paper' not in again['content']
    summary, _ = run_web_turn(handler, '请概括 PMID 456 的摘要。', history, 'owner', enable_tools=False)
    assert 'The authors compared' in summary['content'] and len(requests) == 1
    updated, _ = run_web_turn(handler, '重新查一遍 PMID 456 的 DOI。', history, 'owner')
    assert '10.1000/v2' in updated['content'] and requests == ['EXT_ID:456 AND SRC:MED'] * 2


def test_named_pmid_cache_and_implicit_reference_are_owned_and_batch_scoped(tmp_path, monkeypatch):
    from src.literature.europe_pmc import EuropePMCClient
    from src.web.result_readback import available_reads
    from src.web.web_business import WebTurnProjection
    monkeypatch.setattr(EuropePMCClient, 'search', lambda *a, **kw: pytest.fail('lookup during cache-only read'))
    owned = {'literature_research': {'session_id': 'owner', 'attempts': [],
        'pmid_metadata': {'456': {'doi': '10.1000/owned'}},
        'last_read': {'reference': 'pmid', 'pmid': '456', 'fields': ['doi']}}}
    def catalog(query, owner, entry):
        return available_reads(WebTurnProjection(query, owner, [entry]))
    assert catalog('那 DOI 呢？', 'owner', owned)['named_paper']['pmid'] == '456'
    assert 'named_paper' not in catalog('那 DOI 呢？', 'other', owned)
    foreign = WebTurnProjection('PMID 456 的 DOI 呢？', 'other', []).read_named_paper(
        '456', ['doi'], 'existing', False, 'PMID 456 的 DOI 呢？', evidence=owned['literature_research'])
    assert '10.1000/owned' not in foreign['content'] and 'pubmed.ncbi.nlm.nih.gov' not in foreign['content']
    assert 'named_paper' not in catalog('那 DOI 呢？', 'owner', {'literature_research': {
        'session_id': 'owner', 'candidates': [{'pmid': '789', 'title': 'New'}]}})
    for query in ('PMID 0456。', 'PMID 456abc。', 'PMID 456 和 PMID 789 的 DOI 呢？'):
        assert 'named_paper' not in catalog(query, 'owner', owned)
    proposal = dict(source='named_paper', fields=['doi'], position=1, scope='current', remaining='')
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'foreign_pmid.sqlite'), ReadModel(proposal))
    result, _ = run_web_turn(handler, '只用缓存，PMID 456 的 DOI 呢？', [owned], 'other')
    assert result['status'] == 'partial' and '10.1000/owned' not in result['content']


def test_keyword_paper_search_uses_same_order_and_full_abstract_for_ordinal_reads(monkeypatch, tmp_path):
    from src.literature.europe_pmc import EuropePMCClient
    from src.web.result_readback import available_reads
    from src.web.web_business import WebTurnProjection
    requested = []
    def search(client, query, **kwargs):
        requested.append(query)
        return {'hit_count': 2, 'articles': [
            {'pmid': pmid, 'title': title, 'year': '2020', 'publication_types': ['Journal Article'],
             'url': f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/', 'abstract': f'This study examined {title}.'}
            for pmid, title in [('202', 'First result'), ('101', 'Second result')]]}
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    query = '检索文献：EGFR kinase'
    history = []
    model = ReadModel(publication_proposal({'delivery': 'list', 'query_ref': 'EGFR kinase'}),
                      read('papers', 'abstract', 2), {})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'keywords.sqlite'), model)
    first, _ = run_web_turn(handler, query, history, 'owner')
    assert 'First result' in first['content']
    record = history[-1]
    second = WebTurnProjection('第二篇论文的摘要说了什么？', 'owner', [record])
    assert available_reads(second)['papers']['pmids'] == ['202', '101']
    result = second.read_paper(2)
    assert result['summary_source']['abstract'] == 'This study examined Second result.'
    assert '101' in result['content'] and '202' not in result['content']
    assert requested == ['EGFR kinase']
    foreign = WebTurnProjection(second.query, 'other', [record])
    assert 'papers' not in available_reads(foreign)
    assert foreign.read_paper(2)['status'] == 'partial'
    paraphrase, _ = run_web_turn(handler, '把列表里排第二的论文摘要给我讲讲。', history, 'owner')
    assert 'Second result' in paraphrase['content'] and '101' in paraphrase['content']

    unresolved = ReadModel({}, read('papers', 'abstract', 2), {})
    other_handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'unresolved.sqlite'), unresolved)
    saved = [record]
    clarified, _ = run_web_turn(other_handler, '把列表里排第二的论文摘要给我讲讲。', saved, 'owner')
    assert clarified['status'] == 'partial' and '2 篇' in clarified['content']
    assert '101' in clarified['content'] and '202' in clarified['content']
    assert saved[-1].get('literature_evidence') == record['literature_evidence']
    assert len(unresolved.calls) == 1 and requested == ['EGFR kinase']
    confirmed, _ = run_web_turn(other_handler, '总结 PMID 101 的摘要', saved, 'owner')
    assert '101' in confirmed['content'] and '202' not in confirmed['content']
    assert requested == ['EGFR kinase']


def test_mixed_read_and_new_execution_keep_both_parts(tmp_path):
    from src.agent.tools.property_calculator import PropertyCalculator
    from tests.agent.pi_web_support import PlannedWebModel
    class MixedModel(ReadModel):
        async def decide(self, messages, **kwargs):
            if not self.calls:
                return await super().decide(messages, **kwargs)
            return await PlannedWebModel().decide(messages, **kwargs)
    model = MixedModel(read('properties', 'origin'))
    handler = make_web_handler([PropertyCalculator()], SQLiteAgentStateStore(tmp_path / 'mixed.sqlite'), model)
    complete, frames = run_web_turn(handler, '上面的数值是实测的吗？再计算 CO 的分子量。', descriptor_history(), 'owner')
    assert 'RDKit' in complete['content'] and '32.04' in complete['content']
    result = next(frame for frame in frames if frame['type'] == 'agent_result')
    assert [row['tool_name'] for row in result['tool_result_sequence']] == ['property_calculator']


def test_paper_refresh_updates_one_row_without_replacing_list(monkeypatch, tmp_path):
    from src.literature.europe_pmc import EuropePMCClient
    from src.literature.summary_evidence import prepare_abstract
    def article(pmid, text):
        return {'pmid': pmid, 'title': 'Paper ' + pmid, 'url': f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/',
                'abstract': text}
    first = prepare_abstract(article('123', 'The first result remains in the list.'))
    previous = prepare_abstract(article('456', 'The second result was corrected.'))
    latest = article('456', 'The revised abstract describes the inclusion criteria.')
    history = [{'literature_research': {'session_id': 'owner', 'attempts': [{'sources': [first, previous]}],
        'candidates': [{'pmid': '456', 'title': 'B'}, {'pmid': '123', 'title': 'A'}]}}]
    requested = []
    def fetch(self, query, **kwargs):
        requested.append(query)
        return {'articles': [latest]}
    monkeypatch.setattr(EuropePMCClient, 'search', fetch)
    proposal = {**read('papers', 'abstract'), 'scope': 'refresh'}
    model = ReadModel(proposal, {})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'refresh.sqlite'), model)
    result, _ = run_web_turn(handler, '重新查一下第一篇论文的摘要。', history, 'owner')
    assert requested == ['EXT_ID:456 AND SRC:MED'] and '456' in result['content']
    retained = history[-1]['literature_research']
    assert [row['pmid'] for row in retained['candidates']] == ['456', '123']
    saved = [s for attempt in retained['attempts'] for s in attempt['sources']]
    assert set(s['abstract_sha256'] for s in saved) == {first['abstract_sha256'], prepare_abstract(latest)['abstract_sha256']}


@pytest.mark.parametrize('fields,abstract', [
    (['publication_types'], None),
    (['publication_types', 'abstract'], None),
    (['publication_types', 'abstract'], 'New abstract for the selected paper.'),
])
def test_paper_field_refresh_uses_one_pmid_and_retains_other_rows(tmp_path, monkeypatch, fields, abstract):
    from src.literature.europe_pmc import EuropePMCClient
    from src.literature.summary_evidence import prepare_abstract
    old = prepare_abstract({'pmid': '456', 'url': 'https://pubmed.ncbi.nlm.nih.gov/456/',
                            'abstract': 'Stale abstract from an earlier search.'})
    history = [{'literature_research': {'session_id': 'owner', 'attempts': [{'sources': [old]}],
        'candidates': [{'pmid': '123', 'title': 'First', 'types': 'Review'},
                       {'pmid': '456', 'title': 'Second', 'types': 'Old category', 'excerpt': 'Old excerpt'}]}}]
    requests = []
    def search(self, query, **kwargs):
        requests.append(query)
        return {'articles': [{'pmid': '456', 'url': old['url'], 'title': 'Second',
                              'publication_types': ['Clinical Trial'], 'abstract': abstract}]}
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    proposal = dict(source='papers', fields=fields, position=2, scope='refresh', remaining='')
    model = ReadModel(proposal, {})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'paper_refresh.sqlite'), model)
    question = '重新查一下第二篇的发表类型' + ('和摘要。' if 'abstract' in fields else '。')
    result, _ = run_web_turn(handler, question, history, 'owner')
    assert requests == ['EXT_ID:456 AND SRC:MED'] and 'Clinical Trial' in result['content']
    assert 'Old' not in result['content'] and 'Stale abstract' not in result['content']
    assert ('尚未生成研究结论' in result['content']) == ('abstract' in fields and abstract is None)
    assert ('New abstract' in result['content']) == bool(abstract)
    candidates = history[-1]['literature_research']['candidates']
    assert [c['types'] for c in candidates] == ['Review', 'Clinical Trial']
    sources = [s for a in history[-1]['literature_research']['attempts'] for s in a['sources']]
    assert (old in sources) == ('abstract' not in fields)


def test_numbered_paper_interpretation_is_grounded_in_selected_abstract():
    from src.literature.summary_evidence import prepare_abstract
    from src.web.web_business import WebTurnProjection
    source = prepare_abstract({'pmid':'222', 'abstract':'This study measured enzyme binding in vitro.',
        'url':'https://pubmed.ncbi.nlm.nih.gov/222/'})
    prior = {'session_id':'owner', 'attempts':[{'sources':[source]}], 'candidates':[{'pmid':'222','title':'Paper'}]}
    view = WebTurnProjection('第一篇论文的摘要说了什么？','owner',[{'literature_research':prior}]).read_paper(1)
    assert view.get('summary_source') == source and 'PMID 222' in view['summary_heading']


def test_social_acknowledgement_keeps_only_owned_paper_list(tmp_path):
    from tests.agent.test_scientific_readback_memory import after_acknowledgement, SESSION
    record = {'literature_research': {'session_id': SESSION, 'attempts': [],
                                      'candidates': [{'pmid': '123', 'title': 'Paper'}]},
              'pending_action': 'old'}
    result, retained = after_acknowledgement(tmp_path, record, '第二篇论文的摘要说了什么？')
    assert retained.get('literature_research') == record['literature_research']
    assert 'pending_action' not in retained and '没有对应序号' in result['content']


@pytest.mark.parametrize('proposal,question', [
    (read('papers', 'abstract', 1), '想知道列表里排第二的论文摘要。'),
    (read('papers', 'abstract', 1), '谈谈第一篇的摘要，然后计算 CO 的分子量。'),
    (read('papers', 'abstract', 1, '计算 CO 的分子量。'), '谈谈第一篇的摘要；如果有数据，再计算 CO 的分子量。'),
])
def test_mismatched_selection_or_omitted_action_is_never_bound_as_a_complete_read(proposal, question):
    import asyncio
    from src.web.result_readback import propose_read
    decision = asyncio.run(propose_read(ReadModel(proposal), 'native', question,
        {'papers': {'field': 'abstract', 'positions': 2}}, timeout_seconds=5, max_tokens=400, input_budget=None))
    assert decision is None


def test_readback_refuses_another_explicit_molecule_instead_of_relabeling_the_source():
    import asyncio
    from src.web.result_readback import propose_read
    question = 'CCN 的 logP 来源是实验还是计算？'
    catalog = {'properties': {'field': 'origin', 'positions': 1, 'smiles': 'CCO'}}
    proposal = asyncio.run(propose_read(ReadModel(read('properties', 'origin')), 'native', question,
        catalog, timeout_seconds=5, max_tokens=400, input_budget=None))
    assert proposal is None


def test_explicit_current_card_cannot_read_logp_origin_of_another_card():
    from types import SimpleNamespace
    from src.web.web_business import WebTurnProjection
    projection = WebTurnProjection('刚才的 LogP 是实验测得的吗？这两个数值是怎么得到的？',
                                   'owner', descriptor_history())
    answer = projection.followup(enable_tools=True, resolve_selection=lambda q: SimpleNamespace(canonical_smiles='CCN'))
    assert answer['status'] == 'partial' and '46.07' not in answer['content']


@pytest.mark.parametrize('reply,model_calls', [('预检那份', 0), ('I meant the list that was screened before docking.', 1)])
def test_ambiguous_molecular_row_requires_table_source_without_execution(tmp_path, reply, model_calls):
    from src.web.docking_preflight import LigandPreflight
    from tests.agent.pi_web_support import WebSocket
    from src.web.decision_runtime import _Sender
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'ambiguous.sqlite'),
                               ReadModel(read('preflight', 'identity', 2)))
    history = [{'agent_used': True, 'batch_property_evidence': {'session_id': 'owner', 'trace_id': 't',
        'evidence_id': 'e', 'rows': [{'smiles': 'CCO'}, {'smiles': 'CCN'}]}}]
    sender = _Sender(WebSocket('owner'))
    sender._runtime = handler.decision_runtime
    sender.scientific_memory = history
    sender._ligand_preflight = LigandPreflight('owner', '6SAM', ('CO','C'),
        [(1,'CO',{'ok': True,'canonical_smiles':'CO'}), (2,'C',{'ok': True,'canonical_smiles':'C'})])
    handler.web_senders.append((history, 'owner', sender))
    clarification, frames = run_web_turn(handler, '第二个的 SMILES 是什么？', history, 'owner')
    assert '性质表' in clarification['content'] and '预检' in clarification['content']
    assert not any(frame.get('tool_result_sequence') for frame in frames)
    chosen, _ = run_web_turn(handler, reply, history, 'owner')
    assert '第 2 项' in chosen['content'] and 'SMILES：C。' in chosen['content']
    assert 'CCN' not in chosen['content'] and len(handler.model.calls) == model_calls


def test_previous_descriptor_read_leaves_new_batch_active(tmp_path):
    from copy import deepcopy
    original = descriptor_history()[0]
    current = deepcopy(original)
    current['property_evidence'].update(trace_id='new', evidence_id='other', canonical_smiles='CO',
                                        molecular_weight=32.042, logp=-.3915)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'previous.sqlite'),
        ReadModel(read('properties', 'origin')))
    history = [original, current]
    older, _ = run_web_turn(handler, '想问上一批的 logP，当时是实测的吗？', history, 'owner')
    assert '46.07' in older['content'] and '32.04' not in older['content']
    latest, _ = run_web_turn(handler, '刚才的 LogP 是实验测得的吗？这两个数值是怎么得到的？', history, 'owner')
    assert '32.04' in latest['content'] and '46.07' not in latest['content']


def test_model_interprets_only_the_read_in_an_explicit_sequence(tmp_path):
    from tests.agent.pi_web_support import PlannedWebModel
    from src.agent.tools.property_calculator import PropertyCalculator
    class SequenceModel(ReadModel):
        async def decide(self, messages, **kwargs):
            if 'Resolve a reference' in messages[0].get('content',''):
                question = json.loads(messages[-1]['content'])['question']
                assert '计算 CO' not in question, 'new task incorrectly changes the subject of the read'
                return await super().decide(messages, **kwargs)
            return await PlannedWebModel().decide(messages, **kwargs)
    handler = make_web_handler([PropertyCalculator()], SQLiteAgentStateStore(tmp_path / 'seq.sqlite'),
        SequenceModel(read('properties','origin')))
    complete, _ = run_web_turn(handler, '这些数值是怎么测出来的？接着计算 CO 的分子量。',
        descriptor_history(), 'owner', result_format='summary_details_v1')
    assert 'RDKit' in complete['content'] and '32.04' in complete['content']


def test_card_table_and_preflight_share_ordinals_but_never_selection_authority(tmp_path):
    from src.web.docking_preflight import LigandPreflight
    from src.web.molecular_row_readback import read_molecular_row
    from src.web.scientific_references import ScientificReferenceService, view_reference
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_scientific_reference_store import seed, publish, acknowledge
    store = SQLiteAgentStateStore(tmp_path / 'three.sqlite')
    candidates = publish(store, seed(store))
    assert acknowledge(store, candidates)
    pointer = view_reference(candidates)
    pointer.pop('ordered_keys')
    references = ScientificReferenceService(store)
    preflight = LigandPreflight('session','6SAM',('CO','C'),
        [(1,'CO',{'ok': True,'canonical_smiles':'CO'}), (2,'C',{'ok': True,'canonical_smiles':'C'})])
    history = [{'agent_used': True, 'batch_property_evidence': {'session_id': 'session', 'trace_id': 'mass',
        'evidence_id':'owned', 'rows':[{'smiles':'CCCO'},{'smiles':'CCCC'}]}}]
    def turn(query, old, *, owner='session', ref=pointer):
        p = WebTurnProjection(query,owner,old)
        return read_molecular_row(p,preflight,references,ref),p.entry
    ask, pending = turn('第二个的 SMILES 是什么？', history)
    assert all(label in ask['content'] for label in ('生成卡片','性质表','预检清单'))
    assert turn('生成卡片那份',[pending],ref=None)[0]['content'].endswith('SMILES：CCN。')
    assert turn('性质表',[pending],ref=None)[0]['content'].endswith('SMILES：CCCC。')
    assert turn('预检那份',[pending],ref=None)[0]['content'].endswith('SMILES：C。')
    assert turn('生成卡片那份',[pending],owner='another',ref=None)[0] is None
    cancelled, cleared = turn('取消',[pending])
    assert cancelled and '取消' in cancelled['content'] and 'row_read_pending' not in cleared
    assert turn('预检那份',[cleared],ref=None)[0] is None
    assert turn('生成一份新候选',[pending],ref=None)[0] is None
    changed = LigandPreflight('session','6SAM',('CCCl','C'),
        [(1,'CCCl',{'ok':True,'canonical_smiles':'CCCl'}), (2,'C',{'ok': True,'canonical_smiles':'C'})])
    p = WebTurnProjection('预检那份','session',[pending])
    answer = read_molecular_row(p,changed,references,pointer)
    assert '变化' in answer['content'] and 'SMILES：C。' not in answer['content']

@pytest.mark.parametrize('position,expected', [(2, 'CCN'), (3, 'CCC'), (1, None)])
def test_preflight_subset_reads_original_candidate_number(position, expected):
    from src.web.docking_preflight import LigandPreflight
    from src.web.molecular_row_readback import read_molecular_row
    from src.web.web_business import WebTurnProjection

    preview = LigandPreflight('owner', '6SAM', ('CCN', 'CCC'), [
        (2, 'CCN', {'ok': True, 'canonical_smiles': 'CCN'}),
        (3, 'CCC', {'ok': True, 'canonical_smiles': 'CCC'})])
    projection = WebTurnProjection(f'预检清单第{position}项的 SMILES 是什么？', 'owner', [])
    answer = read_molecular_row(projection, preview, None, None,
                                selected_table='preflight', selected_position=position)
    if expected:
        assert answer['status'] == 'completed' and answer['content'].endswith(f'SMILES：{expected}。')
    else:
        assert answer['status'] == 'partial'


def test_preflight_last_item_reads_last_displayed_number():
    from src.web.docking_preflight import LigandPreflight
    from src.web.molecular_row_readback import read_molecular_row
    from src.web.web_business import WebTurnProjection

    preview = LigandPreflight('owner', '6SAM', ('CCN', 'CCC'), [
        (3, 'CCN', {'ok': True}), (2, 'CCC', {'ok': True})])
    projection = WebTurnProjection('预检清单倒数第一个的 SMILES 是什么？', 'owner', [])
    answer = read_molecular_row(projection, preview, None, None)
    assert answer['status'] == 'completed' and '第 2 项的SMILES：CCC' in answer['content']
    projection = WebTurnProjection('预检清单第3和第2项的 SMILES 是什么？', 'owner', [])
    answer = read_molecular_row(projection, preview, None, None)
    assert answer['status'] != 'completed' or all(s in answer['content'] for s in ('CCN', 'CCC'))
