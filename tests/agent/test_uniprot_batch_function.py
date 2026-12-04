import pytest

from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
from src.agent.tools.target_database_tool import TargetDatabaseTool
from tests.agent.pi_web_support import cleanup_web_handlers, make_web_handler, run_web_turn


QUERY = '查询 UniProt: P02768 和 UniProt: P01308 的蛋白功能和实验结构。'
FUNCTIONS = {'P02768': 'Function A.', 'P01308': 'Function B.'}


def target(accession, function):
    pdb = '1AO6' if accession == 'P02768' else '4INS'
    return dict(uniprot_id=accession, source='UniProt', source_record_id=accession,
                source_url=f'https://www.uniprot.org/uniprotkb/{accession}/entry',
                gene_symbol={'P02768': 'ALB', 'P01308': 'INS'}[accession],
                function=function, organism='Homo sapiens', recommended_structures=[dict(
                    structure_id=pdb, source_url=f'https://www.rcsb.org/structure/{pdb}', stale=False,
                    source='RCSB_PDB', structure_type='experimental', method='X-RAY DIFFRACTION')])


def make_batch_handler(monkeypatch, tmp_path, **outcomes):
    calls = []

    class Service:
        def search_targets(self, accession, *, include_function):
            calls.append((accession, include_function))
            response = outcomes.get(accession, 'resolved')
            if response == 'exception':
                raise OSError('fixture unavailable')
            if response == 'wrong_accession':
                other = 'P01308' if accession == 'P02768' else 'P02768'
                return dict(status='resolved', results=[target(other, 'Wrong assignment.')])
            if response in {'not_found', 'unavailable'}:
                return dict(status=response, results=[])
            row = target(accession, '' if response == 'missing_annotation' else FUNCTIONS[accession])
            if response == 'structures_unavailable':
                row.update(recommended_structures=[], structure_evidence_status='unavailable')
                return dict(status='partial', results=[row])
            if response in {'mismatched_pdb_url', 'unknown_structure_freshness'}:
                structure = row['recommended_structures'][0]
                row['has_experimental_structure'] = True
                if response == 'mismatched_pdb_url':
                    structure['source_url'] = 'https://www.rcsb.org/structure/1AO6'
                else:
                    del structure['stale']
            return dict(status='resolved', results=[row])

    tool = TargetDatabaseTool()
    monkeypatch.setattr(tool, '_get_service', lambda organism=None: Service())
    handler = make_web_handler([tool], SQLiteAgentStateStore(tmp_path / 'batch.sqlite'))
    return handler, calls


@pytest.mark.parametrize('first,second,status,first_text,second_text', [
    ('resolved', 'resolved', 'completed', 'Function A.', 'Function B.'),
    ('resolved', 'missing_annotation', 'partial', 'Function A.', '未返回功能注释'),
    ('resolved', 'not_found', 'partial', 'Function A.', '未找到匹配记录'),
    ('resolved', 'unavailable', 'partial', 'Function A.', '暂时不可用'),
    ('resolved', 'exception', 'partial', 'Function A.', '暂时不可用'),
    ('resolved', 'wrong_accession', 'partial', 'Function A.', '无法核对'),
    ('not_found', 'resolved', 'partial', '未找到匹配记录', 'Function B.'),
    ('not_found', 'unavailable', 'partial', '未找到匹配记录', '暂时不可用'),
    ('wrong_accession', 'wrong_accession', 'partial', '无法核对', '无法核对'),
    ('resolved', 'structures_unavailable', 'partial', 'Function A.', 'Function B.'),
])
def test_web_shows_each_requested_accession_with_its_own_outcome(
        monkeypatch, tmp_path, first, second, status, first_text, second_text):
    handler, calls = make_batch_handler(monkeypatch, tmp_path, P02768=first, P01308=second)
    history = []
    complete, _ = run_web_turn(handler, QUERY, session='batch-functions', history=history,
                               result_format='summary_details_v1')
    assert calls == [('P02768', True), ('P01308', True)]
    assert len(handler.web_results[-1].tool_results) == 1
    content = complete['content']
    first_at = content.index('P02768')
    second_at = content.index('P01308')
    assert first_text in content[first_at:second_at] and second_text in content[second_at:], content
    assert content.count('Function A.') <= 1 and 'Wrong assignment.' not in content
    assert complete['status'] == status
    assert '单一靶点' not in content and 'internal_error' not in content
    if second == 'structures_unavailable':
        assert 'P01308 的实验结构查询暂时不可用' in content
    assert all('target_function_evidence' not in item for item in history)


