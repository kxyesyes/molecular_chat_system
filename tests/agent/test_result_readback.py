"""Follow the real homepage routing path with only the model decision scripted."""
import json

import pytest

from src.agent.contracts.decision import FinishDecision, ToolDecision
from src.agent.decision_transport import DecisionResponse
from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
from tests.agent.pi_web_support import make_web_handler, run_web_turn


class ReadModel:
    def __init__(self, *proposals, native_read=False):
        self.proposals = iter(proposals)
        self.calls = []
        self.native_read = native_read

    async def decide(self, messages, **kwargs):
        self.calls.append(messages)
        proposal = next(self.proposals)
        if self.native_read:
            decision = ToolDecision(version='1', action='tool', tool_name='read_displayed_result',
                                    arguments=proposal, purpose='read the published result')
        else:
            decision = FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(proposal, ensure_ascii=False), evidence_ids=[])
        return DecisionResponse(decision, None, 'read-' + str(len(self.calls)), {})


def read(source, field, position=1, remaining=''):
    return dict(source=source, field=field, position=position, scope='current', remaining=remaining)


def descriptor_history():
    return [{'agent_used': True, 'property_evidence': {'session_id': 'owner', 'trace_id': 'source',
        'evidence_id': 'mw-logp', 'canonical_smiles': 'CCO', 'molecular_weight': 46.069, 'logp': -0.0014}}]


def test_paraphrased_property_origin_reads_verified_values_without_execution(tmp_path):
    model = ReadModel(*(read('properties', 'origin') for _ in range(3)))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'read.sqlite'), model)
    history = descriptor_history()
    complete, frames = run_web_turn(handler, '上面那个 logP 是算的还是测的？', history, 'owner')
    assert complete['status'] == 'completed' and 'RDKit' in complete['content']
    assert len(model.calls) == 1 and history[-1].get('property_evidence', {}).get('evidence_id') == 'mw-logp'
    assert not any(frame.get('tool_result_sequence') for frame in frames)
    again, _ = run_web_turn(handler, '刚才的 LogP 是实验测得的吗？这两个数值是怎么得到的？', history, 'owner')
    assert again['status'] == 'completed' and len(model.calls) == 2
    last, frames = run_web_turn(handler, '这两个数是谁给的？', history, 'owner')
    assert last['status'] == 'completed' and 'RDKit' in last['content'] and len(model.calls) == 3
    assert not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('structure,fragment', [('C[NH3+].[Cl-]', '[Cl-]'), ('CC(=O)[O-].[Na+]', '[Na+]')])
def test_input_structure_read_uses_the_saved_components(tmp_path, structure, fragment):
    from src.agent.tools.property_calculator import PropertyCalculator
    from tests.agent.pi_web_support import PlannedWebModel
    store = SQLiteAgentStateStore(tmp_path / 'component.sqlite')
    history = []
    first = make_web_handler([PropertyCalculator()], store, PlannedWebModel())
    run_web_turn(first, f'计算 SMILES: {structure} 的分子量和 LogP。', history, 'owner')
    evidence = history[-1]['property_evidence']
    model = ReadModel(read('properties', 'input_structure'), native_read=True)
    handler = make_web_handler([], store, model)
    answer, frames = run_web_turn(handler, '点号右边那部分当时也放进去了？', history, 'owner')
    assert answer['status'] == 'completed' and fragment in answer['content']
    assert f"{evidence['molecular_weight']:.2f}" in answer['content'] and len(model.calls) == 1
    assert history[-1]['property_evidence']['evidence_id'] == evidence['evidence_id']
    assert not any(frame.get('tool_result_sequence') for frame in frames)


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


def test_keyword_paper_search_uses_same_order_and_full_abstract_for_ordinal_reads(monkeypatch, tmp_path):
    from src.literature.europe_pmc import EuropePMCClient
    from src.web.result_readback import available_reads
    from src.web.web_business import WebTurnProjection
    requested = []
    def search(client, query):
        requested.append(query)
        return {'hit_count': 2, 'articles': [
            {'pmid': pmid, 'title': title, 'year': '2020', 'publication_types': ['Journal Article'],
             'url': f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/', 'abstract': f'This study examined {title}.'}
            for pmid, title in [('202', 'First result'), ('101', 'Second result')]]}
    monkeypatch.setattr(EuropePMCClient, 'search', search)
    first = WebTurnProjection('检索文献：EGFR kinase', 'owner', [])
    assert 'First result' in first.followup(enable_tools=True)['content']
    second = WebTurnProjection('第二篇论文的摘要说了什么？', 'owner', [first.entry])
    assert available_reads(second)['papers']['pmids'] == ['202', '101']
    result = second.followup(enable_tools=True)
    assert result['summary_source']['abstract'] == 'This study examined Second result.'
    assert '101' in result['content'] and '202' not in result['content']
    assert requested == ['EGFR kinase']
    foreign = WebTurnProjection(second.query, 'other', [first.entry])
    assert 'papers' not in available_reads(foreign)
    assert foreign.followup(enable_tools=True)['status'] == 'partial'
    history = []
    model = ReadModel(read('papers', 'abstract', 2), {})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'keywords.sqlite'), model)
    run_web_turn(handler, first.query, history, 'owner')
    paraphrase, _ = run_web_turn(handler, '把列表里排第二的论文摘要给我讲讲。', history, 'owner')
    assert 'Second result' in paraphrase['content'] and '101' in paraphrase['content']

    unresolved = ReadModel({}, {})
    other_handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'unresolved.sqlite'), unresolved)
    saved = [first.entry]
    clarified, _ = run_web_turn(other_handler, '把列表里排第二的论文摘要给我讲讲。', saved, 'owner')
    assert clarified['status'] == 'partial' and '2 篇' in clarified['content']
    assert '101' in clarified['content'] and '202' in clarified['content']
    assert saved[-1].get('literature_evidence') == first.entry['literature_evidence']
    assert len(unresolved.calls) == 1 and requested == ['EGFR kinase', 'EGFR kinase']
    confirmed, _ = run_web_turn(other_handler, '总结 PMID 101 的摘要', saved, 'owner')
    assert '101' in confirmed['content'] and '202' not in confirmed['content']
    assert requested == ['EGFR kinase', 'EGFR kinase']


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


