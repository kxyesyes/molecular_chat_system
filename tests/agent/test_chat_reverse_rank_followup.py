"""Offline chat integration over real receipts from a tiny synthetic corpus."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from tests.agent.pi_web_support import cleanup_web_handlers, make_web_handler, run_web_turn
from tests.agent.pi_web_support import WebSocket as Socket
from tests.agent.test_reverse_target_rank_followup import ranked
from tests.agent.test_ranked_target_structures import Http


FIRST = '对 CCO 做反向寻靶，列出前五个候选靶点、物种、相似度及局限。'
FOLLOWUP = '查找排名第一的靶点结构，并说明能否继续对接。'


@pytest.mark.parametrize(('state', 'expected'), [
    ('loading', '已校验 120/1000 条'),
    ('ready', '已完成'),
    ('failed', '暂不可用'),
])
def test_reverse_source_status_question_uses_live_snapshot_without_guessing_eta(state, expected):
    from src.web.web_business import WebTurnProjection
    tool = SimpleNamespace(source_status=lambda: {'state': state, 'verified_rows': 120, 'total_rows': 1000})
    boundary = SimpleNamespace(reverse_tool=tool)
    query = '反向寻靶数据源的校验现在进行到哪里？还要等多久？'
    view = WebTurnProjection(query, 'session', [], reverse_boundary=boundary).followup(enable_tools=True)
    assert expected in view['content']
    if state == 'loading':
        assert '无法预计' in view['content'] and view['status'] == 'partial'
    assert WebTurnProjection(query + '请运行反向寻靶。', 'session', [], reverse_boundary=boundary).followup(enable_tools=True) is None


def make_handler(case, *, summarize=False):
    handler = make_web_handler({case.tool.name: case.tool}, case.store)
    handler.model.operation_review = dict(operation='reverse_target_predictor', roles=['task', 'presentation'])
    handler.config.update(agent={'summarize_workflow_results': summarize}, inference={'stream': False})
    return handler


def turn(handler, message, history, session='owner-session'):
    return run_web_turn(handler, message, history, session)


@pytest.mark.parametrize('summarize', [False, True])
def test_chat_captures_owned_current_rank_and_shows_only_requested_five(ranked, summarize):
    handler = make_handler(ranked, summarize=summarize)
    history = []
    result, frames = turn(handler, FIRST, history)
    context = history[-1].get('reverse_target_evidence')
    assert context and context['session_id'] == 'owner-session', (
        result['content'], [item.metadata.get('stop_reason') for item in handler.web_results])
    answer = result['content']
    assert '前 5' in answer and '完整证据保留 10' in answer
    assert 'Synthetic E' in answer and 'Synthetic F' not in answer
    assert '非实验' in answer and 'Morgan/MACCS' in answer
    from src.web.reverse_target_followup import RankedReverseEvidence
    saved = RankedReverseEvidence(ranked.store, ranked.tool)
    assert saved.resolve(context, session_id='owner-session', rank=10)['record']['target_name'] == 'Synthetic J'
    with ranked.store._connect() as connection:
        payload = connection.execute('SELECT output_json FROM agent_checkpoints WHERE id=?',
            (context['observation_id'],)).fetchone()[0]
    assert len(json.loads(payload)['data']) == 10


def test_chat_without_five_request_preserves_ten_row_display(ranked):
    history = []
    result, _ = turn(make_handler(ranked), '对 CCO 做反向寻靶，列出候选靶点。', history)
    assert history[-1].get('reverse_target_evidence')
    assert 'Synthetic J' in result['content'] and '前 10' in result['content']


def test_read_original_rank_sources_without_rag(ranked, monkeypatch):
    from tests.agent.test_result_readback import ReadModel
    handler, history = make_handler(ranked), []
    turn(handler, FIRST, history)
    pointer = history[-1]['reverse_target_evidence']
    model = ReadModel(dict(source='rank_list', field='rows', count=3, include_sources=True,
                           scope='existing', remaining=''))
    monkeypatch.setattr(handler.model, 'decide', model.decide)
    def no_prediction(*args, **kwargs):
        pytest.fail('reading an existing ranking ran a new prediction')
    monkeypatch.setattr(ranked.producer, 'predict_with_receipt', no_prediction)
    result, _ = turn(handler, '把榜单开头三位连同每行依据再给我看看。', history)
    assert result['status'] == 'completed' and len(model.calls) == 1
    assert 'ChEMBL' in result['content'] and '支持来源' in result['content']
    assert 'Synthetic C' in result['content'] and 'Synthetic D' not in result['content']
    assert history[-1]['reverse_target_evidence'] == pointer


def test_relist_prior_five_reuses_current_verified_ranking(ranked, monkeypatch):
    from tests.agent.test_result_readback import ReadModel
    handler, history = make_handler(ranked), []
    turn(handler, '对 CCO 做反向寻靶，列出候选靶点。', history)
    model = ReadModel(dict(source='rank_list', field='rows', count=5, include_sources=True,
                           scope='existing', remaining=''))
    monkeypatch.setattr(handler.model, 'decide', model.decide)
    result, _ = turn(handler, '请列出刚才排名前 5 个候选靶点及其支持证据。', history)
    assert '前 5' in result['content']
    assert '来源 trace' not in result['content'] and '证据摘要' not in result['content']
    assert 'Synthetic E' in result['content'] and 'Synthetic F' not in result['content']
    assert history[-1].get('reverse_target_evidence')
    foreign, _ = turn(handler, '请列出刚才排名前 5 个候选靶点及其支持证据。', history, session='foreign-session')
    assert '无法核对' in foreign['content'] and 'Synthetic A' not in foreign['content']


def test_reverse_rank_projection_does_not_depend_on_model_citing_evidence_id(ranked):
    """The server-owned receipt remains usable when model prose omits its ID."""
    from src.agent.contracts import RunOutcome
    from src.system.scientific_contracts import ToolResult
    from src.web.reverse_target_followup import RankedReverseEvidence
    from src.web.web_business import WebTurnProjection

    payload = deepcopy(ranked.agent)
    payload['final_answer'] = json.dumps({'observations': []})

    class Result:
        metadata = {'binding_profile': 'medchat-web-v1'}
        outcome = RunOutcome.COMPLETED
        success = True
        trace_id = payload['trace_id']
        final_answer = payload['final_answer']
        tool_results = [ToolResult.success_result('reverse_target_predictor')]

        @staticmethod
        def to_legacy_dict():
            return deepcopy(payload)

    projection = WebTurnProjection(
        FIRST, 'owner-session', [],
        reverse_boundary=RankedReverseEvidence(ranked.store, ranked.tool),
    )
    context = SimpleNamespace(query=FIRST, resolved_molecule=None)
    view = projection.capture(Result(), context=context, reverse_count=5)

    assert view and projection.entry.get('reverse_target_evidence')
    assert '前 5 行' in view['final_answer']


@pytest.mark.parametrize('count_phrase', ['前 50 个', '不是前五个，而是前十个', 'top 50', '前五十个'])
def test_unsupported_or_conflicting_count_is_not_claimed_as_five(ranked, count_phrase):
    result, _ = turn(make_handler(ranked), '对 CCO 做反向寻靶，列出' + count_phrase + '候选靶点。', [])
    assert '前 5 行' not in result['content']


@pytest.mark.parametrize('ranked', [{'count': 2}], indirect=True)
def test_fewer_real_hits_are_displayed_at_actual_count(ranked):
    result, _ = turn(make_handler(ranked), FIRST, [])
    assert '前 2 行' in result['content'] and '完整证据保留 2' in result['content']


@pytest.mark.parametrize('ranked', [{'count': 1, 'name': '<img src=x onerror=alert(1)>|[link](x)*_`'}], indirect=True)
def test_rank_display_escapes_untrusted_target_metadata(ranked):
    result, _ = turn(make_handler(ranked), FIRST, [])
    assert '<img' not in result['content'] and '[link]' not in result['content']
    assert '&#124;' in result['content'] and '&lt;img' in result['content']


def test_shared_handler_history_is_not_rank_authority(ranked):
    handler = make_handler(ranked)
    result, _ = turn(handler, FIRST, None)
    assert not any(entry.get('reverse_target_evidence') for entry in handler.conversation_history)


def test_foreign_run_owner_prevents_capture_even_when_live_result_matches(ranked, monkeypatch):
    from src.web.reverse_target_followup import RankedReverseEvidence
    handler = make_handler(ranked)
    original = RankedReverseEvidence.capture
    def changed(boundary, result, **kwargs):
        with ranked.store._connect() as connection:
            connection.execute('UPDATE agent_runs SET session_id=? WHERE trace_id=?',
                ('foreign', result['trace_id']))
        return original(boundary, result, **kwargs)
    monkeypatch.setattr(RankedReverseEvidence, 'capture', changed)
    history = []
    result, _ = turn(handler, FIRST, history)
    assert not history[-1].get('reverse_target_evidence')
    assert '排名证据不可用' in result['content']


def test_first_rank_followup_uses_provider_and_cannot_invoke_docking(ranked, monkeypatch):
    handler, history = make_handler(ranked), []
    turn(handler, FIRST, history)
    import src.web.ranked_target_structures as module
    http = Http()
    monkeypatch.setattr(module, 'BoundedJsonClient', lambda: http)
    def never(*args, **kwargs):
        pytest.fail('rank continuation must not dispatch scientific workflow or rerun reverse')
    monkeypatch.setattr(handler, 'process_decision_message', never)
    monkeypatch.setattr(handler.model, 'decide', never)
    monkeypatch.setattr(ranked.producer, 'predict_with_receipt', never)
    result, frames = turn(handler, FOLLOWUP, history)
    answer = result['content']
    assert all(text in answer for text in ['Synthetic A', 'Homo sapiens', 'P12345', '1ABC', '未启动', '口袋'])
    assert 'https://www.rcsb.org/structure/1ABC' in answer
    assert '| RCSB PDB /' in answer
    assert 'RCSB&#95;PDB' not in answer
    assert 'entry version' in answer and '17' in answer
    assert http.closed == 1
    assert history[-1].get('reverse_target_evidence')
    assert not any(frame['type'] == 'docking_consent' for frame in frames)


def test_repeat_rank_read_uses_same_verified_structure_record(ranked, monkeypatch):
    import src.web.ranked_target_structures as module
    from tests.agent.test_result_readback import ReadModel, read
    handler, history = make_handler(ranked), []
    turn(handler, FIRST, history)
    http = Http()
    monkeypatch.setattr(module, 'BoundedJsonClient', lambda: http)
    original, _ = turn(handler, FOLLOWUP, history)
    assert '1ABC' in original['content'] and http.closed == 1
    decision = ReadModel(read('ranked_targets', 'structures'))
    monkeypatch.setattr(handler.model, 'decide', decision.decide)
    repeated, _ = turn(handler, '我想看看排第一的那个靶点有哪些结构。', history)
    assert '1ABC' in repeated['content'] and http.closed == 1


@pytest.mark.parametrize('mode', ['fresh', 'foreign', 'prose_only', 'intervening', 'retired', 'changed_pointer'])
def test_rank_followup_requires_last_current_owned_evidence(ranked, monkeypatch, mode):
    handler, history = make_handler(ranked), []
    turn(handler, FIRST, history)
    if mode == 'fresh': history = []
    elif mode == 'prose_only': history = [{'user': FIRST, 'assistant': '第一名为 P12345'}]
    elif mode == 'intervening': history.append({'user': '你好', 'assistant': '你好'})
    elif mode == 'retired': ranked.producer.close_strict()
    elif mode == 'changed_pointer': history[-1]['reverse_target_evidence']['trace_id'] = 'rank-trace'
    def never(*args, **kwargs):
        pytest.fail('invalid rank context must not invoke providers, workflow or model')
    import src.web.ranked_target_structures as module
    monkeypatch.setattr(module, 'BoundedJsonClient', never)
    monkeypatch.setattr(handler, 'process_decision_message', never)
    monkeypatch.setattr(handler.model, 'decide', never)
    result, _ = turn(handler, FOLLOWUP, history, 'foreign' if mode == 'foreign' else 'owner-session')
    assert '排名证据' in result['content'] and 'P12345' not in result['content']
    assert not history[-1].get('reverse_target_evidence')


@pytest.mark.parametrize('query', ['查找排名第二的靶点结构。', '查找排名第一的靶点结构，改为小鼠。',
    '不要查找排名第一的靶点结构。', '查找排名第一的靶点结构，并开始对接。'])
def test_ambiguous_or_execution_rank_request_requires_clarification(ranked, monkeypatch, query):
    handler, history = make_handler(ranked), []
    turn(handler, FIRST, history)
    def never(*args, **kwargs):
        pytest.fail('unsupported rank phrase must not be rewritten or executed')
    monkeypatch.setattr(handler, 'process_decision_message', never)
    monkeypatch.setattr(handler.model, 'decide', never)
    import src.web.ranked_target_structures as module
    monkeypatch.setattr(module, 'BoundedJsonClient', never)
    result, _ = turn(handler, query, history)
    assert '明确' in result['content'] and '1ABC' not in result['content']


def test_real_selection_clarification_invalidates_prior_rank(ranked, monkeypatch):
    from src.web.scientific_references import ScientificReferenceService
    handler, history = make_handler(ranked), []
    handler.scientific_references = ScientificReferenceService(ranked.store)
    turn(handler, FIRST, history)
    turn(handler, '计算第二个分子的性质。', history)
    import src.web.ranked_target_structures as module
    monkeypatch.setattr(module, 'BoundedJsonClient', lambda: pytest.fail('intervening clarification must revoke rank'))
    result, _ = turn(handler, FOLLOWUP, history)
    assert '排名证据不可用' in result['content']


def test_fresh_reverse_request_with_ranking_language_is_not_followup(ranked):
    history = []
    result, _ = turn(make_handler(ranked), '对 CCO 做反向寻靶，按相似度排名并列出前五个候选靶点。', history)
    assert '前 5 行' in result['content']
    assert history[-1].get('reverse_target_evidence')


@pytest.mark.parametrize('early_return', ['temperature', 'input_budget', 'allocation_busy', 'tools_disabled'])
def test_early_return_at_admission_consumes_old_rank_pointer(ranked, monkeypatch, early_return):
    from src.web.chat_handler import MAX_RETAINED_ALLOCATIONS
    handler, history = make_handler(ranked), []
    turn(handler, FIRST, history)
    options = dict(enable_rag=False, enable_tools=True)
    query = '你好'
    if early_return == 'temperature': options['temperature'] = float('nan')
    elif early_return == 'input_budget': query = 'x' * (handler._input_limit() + 1)
    elif early_return == 'allocation_busy': handler._allocation_tasks.update(object() for _ in range(MAX_RETAINED_ALLOCATIONS))
    else:
        query, options['enable_tools'] = FOLLOWUP, False
    run_web_turn(handler, query, history, 'owner-session', **options)
    handler._allocation_tasks.clear()
    import src.web.ranked_target_structures as module
    monkeypatch.setattr(module, 'BoundedJsonClient', lambda: pytest.fail('early return must revoke old rank'))
    result, _ = turn(handler, FOLLOWUP, history)
    assert '排名证据不可用' in result['content']


@pytest.mark.parametrize('close_fails', [False, True])
def test_owned_transport_cleanup_never_leaks_through_domain_frames_or_logs(ranked, monkeypatch, caplog, close_fails):
    """Actual Pi Web admission followed by owned domain transport cleanup.

    All HTTP responses remain scripted; cleanup errors must not leak through
    the actual Web runtime's frames or logs.
    """
    import requests

    marker = 'SYNTHETIC_PRIVATE_QUERY_MARKER'
    providers, calls, closes = Http(), [], []
    original_close = requests.Session.close

    def request(session, method, url, **kwargs):
        calls.append(url)
        if 'uniprot.org' in url:
            payload = {'results': providers.records}
        elif 'graphql' in url:
            payload = {'data': {'entries': [providers.entry]}}
        else:
            assert 'search.rcsb.org' in url
            payload = {'total_count': 1, 'result_set': [{'identifier': '1ABC_1'}]}
        response = requests.Response()
        response.status_code = 200
        response.url = url
        response._content = json.dumps(payload).encode('utf-8')
        response._content_consumed = True
        response.headers['Content-Type'] = 'application/json'
        return response

    def close(session):
        original_close(session)
        closes.append(True)
        if close_fails:
            raise OSError(marker)

    monkeypatch.setattr(requests.Session, 'request', request)
    monkeypatch.setattr(requests.Session, 'close', close)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send',
        lambda *a, **kw: pytest.fail('no external network in this regression'))

    handler, history = make_handler(ranked), []
    _, frames = turn(handler, FIRST, history)
    assert history[-1].get('reverse_target_evidence')

    def never(*args, **kwargs):
        pytest.fail('rank transport cleanup must not rerun reverse prediction or execute a workflow')

    monkeypatch.setattr(handler, 'process_decision_message', never)
    monkeypatch.setattr(handler.model, 'decide', never)
    monkeypatch.setattr(ranked.producer, 'predict_with_receipt', never)
    for _ in range(2 if close_fails else 1):
        _, emitted = turn(handler, FOLLOWUP, history)
        frames.extend(emitted)
    assert marker not in json.dumps(frames) and marker not in caplog.text
    assert len(calls) == 4 and closes == [True]
    assert not any(frame['type'] == 'docking_consent' for frame in frames)
    completed = [frame for frame in frames if frame['type'] == 'complete']
    if close_fails:
        assert len(completed) == 3
        assert completed[1]['status'] == 'partial' and '1ABC' not in completed[1]['content']
        assert completed[2]['status'] == 'partial' and '排名证据不可用' in completed[2]['content']
    else:
        assert len(completed) == 2
        assert completed[1]['status'] == 'completed' and '1ABC' in completed[1]['content']


from src.web.first_read import READ_GUIDE


def choose_new_prediction(handler, monkeypatch, message):
    from tests.agent.test_result_readback import ReadModel
    model = ReadModel({'route': 'new_work'})
    original = handler.model.decide

    async def decide(messages, **kwargs):
        assert messages[0]['role'] == 'system'
        if messages[0]['content'].removeprefix(READ_GUIDE).startswith(
                'Resolve a reference to a previously displayed result.'):
            request = json.loads(messages[-1]['content'])
            assert request['question'] == message
            assert request['catalog']['rank_list']['review_new_work']
            return await model.decide(messages, **kwargs)
        return await original(messages, **kwargs)

    monkeypatch.setattr(handler.model, 'decide', decide)
    return model.calls


def observe_scope_only(handler, monkeypatch, message):
    """Read the original question, forbid every later provider decision."""
    calls = []
    original = handler.model.decide

    async def review(messages, **kwargs):
        assert [m['role'] for m in messages] == ['system', 'user']
        assert 'Task: review_execution_scope.' in messages[0]['content']
        assert json.loads(messages[-1]['content'])['original_message'] == message
        assert not calls
        calls.append(messages)
        return await original(messages, **kwargs)

    monkeypatch.setattr(handler.model, 'decide', review)
    return calls
