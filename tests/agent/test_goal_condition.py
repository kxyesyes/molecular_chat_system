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
    preview = GoalCondition.bind(condition(action='select'), '改成 40 Da，会选中谁？', ['CCO'], first)
    for request in ('那就查', '按这个条件检查一下。', '现在执行'):
        assert threshold_request(request, preview)
        assert GoalCondition.bind(condition(), request, ['CCO'], preview).action == 'drug_likeness_assessment'
        with pytest.raises(ValueError):
            GoalCondition.bind(condition(threshold=41), request, ['CCO'], preview)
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
