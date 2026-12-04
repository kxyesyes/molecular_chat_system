import pytest

from src.web.goal_condition import GoalCondition, threshold_request
from tests.agent.test_goal_planning import controlled_scheduler


def condition(**changes):
    return dict(dict(metric='molecular_weight', operator='>', threshold=40, unit='Da',
                     action='drug_likeness_assessment', smiles=['CCO']), **changes)


@pytest.mark.parametrize('query,changes', [
    ('有 40 个候选，如果 CCO 分子量大于 500 Da 才查 Lipinski。', {}),
    ('CCO 的分子量大于 40 Da 且 logP 大于 3 才做 Lipinski。', {}),
    ('计算 CCO 的分子量和 logP，只对 logP 大于 40 的检查 Lipinski。', {}),
    ('如果 CCO 的分子量不大于 40 Da 才做 Lipinski。', {}),
    ('如果 CCO 分子量超过 40 + 500 Da 才做 Lipinski。', {}),
    ('如果 CCO 分子量超过 40–50 Da 才做 Lipinski。', {}),
])
def test_proposal_cannot_detach_a_threshold_from_its_predicate(query, changes):
    with pytest.raises(ValueError):
        GoalCondition.bind(condition(**changes), query, ['CCO'])


def test_upper_bound_and_qualified_predicate_do_not_fall_through_to_unconditional_check():
    query = 'CCO，分子量不大于 40 Da 的做 Lipinski。'
    assert threshold_request(query)
    assert GoalCondition.bind(condition(operator='<='), query, ['CCO']).operator == '<='


def test_numeric_predicate_reaches_conditional_planner_without_a_conjunction_template():
    query = '算一下 CCO 的分子量，只在它超过 40 Da 时检查 Lipinski。'
    assert threshold_request(query)
    assert GoalCondition.bind(condition(), query, ['CCO']).threshold == 40
    assert not threshold_request('请解释 Lipinski 中分子量大于 500 Da 的含义。')


@pytest.mark.parametrize(('predicate', 'operator'), [
    ('45.5 Da > 分子量', '<'), ('45.5 g/mol ≤ MW', '>='),
    ('45.5 Da >= molecular weight', '<='), ('45.5 Da < 分子量', '>'),
])
def test_literal_on_left_binds_the_same_filter_in_both_orientations(predicate, operator):
    query = f'请比较 CCO、CCN 的分子量，把 {predicate} 当作入选条件。对入选者检查 Lipinski。'
    assert threshold_request(query)
    smiles = ['CCO', 'CCN']
    proposal = condition(smiles=smiles, threshold=45.5, operator=operator)
    bound = GoalCondition.bind(proposal, query, smiles)
    rows = [dict(smiles=s, molecular_weight=m) for s, m in zip(smiles, [46.07, 45.08])]
    assert bound.selected(rows) == (['CCN'] if operator.startswith('<') else ['CCO'])
    with pytest.raises(ValueError):
        GoalCondition.bind({**proposal, 'operator': '>' if operator.startswith('<') else '<'}, query, smiles)


@pytest.mark.parametrize('predicate', [
    '45.5 mg > 分子量', '40–45.5 Da > 分子量',
    '40 + 45.5 Da > 分子量', '45.5 Da > 3', '45.5 Da > logP',
    '45.5 Da > 分子量 + 3', '45.5 Da > 分子量差值',
])
def test_bound_must_have_one_literal_and_one_dimensionally_matching_descriptor(predicate):
    with pytest.raises(ValueError):
        GoalCondition.bind(condition(threshold=45.5, operator='<'),
                           f'CCO 的分子量，{predicate}，再查 Lipinski。', ['CCO'])


def test_pi_can_propose_a_verified_filter_without_a_named_rules_tool():
    import asyncio
    from src.web.goal_planning import GoalState
    from tests.agent.test_goal_planning import Model, Tools, finish, plan, run

    smiles = ['CCO', 'CCN']
    state = GoalState('请比较 CCO、CCN 的分子量。入选标准写作 45.5 Da > 分子量，留下入选者。')
    tools = Tools()
    tools.execute_hook = lambda step: dict(ok=True, message='checked', facts=[
        dict(smiles=s, molecular_weight=m) for s, m in zip(smiles, [46.07, 45.08])])

    async def decide(payload, _):
        if payload['observations']:
            assert payload['verified_selection'] == ['CCN']
            return finish(payload['observations'][0]['id'])
        proposal = plan(('property_calculator', {'smiles': smiles}))
        proposal.arguments['condition'] = condition(smiles=smiles, threshold=45.5, operator='<', action='select')
        return proposal

    result = asyncio.run(run(state, Model(decide), tools))
    assert result['status'] == 'completed'
    assert tools.calls == [('property_calculator', {'smiles': smiles})]


