"""A delivered choice belongs to its original socket and survives a rejected reply."""
import asyncio
import json

import pytest

from tests.agent.test_web_decision_runtime import ActualSocket, actual_app, cookie_for, result_of


@pytest.mark.parametrize('query', [
    '请比较 CCO、CCN、CO 的分子量及 FooMetric，先让我选，再对我选中的一个做 Lipinski 检查。',
    '请比较 CCO、CCN、CO 的分子量，先预测 FooMetric 再让我选，再对我选中的一个做 Lipinski 检查。',
    '请比较 CCO、CCN、CO 的分子量，FooMetric，再对我选中的一个做 Lipinski 检查。',
    '请比较 CCO、CCN、CO 的分子量，先让我选，再对我选中的一个做 Lipinski 和 FooMetric 检查。',
])
def test_choice_cannot_consume_an_unknown_scientific_obligation(query):
    from src.web.decision_request import DecisionAdmissionError
    from src.web.pending_candidate import batch_rule_subjects
    from src.web.scientific_obligations import ScientificObligationCompiler
    with pytest.raises(DecisionAdmissionError, match='unsupported_scientific_request'):
        batch_rule_subjects(query, ScientificObligationCompiler().compile(query))


def confirm_choice(msg, text, count=3):
    assert msg['pending_candidate_reply'] == text
    assert msg['row_count'] == count and msg['pending_request']
    return dict(version='1', action='tool', tool_name='candidate_reply', purpose='用户确认本行的待办',
                arguments=dict(intent='execute_pending_check', request_ref=text))


def table_permission(query, rows=('CCO', 'CCN', 'CO'), *, selection='choose_later', metrics=('mw',)):
    """Only the specified new table is authorized, never a later turn or every rule row."""
    from tests.agent.test_web_decision_runtime import chat_decision

    async def respond(payload):
        data = json.loads(payload['messages'][-1]['content'])
        if 'subject_slots' not in data:
            return chat_decision('{"intent":"ordinary"}')
        assert data['original_message'] == query
        assert data['subject_slots'] == {f'smiles:{i}': s for i, s in enumerate(rows, 1)}
        assert selection in data['rule_selections'] and 'selection' not in data
        work = {key: ['property_calculator'] for key in data['subject_slots']}
        answer = dict(intent='authorize', work=work, metrics=list(metrics), selection=selection, holds={})
        if data.get('require_clause_ids'):
            assert ''.join(data['clauses'].values()) == query
            answer['calculation'] = [int(i) for i in data['clauses']]
        return chat_decision(json.dumps(answer))
    return respond


def reviewed_batch(scope='choose_later', metrics=('mw',)):
    return dict(version='1', action='tool', tool_name='plan_goal', purpose='核对完整要求',
                arguments=dict(metrics=list(metrics), checks=[dict(tool='drug_likeness_assessment', scope=scope)]))


