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
    from src.web.pending_candidate import candidate_workflow_clauses
    with pytest.raises(DecisionAdmissionError, match='unsupported_scientific_request'):
        candidate_workflow_clauses(query)


@pytest.mark.parametrize('middle,roles,expected', [
    ('名单摆出来便停笔，等回音', ['table', 'await_user', 'await_user', 'check'], True),
    ('另测轨道能量', ['table', 'other', 'check'], False),
    ('名单摆出来便停笔，另测轨道能量', ['table', 'await_user', 'check'], False),
])
def test_choice_requires_the_model_to_account_for_every_control_clause(middle, roles, expected):
    from src.agent.contracts.decision import FinishDecision
    from src.web.pending_candidate import candidate_workflow_clauses, propose_candidate_workflow
    from tests.agent.test_goal_planning import Model

    query = f'请比较 CCO、CCN、CO 的分子量，{middle}，再对我点名的一个做 Lipinski 检查。'
    clauses, table = candidate_workflow_clauses(query)
    assert ''.join(clauses) == query and table.smiles.splitlines() == ['CCO', 'CCN', 'CO']

    async def review(payload, _):
        assert list(payload['candidate_workflow_clauses'].values()) == clauses
        return FinishDecision(version='1', action='finish', response_kind='chat', evidence_ids=[],
                              text=json.dumps({'choice_by': 'user', 'roles': roles}))
    accepted = asyncio.run(propose_candidate_workflow(Model(review), 'native', clauses, timeout_seconds=5,
        max_tokens=160, input_budget={'max_chars': 20000, 'history_max_chars': 0, 'history': []}))
    assert accepted is expected


def test_unfamiliar_human_choice_wording_preserves_both_original_operands():
    from src.web.pending_candidate import candidate_workflow_clauses
    query = '请比较 CCO、CCN、CO 的分子量；等我亲自拍板；我点名的那条才做 Lipinski 检查。'
    clauses, table = candidate_workflow_clauses(query)
    assert ''.join(clauses) == query and table.smiles.splitlines() == ['CCO', 'CCN', 'CO']
    assert table.metrics == ('mw',)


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
    ("请用倒数第一个", {"quote": "倒数第一个"}, 3),
    ("请用倒数第一个", {"quote": "第一个"}, 0),
    ("那就用开头那一个", "first", 1),
    ("把最末一行拿来继续", "last", 3),
])
def test_semantic_selection_binds_the_original_literal_or_a_display_relation(text, selector, position):
    from src.web.pending_candidate import bind_reply
    proposal = dict(action="select", request_ref=text, selector=selector)
    result = bind_reply(proposal, text, ["CO", "C", "CCN"])
    assert result.position == position
    assert result.action == ("select" if position else "clarify")


@pytest.mark.parametrize('proposal,action', [
    ({'operation': 'execute', 'quote': '请用'}, 'select'),
    ({'operation': 'execute', 'quote': '第二个'}, 'clarify'),
    ({'operation': 'execute', 'quote': '开始执行'}, 'clarify'),
    ({'operation': 'inspect'}, 'inspect'),
])
def test_candidate_execution_review_binds_present_permission_separately_from_the_row(proposal, action):
    from src.agent.contracts.decision import ToolDecision
    from src.web.pending_candidate import CandidateReply, review_candidate_execution
    from tests.agent.test_goal_planning import Model

    async def review(request, _):
        assert set(request) == {'candidate_execution_request', 'deferred_operation'}
        return ToolDecision(version='1', action='tool', tool_name='review_candidate_execution',
                            purpose='判断本轮要交付什么', arguments=proposal)

    result = asyncio.run(review_candidate_execution(Model(review), 'native', '请用第二个继续', ['CCO', 'CCN'],
        '对选中的一项做规则检查', CandidateReply('select', 2), timeout_seconds=5, max_tokens=220,
        input_budget={'max_chars': 20000, 'history_max_chars': 0, 'history': []}))
    assert result.action == action
    assert result.position == (2 if action == 'select' else 0)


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
            if 'candidate_workflow_clauses' in msg:
                return dict(version='1', action='finish', response_kind='chat', evidence_ids=[],
                            text=json.dumps(dict(choice_by='user', roles=['table', 'await_user', 'check'])))
            if 'pending_candidate_reply' in msg:
                assert msg['pending_candidate_reply'] == reply and 'choices' not in msg
                if expected and 'protocol_feedback' not in msg:
                    return dict(version='1', action='finish', response_kind='chat', evidence_ids=[])
                return dict(version='1', action='finish', response_kind='chat', evidence_ids=[],
                            text=json.dumps(dict(action='select', selector='middle', request_ref=reply)))
            if 'candidate_execution_request' in msg:
                assert msg['candidate_execution_request'] == reply
                return dict(version='1', action='tool', tool_name='review_candidate_execution', purpose='确认点名',
                            arguments={'operation': 'execute', 'quote': '请用'})
            if 'subjects' in msg:
                return dict(version='1', action='tool', tool_name='plan_goal', arguments={}, purpose='分步检查')
            if choice := msg.get('candidate_selection'):
                followup_proposals.append(choice)
                assert choice['position'] == 2 and choice['smiles'] == 'CCN'
                assert 'available_rule_subjects' not in msg and 'review_rule_subjects' not in msg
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

        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                start = {'message': '请比较 ' + '、'.join(rows) + ' 的分子量，先让我选择，再对我选中的一个做 Lipinski 检查。'}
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


def test_workflow_model_failure_never_becomes_an_unsupported_metric(actual_app):
    import httpx

    async def scenario():
        async def unavailable(payload):
            return httpx.Response(402, json={})
        async with actual_app(ordinary_policy=None, respond=unavailable) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                frames = await ws.turn({'message': '请比较 CCO、CCN、CO 的分子量，名单摆出来便停笔，'
                                                   '等回音，再对我点名的一个做 Lipinski 检查。'})
                result = result_of(frames)
                assert result['status'] == 'failed' and '模型' in result['final_answer']
                assert not [f for f in frames if f.get('phase') == 'running']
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
                values = ['CCO'] if msg['feedback'] else ['CCCO']
                return dict(version='1', action='tool', tool_name='drug_likeness_assessment',
                            arguments={'smiles': values}, purpose='只检查用户选中的结构')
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
                from src.agent.evidence import EvidenceLedger
                receipt, = bundle.app.agent_state_store.get_run(result_of(reply)['trace_id'])['metadata']['goal_receipts']
                assert receipt['provenance']['input_digest'] == EvidenceLedger.output_digest(
                    ['drug_likeness_assessment', receipt['tool_version'], {'query':'CCO'}])

    asyncio.run(scenario())
