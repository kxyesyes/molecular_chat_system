"""A delivered choice belongs to its original socket and survives a rejected reply."""
import asyncio
import json

from tests.agent.test_web_decision_runtime import ActualSocket, actual_app, cookie_for, result_of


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
