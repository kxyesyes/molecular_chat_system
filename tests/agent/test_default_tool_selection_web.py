"""Default homepage chat, real domain adapters, with an injected model transport."""
import asyncio
import json
import pytest

from tests.agent.test_web_decision_runtime import ActualSocket, actual_app, chat_decision, cookie_for, result_of


def test_qualitative_chat_gets_only_the_current_validated_graph_without_scientific_calls(actual_app):
    async def scenario():
        systems = []
        async def respond(payload):
            if 'offered_count' in payload['messages'][-1]['content']:
                return chat_decision('other')  # The user counted reasons, not executions.
            systems.extend(m['content'] for m in payload['messages'] if 'Immutable result requirements' in m['content'])
            return chat_decision('该结构规模小，键的连接顺序也容易从文字看出。')
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                for query, graph in [('给两个理由说明 CCO 为什么常用作示例。', ('CCO', {'C':2,'O':1}, {'SINGLE':2})),
                                     ('请谈谈 C=C 为什么适合做小例子。', ('C=C', {'C':2}, {'DOUBLE':1})),
                                     ('给两个理由说明为什么需要例子。', None)]:
                    systems.clear()
                    result = result_of(await socket.turn({'message':query}))
                    assert result['status'] == 'completed', result['final_answer']
                    assert not bundle.app.agent_state_store.get_tool_executions(result['trace_id'])
                    assert systems
                    if graph:
                        literal, atoms, bonds = graph
                        encoded = systems[-1].split('Immutable result requirements (not a tool sequence): ', 1)[1]
                        metadata = json.JSONDecoder().raw_decode(encoded)[0]['request']['metadata']
                        assert metadata['input_structures'] == [
                            dict(smiles=literal, graph_atoms=atoms, graph_bonds=bonds)]
                    else:
                        assert 'input_structures' not in systems[-1]
    asyncio.run(scenario())


@pytest.mark.parametrize('question,retained', [
    ('你想比较分子量还是亲脂性？', True),
    ('CCO 的分子量是 99999 Da，请确认？', False),
])
def test_selection_clarification_shows_only_the_checked_question(actual_app, question, retained):
    async def run():
        async def respond(payload):
            return dict(version='1', action='clarify', question=question, missing_fields=['comparison_metric'])
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                result = result_of(await socket.turn({'message': 'CCO、CCN 这两种哪个更有意思？',
                                                      'result_format': 'summary_details_v1'}))
            assert result['metadata']['stop_reason'] == 'request_clarification_required'
            assert (question in result['display_answer']) is retained
            assert not bundle.app.agent_state_store.get_tool_executions(result['trace_id'])
    asyncio.run(run())


@pytest.mark.parametrize(('followup', 'expected_smiles'), [
    ('上面第二个和 OCCO 比起来，谁更重？差多少？', ['CCO', 'OCCO']),
    ('第99项和第一项每摩尔相差多少？', []),
    ('第三项与第二项每摩尔相差多少？', []),
    ('它与第一项每摩尔相差多少？', []),
])
def test_cached_comparison_cannot_substitute_different_rows(actual_app, followup, expected_smiles):
    async def run():
        async def respond(payload):
            prompt = json.loads(payload['messages'][-1]['content'])
            if 'descriptor_table' in prompt:
                return dict(version='1', action='tool', tool_name='compare_recorded_values', purpose='读取已有差值',
                            arguments={'field': 'molecular_weight', 'rows': [1, 2], 'unit': 'g/mol'})
            return dict(version='1', action='tool', tool_name='property_calculator', purpose='比较指定分子',
                        arguments={'subject_ids': list(prompt['subjects'])})
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                first = result_of(await socket.turn({'message': 'CCCO、CCO、CCN，这三种里面哪个的块头最小？'}))
                assert first['status'] == 'completed', first['final_answer']
                result = result_of(await socket.turn({'message': followup}))
                if expected_smiles:
                    assert result['status'] == 'completed', result['final_answer']
                    observations = result['tool_result_sequence']
                    assert len(observations) == 1, result['final_answer']
                    assert [row['smiles'] for row in observations[0]['data']] == expected_smiles
                else:
                    assert result['status'] == 'rejected', result['final_answer']
                    assert not bundle.app.agent_state_store.get_tool_executions(result['trace_id'])
                assert '14.03' not in result['final_answer']
    asyncio.run(run())