@pytest.mark.parametrize('query, pause', [
    ('请比较 CCO、CCN、CO 的分子量；等我亲自拍板；我点名的那条才做 Lipinski 检查。', '等我亲自拍板'),
    ('CCO、CCN、CO 的分子量列好等我拍板后再给选中的分子做 Lipinski。', '等我拍板'),
    ('比较 CCO、CCN、CO 的分子量；看完分子量我来挑；只给选中的做 Lipinski。', '我来挑'),
    ('CCO、CCN、CO 在天平上各有多重。拍板权在我手里，点中的那位才去查 Lipinski。', '拍板权在我手里'),
])
def test_chat_batch_review_sees_the_whole_request_even_with_fused_or_repeated_fields(actual_app, query, pause):
    from src.agent.evidence import EvidenceLedger
    rows = ['CCO', 'CCN', 'CO']
    reviews = []

    async def respond(payload):
        msg = json.loads(payload['messages'][-1]['content'])
        if 'pending_candidate_reply' in msg:
            return confirm_choice(msg, '第二个')
        if 'intents' in msg:
            return dict(version='1', action='finish', response_kind='chat',
                        text=json.dumps(dict(intent='other', calculation=[])), evidence_ids=[])
        assert list(msg['subjects'].values()) == rows
        assert 'unassigned_clauses' not in msg and 'observations' not in msg
        if 'rule_request' in msg:
            assert 'choose_later' in msg['allowed'] and 'reviewed_instructions' not in msg
            reviews.append(msg['rule_request'])
            return dict(version='1', action='tool', tool_name='rule_scope', purpose='等候选择',
                        arguments=dict(selection='choose_later', quote=pause, report=dict(compare=['mw'], rules=['lipinski'])))
        reviews.append(msg['query'])
        return dict(version='1', action='tool', tool_name='plan_goal', purpose='先测量，点名后再检查',
                    arguments=dict(metrics=['mw'], checks=[dict(tool='drug_likeness_assessment', scope='choose_later')]))

    async def scenario():
        async with actual_app(ordinary_policy=None, respond=respond,
                              scope_respond=table_permission(query)) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                first = await ws.turn(dict(message=query))
                result = result_of(first)
                assert result['status'] == 'waiting_for_input', (result['final_answer'], reviews, bundle.protocol_errors)
                assert reviews == [query, query]
                assert '1. CCO、2. CCN、3. CO' in result['final_answer']
                assert [f['tool'] for f in first if f.get('phase') == 'running'] == ['property_calculator']
                second = await ws.turn(dict(message='第二个'))
                assert [f['tool'] for f in second if f.get('phase') == 'running'] == ['drug_likeness_assessment']
                result = result_of(second)
                assert result['status'] == 'completed'
                receipt, = bundle.app.agent_state_store.get_run(result['trace_id'])['metadata']['goal_receipts']
                assert receipt['provenance']['input_digest'] == EvidenceLedger.output_digest(
                    ['drug_likeness_assessment', receipt['tool_version'], {'query': 'CCN'}])
                assert not bundle.protocol_errors
    asyncio.run(scenario())


@pytest.mark.parametrize('mode', ['chat', 'goal_start'])
def test_seed_request_with_an_unknown_metric_never_dispatches_partial_measurements(actual_app, mode):
    async def scenario():
        async def propose_only_known_part(payload):
            return dict(version='1', action='tool', tool_name='plan_goal', purpose='只测量已知部分', arguments={
                'steps': [dict(tool_name='property_calculator', arguments={'smiles':['CCO','CCN']})]})
        async with actual_app(ordinary_policy=None, respond=propose_only_known_part) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                frames = await socket.turn(dict(type=mode, enable_tools=True,
                    message='请比较 CCO、CCN 的分子量和 FooMetric，等我亲自拍板，再对我选中的一个做 Lipinski 检查。'))
                assert not [f for f in frames if f.get('phase') == 'running']
                assert result_of(frames)['status'] in ('rejected','not_calculated')
    asyncio.run(scenario())