def test_numbered_paper_interpretation_is_grounded_in_selected_abstract():
    from src.literature.summary_evidence import prepare_abstract
    from src.web.web_business import WebTurnProjection
    source = prepare_abstract({'pmid':'222', 'abstract':'This study measured enzyme binding in vitro.',
        'url':'https://pubmed.ncbi.nlm.nih.gov/222/'})
    prior = {'session_id':'owner', 'attempts':[{'sources':[source]}], 'candidates':[{'pmid':'222','title':'Paper'}]}
    view = WebTurnProjection('第一篇论文的摘要说了什么？','owner',[{'literature_research':prior}]).followup(enable_tools=True)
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


@pytest.mark.parametrize('question,accepted', [
    ('CCN 的 logP 来源是实验还是计算？', False),
    ('OCC 的 logP 来源是实验还是计算？', True),
    ('请重新计算 CCO 的 logP。', False),
])
def test_property_read_requires_the_stored_structure_and_a_read_request(question, accepted):
    import asyncio
    from src.web.result_readback import propose_read
    catalog = {'properties': {'field': 'origin', 'positions': 1, 'smiles': 'CCO'}}
    proposal = asyncio.run(propose_read(ReadModel(read('properties', 'origin')), 'native', question,
        catalog, timeout_seconds=5, max_tokens=400, input_budget=None))
    assert proposal == (read('properties', 'origin') if accepted else None)


def published_cards(tmp_path, *, confirm=True):
    from src.web.scientific_references import view_reference
    from tests.agent.test_scientific_reference_store import acknowledge, publish, seed

    store = SQLiteAgentStateStore(tmp_path / 'selected-property.sqlite')
    keys = seed(store)
    view = publish(store, keys)
    if confirm:
        assert acknowledge(store, view)
    pointer = view_reference(view)
    pointer.pop('ordered_keys')
    return store, keys, pointer


@pytest.mark.parametrize('field', ['origin', 'input_structure'])
@pytest.mark.parametrize('tools_enabled', [False, True])
def test_confirmed_card_reads_saved_properties_independently_of_tools(tmp_path, field, tools_enabled):
    store, keys, pointer = published_cards(tmp_path)
    history = descriptor_history()
    history[0]['property_evidence']['session_id'] = 'session'
    model = ReadModel(*(read('properties', field) for _ in range(3)))
    handler = make_web_handler([], store, model)
    question = '这张卡片的 logP 是实测还是计算的？' if field == 'origin' else '这张卡片当时用的完整输入结构是什么？'
    for selection, matches in [(keys[0], True), ({'ordinal': 2}, False), ({'ordinal': 1}, True)]:
        result, frames = run_web_turn(handler, question, history, 'session', reference=pointer,
                                      selection=selection, enable_tools=tools_enabled)
        assert result['status'] == ('completed' if matches else 'partial'), (selection, result['content'])
        assert ('RDKit' in result['content']) == matches
        assert not store.get_tool_executions(handler.web_turns[-1].trace_id)
        assert not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('field', ['origin', 'input_structure'])
def test_explicit_current_card_cannot_read_logp_origin_of_another_card(field):
    from types import SimpleNamespace
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    projection = WebTurnProjection('刚才的 LogP 是实验测得的吗？这两个数值是怎么得到的？',
                                   'owner', descriptor_history())
    answer = read_result(projection, read('properties', field), enable_tools=True,
                         read_selection=lambda q: SimpleNamespace(canonical_smiles='CCN'))
    assert answer['status'] == 'partial' and '46.07' not in answer['content']