@pytest.mark.parametrize('abstain_first', [False, True])
def test_homepage_separates_reading_a_previous_value_from_an_independent_run(actual_app, abstain_first):
    async def run():
        inspect = '你提过可以重新计算。我这次只想看现有表里第二项的 logP。'
        repeat = '请用同一个结构和参数独立跑一遍以复核第二项的 logP。'
        out_of_range = repeat.replace('第二项', '第九项')
        offers = []
        attempted = set()
        async def respond(payload):
            request = json.loads(payload['messages'][-1]['content'])
            offers.append((sorted(request), sorted(request.get('catalog', {})), request.get('subjects')))
            if 'catalog' in request and 'question' in request:
                question = request['question']
                if abstain_first and question not in attempted:
                    attempted.add(question)
                    return chat_decision('{}')
                if question in (repeat, out_of_range):
                    name, args = 'request_new_work', {'request_ref': request['question']}
                else:
                    name, args = 'read_displayed_result', dict(source='descriptors', operation='values',
                                                               positions=[2], field='logp', remaining='')
                return dict(version='1', action='tool', tool_name=name, arguments=args, purpose='解析本轮请求')
            if 'available_tables' in request:
                assert request['descriptor_row_count'] == 2
                intent = 'new_work' if request['question'] in (repeat, out_of_range) else 'read_existing'
                review = {'intent': intent}
                if intent == 'new_work' and 'previous_descriptor_row_count' in request:
                    review['batch'] = 'current'
                return chat_decision(json.dumps(review))
            return dict(version='1', action='tool', tool_name='property_calculator', purpose='计算指定分子的性质',
                        arguments={'subject_ids': list(request['subjects'])})
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                initial = result_of(await socket.turn({'message': 'CCO 和 CCN，谁更重？'}))
                assert initial['status'] == 'completed', initial['final_answer']
                original, = initial['tool_result_sequence']
                assert [r['smiles'] for r in original['data']] == ['CCO', 'CCN']
                shown = result_of(await socket.turn({'message': inspect}))
                assert shown['status'] == 'completed' and 'CCN' in shown['final_answer'], shown['final_answer']
                assert not bundle.app.agent_state_store.get_tool_executions(shown['trace_id'])
                offers.clear()
                fresh = result_of(await socket.turn({'message': repeat}))
                assert fresh['status'] == 'completed', (fresh['final_answer'], offers)
                assert [subjects for _, _, subjects in offers if subjects] == [{'smiles:1': 'CCN'}]
                receipt, = fresh['tool_result_sequence']
                assert receipt['tool_name'] == 'property_calculator'
                assert [row['smiles'] for row in receipt['data']] == ['CCN']
                assert len(bundle.app.agent_state_store.get_tool_executions(fresh['trace_id'])) == 1
                unavailable = result_of(await socket.turn({'message': out_of_range}))
                assert unavailable['status'] in ('partial', 'rejected'), unavailable['final_answer']
                assert not bundle.app.agent_state_store.get_tool_executions(unavailable['trace_id'])
    asyncio.run(run())


@pytest.mark.parametrize(('field', 'label'), [('logp', 'logP'), ('tpsa', 'TPSA')])
def test_homepage_repeats_only_the_focused_calculation_and_honors_clarification(actual_app, field, label):
    request = '沿用刚才那个结构和项目，另跑一份数值供我交叉核对。'
    offers = []
    async def respond(payload):
        message = json.loads(payload['messages'][-1]['content'])
        if 'catalog' in message and 'question' in message:
            question = message['question']
            if question == request:
                return dict(version='1', action='tool', tool_name='request_new_work', purpose='复核当前计算',
                            arguments={'request_ref': question})
            if question == '重新算一次':
                return chat_decision('{"route":"clarify"}')
            return dict(version='1', action='tool', tool_name='read_displayed_result', purpose='读第二行',
                        arguments=dict(source='descriptors', operation='values', positions=[2], field=field, remaining=''))
        if 'available_tables' in message:
            offers.append(message)
            return chat_decision('{"intent":"new_work","reuse":"focused_properties","batch":"current"}'
                                 if 'previous_descriptor_row_count' in message else '{"intent":"new_work","reuse":"focused_properties"}')
        return dict(version='1', action='tool', tool_name='property_calculator', purpose='计算分子性质',
                    arguments={'subject_ids': list(message['subjects'])})

    async def run():
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                first = result_of(await socket.turn({'message': 'CCO 和 CCN，谁更重？'}))
                assert first['status'] == 'completed', first['final_answer']
                focus = result_of(await socket.turn({'message': f'从现有结果抄下第二项的 {label}。'}))
                assert focus['status'] == 'completed' and 'CCN' in focus['final_answer']
                assert not bundle.app.agent_state_store.get_tool_executions(focus['trace_id'])
                fresh = result_of(await socket.turn({'message': request}))
                assert fresh['status'] == 'completed', (fresh['final_answer'], offers)
                receipt, = fresh['tool_result_sequence']
                assert receipt['tool_name'] == 'property_calculator' and [r['smiles'] for r in receipt['data']] == ['CCN']
                assert fresh['metadata']['metrics'] == [field], fresh['metadata']
                assert len(bundle.app.agent_state_store.get_tool_executions(fresh['trace_id'])) == 1
                assert [offer['focused_property_fields'] for offer in offers] == [[field]]
                unclear = result_of(await socket.turn({'message': '重新算一次'}))
                assert unclear['status'] == 'partial' and not bundle.app.agent_state_store.get_tool_executions(unclear['trace_id'])
    asyncio.run(run())


