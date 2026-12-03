"""A stopped read must retain only the previously published table of the owning socket."""
import asyncio
import json
from copy import deepcopy

import pytest

from tests.agent.test_admet_readback import evidence
from tests.agent.test_web_decision_runtime import ActualSocket, actual_app, chat_decision, cookie_for
from tests.agent.test_web_decision_runtime_lifecycle import receive_complete


@pytest.mark.parametrize('question', [
    '重新预测另一批 CCC 和 CCCO 的 DILI。',
    '保持这张表的分子，重新预测 DILI。',
    '将 DILI 比较换到 CCC 和 CCCO 那一批。',
    '第一个和第二个的 DILI 能用于训练新模型吗？',
    '把第二项 DILI 保存到项目。',
    '取消这次选择。',
    '对本表以外的 CCCO 和 CCO，DILI 差多少？',
])
def test_interruption_cannot_bind_new_inputs_writes_or_revoked_selection(evidence, question):
    from src.web.result_readback import interrupted_admet_table
    from src.web.web_business import WebTurnProjection
    evidence['read_focus'] = {'positions': [2], 'endpoints': ['DILI']}
    projection = WebTurnProjection(question, 'owner', [{'candidate_evidence': evidence}])
    assert interrupted_admet_table(projection) is None


@pytest.mark.parametrize('query', ['第一项与第二项的 DILI 哪个高？', '刚才 OCC 的 DILI 分数是多少？'])
def test_interruption_keeps_the_source_rows_and_never_authorizes_another_owner(evidence, query):
    from src.web.result_readback import interrupted_admet_table
    from src.web.web_business import WebTurnProjection
    evidence.update(read_focus={'positions': [2], 'endpoints': ['DILI']}, selected_smiles='CCN')
    history = [{'candidate_evidence': evidence, 'pending_named_admet': 'pending'}]
    before = deepcopy(history)
    projection = WebTurnProjection(query, 'owner', history)
    record = interrupted_admet_table(projection)
    assert record == {key: evidence[key] for key in ('session_id', 'trace_id', 'query', 'candidates')}
    foreign = WebTurnProjection(query, 'another-owner', history)
    assert interrupted_admet_table(foreign) is None
    assert history == before


@pytest.mark.parametrize('question', ['第二项和第一项的 DILI 分数相差多少？', '按这张表的 DILI 谁最高？',
                                      '刚才 OCC 的 DILI 分数是多少？'])
def test_stopping_a_delayed_read_keeps_the_same_verified_table_for_followup_and_refresh(actual_app, evidence, question):
    async def run():
        entered, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = []

        async def respond(payload):
            calls.append(payload)
            if len(calls) == 1:
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelling.set()
                    await asyncio.wait_for(release.wait(), 5)
            read = dict(source='admet', field='compare', positions=[2, 1], endpoints=['DILI'],
                        scope='existing', remaining='')
            return chat_decision(json.dumps(read))

        async with actual_app(mode='pi', ordinary_policy='medchat-web-v1', respond=respond) as bundle:
            cookie = await cookie_for(bundle.app)
            owner = bundle.app.app.state.agent_session_store.resolve_and_touch(cookie)
            evidence['session_id'] = owner
            store = bundle.app.agent_state_store
            pointer = store.save_research_readback(owner, {'candidate_evidence': evidence})
            request = {'enable_tools': True, 'enable_rag': False, 'result_format': 'summary_details_v1'}

            async def restore(socket, token):
                await socket.ready()
                await socket.send({'type': 'restore_research_context', 'pointer': token})
                return (await socket.receive())['available']

            async with ActualSocket(bundle.app, cookie) as socket:
                assert await restore(socket, pointer)
                await socket.send({**request, 'message': question})
                accepted = await socket.receive()
                assert accepted['type'] == 'request_accepted'
                await asyncio.wait_for(entered.wait(), 5)
                await socket.send({'type': 'cancel', 'turn_id': accepted['turn_id']})
                await asyncio.wait_for(cancelling.wait(), 5)
                release.set()
                stopped = (await receive_complete(socket))[-1]
                assert stopped['status'] == 'cancelled'
                follow = await socket.turn({**request, 'message': '只读这批的 ADMET，按第二个、再第一个列出 DILI，哪个高？'})
                assert follow[-1]['status'] == 'completed'
                answer = follow[-1]['content']
                assert answer.index('CCN') < answer.index('CCO')
                assert '0.40007' in answer and '0.40008' in answer
                assert not any(frame.get('tool_result_sequence') for frame in follow)
                assert len(calls) == 2
                await socket.send({'type': 'ping', 'timestamp': 42})
                assert await socket.receive() == {'type': 'pong', 'timestamp': 42}
            cancelled_pointer = stopped['metadata']['research_context']
            facts = store.read_research_readback(owner, cancelled_pointer)
            assert set(facts) == {'candidate_evidence'}
            assert facts['candidate_evidence']['trace_id'] == evidence['trace_id']
            assert 'read_focus' not in facts['candidate_evidence']
            async with ActualSocket(bundle.app, cookie) as refreshed:
                assert await restore(refreshed, cancelled_pointer)
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as foreign:
                assert not await restore(foreign, cancelled_pointer)

    asyncio.run(run())


def test_stopping_a_replacement_batch_does_not_publish_the_previous_table(actual_app, evidence):
    async def run():
        entered = asyncio.Event()
        async def respond(payload):
            entered.set()
            await asyncio.Event().wait()

        async with actual_app(mode='pi', ordinary_policy='medchat-web-v1', respond=respond) as bundle:
            cookie = await cookie_for(bundle.app)
            owner = bundle.app.app.state.agent_session_store.resolve_and_touch(cookie)
            evidence.update(session_id=owner, read_focus={'positions': [2], 'endpoints': ['DILI']})
            pointer = bundle.app.agent_state_store.save_research_readback(owner, {'candidate_evidence': evidence})
            async with ActualSocket(bundle.app, cookie) as socket:
                await socket.ready()
                await socket.send({'type': 'restore_research_context', 'pointer': pointer})
                assert (await socket.receive())['available']
                await socket.send({'message': '把本批换成 CCC 和 CCCO，预测这批的 ADMET，查看 DILI。',
                                   'enable_tools': True, 'result_format': 'summary_details_v1'})
                accepted = await socket.receive()
                assert accepted['type'] == 'request_accepted'
                await asyncio.wait_for(entered.wait(), 5)
                await socket.send({'type': 'cancel', 'turn_id': accepted['turn_id']})
                stopped = (await receive_complete(socket))[-1]
                assert stopped['status'] == 'cancelled'
                assert 'research_context' not in stopped.get('metadata', {})
                sender, = bundle.app.decision_runtime.sockets
                assert 'candidate_evidence' not in sender.scientific_memory[-1]
                assert sender.waiting is None

    asyncio.run(run())