@pytest.mark.parametrize('selected', ['CCN', 'CCO'])
def test_direct_catalog_continuation_still_checks_membership_before_dispatch(selected):
    import asyncio
    from src.agent.contracts.decision import ToolDecision
    from src.web.goal_planning import GoalState
    from tests.agent.test_goal_planning import Model, Tools, finish, plan, run
    smiles = ['CCO', 'CCN']
    tools = Tools()
    measure = ('property_calculator', {'smiles': smiles})
    tools.execute_hook = lambda step: dict(ok=True, message='checked', facts=(
        [dict(smiles=s, molecular_weight=m) for s, m in zip(smiles, [46.07, 45.08])]
        if step.tool_name == measure[0] else [dict(smiles=selected)]))
    async def decide(payload, _):
        seen = payload['observations']
        if len(seen) == 2:
            return finish(*(row['id'] for row in seen))
        if seen:
            return ToolDecision(version='1', action='tool', tool_name='drug_likeness_assessment',
                                arguments={'smiles': [selected]}, purpose='check the qualifying row')
        result = plan(measure)
        result.arguments['condition'] = condition(smiles=smiles, threshold=45.5, operator='<')
        return result
    state = GoalState('请比较 CCO、CCN 的分子量，把 45.5 Da > 分子量 当作入选条件。只给入选者检查 Lipinski。')
    result = asyncio.run(run(state, Model(decide), tools))
    assert (result['status'] == 'completed') == (selected == 'CCN')
    assert tools.calls == ([measure, ('drug_likeness_assessment', {'smiles': ['CCN']})]
                           if selected == 'CCN' else [measure])


@pytest.mark.parametrize('echo,expected', [(None, True), ('CCO', True), (['CCO'], True),
                                           ('CO', False), (['CO', 'CCO'], False)])
def test_subjects_come_from_the_server_and_model_echo_must_match(echo, expected):
    query = 'CCO 的分子量如果超过 40 Da 才检查 Lipinski。'
    proposal = condition(smiles=echo)
    if echo is None:
        del proposal['smiles']
    if expected:
        assert GoalCondition.bind(proposal, query, ['CCO']).smiles == ('CCO',)
    else:
        with pytest.raises(ValueError):
            GoalCondition.bind(proposal, query, ['CCO'])


@pytest.mark.parametrize('query', [
    '只对氢键受体数至少为 1 的候选做 Lipinski 检查。',
    'Run the Lipinski check only if the HBA count is at least 1.',
])
def test_count_filter_uses_verified_counts_and_order(query):
    proposed = condition(metric='hba', operator='>=', threshold=1, unit='count', smiles=['CO', 'C', 'CCN'])
    predicate = GoalCondition.bind(proposed, query, proposed['smiles'])
    rows = [dict(smiles=s, hba=count) for s, count in [('CO', 1), ('C', 0), ('CCN', 1)]]
    assert predicate.selected(rows) == ['CO', 'CCN']
    assert predicate.selected(list(reversed(rows))) is None


def test_preview_only_carries_a_named_operation_for_an_explicit_execution_continuation():
    first = GoalCondition.bind(condition(threshold=500), 'CCO 分子量若大于 500 Da 就查 Lipinski。', ['CCO'])
    preview = GoalCondition.bind(condition(action='select'), '改成 40 Da，会选中谁？', ['CCO'], first,
                                 direction={'operator': 'inherit', 'quote': '改成 40 Da'})
    assert preview.pending_action == 'drug_likeness_assessment'
    for request in ('那就查', '按这个条件检查一下。', '就给这些做吧'):
        assert not threshold_request(request, preview)
        with pytest.raises(ValueError):
            GoalCondition.bind(condition(), request, ['CCO'], preview)
    for request in ('不用查', '谢谢', '那就查下一个靶点', '能解释一下吗？'):
        assert not threshold_request(request, preview)
    assert not threshold_request('那就查')


