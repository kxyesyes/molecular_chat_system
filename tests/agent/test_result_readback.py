"""Follow the real homepage routing path with only the model decision scripted."""
import json

import pytest

from src.agent.contracts.decision import FinishDecision
from src.agent.decision_transport import DecisionResponse
from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
from tests.agent.pi_web_support import make_web_handler, run_web_turn


class ReadModel:
    def __init__(self, *proposals):
        self.proposals = iter(proposals)
        self.calls = []

    async def decide(self, messages, **kwargs):
        self.calls.append(messages)
        decision = FinishDecision(version='1', action='finish', response_kind='chat',
            text=json.dumps(next(self.proposals), ensure_ascii=False), evidence_ids=[])
        return DecisionResponse(decision, None, 'read-' + str(len(self.calls)), {})


def read(source, field, position=1, remaining=''):
    return dict(source=source, field=field, position=position, scope='current', remaining=remaining)


def descriptor_history():
    return [{'agent_used': True, 'property_evidence': {'session_id': 'owner', 'trace_id': 'source',
        'evidence_id': 'mw-logp', 'canonical_smiles': 'CCO', 'molecular_weight': 46.069, 'logp': -0.0014}}]


def test_paraphrased_property_origin_reads_verified_values_without_execution(tmp_path):
    model = ReadModel(read('properties', 'origin'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'read.sqlite'), model)
    history = descriptor_history()
    complete, frames = run_web_turn(handler, '上面那个 logP 是算的还是测的？', history, 'owner')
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


def test_mixed_read_and_new_execution_keep_both_parts(tmp_path):
    from src.agent.tools.property_calculator import PropertyCalculator
    from tests.agent.pi_web_support import PlannedWebModel
    class MixedModel(ReadModel):
        async def decide(self, messages, **kwargs):
            if not self.calls:
                return await super().decide(messages, **kwargs)
            return await PlannedWebModel().decide(messages, **kwargs)
    model = MixedModel(read('properties', 'origin', remaining='计算 CO 的分子量。'))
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