def test_ordinary_chat_ordinal_without_any_displayed_table(actual_app):
    async def run():
        async with actual_app(ordinary_policy=None) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                result = result_of(await socket.turn({'message': '给刚入职的同事写第一项日常工作建议。'}))
                assert result['status'] == 'completed', result['final_answer']
                assert not bundle.app.agent_state_store.get_tool_executions(result['trace_id'])
    asyncio.run(run())


def test_new_list_has_its_own_numbering(actual_app):
    async def run():
        async def respond(payload):
            prompt = json.loads(payload['messages'][-1]['content'])
            if 'descriptor_table' in prompt:
                return dict(version='1', action='tool', tool_name='compare_recorded_values', purpose='比较表内质量',
                            arguments={'field': 'molecular_weight', 'rows': [2, 1], 'unit': 'g/mol'})
            return dict(version='1', action='tool', tool_name='property_calculator', purpose='比较当前清单',
                        arguments={'subject_ids': list(prompt['subjects'])})
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                old = result_of(await socket.turn({'message': 'CO、C，谁更重？'}))
                assert old['status'] == 'completed', old['final_answer']
                new = result_of(await socket.turn({'message': '这次看 CCCC、CCN，第二个比另一个每摩尔差多少？'}))
                assert new['status'] == 'completed', new['final_answer']
                observation, = new['tool_result_sequence']
                assert [r['smiles'] for r in observation['data']] == ['CCCC', 'CCN']
    asyncio.run(run())


@pytest.mark.parametrize('fresh_question', [
    '请改为比较 CO 和 CCC 的分子量。',
    '这一轮给 CO 和 CCC 各称一下，按每摩尔的质量列出来。',
])
def test_new_descriptor_batch_recovers_from_a_model_reading_the_old_rows(actual_app, fresh_question):
    async def run():
        offers = []
        async def respond(payload):
            prompt = json.loads(payload['messages'][-1]['content'])
            if 'catalog' in prompt and 'question' in prompt:
                offers.append(prompt)
                reply = dict(source='descriptors', operation='difference', positions=[1, 2],
                             field='molecular_weight', remaining='')
                if prompt['question'].startswith('读表看看'):
                    reply = {'route': 'new_work'}
                return chat_decision(json.dumps(reply, ensure_ascii=False))
            if 'published_smiles' in prompt:
                offers.append(prompt)
                choice = 'evaluate_inputs' if prompt['question'] == fresh_question else 'table_only'
                return chat_decision(json.dumps({'intent':choice}))
            return dict(version='1', action='tool', tool_name='property_calculator', purpose='比较指定结构',
                        arguments={'subject_ids': list(prompt['subjects'])})
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                first = result_of(await socket.turn({'message':'CCO 和 CCN，谁更重？'}))
                assert first['status'] == 'completed'
                fresh = result_of(await socket.turn({'message':fresh_question}))
                assert fresh['status'] == 'completed', fresh['final_answer']
                call, = fresh['tool_result_sequence']
                assert [row['smiles'] for row in call['data']] == ['CO', 'CCC']
                assert len(offers) == 2 and offers[1] == {'question':fresh_question,
                    'requested_smiles':['CO','CCC'], 'published_smiles':['CCO','CCN']}
                miss = result_of(await socket.turn({'message':'只用已有记录比较 CCO 和 CCN 的分子量，不要计算。'}))
                assert miss['status'] == 'partial' and not bundle.app.agent_state_store.get_tool_executions(miss['trace_id'])
                membership = result_of(await socket.turn({'message':'读表看看其中有无 CCO 和 CCN？'}))
                assert membership['status'] == 'partial' and not bundle.app.agent_state_store.get_tool_executions(membership['trace_id'])
                assert 'CCO、CCN' in membership['final_answer'] and offers[-1]['published_smiles'] == ['CO', 'CCC']
    asyncio.run(run())