def test_new_batch_does_not_expose_old_observations_to_pi():
    import asyncio
    from src.web.goal_planning import GoalState
    from tests.agent.test_goal_planning import Model, Tools, run, plan, finish

    tools = Tools()
    old = tools.bind('property_calculator', {'smiles': ['CCO']}, user_texts=['CCO'])
    previous = {old.key: dict(tool_name=old.tool_name, arguments=old.arguments,
                              ok=True, message='verified', facts=[dict(smiles='CCO', molecular_weight=46.07)])}
    prior = GoalCondition(**condition(smiles=('CCO',)))
    state = GoalState('换一批，若 CO 的分子量超过 40 Da 才查 Lipinski。', previous, previous_condition=prior)
    async def decide(payload, n):
        if n == 1:
            assert not payload['observations']
            assert 'previous_condition' not in payload
            step = plan(('property_calculator', {'smiles': ['CO']}))
            step.arguments['condition'] = condition(smiles=['CO'])
            return step
        return finish(payload['observations'][0]['id'])
    tools.execute_hook = lambda step: dict(ok=True, message='verified', facts=[dict(smiles='CO', molecular_weight=32.04)])
    assert asyncio.run(run(state, Model(decide), tools))['status'] == 'completed'


@pytest.mark.parametrize('intent,missing,calls', [('defer', False, []), ('preview', False, []), ('confirm', False, ['CCN']),
                                                   ('confirm', True, []), ('cancel', False, [])])
def test_filter_reply_uses_only_saved_rows(intent, missing, calls):
    import asyncio
    from src.web.goal_planning import GoalState
    from tests.agent.test_goal_planning import Model, Tools, run

    tools = Tools()
    subjects = ['CCO', 'CCN']
    prior = GoalCondition('molecular_weight', '<', 45.5, 'Da', 'select', tuple(subjects),
                          'drug_likeness_assessment')
    batch = tools.bind('property_calculator', {'smiles': subjects}, user_texts=subjects)
    record = dict(tool_name=batch.tool_name, arguments=batch.arguments, ok=True, message='verified',
                  facts=[dict(smiles='CCO', molecular_weight=46.07), dict(smiles='CCN', molecular_weight=45.08)])
    state = GoalState('回复上一轮', {} if missing else {batch.key: record},
                      previous_condition=prior, filter_reply=intent)
    tools.execute_hook = lambda step: dict(ok=True, message='verified', facts=[dict(smiles='CCN')])
    async def unexpected(*args):
        pytest.fail('已核验的预览和确认不应再次规划')
    answer = asyncio.run(run(state, Model(unexpected), tools))
    assert tools.calls == ([('drug_likeness_assessment', {'smiles': calls})] if calls else [])
    assert (answer['status'] == 'completed') != missing
    if intent in ('preview', 'defer'):
        assert state.condition.pending_action == 'drug_likeness_assessment' and 'CCN' in answer['text']
    else:
        assert not state.condition or not state.condition.pending_action


def test_revised_preview_and_failed_confirmation_reuse_only_the_revised_selection():
    import asyncio
    from src.web.goal_planning import GoalState
    from tests.agent.test_goal_planning import Model, Tools, finish, plan, run

    tools = Tools()
    subjects = ['CCO', 'CCN', 'CO']
    rule = 'drug_likeness_assessment'
    prior = GoalCondition('molecular_weight', '<', 45.5, 'Da', 'select', tuple(subjects), rule)
    batch = ('property_calculator', {'smiles': subjects})
    facts = [dict(smiles=s, molecular_weight=v) for s, v in zip(subjects, [46.07, 45.08, 32.04])]
    key = tools.bind(*batch, user_texts=subjects).key
    previous = {key: dict(tool_name=batch[0], arguments=batch[1], facts=facts, ok=True, message='verified')}

    async def decide(request, n):
        if n == 1:
            assert request['numeric_condition'] and request['preview_only']
            proposal = plan(batch)
            proposal.arguments['condition'] = condition(smiles=subjects, operator='<', threshold=40, action='select')
            return proposal
        return finish(*request['verified_plan_evidence_ids'])

    state = GoalState('分子量低于 40 Da 的，先给我看看名单，规则留到下一步。', previous,
                      previous_condition=prior, filter_reply='defer')
    answer = asyncio.run(run(state, Model(decide), tools))
    assert answer['status'] == 'completed' and state.condition.threshold == 40
    assert state.condition.selected(facts) == ['CO'] and state.condition.pending_action == rule
    assert not tools.calls

    async def unexpected(*args):
        pytest.fail('confirmation must use the checked table')

    for ok, status in [(False, 'partial'), (True, 'completed')]:
        state = GoalState('就给这些做吧', state.completed_observations,
                          previous_condition=state.condition, filter_reply='confirm')
        tools.execute_hook = lambda step: dict(ok=ok, message='checked' if ok else 'temporary failure',
                                               facts=[dict(smiles='CO')] if ok else [])
        result = asyncio.run(run(state, Model(unexpected), tools))
        assert result['status'] == status
        assert state.condition.pending_action == (None if ok else rule)
    assert tools.calls == [(rule, {'smiles': ['CO']})] * 2


