"""A plain homepage message may require a second check chosen from the first result."""
import asyncio
import json
import pytest

from tests.agent.test_web_decision_runtime import ActualSocket, actual_app, cookie_for, result_of


@pytest.mark.parametrize('revoke_during_review', [False, True])
def test_colloquial_measurement_can_use_only_the_confirmed_selected_card(actual_app, revoke_during_review):
    from tests.agent.test_web_decision_runtime_references import historical_source, pointer, reference_post

    offered = []
    store = None
    async def decide(payload):
        content = payload['messages'][-1]['content']
        try:
            current = json.loads(content)
        except ValueError:
            current = {}
        if isinstance(current, dict) and current.get('subjects'):
            offered.append(current['subjects'])
            if revoke_during_review:
                store.update_run_status('trace', 'failed')
            return dict(version='1', action='tool', tool_name='property_calculator',
                        arguments={'subject_ids': ['smiles:1'], 'metrics': ['mw']}, purpose='measure the selected structure')
        return dict(version='1', action='finish', response_kind='chat', text='请说明要测量的结构。', evidence_ids=[])

    async def scenario():
        nonlocal store
        async with actual_app(ordinary_policy=None, respond=decide) as bundle:
            store = bundle.app.agent_state_store
            cookie = await cookie_for(bundle.app)
            async with ActualSocket(bundle.app, cookie) as ws:
                await ws.ready()
                _, event = historical_source(bundle)
                assert (await reference_post(bundle.app, cookie, 'confirm', event['reference'])).status_code == 200
                question = dict(message='卡片上这一个，天平的读数折成 Da 会是多少？',
                                reference=pointer(event), selection={'ordinal': 2})
                frames = await ws.turn(question)
                assert offered == [{'smiles:1': 'CCN'}]
                result = result_of(frames)
                if revoke_during_review:
                    assert result['status'] == 'rejected' and not result['tool_result_sequence']
                    return
                assert '45.08' in result['final_answer']
                assert 'logP' not in result['final_answer'] and 'TPSA' not in result['final_answer']
                assert [r['tool_name'] for r in result['tool_result_sequence']] == ['property_calculator']
                run = store.get_run(result['trace_id'])
                assert run['query'] == question['message']
    asyncio.run(scenario())


def test_conditional_card_uses_confirmed_row_and_rejects_revoked_view(actual_app):
    from tests.agent.test_web_decision_runtime_references import historical_source, pointer, reference_post

    async def scenario():
        async def decide(payload):
            request = json.loads(payload['messages'][-1]['content'])
            if 'filter_message' in request:
                intent = 'confirm' if request['filter_message'] == '那就查' else 'defer'
                return dict(version='1', action='tool', tool_name='filter_intent', purpose='识别对上轮预览的操作',
                            arguments={'intent': intent})
            if set(request) == {'query'}:
                return dict(version='1', action='tool', tool_name='read_direction', purpose='只修改阈值',
                            arguments={'operator': 'inherit', 'quote': '改成 40 Da'})
            if request['plan_revision'] != request['revision']:
                assert request['referenced_smiles'] == ['CCN']
                preview = '会选中谁' in request['goal']
                execute = request['goal'] == '那就查'
                steps = [dict(tool_name='property_calculator', arguments=dict(smiles=['CCN']))]
                if execute:
                    steps.append(dict(tool_name='drug_likeness_assessment', arguments=dict(smiles=['CCN'])))
                return dict(version='1', action='tool', tool_name='plan_goal', purpose='筛选已选候选',
                            arguments=dict(steps=steps, condition=dict(metric='molecular_weight', operator='>',
                                           threshold=40 if preview or execute else 500, unit='Da',
                                           action='select' if preview else 'drug_likeness_assessment')))
            return dict(version='1', action='finish', response_kind='scientific', text='完成',
                        evidence_ids=[r['id'] for r in request['observations']])
        async with actual_app(ordinary_policy=None, respond=decide) as bundle:
            cookie = await cookie_for(bundle.app)
            async with ActualSocket(bundle.app, cookie) as ws:
                await ws.ready()
                _, event = historical_source(bundle)
                assert (await reference_post(bundle.app, cookie, 'confirm', event['reference'])).status_code == 200
                query = dict(message='计算所选分子的分子量，超过 500 Da 才做 Lipinski。',
                             reference=pointer(event), selection={'ordinal': 2})
                frames = await ws.turn(query)
                result = result_of(frames)
                assert result['status'] == 'completed' and '跳过' in result['final_answer'], result
                assert 'CCN' in result['final_answer'] and 'CCO' not in result['final_answer']
                assert [f['tool'] for f in frames if f.get('phase') == 'running'] == ['property_calculator']
                for text, tools in [('如果改成 40 Da，会选中谁？', []), ('那就查', ['drug_likeness_assessment'])]:
                    reply = await ws.turn(dict(query, message=text))
                    result = result_of(reply)
                    assert result['status'] == 'completed' and 'CCN' in result['final_answer'], result
                    assert [f['tool'] for f in reply if f.get('phase') == 'running'] == tools
                bundle.app.agent_state_store.update_run_status('trace', 'failed')
                frames = await ws.turn(query)
                assert result_of(frames)['status'] == 'rejected'
                assert not any(f.get('phase') == 'running' for f in frames)
    asyncio.run(scenario())


