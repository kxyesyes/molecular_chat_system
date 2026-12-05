import asyncio

import pytest

from src.web import result_readback
from src.web.web_business import WebTurnProjection
from tests.agent.test_result_readback import ReadModel, read


def propose(question, proposal, catalog):
    return asyncio.run(result_readback.propose_read(ReadModel(proposal), 'native', question, catalog,
        max_tokens=400, timeout_seconds=5, input_budget=None))


def paper(pmid):
    return {'pmid': pmid, 'title': 'Paper ' + pmid}


def test_admet_read_repair_can_only_supply_evidence_for_unbound_table_fields():
    query = '先考虑穿越脑部屏障的能力，再比较肝损伤。'
    read = dict(source='admet', field='assess_priority', positions=[2, 1], endpoints=['BBB', 'DILI'],
                scope='existing', remaining='', directions=['higher', 'lower'])
    catalog = ['BBB_Martins', 'DILI', 'hERG']
    gaps = result_readback.unbound_admet_fields(query, read, catalog)
    assert gaps == {'BBB': 'BBB_Martins'}
    for quoted, expected in [
        ({'BBB': '穿越脑部屏障的能力'}, {'BBB': '穿越脑部屏障的能力'}),
        ({'BBB': '肝损伤'}, {}),
        ({'BBB': '未提到的词'}, {}),
        ({'BBB': '肝损伤', 'hERG': '肝损伤'}, {}),
    ]:
        merged = asyncio.run(result_readback.repair_admet_refs(ReadModel({'endpoint_refs': quoted}),
            'native', query, read, catalog, gaps, max_tokens=200, timeout_seconds=5, input_budget=None))
        assert merged == ({**read, 'endpoint_refs': expected} if expected else read)


def papers(*ids, owner='owner'):
    return {'literature_research': {'session_id': owner, 'attempts': [],
                                    'candidates': [paper(i) for i in ids]}}


@pytest.mark.parametrize('scope', ['current', 'refresh'])
def test_existing_only_never_authorizes_fetch_for_missing_paper_or_structure(scope):
    question = '不要重新查，只用已有摘要，第一篇论文说了什么？'
    view = WebTurnProjection(question, 'owner', [papers('101')])
    selected = propose(question, {**read('papers','abstract'), 'scope':scope}, result_readback.available_reads(view))
    assert selected and selected['scope'] == 'existing'
    answer = result_readback.read_result(view, selected, enable_tools=True)
    assert answer['status'] == 'partial' and not answer.get('research_lookup_pmid')


@pytest.mark.parametrize('fields', [[], ['claims'], ['abstract', 'abstract'], 'abstract', [{}]])
def test_paper_fields_must_be_distinct_members_of_the_published_catalog(fields):
    question = '请读第一篇的发表类型。'
    view = WebTurnProjection(question, 'owner', [papers('101')])
    request = dict(source='papers', fields=fields, position=1, scope='existing', remaining='')
    assert propose(question, request, result_readback.available_reads(view)) is None


def test_named_record_binds_literal_pmid_without_a_displayed_row():
    question = '请给我 PMID 456 的 DOI。'
    catalog = result_readback.available_reads(WebTurnProjection(question, 'owner', []))
    request = dict(source='named_paper', pmid='456', fields=['doi'], scope='current', remaining='')
    assert propose(question, request, catalog)['pmid'] == '456'
    assert propose(question, {**request, 'pmid': '789'}, catalog) is None
    assert propose(question, {**request, 'position': 2}, catalog) is None
    assert propose(question + '然后计算 CCO 的分子量。', request, catalog) is None


def test_wrong_paper_id_or_dropped_compound_operation_is_not_an_authorized_read():
    for question in ('告诉我 PMID 999 的摘要。', '第一篇论文的摘要说了什么？另外查询 P06276。',
                     'Summarise the second paper.', '比较第一篇和第二篇的摘要。'):
        view = WebTurnProjection(question, 'owner', [papers('101', '202')])
        assert propose(question, read('papers','abstract'), result_readback.available_reads(view)) is None


def test_history_uses_previous_distinct_owned_batch_for_explicit_pmid_and_reverse_ordinal():
    previous, current = papers('101','202','303'), papers('404','505')
    question = '上一批论文倒数第二篇（PMID 202）的摘要呢？'
    history = [previous, papers('999',owner='foreign'), current, current]
    view = WebTurnProjection(question, 'owner', [current])
    prior = result_readback.prior_catalog_projection(view, history)
    catalog = result_readback.available_reads(prior)
    assert catalog['papers']['positions'] == 3
    assert propose(question, read('papers','abstract',2), catalog)
    assert not propose(question, read('papers','abstract',1), catalog)
    assert view.history[-1]['literature_research'] == current['literature_research']


@pytest.mark.parametrize('qualifier', ['小鼠', 'P06276'])
def test_first_rank_does_not_override_an_explicit_species_or_accession(qualifier, monkeypatch):
    from types import SimpleNamespace
    query = f'看看排名第一的那个{qualifier}靶点的结构。'
    boundary = SimpleNamespace(resolve=lambda *args, **kwargs: {'record':
        {'organism': 'Homo sapiens', 'target_identifier': 'P00533', 'target_uniprot_id': 'P00533'}})
    projection = WebTurnProjection(query, 'owner', [{'reverse_target_evidence': {'session_id':'owner'}}],
                                   reverse_boundary=boundary)
    monkeypatch.setattr(result_readback, 'read_first_rank_structures',
                        lambda *args, **kwargs: pytest.fail('foreign target lookup reached the provider'))
    answer = result_readback.read_result(projection, read('ranked_targets','structures'), enable_tools=True)
    assert answer['status'] == 'partial'