@pytest.mark.parametrize("text,selector,position", [
    ("那就请用排在中间那条", {"quote": "2"}, 0),
    ("我想挑第十二项", {"quote": "二"}, 0),
    ("就照 CCN 那一行来", {"quote": "C"}, 0),
    ("就照 CCN 那一行来", {"quote": "CCN"}, 3),
    ("就按第二个来", "first", 0),
    ("就用第一项吧", "first", 1),
    ("给第一项做吧", "last", 0),
    ("用倒数第一个继续", "last", 3),
    ("用 CCN 做吧", "middle", 0),
    ("第二个和第三个", {"quote": "第二个"}, 0),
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
        followup_proposals = []
        def step(tool, values):
            return dict(version='1', action='tool', tool_name='plan_goal', purpose='核对输入',
                        arguments={'steps': [dict(tool_name=tool, arguments={'smiles': values})]})

        async def respond(payload):
            msg = json.loads(payload['messages'][-1]['content'])
            if msg.get('pending_candidate_reply') == '第二个':
                assert expected is None
                return confirm_choice(msg, '第二个', len(rows))
            if 'rule_request' in msg:
                assert 'choose_later' in msg['allowed']
                return dict(version='1', action='tool', tool_name='rule_scope', purpose='等用户选择',
                            arguments=dict(selection='choose_later', quote='先让我选择'))
            if 'pending_candidate_reply' in msg:
                assert msg['pending_candidate_reply'] == reply and 'choices' not in msg
                return dict(version='1', action='finish', response_kind='chat', evidence_ids=[],
                            text=json.dumps(dict(action='select', selector='middle', request_ref=reply)))
            if 'goal_tools' in msg:
                assert list(msg['subjects'].values()) == rows
                return dict(version='1', action='tool', tool_name='plan_goal', purpose='先列出分子量再等待选择',
                            arguments=dict(metrics=['mw'], checks=[dict(tool='drug_likeness_assessment', scope='choose_later')]))
            if choice := msg.get('candidate_selection'):
                followup_proposals.append(choice)
                assert choice['position'] == 2 and choice['smiles'] == 'CCN'
                assert 'all_rule_subjects' not in msg and 'rule_dependency' not in msg
                assert msg['requested_checks'] == {'drug_likeness_assessment': ['CCN']}
                checks = [r for r in msg['observations'] if r['tool_name'] == 'drug_likeness_assessment']
                if checks:
                    return dict(version='1', action='finish', response_kind='scientific',
                                text='完成', evidence_ids=[checks[0]['id']])
                return dict(version='1', action='tool', tool_name='drug_likeness_assessment',
                            arguments={'smiles': ['CCN']}, purpose='执行已确认的规则检查')
            if msg.get('observations'):
                return dict(version='1', action='clarify', question='选择哪一项？', missing_fields=['candidate'])
            return step('property_calculator', rows)

        query = '请比较 ' + '、'.join(rows) + ' 的分子量，先让我选择，再对我选中的一个做 Lipinski 检查。'
        async with actual_app(ordinary_policy=None, respond=respond,
                              scope_respond=table_permission(query, rows)) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                start = {'message': query}
                if expected is None:
                    start.update(type='goal_start', enable_tools=True)
                first = await ws.turn(start)
                assert result_of(first)['status'] == 'waiting_for_input', result_of(first)['final_answer']
                assert [f['tool'] for f in first if f.get('phase') == 'running'] == ['property_calculator']
                frames = await ws.turn({'message': reply})
                calls = [f['tool'] for f in frames if f.get('phase') == 'running']
                assert result_of(frames)['status'] == ('completed' if expected else 'waiting_for_input')
                assert calls == (['drug_likeness_assessment'] if expected else [])
                if not expected:
                    assert '第 2' in result_of(frames)['final_answer'] and '第 3' in result_of(frames)['final_answer']
                    frames = await ws.turn({'message': '第二个'})
                    assert result_of(frames)['status'] == 'completed'
                from src.agent.evidence import EvidenceLedger
                result = result_of(frames)
                receipt, = bundle.app.agent_state_store.get_run(result['trace_id'])['metadata']['goal_receipts']
                assert receipt['provenance']['input_digest'] == EvidenceLedger.output_digest(
                    ['drug_likeness_assessment', receipt['tool_version'], {'query':'CCN'}])
                assert not followup_proposals
                assert 'Lipinski' in result['display_answer'] and 'Veber' not in result['display_answer']
    asyncio.run(scenario())


def test_retry_invalid_chat_choice_does_not_drop_the_connection_or_batch(actual_app):
    from tests.agent.test_web_decision_runtime import chat_decision

    async def scenario():
        question = 'CCCO、CCO，哪种块头更大？接着让我选一个再检查。'
        reviews = []

        def plan(steps):
            return dict(version='1', action='tool', tool_name='plan_goal', arguments={'steps': steps}, purpose='核对结构')

        async def respond(payload):
            msg = json.loads(payload['messages'][-1]['content'])
            if 'pending_candidate_reply' in msg:
                return confirm_choice(msg, '第二个', 2)
            if 'subjects' in msg:
                return dict(version='1', action='tool', tool_name='plan_goal', arguments={}, purpose='分步检查')
            if msg.get('review_difference'):
                reviews.append(msg)
                return chat_decision('none')
            if choice := msg.get('candidate_selection'):
                assert choice['smiles'] == 'CCO'
                checks = [r for r in msg['observations'] if r['tool_name'] == 'drug_likeness_assessment']
                if checks:
                    return dict(version='1', action='finish', response_kind='scientific',
                                text='完成', evidence_ids=[checks[0]['id']])
                values = ['CCO'] if msg['feedback'] else ['CCCO']
                return dict(version='1', action='tool', tool_name='drug_likeness_assessment',
                            arguments={'smiles': values}, purpose='只检查用户选中的结构')
            if msg['observations']:
                return dict(version='1', action='clarify', question='选择哪一项？', missing_fields=['candidate'])
            return plan([dict(tool_name='property_calculator', arguments={'smiles': ['CCCO', 'CCO']})])

        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                start = await ws.turn({'message': question})
                assert reviews == [{'review_difference': True, 'goal': question}]
                assert result_of(start)['status'] == 'waiting_for_input', result_of(start)['final_answer']
                await ws.send({'message': '第二个', 'unknown_option': 'invalid'})
                assert (await ws.receive())['code'] == 'invalid_frame'
                reply = await ws.turn({'message': '第二个'})
                assert result_of(reply)['status'] == 'completed'
                assert [f['tool'] for f in reply if f.get('phase') == 'running'] == ['drug_likeness_assessment']
                from src.agent.evidence import EvidenceLedger
                receipt, = bundle.app.agent_state_store.get_run(result_of(reply)['trace_id'])['metadata']['goal_receipts']
                assert receipt['provenance']['input_digest'] == EvidenceLedger.output_digest(
                    ['drug_likeness_assessment', receipt['tool_version'], {'query':'CCO'}])

    asyncio.run(scenario())


@pytest.mark.parametrize('fault', ['unsupported', 'omitted', 'conflicting', 'wrong_metric', 'clarify'])
def test_pi_cannot_drop_an_independent_measurement_while_confirming_a_choice(actual_app, fault):
    query = '请比较 CCO、CCN、CO 的分子量，另测轨道能量，再对我选中的一个做 Lipinski 检查。'

    async def scenario():
        reviews = []

        async def respond(payload):
            msg = json.loads(payload['messages'][-1]['content'])
            if 'rule_request' in msg:
                reviews.append(msg['rule_request'])
                return dict(version='1', action='tool', tool_name='rule_scope', purpose='等待点名',
                            arguments=dict(selection='choose_later', quote='我选中的一个'))
            assert 'goal_tools' in msg and 'observations' not in msg
            reviews.append(msg['query'])
            if fault == 'clarify':
                return dict(version='1', action='clarify', question='需要哪项额外测量？', missing_fields=['metric'])
            if fault == 'omitted':
                return dict(version='1', action='tool', tool_name='plan_goal', purpose='只执行已知部分',
                            arguments=dict(metrics=['mw'], checks=[]))
            if fault == 'conflicting':
                return reviewed_batch('all')
            return reviewed_batch(metrics=['mw', 'orbital_energy'] if fault == 'unsupported' else ['logp'])

        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                frames = await ws.turn(dict(message=query))
                assert reviews == [query, query] and not bundle.protocol_errors
                assert not [f for f in frames if f.get('phase') == 'running']
                assert result_of(frames)['status'] in ('rejected', 'not_calculated')
    asyncio.run(scenario())