@pytest.mark.parametrize('confirmation', ['大于 40 Da 就查 Lipinski。', '就给这些做吧'])
def test_chat_threshold_reuses_rdkit_and_preserves_preview_vs_execution(actual_app, confirmation):
    async def scenario():
        async def decide(payload):
            request = json.loads(payload['messages'][-1]['content'])
            if 'filter_message' in request:
                intent = {'如果改成 40 Da，会选中谁？': 'defer', '先看看哪些符合，暂时别查': 'preview',
                          '就给这些做吧': 'confirm'}.get(request['filter_message'], 'other')
                return dict(version='1', action='tool', tool_name='filter_intent', purpose='识别本轮操作',
                            arguments={'intent': intent})
            if set(request) == {'query'}:
                return dict(version='1', action='tool', tool_name='read_direction', purpose='只修改阈值',
                            arguments={'operator': 'inherit', 'quote': '改成 40 Da'})
            text = request['goal']
            preview = '选中谁' in text
            limit = 500 if '500' in text else 40
            steps = [dict(tool_name='property_calculator', arguments=dict(smiles=['CCO']))]
            records = request['observations']
            if limit == 40 and not preview and records:
                steps.append(dict(tool_name='drug_likeness_assessment', arguments=dict(smiles=['CCO'])))
            if request['plan_revision'] != request['revision'] or len(records) < len(steps):
                condition = dict(metric='molecular_weight', operator='>', threshold=limit, unit='Da',
                    smiles=['CCO'], action='select' if preview else 'drug_likeness_assessment')
                return dict(version='1', action='tool', tool_name='plan_goal', purpose='根据性质筛选',
                            arguments=dict(steps=steps, condition=condition))
            return dict(version='1', action='finish', response_kind='scientific', text='完成',
                        evidence_ids=[r['id'] for r in records if r['tool_name'] in {s['tool_name'] for s in steps}])

        async with actual_app(ordinary_policy=None, respond=decide) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                for message, calls, reused, word in [
                    ('计算 CCO 的分子量；如果大于 500 Da，才检查 Lipinski 规则。', ['property_calculator'], [], '跳过'),
                    ('如果改成 40 Da，会选中谁？', [], ['property_calculator'], 'CCO'),
                    ('先看看哪些符合，暂时别查', [], ['property_calculator'], '仅预览'),
                    (confirmation, ['drug_likeness_assessment'], ['property_calculator'], 'Lipinski'),
                ]:
                    frames = await ws.turn(dict(type='chat', message=message))
                    result = result_of(frames)
                    assert result['status'] == 'completed' and word in result['final_answer'], result
                    assert [f['tool'] for f in frames if f.get('phase') == 'running'] == calls
                    assert [f['tool'] for f in frames if f.get('phase') == 'reused'] == reused
                    receipt = bundle.app.agent_state_store.get_run(result['trace_id'])['metadata']['goal_receipts']
                    assert [r['tool_name'] for r in receipt] == calls
    asyncio.run(scenario())


