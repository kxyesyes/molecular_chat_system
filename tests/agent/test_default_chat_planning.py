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
            if 'comparison_fields' in current:
                return tool('review_comparison_steps', {'rules_clause': question.split('，')[-1], 'order': 'min'})
            if 'rules_clause' in current:
                return tool('select_rule_subject', {'scope': 'comparison', 'quote': '较轻'})
            if 'subjects' in current:
                assert current['required_decision'] == 'review_rule_scope', 'The first lookup alone cannot answer this goal'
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
        async def decide(payload):
            current = json.loads(payload['messages'][-1]['content'])
            if 'comparison_fields' in current:
                name, arguments = 'review_comparison_steps', {'rules_clause': '再对两者分别做 Lipinski 规则检查。', 'order': 'all'}
            else:
                assert 'rules_clause' in current
                name, arguments = 'select_rule_subject', {'scope': 'all', 'quote': '两者'}
            return dict(version='1', action='tool', tool_name=name, arguments=arguments, purpose='理解检查范围')
        async with actual_app(ordinary_policy=None, respond=decide) as bundle:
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


@pytest.mark.parametrize(('question', 'rule_clause', 'object_text', 'scope', 'order', 'expected'), [
    ('Compare the molecular weights of CCN and CCO and apply Lipinski to the lighter one.',
     'apply Lipinski to the lighter one', 'the lighter one', 'comparison', 'min', ['CCN']),
    ('Could I please compare the molecular weights of CCN and CCO and apply Lipinski to the heavier one?',
     'apply Lipinski to the heavier one?', 'the heavier one', 'comparison', 'max', ['CCO']),
    ('Compare the molecular weights of CCN and CCO and apply Lipinski to both.',
     'apply Lipinski to both.', 'both', 'all', 'all', ['CCN', 'CCO']),
    ('Compare logP for CCN and CCO; run Lipinski on all candidates that share the highest logP.',
     'run Lipinski on all candidates that share the highest logP.', 'all candidates that share the highest logP',
     'all_matches', 'max_ties', ['CCO']),
    ('Compare logP for CCN and CCO; run Lipinski only on whoever has the higher logP.',
     'run Lipinski only on whoever has the higher logP.', 'whoever has the higher logP', 'comparison', 'max', ['CCO']),
])
def test_fresh_comparison_binds_later_rules_to_the_requested_subject(actual_app, question, rule_clause, object_text, scope, order, expected):
    table = ['CCN', 'CCO']
    async def scenario():
        async def decide(payload):
            args = json.loads(payload['messages'][-1]['content'])
            def tool(name, fields):
                return dict(version='1', action='tool', tool_name=name, arguments=fields, purpose='Interpret the request.')
            if 'candidate_words' in args:
                return tool('review_subject_words', {'prose':['I']})
            if 'comparison_fields' in args:
                return tool('review_comparison_steps', {'rules_clause':rule_clause, 'order':order})
            if 'rules_clause' in args:
                return tool('select_rule_subject', {'scope':scope, 'quote':object_text})
            if 'clauses' in args:
                field = 'logp' if 'logP' in question else 'molecular_weight'
                return tool('review_descriptor_display', {'extrema': [{'clause': 0, 'field': field, 'order': order.split('_')[0]}]})
            observations = args['observations']
            steps = [dict(tool_name='property_calculator', arguments={'smiles':table})]
            if observations:
                steps.append(dict(tool_name='drug_likeness_assessment', arguments={'smiles':expected}))
            if len(observations) < len(steps):
                return tool('plan_goal', {'steps':steps})
            return dict(version='1',action='finish',response_kind='scientific',text='Done.',
                        evidence_ids=[r['id'] for r in observations])
        async with actual_app(ordinary_policy=None, respond=decide) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                result = result_of(await ws.turn(dict(message=question)))
                assert result['status'] == 'completed', result['final_answer']
                store = bundle.app.agent_state_store
                if scope == 'all':
                    assert [(s['tool_name'], [r['smiles'] for r in s['data']]) for s in result['tool_result_sequence']] == [
                        ('property_calculator', table), ('drug_likeness_assessment', expected)]
                else:
                    receipts = store.get_run(result['trace_id'])['metadata']['goal_receipts']
                    assert [r['tool_name'] for r in receipts] == ['property_calculator','drug_likeness_assessment']
                    from src.agent.evidence.ledger import EvidenceLedger
                    for receipt, molecules in zip(receipts, [table, expected]):
                        assert receipt['provenance']['input_digest'] == EvidenceLedger.output_digest(
                            [receipt['tool_name'], receipt['tool_version'], {'query': '\n'.join(molecules)}])
                    assert all((s + '：Lipinski' in result['final_answer']) == (s in expected) for s in table)
    asyncio.run(scenario())


