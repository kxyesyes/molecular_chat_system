import json
from copy import deepcopy

import pytest

from src.admet.backend import ADMETAIBackend
from src.agent.candidate_evidence_followup import accepted_candidate_evidence
from src.web.result_readback import available_reads, read_result
from src.web.web_business import WebTurnProjection
from tests.agent.test_candidate_evidence_followup import observation
from tests.agent.test_web_decision_runtime import actual_app, ActualSocket, cookie_for


QUESTION = ('请核查刚才这个 hERG 模型的训练标签定义和原始文献，给出可访问来源。'
            '找不到就说未核实，不要凭经验补 IC50 截点，也不要重新预测。')
READ = {'source': 'model_dataset', 'endpoint': 'hERG', 'field': 'label_reference'}
URL = 'https://tdcommons.ai/single_pred_tasks/tox/#herg-blockers'


def evidence():
    class Row:
        def to_dict(self):
            return {'hERG': .1}
    backend = ADMETAIBackend(model=object(), weights_id='test', endpoint_info={'hERG': {
        'task_type': 'classification', 'category': 'Toxicity', 'unit': 'probability', 'dataset_url': URL}})
    row = backend._row_from_prediction('CCO', 'm1', Row())
    return accepted_candidate_evidence({'trace_id': 't', 'tool_result_sequence': [
        observation('admet_predictor', [row], 'e')]}, '预测 CCO 的 hERG。', 'owner')


def test_prediction_keeps_model_to_dataset_link():
    record = evidence()['candidates'][0]['admet']
    assert record['model_version'] == '1.4.0'
    assert record['endpoints']['hERG']['dataset_url'] == URL


@pytest.mark.parametrize('admet', [None, {'model_version': '1.4.0', 'endpoints': {'hERG': None}}])
def test_old_predictions_without_dataset_metadata_offer_no_verifier(admet):
    prior = evidence()
    prior['candidates'][0]['admet'] = admet
    before = deepcopy(prior)
    view = WebTurnProjection(QUESTION, 'owner', [{'candidate_evidence': prior}])
    assert 'model_dataset' not in available_reads(view)
    assert prior == before


def test_source_followup_uses_owned_record_and_preserves_predictions(monkeypatch):
    from src.literature import model_sources
    calls = []
    def verify():
        calls.append(True)
        return {'content': '标签已核实；IC50 截点未核实。', 'status': 'partial',
                'source_record': {'dataset_url': URL}}
    monkeypatch.setattr(model_sources, 'verify_herg_sources', verify)
    prior = evidence()
    before = deepcopy(prior)
    view = WebTurnProjection(QUESTION, 'owner', [{'candidate_evidence': prior}])
    result = read_result(view, READ, enable_tools=True)
    assert calls == [True] and 'IC50 截点未核实' in result['content']
    assert prior == before == view.entry['candidate_evidence']
    assert view.entry['model_source_evidence']['session_id'] == 'owner'


@pytest.mark.parametrize('case', ['foreign', 'disabled', 'no_link', 'no_history'])
def test_no_source_claim_without_permission_or_bound_model(case, monkeypatch):
    from src.literature import model_sources
    monkeypatch.setattr(model_sources, 'verify_herg_sources', lambda: pytest.fail('must not fetch'))
    prior = evidence()
    if case == 'no_link':
        prior['candidates'][0]['admet']['endpoints']['hERG'].pop('dataset_url', None)
    view = WebTurnProjection(QUESTION, 'foreign' if case == 'foreign' else 'owner',
        [] if case == 'no_history' else [{'candidate_evidence': prior}])
    assert ('model_dataset' in available_reads(view)) == (case == 'disabled')
    result = read_result(view, READ, enable_tools=case != 'disabled')
    assert result['status'] != 'completed' and '未核实' in result['content']


def test_source_request_does_not_swallow_additional_science(monkeypatch):
    from src.literature import model_sources
    monkeypatch.setattr(model_sources, 'verify_herg_sources', lambda: pytest.fail('must not fetch'))
    view = WebTurnProjection(QUESTION + '再计算 CCO 的分子量。', 'owner',
                             [{'candidate_evidence': evidence()}])
    assert view.followup(enable_tools=True) is None
    assert read_result(view, READ, enable_tools=True)['status'] == 'partial'


@pytest.mark.parametrize('ending', ['', '？'])
def test_source_question_punctuation_is_optional(ending):
    question = QUESTION.split('。')[0] + ending
    view = WebTurnProjection(question, 'owner', [])
    assert 'model_dataset' not in available_reads(view)
    result = read_result(view, READ, enable_tools=True)
    assert '未核实' in result['content']


