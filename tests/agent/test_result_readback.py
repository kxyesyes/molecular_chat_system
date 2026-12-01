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