def read_back(handler, query, history, session='ordered'):
    complete, frames = run_web_turn(handler, query, history, session, result_format='summary_details_v1')
    assert not any(frame.get('event', {}).get('event') == 'tool_started' for frame in frames), frames
    assert not handler.agent_system.state_store.get_tool_executions(handler.web_turns[-1].trace_id)
    return complete


def saved_target_history():
    rows = [dict(uniprot_id=acc, function=note, status='annotated', experimental=True, example_pdb=pdb)
            for (acc, note), pdb in zip(FUNCTIONS.items(), ('1AO6', '4INS'))]
    return [{'target_batch_evidence': dict(session_id='ordered', evidence_id='db1', rows=rows, topic='function')}]


@pytest.mark.parametrize('question', [
    '先讲第2项，再讲第1项，各自的功能是什么？',
    '按 UniProt: P01308、UniProt: P02768 这个次序读出原功能注释。',
    '按 UniProt: P01308、第1项的次序读出功能。',
])
def test_pi_batch_read_uses_requested_order_even_if_proposal_reverses_it(tmp_path, question):
    from tests.agent.test_result_readback import ReadModel

    history = saved_target_history()
    proposal = dict(source='target_batch', operation='lookup', positions=[1, 2], fields=['function'])
    model = ReadModel(proposal)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'order.sqlite'), model)
    result = read_back(handler, question, history)
    assert result['status'] == 'completed', result['content']
    assert result['content'].index('P01308') < result['content'].index('P02768')
    assert [row['uniprot_id'] for row in history[-1]['target_batch_evidence']['rows']] == list(FUNCTIONS)
    assert len(model.calls) == 1


@pytest.mark.parametrize('continuation', ['用同样两个角度讲第1项。', '上一个呢？'])
def test_pi_batch_read_reuses_both_requested_fields_when_switching_rows(tmp_path, continuation):
    from tests.agent.test_result_readback import ReadModel

    history = saved_target_history()
    model = ReadModel(dict(source='target_batch', operation='lookup', positions=[2], fields=['function', 'experimental']),
                      dict(source='target_batch', operation='lookup', positions=[1]))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'continuation.sqlite'), model)
    second = read_back(handler, '说说第二项做什么，连同有没有实测结构一起讲。', history)
    assert all(term in second['content'] for term in ('P01308', 'Function B.', '4INS'))
    first = read_back(handler, continuation, history)
    assert first['status'] == 'completed', first['content']
    assert all(term in first['content'] for term in ('P02768', 'Function A.', '1AO6'))
    assert 'P01308' not in first['content'] and len(model.calls) == 2


@pytest.mark.parametrize('question,order,expected', [
    ('把刚才那份名单翻过来，从末尾一路讲到开头，每个蛋白做什么？', 'reverse', ['P01308', 'P02768']),
    ('沿用刚才整张表的排列，每个蛋白做什么？', 'display', ['P02768', 'P01308']),
    ('只读第2项的功能。', 'display', []),
    ('只读 UniProt: P01308 的功能。', 'reverse', []),
    ('只读 UniProt: P00533 的功能。', 'display', []),
    ('另一个呢？', 'reverse', []),
])
def test_pi_whole_target_batch_order_must_respect_explicit_subset(tmp_path, question, order, expected):
    from tests.agent.test_result_readback import ReadModel

    history = saved_target_history()
    model = ReadModel(dict(source='target_batch', operation='lookup', positions=[], row_order=order, fields=['function']))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'whole.sqlite'), model)
    result = read_back(handler, question, history)
    if expected:
        assert result['status'] == 'completed', result['content']
        assert result['content'].index(expected[0]) < result['content'].index(expected[1])
    else:
        assert result['status'] == 'partial' and not any(acc in result['content'] for acc in FUNCTIONS)
    assert len(model.calls) == 1