def test_default_chat_selects_only_the_missing_real_check_and_keeps_the_batch(actual_app):
    async def run():
        proposals = []

        async def respond(payload):
            content = json.dumps(payload["messages"][-1], ensure_ascii=False)
            if "descriptor_table" in content and "轻多少" in content:
                return dict(version="1", action="tool", tool_name="compare_recorded_values",
                            arguments={"field": "molecular_weight", "rows": [2, 1], "unit": "Da"},
                            purpose="读取现有的质量差值")
            if "smiles:1" not in content:
                return chat_decision("这轮只聊天。")
            rule = "规则" in content
            name = "drug_likeness_assessment" if rule else "property_calculator"
            proposals.append(name)
            ids = ["smiles:1"] if rule else ["smiles:1", "smiles:2", "smiles:3"]
            return dict(version="1", action="tool", tool_name=name,
                        arguments={"subject_ids": ids}, purpose="回答当前问题")

        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            store = bundle.app.agent_state_store
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                async def ask(message, **options):
                    result = result_of(await socket.turn({"type": "chat", "message": message, **options}))
                    return result, [r["tool_name"] for r in store.get_tool_executions(result["trace_id"])]

                query = "CCO、CCN、CO，这三种里面哪个的块头最小？"
                result, calls = await ask(query, enable_tools=False)
                assert not calls and not proposals
                result, calls = await ask(query)
                assert result["status"] == "completed" and calls == ["property_calculator"], result["final_answer"]
                assert proposals == ["property_calculator"]
                assert all(smiles in result["final_answer"] for smiles in ("CCO", "CCN", "CO"))
                result, calls = await ask("只对上面第二个看看，它违反了几条 Lipinski 规则？")
                assert calls == ["drug_likeness_assessment"], result["final_answer"]
                rows = result["tool_result_sequence"][0]["data"]
                assert [r["smiles"] for r in rows] == ["CCN"]
                assert proposals == ["property_calculator", "drug_likeness_assessment"]
                result, calls = await ask("它比最重的轻多少？")
                assert not calls and "0.99 Da" in result["final_answer"], result["final_answer"]
                assert proposals == ["property_calculator", "drug_likeness_assessment"]
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as other:
                await other.ready()
                result = result_of(await other.turn({"message": "它比最重的轻多少？"}))
                assert "0.99" not in result["final_answer"] and not store.get_tool_executions(result["trace_id"])
                assert proposals == ["property_calculator", "drug_likeness_assessment"]

    asyncio.run(run())


def test_ranked_followup_uses_the_current_ordinary_property_table_in_chat_and_goal_mode(actual_app):
    from src.agent.evidence import EvidenceLedger

    async def run():
        followup = '只给较轻的那个查 Lipinski 规则。'
        indirect = '上次称重读数靠下的那一份，拿去做 Lipinski。'
        qualified = '沿用上张性质表，称重读数靠下的那一份拿去做 Lipinski。'
        rule_clause = '只给它查 Lipinski 规则。'
        compound = '表里哪个最轻？' + rule_clause
        every = '两个都分别检查 Lipinski 规则。'
        all_question = '表里哪个最轻？' + every
        async def respond(payload):
            if any('Classify the entire unchanged current request' in m['content']
                   for m in payload['messages'] if m['role'] == 'system'):
                from tests.agent.ordinary_chat_fixtures import intent_http_response
                return intent_http_response('scientific_execution')
            prompt = json.loads(payload['messages'][-1]['content'])
            if prompt.get('question') == qualified and 'action_clause' in prompt:
                assert prompt['last_reply_has_active_table']
                return dict(version='1', action='tool', tool_name='bind_table_action', purpose='核对刚展示的表',
                            arguments=dict(intent='apply_rules', table='active', table_ref='沿用上张性质表',
                                           action='称重读数靠下的那一份拿去做 Lipinski。'))
            if prompt.get('question') in (followup, indirect, qualified):
                if 'rules_clause' in prompt:
                    quote = '较轻的那个' if prompt['question'] == followup else '称重读数靠下的那一份'
                    return dict(version='1', action='tool', tool_name='select_rule_subject', purpose='核对对象',
                                arguments={'scope': 'comparison', 'quote': quote})
                if 'clauses' in prompt:
                    return dict(version='1', action='tool', tool_name='review_descriptor_display', purpose='核对方向',
                                arguments={'extrema': [{'field': 'molecular_weight', 'order': 'min', 'clause': 0}]})
            if prompt.get('question') in (compound, all_question):
                tail = rule_clause if prompt['question'] == compound else every
                if prompt.get('rules_clause') == tail:
                    return dict(version='1', action='tool', tool_name='select_rule_subject', purpose='解释指代',
                                arguments=({'scope': 'comparison', 'quote': '它'} if tail == rule_clause else
                                           {'scope': 'all', 'quote': '两个都'}))
                if 'descriptors' in prompt.get('catalog', {}):
                    return dict(version='1', action='tool', tool_name='read_displayed_result', purpose='比较原表',
                                arguments=dict(source='descriptors', operation='lowest', field='molecular_weight',
                                               positions=[], remaining=tail))
            if 'subjects' in prompt:
                ids = list(prompt['subjects'])
                if prompt['query'] == followup:
                    return dict(version='1', action='tool', tool_name='plan_goal', purpose='按质量选择分子',
                                arguments={'dependency': dict(field='molecular_weight', order='min', subject_ids=ids)})
                return dict(version='1', action='tool', tool_name='property_calculator', purpose='比较质量',
                            arguments={'subject_ids': ids})
            observations = prompt.get('observations', [])
            if prompt.get('referenced_smiles') and not prompt.get('rule_dependency') and every in str(prompt.get('goal', '')):
                rules = [r for r in observations if r['tool_name'] == 'drug_likeness_assessment']
                if rules:
                    return dict(version='1', action='finish', response_kind='scientific', text='完成',
                                evidence_ids=[r['id'] for r in rules])
                return dict(version='1', action='tool', tool_name='plan_goal', purpose='检查所有指定行',
                            arguments={'steps': [dict(tool_name='drug_likeness_assessment',
                                arguments={'smiles': prompt['referenced_smiles']})]})
            if not observations:
                return dict(version='1', action='clarify', question='请提供要比较的分子。', missing_fields=['smiles'])
            properties = next(r for r in observations if r['tool_name'] == 'property_calculator')
            if any(row['tool_name'] == 'drug_likeness_assessment' for row in observations):
                return dict(version='1', action='finish', response_kind='scientific', text='完成',
                            evidence_ids=[row['id'] for row in observations])
            rows = properties['facts']
            winner = min(rows, key=lambda r: r['raw_properties']['molecular_weight'])['smiles']
            args = {'steps': [
                dict(tool_name='property_calculator', arguments={'smiles': [r['smiles'] for r in rows]}),
                dict(tool_name='drug_likeness_assessment', arguments={'smiles': [winner]}),
            ]}
            if 'review_rule_subjects' in prompt:
                args['dependency'] = dict(field='molecular_weight', order='min',
                                          subject_ids=list(prompt['review_rule_subjects']))
            return dict(version='1', action='tool', tool_name='plan_goal', purpose='只检查较轻分子', arguments=args)

        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            store = bundle.app.agent_state_store
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                for mode, batch, winner, question in [('chat', ['CCO', 'CCN'], 'CCN', compound),
                        ('chat', ['CN', 'CCCl'], 'CN', followup), ('goal_start', ['CO', 'CCC'], 'CO', followup),
                        ('chat', ['CCCl', 'CO'], 'CO', indirect), ('chat', ['CCCCl', 'CCCN'], 'CCCN', qualified)]:
                    first = result_of(await socket.turn({'type': 'chat', 'enable_tools': True,
                        'message': f'比较 {batch[0]} 和 {batch[1]} 的分子量。'}))
                    assert first['status'] == 'completed', first['final_answer']
                    assert [r['tool_name'] for r in store.get_tool_executions(first['trace_id'])] == ['property_calculator']
                    frames = await socket.turn({'type': mode, 'message': question, 'enable_tools': True})
                    result = result_of(frames)
                    assert result['status'] == 'completed', result['final_answer']
                    assert [f['tool'] for f in frames if f.get('phase') == 'running'] == ['drug_likeness_assessment']
                    receipt, = store.get_run(result['trace_id'])['metadata']['goal_receipts']
                    assert receipt['provenance']['input_digest'] == EvidenceLedger.output_digest(
                        ['drug_likeness_assessment', receipt['tool_version'], {'query': winner}])
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as both:
                await both.ready()
                await both.turn({'message': '比较 CCO 和 CCN 的分子量。'})
                frames = await both.turn({'message': all_question, 'enable_tools': True})
                result = result_of(frames)
                assert result['status'] == 'completed' and 'CCN' in result['final_answer']
                assert [f['tool'] for f in frames if f.get('phase') == 'running'] == ['drug_likeness_assessment']
                receipt, = store.get_run(result['trace_id'])['metadata']['goal_receipts']
                assert receipt['provenance']['input_digest'] == EvidenceLedger.output_digest(
                    ['drug_likeness_assessment', receipt['tool_version'], {'query': 'CCO\nCCN'}])
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as fresh:
                await fresh.ready()
                frames = await fresh.turn({'type': 'goal_start', 'message': followup, 'enable_tools': True})
                assert result_of(frames)['status'] != 'completed'
                assert not [f for f in frames if f.get('phase') == 'running']
    asyncio.run(run())


