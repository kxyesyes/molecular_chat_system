"""A delivered choice belongs to its original socket and survives a rejected reply."""
import asyncio
import json

import pytest

from tests.agent.test_web_decision_runtime import ActualSocket, actual_app, cookie_for, result_of


@pytest.mark.parametrize("text,selector,position", [
    ("那就请用排在中间那条", {"quote": "2"}, 0),
    ("我想挑第十二项", {"quote": "二"}, 0),
    ("就照 CCN 那一行来", {"quote": "C"}, 0),
    ("就照 CCN 那一行来", {"quote": "CCN"}, 3),
    ("那就用开头那一个", "first", 1),
    ("把最末一行拿来继续", "last", 3),
])
def test_semantic_selection_binds_the_original_literal_or_a_display_relation(text, selector, position):
    from src.web.pending_candidate import bind_reply
    proposal = dict(action="select", request_ref=text, selector=selector)
    result = bind_reply(proposal, text, ["CO", "C", "CCN"])
    assert result.position == position
    assert result.action == ("select" if position else "clarify")


@pytest.mark.parametrize('rows,expected', [(['CCO', 'CCN', 'CO'], 'CCN'), (['CCO', 'CCN', 'CO', 'C'], None)])
def test_spoken_middle_choice_binds_only_a_unique_displayed_row(actual_app, rows, expected):
    reply = '那就请用排在中间那条'
    async def scenario():
        def step(tool, values):
            return dict(version='1', action='tool', tool_name='plan_goal', purpose='核对输入',
                        arguments={'steps': [dict(tool_name=tool, arguments={'smiles': values})]})

        async def respond(payload):
            msg = json.loads(payload['messages'][-1]['content'])
            if 'pending_candidate_reply' in msg:
                assert msg['pending_candidate_reply'] == reply and msg['choices'] == rows
                return dict(version='1', action='finish', response_kind='chat', evidence_ids=[],
                            text=json.dumps(dict(action='select', selector='middle', request_ref=reply)))
            if 'subjects' in msg:
                return dict(version='1', action='tool', tool_name='plan_goal', arguments={}, purpose='分步检查')
            if choice := msg.get('candidate_selection'):
                assert choice['position'] == 2 and choice['smiles'] == 'CCN'
                checks = [r for r in msg['observations'] if r['tool_name'] == 'drug_likeness_assessment']
                if checks:
                    return dict(version='1', action='finish', response_kind='scientific',
                                text='完成', evidence_ids=[checks[0]['id']])
                return step('drug_likeness_assessment', ['CCN'])
            if msg.get('observations'):
                return dict(version='1', action='clarify', question='选择哪一项？', missing_fields=['candidate'])
            return step('property_calculator', rows)

        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                start = {'message': '、'.join(rows) + '，哪种块头更大？接着让我选一个再检查。'}
                if expected is None:
                    start.update(type='goal_start', enable_tools=True)
                first = await ws.turn(start)
                assert result_of(first)['status'] == 'waiting_for_input'
                frames = await ws.turn({'message': reply})
                calls = [f['tool'] for f in frames if f.get('phase') == 'running']
                assert result_of(frames)['status'] == ('completed' if expected else 'waiting_for_input')
                assert calls == (['drug_likeness_assessment'] if expected else [])
                if not expected:
                    assert '第 2' in result_of(frames)['final_answer'] and '第 3' in result_of(frames)['final_answer']
                    assert result_of(await ws.turn({'message': '第二个'}))['status'] == 'completed'
    asyncio.run(scenario())


def test_retry_invalid_chat_choice_does_not_drop_the_connection_or_batch(actual_app):
    async def scenario():
        def plan(steps):
            return dict(version='1', action='tool', tool_name='plan_goal', arguments={'steps': steps}, purpose='核对结构')

        async def respond(payload):
            msg = json.loads(payload['messages'][-1]['content'])
            if 'subjects' in msg:
                return dict(version='1', action='tool', tool_name='plan_goal', arguments={}, purpose='分步检查')
            if choice := msg.get('candidate_selection'):
                assert choice['smiles'] == 'CCO'
                checks = [r for r in msg['observations'] if r['tool_name'] == 'drug_likeness_assessment']
                if checks:
                    return dict(version='1', action='finish', response_kind='scientific',
                                text='完成', evidence_ids=[checks[0]['id']])
                return plan([dict(tool_name='drug_likeness_assessment', arguments={'smiles': ['CCO']})])
            if msg['observations']:
                return dict(version='1', action='clarify', question='选择哪一项？', missing_fields=['candidate'])
            return plan([dict(tool_name='property_calculator', arguments={'smiles': ['CCCO', 'CCO']})])

        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                start = await ws.turn({'message': 'CCCO、CCO，哪种块头更大？接着让我选一个再检查。'})
                assert result_of(start)['status'] == 'waiting_for_input', result_of(start)['final_answer']
                await ws.send({'message': '第二个', 'unknown_option': 'invalid'})
                assert (await ws.receive())['code'] == 'invalid_frame'
                reply = await ws.turn({'message': '第二个'})
                assert result_of(reply)['status'] == 'completed'
                assert [f['tool'] for f in reply if f.get('phase') == 'running'] == ['drug_likeness_assessment']

    asyncio.run(scenario())