def test_verified_source_is_reused_only_by_the_bound_prediction(monkeypatch):
    from src.literature import model_sources
    calls = []
    def verify():
        calls.append(True)
        return {'content': '已核实该模型使用二分类标签。', 'status': 'partial',
                'source_record': {'dataset_url': URL, 'dataset_status': 'verified'}}
    monkeypatch.setattr(model_sources, 'verify_herg_sources', verify)
    first = WebTurnProjection(QUESTION, 'owner', [{'candidate_evidence': evidence()}])
    initial = read_result(first, READ, enable_tools=True)
    later = WebTurnProjection('那给我看一下刚才核实的出处。', 'owner', [first.entry])
    assert read_result(later, {**READ, 'scope': 'existing'}, enable_tools=False) == initial
    assert read_result(later, READ, enable_tools=True) == initial and len(calls) == 1
    read_result(later, {**READ, 'scope': 'refresh'}, enable_tools=True)
    assert len(calls) == 2
    for field, value in [('trace_id', 'new-prediction'), ('session_id', 'another-owner')]:
        other = deepcopy(first.entry)
        other['candidate_evidence'][field] = value
        view = WebTurnProjection('只读上次记录。', 'owner', [other])
        assert '未核实' in read_result(view, {**READ, 'scope':'existing'}, enable_tools=False)['content']
    assert len(calls) == 2


def test_dataset_parser_excludes_neighbor_dataset_cutoffs():
    from src.literature.model_sources import parse_herg_section
    page = '''<h3 id="herg-blockers">hERG blockers</h3>
    <p>Task Description: Binary classification. Given a drug SMILES string,
    predict whether it blocks (1) or not blocks (0).</p>
    <a href="https://pubs.acs.org/doi/abs/10.1021/acs.molpharmaceut.6b00471?tracking=x">Reference</a>
    <h3 id="herg-central">hERG Central</h3><p>IC50 less than 10µM</p>'''
    record = parse_herg_section(page)
    assert record['label_definition'] == '1=blocker; 0=non-blocker'
    assert record['doi'] == '10.1021/acs.molpharmaceut.6b00471'
    assert '10µM' not in record['section_text'] and 'tracking' not in str(record)
    assert parse_herg_section(page.replace('blocks (1)', 'different labels')) is None


def test_verification_records_source_without_claiming_fulltext(monkeypatch):
    from src.literature import model_sources
    monkeypatch.setattr(model_sources, '_fetch_dataset_page', lambda: '''
        <h3 id="herg-blockers">hERG blockers</h3><p>Binary classification.
        blocks (1) or not blocks (0)</p>
        <a href="https://pubs.acs.org/doi/abs/10.1021/acs.molpharmaceut.6b00471">Reference</a>''')
    monkeypatch.setattr(model_sources.EuropePMCClient, 'search', lambda *args, **kwargs: {
        'articles': [{'doi': None}, {'doi': '10.1021/acs.molpharmaceut.6b00471',
        'title': 'Reference title', 'year': '2016', 'pmid': '123',
        'url': 'https://pubmed.ncbi.nlm.nih.gov/123/'}]})
    result = model_sources.verify_herg_sources()
    assert 'Reference title' in result['content'] and '未核实' in result['content']
    assert result['source_record']['fulltext_status'] == 'not_retrieved'


@pytest.mark.parametrize('question,read_source', [
    (QUESTION, True),
    ('这个预测里，正例是怎么定义的？我只想看训练集出处。', True),
    ('“核查 hERG 模型的训练标签定义和原始文献”这句按钮文案怎么缩短？', False),
])
def test_source_record_survives_full_web_turn(actual_app, monkeypatch, question, read_source):
    import asyncio
    from src.literature import model_sources
    calls, catalogs = [], []
    def verify():
        calls.append(True)
        return {'content': '标签已核实；IC50 截点未核实。', 'status': 'partial',
                'source_record': {'dataset_url': URL}}
    monkeypatch.setattr(model_sources, 'verify_herg_sources', verify)
    async def respond(payload):
        raw = payload['messages'][-1]['content']
        if raw == question:
            text = '可以写“查看标签来源”。'
        else:
            data = json.loads(raw)
            catalogs.append(data['catalog'])
            if read_source:
                return dict(version='1', action='tool', tool_name='read_displayed_result', purpose='verify source',
                            arguments={'source': 'model_dataset', 'endpoint': 'hERG', 'field': 'label_reference'})
            text = '{"route":"new_work"}'
        return dict(version='1', action='finish', response_kind='chat', evidence_ids=[], text=text)
    async def run():
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            cookie = await cookie_for(bundle.app)
            async with ActualSocket(bundle.app, cookie) as socket:
                await socket.ready()
                sender, = bundle.app.decision_runtime.sockets
                prior = evidence()
                prior['session_id'] = sender.scope['agent_session_id']
                sender.scientific_memory[:] = [{'candidate_evidence': deepcopy(prior)}]
                frames = await socket.turn({'message': question, 'enable_rag': False})
                assert len(catalogs) == 1 and catalogs[0]['model_dataset']['endpoint'] == 'hERG'
                assert len(calls) == int(read_source)
                if read_source:
                    assert frames[-1]['content'] == '标签已核实；IC50 截点未核实。'
                    assert sender.scientific_memory[-1]['candidate_evidence'] == prior
                    assert sender.scientific_memory[-1]['model_source_evidence']['dataset_url'] == URL
                else:
                    assert '查看标签来源' in frames[-1]['content']
                assert not bundle.claims and not bundle.protocol_errors
    asyncio.run(run())