def test_numbered_rule_check_preserves_the_whole_table_answer_and_actual_input(actual_app):
    from src.agent.evidence import EvidenceLedger

    async def run():
        heading = '两行谁更重？'
        missing = '规则是对第一个查，不一定是最重的。'
        named = 'Lipinski 规则是对第一个查，不一定是最重的。'

        async def respond(payload):
            prompt = json.loads(payload['messages'][-1]['content'])
            if prompt.get('question') in (heading + missing, heading + named):
                return dict(version='1', action='tool', tool_name='read_displayed_result', purpose='查看一行',
                            arguments=dict(source='descriptors', operation='values', positions=[1],
                                           field='molecular_weight', remaining=''))
            if prompt.get('comparison') == heading:
                assert prompt['continuation'] in (missing, named)
                return dict(version='1', action='tool', tool_name='review_numbered_comparison', purpose='核对两个要求',
                            arguments=dict(field='molecular_weight', order='max', intent='check'))
            if 'subjects' in prompt:
                return dict(version='1', action='tool', tool_name='property_calculator', purpose='比较本批',
                            arguments={'subject_ids': list(prompt['subjects'])})
            assert prompt['referenced_smiles'] == ['CCN']
            rules = [r for r in prompt['observations'] if r['tool_name'] == 'drug_likeness_assessment']
            if rules:
                return dict(version='1', action='finish', response_kind='scientific', text='完成',
                            evidence_ids=[r['id'] for r in rules])
            return dict(version='1', action='tool', tool_name='plan_goal', purpose='检查指定行',
                        arguments={'steps': [dict(tool_name='drug_likeness_assessment', arguments={'smiles': ['CCN']})]})

        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            store = bundle.app.agent_state_store
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                seed = result_of(await socket.turn({'message': '比较 CCN 和 CCO 的分子量。'}))
                assert seed['status'] == 'completed'
                frames = await socket.turn({'message': heading + missing})
                result = result_of(frames)
                assert result['status'] == 'partial' and all(
                    s in result['final_answer'] for s in ('第 2 项 CCO（46.069 Da）', 'CCN', '哪项规则')), result
                assert not store.get_tool_executions(result['trace_id'])
                frames = await socket.turn({'message': heading + named, 'enable_tools': True})
                result = result_of(frames)
                assert result['status'] == 'completed' and all(
                    s in result['final_answer'] for s in ('第 2 项 CCO（46.069 Da）', 'CCN')), result
                assert [f['tool'] for f in frames if f.get('phase') == 'running'] == ['drug_likeness_assessment']
                receipt, = store.get_run(result['trace_id'])['metadata']['goal_receipts']
                assert receipt['provenance']['input_digest'] == EvidenceLedger.output_digest(
                    ['drug_likeness_assessment', receipt['tool_version'], {'query': 'CCN'}])

    asyncio.run(run())