def test_disagreement_about_rule_scope_stops_before_scientific_execution(actual_app):
    async def scenario():
        clause = 'run Lipinski only on whoever has the higher logP'
        query = 'Compare logP for CCN and CCO; ' + clause
        async def decide(payload):
            request = json.loads(payload['messages'][-1]['content'])
            if 'comparison_fields' in request:
                name, arguments = 'review_comparison_steps', {'order': 'all', 'rules_clause': clause}
            else:
                assert 'rules_clause' in request
                name, arguments = 'select_rule_subject', {'scope': 'comparison', 'quote': 'whoever has the higher logP'}
            return dict(version='1', action='tool', tool_name=name, arguments=arguments, purpose='Review the scope.')
        async with actual_app(ordinary_policy=None, respond=decide) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                result = result_of(await ws.turn(dict(message=query)))
                assert result['status'] != 'completed'
                assert not bundle.app.agent_state_store.get_tool_executions(result['trace_id'])
    asyncio.run(scenario())


def test_comparison_without_rule_request_keeps_the_property_only_plan():
    from src.web.compound_descriptor_goal import comparison_rule_inputs
    from src.web.scientific_obligations import ScientificObligationCompiler
    query = 'Compare the molecular weights of CCN and CCO'
    plan = ScientificObligationCompiler().compile(query)
    assert plan.required_tools == ('property_calculator',)
    assert comparison_rule_inputs(query, None, plan) is None


def test_independent_rule_check_uses_only_the_confirmed_batch(actual_app):
    from src.agent.evidence.ledger import EvidenceLedger
    async def scenario():
        smiles = ['CCN', 'CCO']
        async def decide(payload):
            request = json.loads(payload['messages'][-1]['content'])
            def propose(name, args):
                return dict(version='1', action='tool', tool_name=name, arguments=args, purpose='核对整批')
            if request.get('required_decision') == 'review_rule_scope':
                return propose('plan_goal', {'dependency': None})
            if 'rules_clause' in request:
                return propose('select_rule_subject', {'scope': 'all', 'quote': '两个分子都'})
            observations = request['observations']
            if observations:
                return dict(version='1', action='finish', response_kind='scientific', text='完成',
                            evidence_ids=[obs['id'] for obs in observations])
            return propose('plan_goal', {'steps': [
                {'tool_name': 'drug_likeness_assessment', 'arguments': {'smiles': smiles}}]})
        async with actual_app(ordinary_policy=None, respond=decide) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                result = result_of(await ws.turn({'message': 'CCN 和 CCO，两个分子都做 Lipinski。'}))
                assert result['status'] == 'completed', result['final_answer']
                receipts = bundle.app.agent_state_store.get_run(result['trace_id'])['metadata']['goal_receipts']
                only, = receipts
                assert only['tool_name'] == 'drug_likeness_assessment'
                assert only['provenance']['input_digest'] == EvidenceLedger.output_digest(
                    [only['tool_name'], only['tool_version'], {'query': '\n'.join(smiles)}])
    asyncio.run(scenario())