@pytest.mark.parametrize('previous_op', [None, '>'])
def test_colloquial_direction_must_agree_with_this_turns_independent_read(previous_op):
    subjects = ['CCO', 'CCN']
    prior = GoalCondition(**condition(operator=previous_op, smiles=tuple(subjects))) if previous_op else None
    query = '改成分子量不到 45.5 Da 的才查 Lipinski。'
    proposed = condition(operator='<', threshold=45.5, smiles=subjects)
    if prior:
        with pytest.raises(ValueError):
            GoalCondition.bind({**proposed, 'operator': '>'}, query, subjects, prior)
    direction = {'operator': '<', 'quote': '不到 45.5 Da'}
    result = GoalCondition.bind(proposed, query, subjects, prior, direction=direction)
    rows = [dict(smiles='CCO', molecular_weight=46.069), dict(smiles='CCN', molecular_weight=45.085)]
    assert result.selected(rows) == ['CCN']
    for invalid in ({'operator': '>', 'quote': '不到 45.5 Da'},
                    {'operator': '<', 'quote': '小于 45.5 Da'}, {'operator': '<', 'quote': 'Lipinski'},
                    {'operator': '<', 'quote': '45.5 Da'}):
        with pytest.raises(ValueError):
            GoalCondition.bind(proposed, query, subjects, prior, direction=invalid)


def test_explicitly_keeping_direction_needs_a_previous_bound_condition():
    query = '方向照旧，门槛改成 46 Da。'
    direction = {'operator': 'inherit', 'quote': '方向照旧'}
    proposed = condition(operator='<', threshold=46)
    prior = GoalCondition(**condition(operator='<', smiles=('CCO',)))
    assert GoalCondition.bind(proposed, query, ['CCO'], prior, direction=direction).operator == '<'
    with pytest.raises(ValueError):
        GoalCondition.bind(proposed, query, ['CCO'], direction=direction)


def test_revised_condition_can_propose_only_the_remaining_rule_check():
    import asyncio
    import json
    from src.agent.contracts.decision import FinishDecision
    from src.web.goal_planning import GoalState
    from tests.agent.test_goal_planning import Model, Tools, finish, plan, run

    tools = Tools()
    subjects = ['CCO', 'CCN']
    measure = tools.bind('property_calculator', {'smiles': subjects}, user_texts=subjects)
    prior = GoalCondition(**condition(smiles=tuple(subjects)))
    facts = [dict(smiles='CCO', molecular_weight=46.069), dict(smiles='CCN', molecular_weight=45.085)]
    record = dict(tool_name=measure.tool_name, arguments=measure.arguments, facts=facts, ok=True, message='checked')
    state = GoalState('改成分子量不到 45.5 Da 的才查 Lipinski。', {measure.key: record}, previous_condition=prior)
    rules = ('drug_likeness_assessment', {'smiles': ['CCN']})
    async def decide(request, n):
        if 'query' in request:
            assert request == {'query': state.goal}
            return FinishDecision(version='1', action='finish', response_kind='chat', evidence_ids=[],
                                  text=json.dumps({'operator': '<', 'quote': '不到 45.5 Da'}))
        if n == 1:
            proposal = plan(rules)
            proposal.arguments['condition'] = condition(smiles=subjects, threshold=45.5, operator='<')
            return proposal
        return finish(*(row['id'] for row in request['observations']))
    tools.execute_hook = lambda step: dict(ok=True, message='checked', facts=[dict(smiles='CCN')])
    assert asyncio.run(run(state, Model(decide), tools))['status'] == 'completed'
    assert tools.calls == [rules]