@pytest.mark.parametrize('owner,scope,enabled', [('foreign', 'current', True), ('current', 'existing', True),
                                                ('current', 'current', False)])
def test_web_source_selection_requires_owned_link_and_permission(actual_app, monkeypatch, owner, scope, enabled):
    import asyncio
    from src.literature import model_sources
    monkeypatch.setattr(model_sources, 'verify_herg_sources', lambda: pytest.fail('unexpected source request'))
    offered = []
    async def decide(payload):
        raw = payload['messages'][-1]['content']
        if raw == QUESTION:
            assert any('prediction_record' in msg['content'] for msg in payload['messages'] if msg['role'] == 'system')
            offered.append(None)
            return dict(version='1', action='clarify', question='这项来源尚未核实，可以提供预测记录吗？',
                        missing_fields=['prediction_record'])
        offered.append(json.loads(raw)['catalog']['model_dataset'])
        return dict(version='1', action='tool', tool_name='read_displayed_result', purpose='label source',
                    arguments={**READ, 'scope': scope})
    async def exercise():
        async with actual_app(ordinary_policy=None, respond=decide) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                sender, = bundle.app.decision_runtime.sockets
                record = evidence()
                record['session_id'] = sender.scope['agent_session_id'] if owner == 'current' else 'other-session'
                sender.scientific_memory[:] = [{'candidate_evidence': record}]
                frames = await socket.turn({'message': QUESTION, 'enable_tools': enabled})
                assert len(offered) == 1 and bool(offered[0]) == (owner == 'current')
                assert frames[-1]['status'] != 'completed' and '未核实' in frames[-1]['content']
                assert not bundle.claims and not bundle.protocol_errors
                assert 'model_source_evidence' not in sender.scientific_memory[-1]
    asyncio.run(exercise())


def test_can_return_to_prediction_value_without_another_source_lookup(actual_app, monkeypatch):
    import asyncio
    from src.literature import model_sources
    calls, offered = [], []
    def verify():
        calls.append(True)
        return {'content': '已核实训练标签。', 'status': 'partial',
                'source_record': {'dataset_url': URL, 'dataset_status': 'verified'}}
    async def decide(payload):
        data = json.loads(payload['messages'][-1]['content'])
        offered.append(set(data['catalog']))
        if data['question'] in (QUESTION, '那训练集的定义呢？'):
            return dict(version='1', action='tool', tool_name='read_displayed_result', arguments=READ, purpose='source')
        assert 'admet' in data['catalog']
        read = dict(source='admet', field='value', positions=[1], endpoints=['hERG'], scope='existing', remaining='')
        return dict(version='1', action='finish', response_kind='chat', evidence_ids=[], text=json.dumps(read))
    monkeypatch.setattr(model_sources, 'verify_herg_sources', verify)
    async def exercise():
        async with actual_app(ordinary_policy=None, respond=decide) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                sender, = bundle.app.decision_runtime.sockets
                record = evidence()
                record['session_id'] = sender.scope['agent_session_id']
                sender.scientific_memory[:] = [{'candidate_evidence': record}]
                first = await socket.turn({'message': QUESTION})
                assert '已核实训练标签' in first[-1]['content']
                second = await socket.turn({'message': '回到刚才那行，我想知道 hERG 的预测值。'})
                assert len(offered) == 2 and {'admet', 'model_dataset'} <= offered[1]
                assert '0.1' in second[-1]['content'] and calls == [True]
                third = await socket.turn({'message': '那训练集的定义呢？'})
                assert '已核实训练标签' in third[-1]['content'] and len(offered) == 3
                assert calls == [True] and not bundle.claims and not bundle.protocol_errors
    asyncio.run(exercise())