def test_reading_whole_target_table_clears_single_focus_and_keeps_original_slots():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection

    history = saved_target_history()
    history[-1]['target_batch_evidence']['selected_position'] = 1
    qry = WebTurnProjection('把名单从末尾读到开头。', 'ordered', history)
    whole = dict(source='target_batch', operation='lookup', positions=[], row_order='reverse',
                 scope='existing', remaining='', fields=['experimental'])
    result = read_displayed(qry, whole)
    assert result['status'] == 'completed' and result['content'].index('4INS') < result['content'].index('1AO6')
    table = qry.entry['target_batch_evidence']
    assert table['selected_position'] is None and [row['uniprot_id'] for row in table['rows']] == list(FUNCTIONS)
    relative = WebTurnProjection('另一个呢？', 'ordered', [qry.entry])
    result = read_displayed(relative, dict(source='target_batch', operation='lookup', positions=[2],
                                           scope='existing', remaining=''))
    assert result['status'] == 'partial' and '4INS' not in result['content']


@pytest.mark.parametrize('first,second', [('P02768', 'P01308'), ('P01308', 'P02768')])
def test_batch_followups_preserve_order_through_second_then_first(monkeypatch, tmp_path, first, second):
    handler, calls = make_batch_handler(monkeypatch, tmp_path, **{second: 'structures_unavailable'})
    history = []
    query = f'查询 UniProt: {first} 和 UniProt: {second} 的蛋白功能和实验结构。'
    lookup, _ = run_web_turn(handler, query, history, 'ordered', result_format='summary_details_v1')
    assert lookup['status'] == 'partial' and FUNCTIONS[second] in lookup['content']

    for question, wanted, other in [('第二个主要做什么？', second, first), ('那第一个呢？', first, second)]:
        answer = read_back(handler, question, history)
        assert answer['status'] == 'completed', answer['content']
        assert wanted in answer['content'] and FUNCTIONS[wanted] in answer['content'], answer['content']
        assert other not in answer['content'] and FUNCTIONS[other] not in answer['content']

    assert calls == [(first, True), (second, True)]


def test_batch_followups_report_missing_structures_and_keep_verified_function(monkeypatch, tmp_path):
    handler, calls = make_batch_handler(monkeypatch, tmp_path, P01308='structures_unavailable')
    history = []
    lookup, _ = run_web_turn(handler, QUERY, history, 'ordered')
    assert lookup['status'] == 'partial'
    structures = read_back(handler, '第二个有实验结构吗？', history)
    content = structures['content']
    assert structures['status'] == 'partial' and 'P01308' in content, content
    assert any(word in content for word in ('未取得', '未获取', '不可用', '未能', '无法', '未知', '未核', '未返回')), content
    assert 'P02768' not in content and '1AO6' not in content and '4INS' not in content
    first = read_back(handler, '那第一个呢？', history)
    assert first['status'] == 'completed', first['content']
    assert 'P02768' in first['content'] and '1AO6' in first['content'], first['content']
    assert 'P01308' not in first['content'] and '4INS' not in first['content']
    function = read_back(handler, '第二个主要做什么？', history)
    assert function['status'] == 'completed' and FUNCTIONS['P01308'] in function['content'], function['content']
    assert calls == [('P02768', True), ('P01308', True)]


def test_batch_followups_keep_a_missing_first_slot(monkeypatch, tmp_path):
    handler, calls = make_batch_handler(monkeypatch, tmp_path, P02768='not_found')
    history = []
    lookup, _ = run_web_turn(handler, QUERY, history, 'ordered')
    assert lookup['status'] == 'partial'
    second = read_back(handler, '第二个主要做什么？', history)
    assert second['status'] == 'completed' and FUNCTIONS['P01308'] in second['content'], second['content']
    first = read_back(handler, '那第一个呢？', history)
    assert first['status'] == 'partial' and 'P02768' in first['content'], first['content']
    assert all(term not in first['content'] for term in ('P01308', *FUNCTIONS.values()))
    assert calls == [('P02768', True), ('P01308', True)]