@pytest.mark.parametrize('already_checked', [True, False])
def test_finish_review_cites_only_matching_receipts_and_waits_for_missing_rule(already_checked):
    import asyncio
    from src.web.goal_planning import GoalState
    from tests.agent.test_goal_planning import Model, Tools, finish, plan, run

    tools = Tools()
    subjects = ['CCO', 'CCN']
    props = ('property_calculator', {'smiles': subjects})
    rules = ('drug_likeness_assessment', {'smiles': ['CCO']})
    def record(step, facts):
        return dict(tool_name=step[0], arguments=step[1], facts=facts, ok=True, message='checked')
    obsolete = ('drug_likeness_assessment', {'smiles': ['CCN']})
    known = [(props, [dict(smiles='CCO', molecular_weight=46.069), dict(smiles='CCN', molecular_weight=45.085)]),
             (obsolete, [dict(smiles='CCN')])]
    if already_checked:
        known.append((rules, [dict(smiles='CCO')]))
    previous = {tools.bind(*step, user_texts=subjects).key: record(step, facts) for step, facts in known}
    state = GoalState('分子量大于 46 Da 才查 Lipinski。', previous,
                      previous_condition=GoalCondition(**condition(smiles=tuple(subjects))))
    tools.execute_hook = lambda step: dict(ok=True, message='checked', facts=[dict(smiles='CCO')])
    async def decide(request, n):
        if n == 1:
            assert 'verified_plan_evidence_ids' not in request
            # The planner can begin with the measurement table alone, even if the
            # requested check on its selected rows already has a reusable receipt.
            proposal = plan(props)
            proposal.arguments['condition'] = condition(threshold=46, smiles=subjects)
            return proposal
        if not already_checked and n == 2:
            assert 'verified_plan_evidence_ids' not in request
            return plan(rules)
        assert request['verified_plan_evidence_ids'] == ['p1', 'p3' if already_checked else 'r1']
        return finish(*request['verified_plan_evidence_ids'])
    model = Model(decide)
    assert asyncio.run(run(state, model, tools))['status'] == 'completed'
    assert len(model.inputs) == (2 if already_checked else 3)
    assert tools.calls == ([] if already_checked else [rules])


def test_conditional_plan_does_not_dispatch_an_unrequested_catalog_tool():
    import asyncio
    from src.web.goal_planning import GoalState
    from tests.agent.test_goal_planning import Model, Tools, plan, run, PROPERTY, TARGET

    state = GoalState('项目代号 P06276。若 CCO 分子量高于 40 Da，才查 Lipinski。')
    tools = Tools()
    async def decide(payload, n):
        proposed = plan(TARGET, PROPERTY)
        proposed.arguments['condition'] = condition()
        return proposed
    result = asyncio.run(run(state, Model(decide), tools, calls=2))
    assert not tools.calls and result['status'] != 'completed'


def test_displayed_filter_explains_selection_only_for_its_own_batch():
    from src.web.displayed_science import catalog, read_displayed
    from src.web.web_business import WebTurnProjection

    rows = [dict(smiles='CCO', molecular_weight=46.07), dict(smiles='CCN', molecular_weight=45.08)]
    cutoff = GoalCondition(**condition(operator='<', threshold=45.5, smiles=('CCO', 'CCN')))
    table = dict(rows=rows, session_id='a', trace_id='t', evidence_id='r1', tool_version='v1')
    entry = dict(batch_property_evidence=table, conditional_goal=dict(session_id='a', condition=cutoff,
                 table=('t', 'r1')))
    view = WebTurnProjection('为什么这次换成第二个？请引用刚才的分子量。', 'a', [entry])
    assert catalog(view)['descriptors']['filter']['operator'] == '<'
    read = dict(source='descriptors', operation='selection_basis', positions=[2], scope='existing', remaining='')
    answer = read_displayed(view, read)
    assert answer['status'] == 'completed'
    assert all(x in answer['content'] for x in ('第 2 项 CCN', '45.08', '45.5', '符合'))
    assert 'descriptors' not in catalog(WebTurnProjection(view.query, 'b', [entry]))
    view = WebTurnProjection(view.query, 'a', [dict(entry, batch_property_evidence=dict(table, trace_id='new'))])
    assert 'filter' not in catalog(view)['descriptors']


@pytest.mark.parametrize('query', [
    'Use Lipinski if the molecular weight of CCO is not greater than 40 Da.',
    '如果 CCO 的分子量没有超过 40 Da，则检查 Lipinski。',
])
def test_negated_comparator_does_not_authorize_inverse_membership(query):
    assert GoalCondition.bind(condition(operator='<='), query, ['CCO']).operator == '<='
    with pytest.raises(ValueError):
        GoalCondition.bind(condition(operator='>'), query, ['CCO'])


def test_prohibition_in_execution_clause_does_not_authorize_a_check():
    query = "If the molecular weight of CCO is above 40 Da, don't check Lipinski."
    with pytest.raises(ValueError):
        GoalCondition.bind(condition(), query, ['CCO'])