def test_goal_receives_only_the_single_row_bound_by_chat():
    from src.web.goal_planning import GoalState, _GoalRun
    state = GoalState('对选中的那个先看性质，再看规则。', referenced_smiles=('CCO',))
    run = _GoalRun(state, None, 'json', None, None, None, 16000, 6, 4, None, 0)
    assert run.binding_inputs == (state.goal, 'CCO')
    assert state.user_texts == (state.goal,)


@pytest.mark.parametrize('question', [
    'CCCO、CCO，先弄清谁更重，再只看较轻那个能不能通过类药规则。',
    '比较 CCCO、CCO，只对较轻的那个看类药性。',
    '先比较 CCCO 和 CCO 的分子量，再对较轻的那个进行 Lipinski 规则检查。',
    '先比较 CCCO 和 CCO 的分子量，较轻的那个做 Lipinski 规则检查。',
])
def test_default_chat_runs_only_the_conditional_readonly_steps(actual_app, question):
    async def scenario():
        async def decide(payload):
            current = json.loads(payload['messages'][-1]['content'])
            def tool(name, arguments):
                return dict(version='1', action='tool', tool_name=name, arguments=arguments, purpose='分析此问题')
            if 'subjects' in current:
                assert current['required_decision'] == 'rank_then_check', 'The first lookup alone cannot answer this goal'
                return tool('plan_goal', {'dependency': {
                    'field': 'molecular_weight', 'order': 'min', 'subject_ids': ['smiles:1', 'smiles:2']}})
            assert 'observations' in current
            facts = current['observations']
            steps = [dict(tool_name='property_calculator', arguments=dict(smiles=['CCCO', 'CCO']))]
            if facts:
                lighter = min(facts[0]['facts'], key=lambda row: row['molecular_weight'])
                steps.append(dict(tool_name='drug_likeness_assessment', arguments=dict(smiles=[lighter['smiles']])))
            if len(facts) < len(steps):
                return tool('plan_goal', dict(steps=steps))
            return dict(version='1', action='finish', response_kind='scientific', text='完成',
                        evidence_ids=[item['id'] for item in facts])

        async with actual_app(ordinary_policy=None, respond=decide) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                frames = await ws.turn(dict(type='chat', message=question))
                result = result_of(frames)
                assert result['status'] == 'completed', result['final_answer']
                assert [f['tool'] for f in frames if f.get('phase') == 'running'] == [
                    'property_calculator', 'drug_likeness_assessment']
                assert any(f.get('phase') == 'planning' and f.get('from_chat') is True for f in frames)
                text = result['final_answer']
                assert 'CCCO' in text and 'CCO：Lipinski' in text and 'CCCO：Lipinski' not in text
                run = bundle.app.agent_state_store.get_run(result['trace_id'])
                assert run['status'] == 'completed' and len(run['metadata']['goal_receipts']) == 2

    asyncio.run(scenario())


def test_conditional_chat_requires_a_bound_observation_before_planning(actual_app):
    async def scenario():
        async def decide(payload):
            return dict(version='1', action='tool', tool_name='plan_goal', arguments={}, purpose='按条件决定')
        async with actual_app(ordinary_policy=None, respond=decide) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                frames = await ws.turn(dict(message='比较 CCCO、CCO，只对较轻的那个看类药性。'))
                assert len(bundle.calls) == 1 and not any(f.get('from_chat') for f in frames)
                result = result_of(frames)
                assert result['status'] != 'completed' and not bundle.app.agent_state_store.get_tool_executions(result['trace_id'])
    asyncio.run(scenario())


def test_comparing_weight_then_checking_both_runs_rules_on_both_in_order(actual_app):
    async def scenario():
        async with actual_app(ordinary_policy=None) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                result = result_of(await ws.turn(dict(
                    message='先比较 CCO 和 CCCO 的分子量，再对两者分别做 Lipinski 规则检查。')))
                assert result['status'] == 'completed', result['final_answer']
                assert [(step['tool_name'], [row['smiles'] for row in step['data']])
                        for step in result['tool_result_sequence']] == [
                    ('property_calculator', ['CCO', 'CCCO']),
                    ('drug_likeness_assessment', ['CCO', 'CCCO']),
                ]
    asyncio.run(scenario())