def test_colloquial_comparison_displays_units_then_reads_the_recorded_difference(actual_app):
    async def run():
        async def respond(payload):
            prompt = json.loads(payload['messages'][-1]['content'])
            if 'descriptor_table' in prompt:
                return dict(version='1', action='tool', tool_name='compare_recorded_values', purpose='比较旧记录',
                            arguments={'field': 'molecular_weight', 'rows': [1, 2], 'unit': 'Da'})
            return dict(version='1', action='tool', tool_name='property_calculator', purpose='比较质量与亲油性',
                        arguments={'subject_ids': ['smiles:1', 'smiles:2'], 'display_extrema': [
                            dict(field='molecular_weight', order='max', request_ref='谁更重'),
                            dict(field='logp', order='max', request_ref='谁更亲油')]})
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                result = result_of(await socket.turn({'message': '这里有两种醇，CCCO 和 CCO。谁更重，谁更亲油？请把两者的数值列出来，质量用 g/mol。'}))
                text = result['final_answer']
                assert all(word in text for word in ('CCCO', 'CCO', 'g/mol', 'logP', 'CCCO计算分子量最大', 'CCCO计算 logP 最高')), text
                assert '名称与所给结构' not in result['display_answer']
                answer = result_of(await socket.turn({'message': '沿用上面的数值，这两种醇每摩尔的质量相差多少？'}))
                assert '14.03 g/mol' in answer['final_answer'] and 'CCCO' in answer['final_answer']
                assert not bundle.app.agent_state_store.get_tool_executions(answer['trace_id'])
    asyncio.run(run())


@pytest.mark.parametrize('direction', [None, 'min', 'max'])
def test_only_requested_extremum_uses_the_verified_precision(actual_app, direction):
    rows = ['Cc1cc(O)cc(F)c1', 'CCc1cc(N)cc(OC)c1']
    criterion = {'min': '哪一个更喜欢水相', 'max': '谁更偏爱油相'}.get(direction)
    query = '这里有两种结构，' + ' 和 '.join(rows) + '。请把各自的数值列出来。'
    if criterion:
        query += criterion + '？'
    async def scenario():
        async def respond(payload):
            prompt = json.loads(payload['messages'][-1]['content'])
            if 'clauses' in prompt:
                assert prompt == {'question':query, 'clauses':[criterion]}
                return dict(version='1',action='finish',response_kind='chat',evidence_ids=[],
                            text=json.dumps({'extrema':[{'clause':0, 'field':'logp', 'order':direction}]}))
            args = {'subject_ids': list(prompt['subjects'])}
            if criterion:
                args['display_extrema'] = [dict(field='logp', order=direction, request_ref=criterion)]
            return dict(version='1', action='tool', purpose='核对性质', tool_name='property_calculator', arguments=args)
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                result = result_of(await socket.turn({'message': query}))
                assert result['status'] == 'completed', result['final_answer']
                assert [r['tool_name'] for r in result['tool_result_sequence']] == ['property_calculator']
                text = result['display_answer']
                assert all(row in text for row in rows) and '分子量最大' not in text
                if direction:
                    winner = rows[0 if direction == 'min' else 1]
                    assert winner + '计算 logP 最' + ('低' if direction == 'min' else '高') in text
                    assert '并列' not in text
                else:
                    assert 'logP 最高' not in text and 'logP 最低' not in text
    asyncio.run(scenario())