@pytest.mark.parametrize('case', ['foreign', 'unconfirmed', 'revision', 'unknown_row'])
def test_read_only_card_requires_an_owned_confirmed_row(tmp_path, case):
    store, _, pointer = published_cards(tmp_path, confirm=case != 'unconfirmed')
    if case == 'revision':
        pointer['revision'] = '0' * 64
    session = 'other' if case == 'foreign' else 'session'
    history = descriptor_history()
    history[0]['property_evidence']['session_id'] = session
    handler = make_web_handler([], store, ReadModel(read('properties', 'origin')))
    result, _ = run_web_turn(handler, '刚才的 logP 是怎么算出来的？', history, session,
        reference=pointer, selection={'ordinal': 3 if case == 'unknown_row' else 1}, enable_tools=False)
    assert result['status'] != 'completed' and '46.07' not in result['content'] and 'RDKit' not in result['content']
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


@pytest.mark.parametrize('selection', [{'ordinal': 2}, None])
def test_property_read_uses_original_card_ordinal_for_the_single_saved_record(tmp_path, selection):
    store, _, pointer = published_cards(tmp_path)
    history = descriptor_history()
    history[0]['property_evidence'].update(session_id='session', canonical_smiles='CCN', molecular_weight=45.085,
                                           logp=-0.0348)
    handler = make_web_handler([], store, ReadModel(read('properties', 'origin')))
    result, _ = run_web_turn(handler, '第2个候选的 logP 是测的还是算的？', history, 'session',
                             reference=pointer, selection=selection, enable_tools=False)
    assert result['status'] == 'completed' and 'RDKit' in result['content'], result['content']
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


@pytest.mark.parametrize('question,expected', [
    ('倒数第一个候选的原始记录', 'CCN'), ('candidate #2', 'CCN'),
    ('第一项也就是 candidate #2', None), ('第3条记录', None),
])
def test_read_row_checks_all_ordinal_references_in_the_same_view(tmp_path, question, expected):
    from src.web.scientific_references import ScientificReferenceService
    store, _, pointer = published_cards(tmp_path)
    records = ScientificReferenceService(store)
    if expected is None:
        with pytest.raises(ValueError):
            records.read_row(question, pointer, {'ordinal': 1}, session_id='session')
    else:
        assert records.read_row(question, pointer, None, session_id='session').canonical_smiles == expected


def test_selected_card_binds_only_the_current_read_clause():
    from types import SimpleNamespace
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection

    current = '解释所选卡片的 logP 来源。'
    remaining = '然后查询第2个候选的结构。'
    question = WebTurnProjection(current + remaining, 'owner', descriptor_history())
    bound = []
    def read_card(clause):
        bound.append(clause)
        return SimpleNamespace(canonical_smiles='CCO')
    reply = read_result(question, read('properties', 'origin', remaining=remaining),
                        enable_tools=False, read_selection=read_card)
    assert bound == [current] and 'RDKit' in reply['content']


@pytest.mark.parametrize('position, matches', [(2, True), (1, False)])
@pytest.mark.parametrize('selection', [{'ordinal': 1}, None])
def test_named_property_table_uses_its_own_order_with_a_card_view(tmp_path, position, matches, selection):
    store, _, pointer = published_cards(tmp_path)
    history = descriptor_history()
    history[0]['property_evidence']['session_id'] = 'session'
    history[0]['batch_property_evidence'] = dict(trace_id='batch', evidence_id='list', session_id='session',
        rows=[{'smiles': 'CCN', 'logp': -0.0348}, {'smiles': 'CCO', 'logp': -0.0014}])
    handler = make_web_handler([], store, ReadModel(read('properties', 'origin')))
    result, _ = run_web_turn(handler, f'性质表第{position}项的 logP 是算出来的吗？', history, 'session',
        reference=pointer, selection=selection, enable_tools=False)
    assert (result['status'] == 'completed') == matches, result['content']
    assert ('RDKit' in result['content']) == matches
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


@pytest.mark.parametrize('ordinal,accepted', [('一', False), ('二', True)])
def test_selected_property_record_binds_ordinals_to_the_original_batch(ordinal, accepted):
    import asyncio
    from src.web.result_readback import available_reads, propose_read
    from src.web.web_business import WebTurnProjection
    history = descriptor_history()
    history[0]['property_evidence'].update(canonical_smiles='CCN', molecular_weight=45.085, logp=-0.0348)
    history[0]['batch_property_evidence'] = {
        'trace_id': 'batch', 'evidence_id': 'properties', 'session_id': 'owner',
        'rows': [{'smiles': 'CCO', 'logp': -0.0014}, {'smiles': 'CCN', 'logp': -0.0348}]}
    query = f'第{ordinal}个的数是算出来的吗？'
    catalog = available_reads(WebTurnProjection(query, 'owner', history))
    proposed = read('properties', 'origin')
    result = asyncio.run(propose_read(ReadModel(proposed), 'native', query,
                                      catalog, timeout_seconds=5, max_tokens=400, input_budget=None))
    assert result == (proposed if accepted else None)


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
        ReadModel(read('properties', 'origin'), read('properties', 'origin')))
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