def test_batch_followups_use_latest_batch_and_reject_foreign_session(monkeypatch, tmp_path):
    handler, calls = make_batch_handler(monkeypatch, tmp_path)
    history = []
    run_web_turn(handler, QUERY, history, 'ordered')
    reversed_query = '查询 UniProt: P01308 和 UniProt: P02768 的蛋白功能和实验结构。'
    latest, _ = run_web_turn(handler, reversed_query, history, 'ordered')
    assert latest['status'] == 'completed'
    ours = read_back(handler, '只讲第二个的功能。', history)
    assert 'P02768' in ours['content'] and FUNCTIONS['P02768'] in ours['content'], ours['content']
    assert 'P01308' not in ours['content'] and FUNCTIONS['P01308'] not in ours['content']

    model_calls = len(handler.model.messages)
    foreign = read_back(handler, '第二个主要做什么？', history, session='other')
    assert all(term not in foreign['content'] for term in (*FUNCTIONS, *FUNCTIONS.values()))
    assert '请' in foreign['content'] and any(term in foreign['content'] for term in
                                               ('对象', '编号', '蛋白', '靶点', 'UniProt', '条目', '名称')), foreign['content']
    for messages in handler.model.messages[model_calls:]:
        assert all(term not in str(messages) for term in (*FUNCTIONS, *FUNCTIONS.values()))
    assert calls == [('P02768', True), ('P01308', True), ('P01308', True), ('P02768', True)]


@pytest.mark.parametrize('greeting,questions', [
    (False, ['第二个有实验结构吗？', '第二个有实验结构吗？']),
    (True, ['第二个蛋白有实验结构吗？']),
], ids=['repeat-without-list', 'protein-after-greeting'])
def test_target_ordinal_without_a_list_keeps_requesting_clarification(monkeypatch, tmp_path, greeting, questions):
    handler, calls = make_batch_handler(monkeypatch, tmp_path)
    history = []
    if greeting:
        run_web_turn(handler, '你好', history, 'ordered')
    before = len(handler.model.messages)
    for question in questions:
        reply = read_back(handler, question, history)
        assert reply['status'] == 'partial' and '请' in reply['content'], reply['content']
        assert any(word in reply['content'] for word in ('编号', '清单', '靶点', '蛋白', 'UniProt'))
    assert not calls and len(handler.model.messages) == before


def test_target_ordinal_leaves_an_ordinary_numbered_list_to_chat():
    from src.web.web_business import WebTurnProjection

    history = [{'user': '推荐两种水果。', 'assistant': '1. 苹果\n2. 香蕉'}]
    turn = WebTurnProjection('那第二个呢？', 'ordinary', history)
    assert turn.followup(enable_tools=False) is None


@pytest.mark.parametrize('response', ['mismatched_pdb_url', 'unknown_structure_freshness'])
def test_target_ordinal_omits_an_unverified_pdb_example(monkeypatch, tmp_path, response):
    handler, calls = make_batch_handler(monkeypatch, tmp_path, P01308=response)
    history = []
    run_web_turn(handler, QUERY, history, 'ordered')
    reply = read_back(handler, '第二个有实验结构吗？', history)
    assert 'P01308' in reply['content'] and '实验结构' in reply['content'], reply['content']
    assert '4INS' not in reply['content'] and '1AO6' not in reply['content'], reply['content']
    assert calls == [('P02768', True), ('P01308', True)]


@pytest.mark.parametrize('structure_receipt', [None, 'different-lookup'])
def test_unbound_structure_view_keeps_overlapping_target_tables_ambiguous(monkeypatch, tmp_path, structure_receipt):
    handler, calls = make_batch_handler(monkeypatch, tmp_path)
    history = []
    run_web_turn(handler, QUERY, history, 'ordered')
    structures = history[-1]['target_structure_evidence']
    if structure_receipt is None:
        structures.pop('evidence_id', None)  # Older saved structure records have no common receipt.
    else:
        structures['evidence_id'] = structure_receipt
    before = len(handler.model.messages)
    reply = read_back(handler, '第二个有实验结构吗？', history)
    assert len(handler.model.messages) > before
    assert reply['status'] == 'partial' and '请' in reply['content']
    assert all(acc not in reply['content'] for acc in FUNCTIONS)
    assert calls == [('P02768', True), ('P01308', True)]