def test_unconfirmed_colloquial_extremum_never_delivers_a_scientific_winner(actual_app):
    question = '这里有两种结构，CCO 和 CCN。哪一个更喜欢水相？'
    async def scenario():
        async def respond(payload):
            prompt = json.loads(payload['messages'][-1]['content'])
            if 'clauses' in prompt:
                assert prompt == {'question': question, 'clauses':['哪一个更喜欢水相']}
                return dict(version='1',action='finish',response_kind='chat',evidence_ids=[],
                            text=json.dumps({'extrema':[{'clause':0,'field':'logp','order':'min'}]}))
            return dict(version='1',action='tool',tool_name='property_calculator',purpose='比较候选',
                arguments={'subject_ids':list(prompt['subjects']), 'display_extrema':[
                    {'field':'logp','order':'max','request_ref':'哪一个更喜欢水相'}]})
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                result = result_of(await socket.turn({'message':question}))
                assert result['status'] != 'completed' and 'logP 最高' not in result['final_answer']
                assert not bundle.app.agent_state_store.get_tool_executions(result['trace_id'])
                assert len(bundle.calls) == 2 and not bundle.protocol_errors
    asyncio.run(scenario())


@pytest.mark.parametrize('question', ['第二个和第一个的 logP 差多少？', '沿用上面的数值，这两种结构的 logP 相差多少？'])
def test_logp_difference_reuses_unrounded_measurements(actual_app, question):
    async def run():
        async def respond(payload):
            prompt = json.loads(payload['messages'][-1]['content'])
            if 'displayed_row_count' in prompt:
                return dict(version='1', action='tool', tool_name='bind_comparison_rows', purpose='核对所指的两行',
                            arguments={'reference': '这两种结构', 'field': 'logp', 'named_subjects': []})
            if 'descriptors' in prompt.get('catalog', {}):
                return dict(version='1', action='tool', tool_name='read_displayed_result', purpose='比较记录',
                            arguments={'source': 'descriptors', 'operation': 'difference', 'field': 'logp',
                                       'positions': [2, 1], 'remaining': ''})
            return dict(version='1', action='tool', tool_name='property_calculator', purpose='计算性质',
                        arguments={'subject_ids': ['smiles:1', 'smiles:2']})
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                first = result_of(await socket.turn({'message': 'CCO 和 CCN 谁更亲油？请列出数值。'}))
                assert [r['tool_name'] for r in first['tool_result_sequence']] == ['property_calculator']
                answer = result_of(await socket.turn({'message': question}))
                assert answer['status'] == 'completed' and '0.0336' in answer['final_answer'], answer
                assert not bundle.app.agent_state_store.get_tool_executions(answer['trace_id'])
    asyncio.run(run())


def test_display_only_rows_cannot_supply_an_exact_logp_difference():
    from src.web.property_comparison import descriptor_difference
    batch = {'rows': [dict(smiles='CCO', logp=-.001), dict(smiles='CCN', logp=-.035)]}
    answer, complete = descriptor_difference(batch, dict(field='logp', rows=[1, 2], unit='logP'), '')
    assert not complete and '原始 logP' in answer and '0.034' not in answer


def test_selected_property_tool_preserves_an_unfinished_interpretation(actual_app):
    async def run():
        async def respond(payload):
            return dict(version='1', action='tool', tool_name='property_calculator', purpose='比较质量',
                        arguments={'subject_ids': ['smiles:1', 'smiles:2']})
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                result = result_of(await socket.turn({'message': 'CCCO、CCO，谁的块头更大？再解释这些数值。'}))
                assert [r['tool_name'] for r in result['tool_result_sequence']] == ['property_calculator']
                assert result['status'] == 'partial', result['final_answer']
                assert any('解释' in warning or '说明' in warning for warning in result['warnings'])
    asyncio.run(run())


def test_colloquial_uniprot_function_question_reaches_the_scoped_target_service(actual_app, monkeypatch):
    from src.agent.tools.target_database_tool import TargetDatabaseTool

    lookups = []
    class Service:
        def search_targets(self, accession, **kwargs):
            lookups.append((accession, kwargs))
            return dict(status='not_found', results=[], warnings=[], lookup_path=[])
    monkeypatch.setattr(TargetDatabaseTool, '_get_service', lambda self, organism=None: Service())

    async def run():
        async def respond(payload):
            if 'uniprot:1' in payload['messages'][-1]['content']:
                return dict(version='1', action='tool', tool_name='target_database_search',
                            arguments={'subject_ids': ['P02768']}, purpose='查阅功能注释')
            if not lookups:
                return dict(version='1', action='tool', tool_name='target_database_search',
                            arguments={'step_ref': 'target_database_search'}, purpose='读取 UniProt 数据')
            return dict(version='1', action='clarify', question='没有检索到记录。', missing_fields=['target'])
        async with actual_app(ordinary_policy=None, optional_tools=True, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                result = result_of(await socket.turn({'message': '人血清白蛋白 P02768 在体内忙些什么？请查一下它公开记录的作用。'}))
            assert lookups == [('P02768', {'include_function': True})], result['final_answer']
    asyncio.run(run())


@pytest.mark.parametrize(('accessions', 'selected_slots'), [
    (('P02768', 'P01308'), ['uniprot:1', 'uniprot:2']),
    (('P01308', 'P02768'), ['uniprot:1', 'uniprot:2']),
    (('P02768', 'P01308'), ['uniprot:1']),
], ids=['complete', 'reversed-question', 'incomplete-selection'])
def test_colloquial_uniprot_batch_requires_all_named_targets(actual_app, monkeypatch, accessions, selected_slots):
    from src.agent.tools.target_database_tool import TargetDatabaseTool
    from tests.agent.test_pi_web_business import compiled_decision

    annotations = {'P02768': 'Recorded function A.', 'P01308': 'Recorded function B.'}
    lookups = []
    offered = []

    class Service:
        def search_targets(self, accession, **kwargs):
            lookups.append((accession, kwargs))
            record = dict(uniprot_id=accession, source='UniProt', source_record_id=accession,
                          source_url=f'https://www.uniprot.org/uniprotkb/{accession}/entry',
                          function=annotations[accession], recommended_structures=[])
            return dict(status='resolved', results=[record])

    monkeypatch.setattr(TargetDatabaseTool, '_get_service', lambda self, organism=None: Service())

    async def run():
        async def respond(payload):
            message = payload['messages'][-1]
            if message['role'] == 'user' and '"subjects"' in message['content']:
                offered.append(json.loads(message['content'])['subjects'])
                return dict(version='1', action='tool', tool_name='target_database_search',
                            arguments={'subject_ids': selected_slots}, purpose='查阅所指蛋白的功能')
            return await compiled_decision(payload)

        async with actual_app(ordinary_policy=None, optional_tools=True, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                query = f'{accessions[0]} 和 {accessions[1]} 在体内各自忙些什么？'
                result = result_of(await socket.turn({'message': query, 'result_format': 'summary_details_v1'}))
            assert not bundle.protocol_errors, bundle.protocol_errors
            assert offered == [{'uniprot:1': accessions[0], 'uniprot:2': accessions[1]}]
            executions = bundle.app.agent_state_store.get_tool_executions(result['trace_id'])
            if len(selected_slots) < len(accessions):
                assert not lookups and not executions
                assert result['metadata']['stop_reason'] == 'request_clarification_required'
                return
            assert lookups == [(accession, {'include_function': True}) for accession in accessions]
            assert [entry['tool_name'] for entry in executions] == ['target_database_search']
            answer = result['display_answer']
            assert result['status'] == 'completed', answer
            first, second = accessions
            first_section, marker, remaining = answer.partition(annotations[first])
            assert marker and first_section.rfind(first) > first_section.rfind(second), answer
            second_section, marker, _ = remaining.partition(annotations[second])
            assert marker and second_section.rfind(second) > second_section.rfind(first), answer

    asyncio.run(run())


@pytest.mark.parametrize('query, structures', [
    ('Could I get the molecular weight of CCO?', ['CCO']),
    ('Could I see what CCO weighs?', ['CCO']),
    ('I would like the molecular weights of CCN and CCO', ['CCN', 'CCO']),
    ('Could I calculate the molecular weight of CCO?', ['CCO']),
    ('Could I calculate the molecular weight of SMILES: I', ['I']),
    ('Could I get the molecular weight of SMILES: CCO', ['CCO']),
])
def test_fresh_measurement_binds_structures_from_the_original_message(actual_app, query, structures):
    async def scenario():
        decisions = []
        async def respond(payload):
            text = payload['messages'][-1]['content']
            request = json.loads(text)
            if 'candidate_words' in request:
                assert request['question'] == query and request['candidate_words'] == ['I']
                decisions.append('roles')
                return dict(version='1', action='tool', tool_name='review_subject_words',
                            arguments={'prose':['I']}, purpose='Identify the speaker.')
            if 'subjects' in request:
                assert request['query'] == query
                assert list(request['subjects'].values()) == structures
                return dict(version='1', action='tool', tool_name='property_calculator',
                            arguments={'subject_ids':list(request['subjects']), 'metrics':['mw']},
                            purpose='Return the requested molecular weights.')
            return chat_decision('请核对分子。')
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                result = result_of(await socket.turn({'message':query}))
                assert result['status'] == 'completed', result['final_answer']
                receipt, = result['tool_result_sequence']
                assert receipt['tool_name'] == 'property_calculator'
                assert [r['smiles'] for r in receipt['data']] == structures
                assert len(bundle.app.agent_state_store.get_tool_executions(result['trace_id'])) == 1
                assert decisions == ['roles']
    asyncio.run(scenario())


@pytest.mark.parametrize('proposed', [{}, {'prose':['CCO']}, {'prose':['I','I']}])
def test_uncertain_new_structure_never_starts_a_calculation(actual_app, proposed):
    async def scenario():
        async def respond(payload):
            return dict(version='1', action='tool', tool_name='review_subject_words',
                        arguments=proposed, purpose='Review a possible molecular reference.')
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                result = result_of(await socket.turn({'message':'Could I get the molecular weight of CCO?'}))
                assert result['status'] != 'completed'
                assert not bundle.app.agent_state_store.get_tool_executions(result['trace_id'])
    asyncio.run(scenario())
