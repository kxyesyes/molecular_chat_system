import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from src.agent.contracts.decision import FinishDecision, ToolDecision
from src.agent.decision_transport import DecisionResponse
from src.web.goal_planning import GoalState, run_goal


@pytest.mark.parametrize('initial_dependency', [True, False])
def test_model_can_bind_a_rule_to_an_ordered_table_before_a_winner_exists(initial_dependency):
    query = '请给 CCO 和 CCN 做一张分子量从小到大的表。排头的那一行单独交去做 Lipinski，这两部分都给我。'
    smiles = ['CCO', 'CCN']
    measurement = ('property_calculator', {'smiles': smiles})
    check = ('drug_likeness_assessment', {'smiles': ['CCN']})
    tools = Tools()
    def observed(step):
        facts = ([dict(smiles=s, molecular_weight=v) for s, v in zip(smiles, [46.07, 45.08])]
                 if step.tool_name == measurement[0] else [dict(smiles='CCN')])
        return dict(ok=True, message='verified', facts=facts)
    tools.execute_hook = observed
    async def decide(payload, _):
        observations = payload['observations']
        if not observations:
            proposed = plan(measurement)
            if initial_dependency:
                proposed.arguments['dependency'] = dict(field='molecular_weight', order='min', display_order='ascending',
                                                       subject_ids=['smiles:1', 'smiles:2'])
            return proposed
        if len(observations) == 1:
            return plan(measurement, check)
        return finish(*(row['id'] for row in observations))

    model = Model(decide, scope='lightest', display='ascending', authorize_slots=permit_rank(query))
    result = asyncio.run(run(GoalState(query), model, tools))
    assert [r['original_message'] for r in model.requests if 'subject_slots' in r] == [query]
    assert tools.calls == [measurement, check]
    assert result['status'] == 'completed'
    assert result['text'].index('| 2 | `CCN`') < result['text'].index('| 1 | `CCO`')
    assert tools.calls[0][1]['smiles'] == ['CCO', 'CCN']


@pytest.mark.parametrize('operator,limit,raw,shown,expected', [
    ('>', 500, 46.069, 46.07, []),
    ('>', 40, 46.069, 46.07, ['CCO']),
    ('>', 46, 46, 46, []),
    ('>=', 46, 46, 46, ['CCO']),
    ('>', 46, 46.004, 46, ['CCO']),
    ('>', 46, None, 46, None),
])
def test_threshold_condition_controls_dispatch_and_finish(operator, limit, raw, shown, expected):
    state = GoalState(f'计算 CCO 的分子量，如果分子量 {operator} {limit} Da 才检查 Lipinski。')
    tools = Tools()
    row = dict(smiles='CCO', molecular_weight=shown)
    if raw is not None:
        row['raw_properties'] = {'molecular_weight': raw}
    tools.execute_hook = lambda step: dict(ok=True, message='verified', facts=(
        [row] if step.tool_name == PROPERTY[0] else [dict(smiles='CCO', lipinski_violations=0)]))
    async def decide(payload, n):
        if 'filter_message' in payload:
            return ToolDecision(version='1', action='tool', tool_name='filter_intent', purpose='Review scope',
                                arguments=dict(intent='apply', rule_ref='Lipinski', execution_request='检查', data_use='allow_new',
                                               direction={'matches': 'keep'}))
        if not payload['observations']:
            proposed = plan(PROPERTY)
            proposed.arguments['condition'] = dict(metric='molecular_weight', operator=operator, threshold=limit,
                unit='Da', action='drug_likeness_assessment', smiles=['CCO'])
            return proposed
        if expected and len(payload['observations']) == 1:
            return plan(PROPERTY, RULES)
        return finish(*(r['id'] for r in payload['observations']))
    result = asyncio.run(run(state, Model(decide), tools))
    assert tools.calls == ([PROPERTY, RULES] if expected else [PROPERTY])
    assert result['status'] == ('partial' if expected is None else 'completed'), result
    if expected == []:
        assert '跳过' in result['text']


@pytest.mark.parametrize('query,action', [
    ('只根据已有数据，若 CCO 的分子量大于 40 Da，才检查 Lipinski。','drug_likeness_assessment'),
    ('如果 CCO 的分子量大于 40 kDa 才查 Lipinski。','drug_likeness_assessment'),
    ('如果 CCO 的分子量大于 40 Da，会选中谁？只想看名单，不要检查 Lipinski。','drug_likeness_assessment'),
])
def test_conditional_request_cannot_authorize_new_work_without_evidence_or_matching_units(query, action):
    state = GoalState(query)
    tools = Tools()
    tools.execute_hook = lambda step: dict(ok=True, message='verified', facts=[
        dict(smiles='CCO', molecular_weight=46.07, raw_properties={'molecular_weight': 46.069})])
    async def decide(payload, n):
        proposed = plan(PROPERTY, RULES)
        proposed.arguments['condition'] = dict(metric='molecular_weight', operator='>', threshold=40,
            unit='Da', action=action, smiles=['CCO'])
        return proposed
    answer = asyncio.run(run(state, Model(decide), tools, calls=3))
    assert tools.calls == [] and answer['status'] != 'completed'


PROPERTY = ("property_calculator", {"smiles": ["CCO"]})


def test_invalid_conditional_proposal_gets_one_actionable_repair_without_dispatch():
    state = GoalState('如果 CCO 分子量超过 500 Da 才查 Lipinski')
    tools = Tools()

    async def decide(payload, n):
        if 'filter_message' in payload:
            return ToolDecision(version='1', action='tool', tool_name='filter_intent', purpose='Review scope',
                arguments=dict(intent='apply', rule_ref='Lipinski', execution_request='查', data_use='allow_new',
                               direction=dict(operator='>', quote='超过 500 Da')))
        attempt = plan(PROPERTY)
        attempt.arguments['condition'] = dict(metric='molecular_weight', operator='>', threshold=505,
                                              unit='Da', action='drug_likeness_assessment', smiles=['CCO'])
        return attempt

    model = Model(decide)
    result = asyncio.run(run(state, model, tools))
    assert len(model.inputs) == 3 and model.inputs[0]['filter_message'] == state.goal
    assert '条件' in model.inputs[2]['feedback']
    assert result['status'] == 'not_calculated'
    assert '条件' in result['text']
    assert tools.calls == []

RULES = ("drug_likeness_assessment", {"smiles": ["CCO"]})
TARGET = ("target_database_search", {"uniprot_id": "P06276"})


@pytest.fixture(autouse=True)
def controlled_scheduler(request, monkeypatch):
    if request.node.name == "test_official_pi_drives_the_whole_goal_until_verified_finish":
        return
    from src.web import goal_planning
    class Scheduler:
        async def run(self, options, *, request_model, execute_tool):
            for _ in range(options["maxModelCalls"]):
                response = await request_model({"messages": [{"role": "user", "content": options["prompt"]}]})
                if (await execute_tool(response["toolCall"])).get("terminate"):
                    return {"runtime": "pi", "terminated": True}
            pytest.fail("goal did not finish within the Pi budget")
    monkeypatch.setattr(goal_planning, "PiRuntimeBridge", Scheduler)


def plan(*steps):
    return ToolDecision(version="1", action="tool", tool_name="plan_goal",
        arguments={"steps": [{"tool_name": name, "arguments": args} for name, args in steps]},
        purpose="choose the relevant checks")


def finish(*ids):
    return FinishDecision(version="1", action="finish", response_kind="scientific",
        text="INVENTED molecular weight: 99999", evidence_ids=list(ids))


class Model:
    def __init__(self, decide, *, scope=None, display=None, difference=None, measurements=None,
                 verify=None, authorize_slots=None):
        self.authorize_slots = authorize_slots
        self.verify = verify
        self.measurements = measurements
        self.difference = difference
        self.scope, self.display = scope, display
        self.decisions = decide
        self.inputs = []
        self.requests = []
        self.revision_plan = None
        self.revision_scope = None

    async def decide(self, messages, **kwargs):
        self.requests.append(json.loads(messages[-1]["content"]))
        if 'Task: review_execution_scope.' in messages[0]['content']:
            scope = dict(intent='ordinary')
            if self.authorize_slots and 'subject_slots' in self.requests[-1]:
                assert not {'subjects', 'goal_tools', 'plan', 'background_clauses'} & self.requests[-1].keys()
                scope = self.authorize_slots(self.requests[-1])
                if 'selection' in scope:
                    decision = ToolDecision(version='1', action='tool', tool_name='review_stages',
                                            purpose='Verify both stages', arguments=scope)
                    return DecisionResponse(decision, None, 'scope', {})
            elif self.verify and 'revision_context' not in self.requests[-1]:
                assert 'Check especially for any missing restriction' in messages[0]['content']
                assert not {'subjects', 'goal_tools', 'plan'} & self.requests[-1].keys()
                scope = self.verify(self.requests[-1]['original_message'])
            if self.revision_scope and 'revision_context' in self.requests[-1]:
                scope = (self.revision_scope(self.requests[-1]['original_message'])
                         if callable(self.revision_scope) else dict(self.revision_scope))
            if self.revision_plan and 'revision_context' in self.requests[-1]:
                scope.update(self.revision_plan['steps'][0])
                if 'report' in self.revision_plan:
                    scope['report'] = self.revision_plan['report']
            return DecisionResponse(FinishDecision(version='1', action='finish', response_kind='chat',
                text=json.dumps(scope), evidence_ids=[]), None, 'scope', {})
        current = json.loads(messages[-1]["content"])
        if 'goal_tools' in current and self.measurements is not None:
            decision = ToolDecision(version='1', action='tool', tool_name='plan_goal',
                                    purpose='interpret', arguments=self.measurements)
            return DecisionResponse(decision, None, "measurements", {})
        if current.get('review_difference') and self.difference:
            decision = FinishDecision(version='1', action='finish', response_kind='chat',
                                      text=self.difference, evidence_ids=[])
            return DecisionResponse(decision, None, "difference", {})
        if 'rule_request' in current and self.scope:
            from src.agent.planning.request_parsing import positive_intent_text
            args = dict(selection=self.scope, quote=positive_intent_text(current['rule_request']).strip('，'))
            if self.display:
                args['display_order'] = self.display
            decision = ToolDecision(version='1', action='tool', tool_name='rule_scope',
                                    purpose='Interpret the rule scope', arguments=args)
            return DecisionResponse(decision, None, "scope", {})
        self.inputs.append(current)
        decision = await self.decisions(current, len(self.inputs))
        return DecisionResponse(decision, None, "c1", {})


@pytest.mark.parametrize('fresh', [False, True])
def test_property_refresh_uses_whole_request_before_recalculating_existing_rows(monkeypatch, fresh):
    from src.agent.tooling.factory import build_tool_registry
    from src.agent.tools.property_calculator import PropertyCalculator
    from src.web.goal_tools import GoalTools

    calculator = PropertyCalculator()
    registry = build_tool_registry([calculator])
    calls = []
    run_calculation = calculator.calculate_properties
    def counted(smiles, **kwargs):
        calls.append(smiles)
        return run_calculation(smiles, **kwargs)
    monkeypatch.setattr(calculator, 'calculate_properties', counted)
    try:
        tools = GoalTools(registry)
        old, new = ['CCO', 'CCN'], ['CCO', 'CCN', 'CO']
        request = ('把 CCO、CCN、CO 从头独立跑一遍性质。' if fresh else
                   '沿用 CCO、CCN 的性质，加一行 CO，给我完整的表。')
        prior = GoalState('计算 CCO、CCN 的性质')
        prior.session_id, prior.trace_id = 'owner', 'prior'
        async def original(payload, turn):
            return plan((PROPERTY[0], {'smiles': old})) if turn == 1 else finish(payload['observations'][0]['id'])
        assert asyncio.run(run(prior, Model(original, difference='none'), tools))['status'] == 'completed'
        calls.clear()
        current = GoalState(request, prior.completed_observations)
        current.session_id, current.trace_id = 'owner', 'current'
        async def followup(payload, turn):
            if payload.get('review_descriptor_refresh'):
                assert payload['goal'] == request and payload['verified_smiles'] == old
                return FinishDecision(version='1', action='finish', response_kind='chat',
                    text='refresh' if fresh else 'reuse', evidence_ids=[])
            if turn == 1:
                # Both actually occur in the user text. Only one authorizes redoing old rows.
                return plan((PROPERTY[0], {'smiles': new, 'refresh_request': '从头独立跑一遍' if fresh else 'CCO'}))
            record = next(r for r in payload['observations'] if r['arguments']['smiles'] == new)
            return finish(*(record.get('evidence_ids') or [record['id']]))
        result = asyncio.run(run(current, Model(followup, difference='none'), tools))
        assert calls == (new if fresh else ['CO'])
        assert result['status'] == 'completed', result
        assert [row['smiles'] for row in next(iter(current.completed_observations.values()))['facts']] == new
    finally:
        registry.close()


def test_expanding_and_reordering_rdkit_table_uses_each_physical_row_and_cites_its_source(monkeypatch):
    from src.agent.tools.property_calculator import PropertyCalculator
    from src.agent.tooling.factory import build_tool_registry
    from src.web.goal_tools import GoalTools

    calculator = PropertyCalculator()
    calculate = calculator.calculate_properties
    calls = []
    def counted(smiles, **kwargs):
        calls.append(smiles)
        return calculate(smiles, **kwargs)
    monkeypatch.setattr(calculator, 'calculate_properties', counted)
    registry = build_tool_registry([calculator])
    tools = GoalTools(registry)
    try:
        previous = {}
        for trace, order, expected in [('first', ['CCO'], ['CCO']), ('more', ['CCO', 'CCN'], ['CCN']),
                                      ('reorder', ['CCN', 'CCO', 'CCN'], [])]:
            state = GoalState('计算 ' + '、'.join(order) + ' 的 logP', previous)
            state.session_id, state.trace_id = 'owner', trace
            before = len(calls)
            async def decide(payload, turn):
                if turn == 1:
                    return plan(('property_calculator', {'smiles': order}))
                record = next(r for r in payload['observations'] if r['arguments']['smiles'] == order)
                ids = record['evidence_ids'] if 'evidence_ids' in record else [record['id']]
                if len(set(ids)) > 1 and turn == 2:
                    return finish(ids[0])
                return finish(*ids)
            model = Model(decide, difference='none')
            answer = asyncio.run(run(state, model, tools))
            assert calls[before:] == expected
            assert answer['status'] == 'completed', answer
            assert len(state.receipts) == bool(expected)
            previous = state.completed_observations
            record, = previous.values()
            assert [r['smiles'] for r in record['facts']] == order
            if trace == 'first':
                original = record['facts'][0]['raw_properties']
                continue
            assert 'rejected' in model.inputs[-1]['feedback'].lower()
            assert [s['trace_id'] for s in record['row_sources']] == [
                'first' if smiles == 'CCO' else 'more' for smiles in order]
            assert all(s['position'] == 1 for s in record['row_sources'])
            assert next(r for r in record['facts'] if r['smiles'] == 'CCO')['raw_properties'] == original
    finally:
        registry.close()


@pytest.mark.parametrize('revised', [False, True])
def test_adaptive_property_expansion_consumes_only_the_missing_input_in_a_single_goal(revised):
    from src.agent.tools.property_calculator import PropertyCalculator
    from src.agent.tooling.factory import build_tool_registry
    from src.web.goal_tools import GoalTools

    registry = build_tool_registry([PropertyCalculator()])
    try:
        tools = GoalTools(registry)
        state = GoalState('先看 CCO 的性质，再考虑 CCN，比一下两者的 logP。')
        state.session_id, state.trace_id = 'owner', 'one-goal'
        async def decide(payload, turn):
            if turn == 1:
                return plan(PROPERTY)
            if turn == 2:
                return plan(('property_calculator', {'smiles': ['CCN', 'CCO'] if revised else ['CCO', 'CCN']}))
            return finish(*payload['observations'][-1]['evidence_ids'])
        async def progress(revision, phase, *args):
            if revised and revision == 1 and phase == 'observed':
                state.revise('现在按 CCN、CCO 的顺序列出 logP。')
        model = Model(decide, difference='none', measurements=dict(metrics=['logp'], checks=[]) if revised else None,
                      verify=approval('CCN、CCO', 'logp') if revised else None)
        answer = asyncio.run(run(state, model, tools, progress=progress))
        assert answer['status'] == 'completed', (answer, [p['feedback'] for p in model.inputs])
        assert [r['provenance']['input_digest'] for r in state.receipts] == [
            tools.bind('property_calculator', {'smiles': [s]}, user_texts=[s]).key for s in ['CCO', 'CCN']]
        record, = state.completed_observations.values()
        assert [s['evidence_id'] for s in record['row_sources']] == (['r2', 'r1'] if revised else ['r1', 'r2'])
    finally:
        registry.close()


@pytest.mark.parametrize('case', ['replace', 'hypothetical', 'missing_row', 'wrong_order', 'clipped_scope'])
def test_waiting_batch_change_binds_the_reviewed_original_request_and_order(case):
    from src.agent.tools.property_calculator import PropertyCalculator
    from src.agent.tooling.factory import build_tool_registry
    from src.web.goal_tools import GoalTools

    registry = build_tool_registry([PropertyCalculator()])
    try:
        tools = GoalTools(registry)
        initial = GoalState('比较 CCO、CCN 的 logP')
        initial.trace_id, initial.session_id = 'first', 'owner'
        async def start(payload, turn):
            return plan((PROPERTY[0], {'smiles': ['CCO', 'CCN']})) if turn == 1 else finish('r1')
        assert asyncio.run(run(initial, Model(start, difference='none'), tools))['status'] == 'completed'
        order = ['CCN', 'CO']
        key, = initial.completed_observations
        goal = '这轮名单我定了，按 CCN、CO 这个次序列出 logP。'
        if case == 'hypothetical':
            goal = '假如把名单写成 CCN、CO，原表里比较轻的是谁？暂时还是留着原单。'
        pending = (key, '等我挑一个再查规则。')
        state = GoalState(goal, initial.completed_observations, pending)
        state.trace_id, state.session_id = 'next', 'owner'
        async def choose(payload, turn):
            if not payload.get('review_candidate_change') and turn == 1:
                proposal = plan((PROPERTY[0], {'smiles': order}))
                proposal.arguments['replace_candidate_batch'] = True
                return proposal
            if payload.get('review_candidate_change'):
                assert payload['goal'] == goal and not payload['observations'] and not payload['plan']
                if case == 'hypothetical':
                    return plan(('candidate_view', {'field': 'molecular_weight', 'show': 'min'}))
                values = order[::-1] if case == 'wrong_order' else order[:1] if case == 'missing_row' else order
                proposal = plan((PROPERTY[0], {'smiles': values}))
                proposal.arguments['replace_candidate_batch'] = {'request_ref': goal[4:] if case == 'clipped_scope' else goal}
                return proposal
            record = payload['observations'][-1]
            return finish(*(record.get('evidence_ids') or [record['id']]))
        answer = asyncio.run(run(state, Model(choose, difference='none'), tools))
        if case == 'replace':
            assert answer['status'] == 'completed' and len(state.receipts) == 1
            assert state.receipts[0]['provenance']['input_digest'] == tools.bind(
                PROPERTY[0], {'smiles': ['CO']}, user_texts=['CO']).key
            assert state.next_candidate_question is None
            record, = state.completed_observations.values()
            assert [r['smiles'] for r in record['facts']] == order
        else:
            assert answer['status'] == 'waiting_for_input' and state.receipts == []
            assert state.next_candidate_question == pending
            if case == 'hypothetical':
                assert '第 2 个 CCN' in answer['text']
    finally:
        registry.close()


@pytest.mark.parametrize('kind,show', [('unrounded', 'max'), ('unrounded', 'min'), ('legacy', 'max'),
                                       ('tie', 'min')])
def test_waiting_candidate_extreme_uses_the_precision_of_the_verified_observation(kind, show):
    from rdkit import Chem
    from rdkit.Chem import Crippen
    values = ['Cc1cc(O)cc(F)c1', 'CCc1cc(N)cc(OC)c1']
    if kind == 'tie':
        values = ['N[C@](F)(Cl)Br', 'N[C@@](F)(Cl)Br']
    raw = [Crippen.MolLogP(Chem.MolFromSmiles(s)) for s in values]
    assert (raw[0] == raw[1]) == (kind == 'tie')
    facts = [dict(smiles=s, logp=round(v, 3), units={}) for s, v in zip(values, raw)]
    assert facts[0]['logp'] == facts[1]['logp']
    if kind != 'legacy':
        for row, value in zip(facts, raw):
            row['raw_properties'] = {'logp': value}
    tools = Tools()
    args = {'smiles': values}
    key = tools.bind(PROPERTY[0], args, user_texts=values).key
    previous = {key: dict(tool_name=PROPERTY[0], arguments=args, ok=True, facts=facts, message='verified')}
    state = GoalState('比较表中两行的 logP。', previous, (key, '待选'))
    async def decide(payload, turn):
        return plan(('candidate_view', {'field': 'logp', 'show': show}))
    answer = asyncio.run(run(state, Model(decide), tools, calls=1))
    assert answer['status'] == 'waiting_for_input' and not tools.calls
    text = answer['text'].split('\n\n')[0]
    if kind == 'unrounded':
        winner = (max if show == 'max' else min)(range(2), key=raw.__getitem__)
        assert values[winner] in text and values[1-winner] not in text
    else:
        assert all(s in text for s in values)
        assert ('无法区分' if kind == 'legacy' else '并列') in text


def test_waiting_replacement_keeps_the_choice_when_no_model_budget_remains_for_review():
    tools = Tools()
    args = {'smiles': ['CCO', 'CCN']}
    key = tools.bind(PROPERTY[0], args, user_texts=args['smiles']).key
    record = dict(tool_name=PROPERTY[0], arguments=args, ok=True,
                  facts=[dict(smiles=s) for s in args['smiles']], message='verified')
    pending = (key, '选择后再执行')
    state = GoalState('把当前名单更新为 CCN、CO。', {key: record}, pending)
    async def propose(payload, turn):
        change = plan((PROPERTY[0], {'smiles': ['CCN', 'CO']}))
        change.arguments['replace_candidate_batch'] = True
        return change
    answer = asyncio.run(run(state, Model(propose), tools, calls=1))
    assert answer['status'] == 'waiting_for_input' and state.next_candidate_question == pending
    assert state.model_requests == 1 and not tools.calls and not state.receipts


def test_duplicated_smiles_does_not_validate_changed_evidence_in_a_different_position():
    from copy import deepcopy
    from src.agent.tools.property_calculator import PropertyCalculator
    from src.agent.tooling.factory import build_tool_registry
    from src.web.goal_tools import GoalTools

    registry = build_tool_registry([PropertyCalculator()])
    try:
        tools = GoalTools(registry)
        step = (PROPERTY[0], {'smiles': ['CCO', 'CCO']})
        previous = {}
        for trace in ('initial', 'retry'):
            state = GoalState('列出 CCO、CCO 的 logP', previous)
            state.session_id, state.trace_id = 'owner', trace
            async def decide(payload, turn):
                if turn == 1:
                    return plan(step)
                record = payload['observations'][-1]
                return finish(*(record.get('evidence_ids') or [record['id']]))
            assert asyncio.run(run(state, Model(decide, difference='none'), tools))['status'] == 'completed'
            record, = state.completed_observations.values()
            assert all(row['logp'] < 0 for row in record['facts'])
            previous = deepcopy(state.completed_observations)
            prior, = previous.values()
            prior['facts'][1]['logp'] = 9999
    finally:
        registry.close()


@pytest.mark.parametrize('case', ['ordinary', 'other_owner', 'old_backend', 'old_adapter', 'changed_fact',
                                  'refresh', 'failure'])
def test_ordinary_descriptor_row_replans_only_from_current_physical_evidence(monkeypatch, case):
    from src.agent.tools.property_calculator import PropertyCalculator
    from src.agent.tooling.factory import build_tool_registry
    from src.web.goal_delivery import inherit_property_batch
    from src.web.goal_tools import GoalTools
    from src.web.property_comparison import accepted_property_evidence

    calculator = PropertyCalculator()
    registry = build_tool_registry([calculator])
    try:
        tools = GoalTools(registry)
        adapter = registry.resolve('property_calculator')
        item = adapter.execute({'query': 'CCO'})
        result = dict(trace_id='original', tool_result_sequence=[
            dict(tool_name=item.tool_name, status='succeeded', success=True, data=item.data,
                 quality={'validated': True, 'evidence_id': 'receipt'},
                 provenance=dict(tool_name=item.tool_name, tool_version=adapter.spec.version,
                                 input_digest='original-input', fallback_used=False, demo_mode=False))])
        saved = accepted_property_evidence(result, '计算 CCO 的 logP', 'owner')
        if case == 'old_backend':
            saved['row_sources'][0]['backend_version'] = 'retired'
        elif case == 'old_adapter':
            saved['tool_version'] = 'retired'
        elif case == 'changed_fact':
            saved['descriptor_row']['raw_properties']['logp'] = 145
        owner = 'other' if case == 'other_owner' else 'owner'
        order = ['CCO', 'CCN']
        query = ('重新计算' if case == 'refresh' else '计算') + ' CCO、CCN 的 logP'
        state = GoalState(query)
        state.session_id, state.trace_id = owner, 'new'
        inherit_property_batch(state, [{'property_evidence': saved}], owner, tools)
        assert not state.previous  # The prior row cannot authorize a new subject or old plan.
        calls = []
        calculate = calculator.calculate_properties
        def counted(smiles, **kwargs):
            calls.append(smiles)
            return None if case == 'failure' else calculate(smiles, **kwargs)
        monkeypatch.setattr(calculator, 'calculate_properties', counted)
        async def decide(payload, turn):
            if payload.get('review_descriptor_refresh'):
                assert case == 'refresh' and payload['verified_smiles'] == ['CCO']
                return FinishDecision(version='1', action='finish', response_kind='chat', text='refresh', evidence_ids=[])
            if turn == 1:
                return plan(('property_calculator', dict(smiles=order,
                            **({'refresh_request': '重新计算'} if case == 'refresh' else {}))))
            record = payload['observations'][-1]
            if case == 'failure':
                from src.agent.contracts.decision import ClarifyDecision
                return ClarifyDecision(version='1', action='clarify', question='请核对未完成的输入。',
                                       missing_fields=['goal'])
            return finish(*(record.get('evidence_ids') or [record['id']]))
        answer = asyncio.run(run(state, Model(decide, difference='none'), tools))
        assert calls == (['CCN'] if case in {'ordinary', 'failure'} else order)
        assert answer['status'] == ('partial' if case == 'failure' else 'completed'), answer
        if case == 'failure':
            assert '第 2 项 CCN' in answer['text'] and 'CCO' in answer['text']
        if case == 'ordinary':
            from src.web.property_rows import table_record
            from src.web.displayed_science import read_displayed
            from src.web.web_business import WebTurnProjection
            record, = state.completed_observations.values()
            table = table_record(record, owner, state.trace_id)
            assert table.get('view_id') and 'evidence_id' not in table
            view = WebTurnProjection('第二个的 logP 是多少？', owner, [{'batch_property_evidence': table}])
            reply = read_displayed(view, dict(source='descriptors', scope='existing', operation='values',
                                              positions=[2], fields=['logp'], remaining=''))
            assert reply['status'] == 'completed'
            selected = view.entry['property_evidence']
            assert selected['trace_id'] == 'new' and selected['evidence_id'] == 'r1'
    finally:
        registry.close()


class Tools:
    catalog = {name: dict(description=name) for name, _ in (PROPERTY, RULES, TARGET)}

    def __init__(self):
        self.calls = []
        self.version = 1
        self.execute_hook = None

    def bind(self, name, arguments, *, user_texts):
        if name not in self.catalog:
            raise ValueError("not allowed")
        return SimpleNamespace(key=json.dumps([name, arguments, self.version]), arguments=arguments,
                               tool_name=name, version=self.version)

    def execute(self, step, *, dispatch_guard=None):
        if dispatch_guard and not dispatch_guard():
            return None
        self.calls.append((step.tool_name, step.arguments))
        if self.execute_hook:
            return self.execute_hook(step)
        return {"ok": True, "message": "verified " + step.tool_name, "facts": {"value": 46.07}}


@pytest.mark.parametrize("repeat_error", [False, True])
def test_repair_malformed_native_plan_before_dispatch(repeat_error):
    from src.agent.contracts import AgentErrorCode, AgentExecutionError

    class Provider:
        calls = 0

        async def decide(self, messages, **kwargs):
            self.calls += 1
            request = json.loads(messages[-1]["content"])
            if self.calls > 1 and not repeat_error:
                if self.calls == 2:
                    assert "invalid_decision_json" in request["feedback"]
                    return DecisionResponse(plan(PROPERTY), None, "p1", {})
                return DecisionResponse(finish(request["observations"][0]["id"]), None, "p2", {})
            return DecisionResponse(None, AgentExecutionError(AgentErrorCode.INVALID_OUTPUT, "invalid plan",
                {"reason": "invalid_decision_json"}), None, {"mode": "native", "native_response_shape": {
                    "call_count": 1, "content_present": False, "function_name_valid": True, "call_id_valid": True}})

    model, tools = Provider(), Tools()
    result = asyncio.run(run(GoalState("inspect CCO"), model, tools))
    assert (result["status"], len(tools.calls), model.calls) == (
        ("not_calculated", 0, 2) if repeat_error else ("completed", 1, 3))


async def run(state, model, tools, progress=None, **budget):
    async def quiet(*args):
        pass
    return await run_goal(state, model=model, mode="native", tools=tools, progress=progress or quiet,
        cancelled=lambda: False, input_limit=20000,
        max_model_requests=budget.get("calls", 8), max_tool_attempts=budget.get("tools", 5))


@pytest.mark.parametrize('kind', ['concept', 'measurement', 'mixed', 'prediction', 'labelled_mixed'])
def test_goal_activity_intent_precedes_domain_dispatch(kind):
    from src.agent.tooling.factory import build_tool_registry
    from src.web.goal_tools import GoalTools
    from tests.agent.test_browser_evidence_followup import SyntheticActivity, prediction

    measurement = '实验记录的 IC50 是 25 nM，换成 pIC50'
    prediction_clause = '预测 CCO 对 BuChE 的活性'
    if kind == 'labelled_mixed':
        kind = 'mixed'
        prediction_clause = '用模型估一下乙醇（SMILES 为 CCO）对 BuChE 的 pIC50'
    concept = '不要做预测，只解释 pIC50 与浓度变化方向相反的原因'
    query = {'concept': concept, 'measurement': measurement, 'prediction': prediction_clause,
             'mixed': measurement + '；同时' + prediction_clause}[kind]
    explanation = '摩尔浓度取负的常用对数，浓度越小，pIC50 越大。'
    async def decide(request, n):
        if n == 2:
            assert kind == 'mixed' and not activity.calls
            return confirm_conversion(request, query, '25 nM')
        assert n == 1 and request['query'] == query
        if kind == 'concept':
            return FinishDecision(version='1', action='finish', response_kind='chat',
                                  evidence_ids=[], text=explanation)
        arguments = {}
        if kind in ('measurement', 'mixed'):
            arguments['measurement'] = dict(quantity='IC50', reading='25 nM', output='pIC50')
        if kind == 'prediction':
            arguments['prediction'] = prediction_clause
        elif kind == 'mixed':
            arguments.update(prediction='同时' + prediction_clause, prediction_requires=[])
        return ToolDecision(version='1', action='tool', tool_name='interpret_activity',
                            purpose='辨别实验记录与新预测', arguments=arguments)

    activity = SyntheticActivity([prediction('CCO', 4.3)])
    registry = build_tool_registry([activity])
    try:
        state = GoalState(query)
        answer = asyncio.run(run(state, Model(decide), GoalTools(registry)))
        assert answer['status'] == 'completed', answer
        assert state.model_requests == 1 + int(kind == 'mixed')
        assert len(activity.calls) == (1 if kind in ('prediction', 'mixed') else 0)
        assert [r['tool_name'] for r in state.receipts] == [activity.name] * len(activity.calls)
        if kind in ('prediction', 'mixed'):
            from src.agent.tools.activity_input import parse_activity_input
            from src.agent.tools.base_tool import BaseMolecularTool
            _, values, target = parse_activity_input(activity.calls[0], BaseMolecularTool('test', ''))
            assert values == ['CCO'] and target == 'BuChE'
            assert '4.3' in answer['text'] and 'BuChE' in answer['text'] and '预测' in answer['text']
        if kind in ('measurement', 'mixed'):
            assert '7.6021' in answer['text'] and '25' in answer['text']
        if kind == 'concept':
            assert answer['text'] == explanation
    finally:
        registry.close()


def test_goal_is_available_with_only_activity_prediction_registered():
    from src.web.goal_delivery import goal_available
    assert goal_available({'activity_predictor'})


@pytest.mark.parametrize('second_target', ['PDE', 'EGFR', None])
def test_goal_mixed_prediction_preserves_all_requested_targets(second_target):
    from src.agent.tooling.factory import build_tool_registry
    from src.web.goal_tools import GoalTools
    from tests.agent.test_activity_quantity_chat import interpret
    from tests.agent.test_browser_evidence_followup import SyntheticActivity, prediction

    measured = '实验 IC50 是 25 nM，请换成 pIC50'
    quoted_prediction = '预测 CCN 对 BuChE 的 pIC50'
    if second_target:
        query = f'{measured}；同时{quoted_prediction}，以及对 {second_target} 的 pIC50。'
    else:
        query = f'{quoted_prediction}；另外，{measured}。'

    measurement = dict(quantity='IC50', reading='25 nM', output='pIC50')
    async def decide(request, n):
        if n == 1:
            assert request['query'] == query
            return interpret(measurement=measurement, prediction=quoted_prediction)
        assert n == 2 and second_target is None and not activity.calls
        assert request == dict(clauses=[quoted_prediction + '；', '另外，', '实验 IC50 是 25 nM，', '请换成 pIC50。'],
                               completed_conversion=measurement)
        assert ''.join(request['clauses']) == query
        return FinishDecision(version='1', action='finish', response_kind='chat', evidence_ids=[],
                              text=json.dumps(dict(operation='activity_predictor',
                                                   roles=['task', 'converted', 'converted', 'converted'])))

    activity = SyntheticActivity([prediction('CCN', 4.8)])
    registry = build_tool_registry([activity])
    try:
        state = GoalState(query)
        model = Model(decide)
        answer = asyncio.run(run(state, model, GoalTools(registry)))
        assert '7.6021' in answer['text'], answer
        assert state.next_candidate_question is None
        assert len(model.requests) == (1 if second_target else 2)
        if second_target:
            assert answer['status'] == 'partial' and not activity.calls and not state.receipts, answer
            assert '4.8' not in answer['text']
        else:
            assert answer['status'] == 'completed' and len(activity.calls) == len(state.receipts) == 1
            assert '4.8' in answer['text'] and 'BuChE' in answer['text']
            from src.agent.tools.activity_input import parse_activity_input, requested_activity_endpoint
            from src.agent.tools.base_tool import BaseMolecularTool
            _, rows, target = parse_activity_input(activity.calls[0], BaseMolecularTool('test', ''))
            assert rows == ['CCN'] and target == 'BuChE'
            assert requested_activity_endpoint(activity.calls[0]) == 'pIC50'
    finally:
        registry.close()


@pytest.mark.parametrize('kind', ['mixed', 'repeat', 'bare_repeat', 'schema_then_finish', 'concept', 'reading_concept'])
def test_goal_quantity_rechecks_a_numeric_finish_before_dispatch(kind):
    from src.agent.contracts import AgentErrorCode, AgentExecutionError
    from src.agent.tooling.factory import build_tool_registry
    from src.web.goal_tools import GoalTools
    from tests.agent.test_browser_evidence_followup import SyntheticActivity, prediction

    measurement = '实验 IC50 大于 25 nM，换算成 pIC50'
    prediction_clause = '预测 CCO 对 BuChE 的 pIC50'
    query = {
        'mixed': measurement + '；另外' + prediction_clause,
        'concept': '只解释 pIC50 定义中以 10 为底的含义',
        'reading_concept': '报告的 IC50 是 25 nM。我关心的是概念：为什么 pIC50 越大，对应的半数抑制浓度越小？',
    }.get(kind, measurement)
    explanation = 'pIC50 使用以十为底的负常用对数。'
    wrong = FinishDecision(version='1', action='finish', response_kind='chat', evidence_ids=[],
                           text='换算结果是 9.87654。' if kind == 'bare_repeat' else 'pIC50 = 9.87654。')
    prompts, approvals = [], []

    class Provider:
        async def decide(self, messages, **kwargs):
            if 'Task: review_single_operation.' in messages[0]['content']:
                assert kind == 'mixed' and len(prompts) == 2 and not activity.calls
                approval = confirm_conversion(json.loads(messages[-1]['content']), query, '大于 25 nM')
                approvals.append(query)
                return DecisionResponse(approval, None, 'conversion-scope', {})
            prompts.append(messages)
            assert json.loads(messages[-1]['content'])['query'] == query
            if kind == 'schema_then_finish' and len(prompts) == 1:
                error = AgentExecutionError(AgentErrorCode.INVALID_OUTPUT, 'invalid plan', {'reason': 'invalid_decision_json'})
                return DecisionResponse(None, error, None, {'mode': 'native', 'native_response_shape': {
                    'call_count': 1, 'content_present': False, 'function_name_valid': True, 'call_id_valid': True}})
            if kind == 'concept':
                choice = FinishDecision(version='1', action='finish', response_kind='chat',
                                        text=explanation, evidence_ids=[])
            elif kind == 'mixed' and len(prompts) == 2:
                choice = ToolDecision(version='1', action='tool', tool_name='interpret_activity',
                    arguments={'measurement': dict(quantity='IC50', reading='大于 25 nM', output='pIC50'),
                               'prediction': '另外' + prediction_clause, 'prediction_requires': []},
                    purpose='完成实验换算和所请求的新预测')
            else:
                choice = wrong
            return DecisionResponse(choice, None, 'intent', {})

    activity = SyntheticActivity([prediction('CCO', 4.3)])
    registry = build_tool_registry([activity])
    try:
        state = GoalState(query)
        answer = asyncio.run(run(state, Provider(), GoalTools(registry)))
        assert len(prompts) == (1 if kind == 'concept' else 2)
        assert approvals == ([query] if kind == 'mixed' else [])
        assert state.model_requests == len(prompts) + len(approvals)
        assert len(activity.calls) == int(kind == 'mixed')
        assert '9.87654' not in answer['text']
        if kind == 'concept':
            assert answer == {'status': 'completed', 'text': explanation}
        else:
            first, second = [p[0]['content'] for p in prompts]
            assert second.startswith(first) and len(second) > len(first)
            assert '9.87654' not in second
            if kind == 'mixed':
                assert answer['status'] == 'completed'
                assert all(value in answer['text'] for value in ('< 7.6021', '4.3', 'CCO'))
            elif kind == 'bare_repeat':
                assert answer['status'] == 'partial' and '7.6021' not in answer['text'] and not state.receipts
            elif kind == 'reading_concept':
                text = answer['text']
                assert answer['status'] == 'completed' and not state.receipts, answer
                assert all(word in text for word in ('pIC50', '负', '对数', '浓度', '越大'))
                assert ('越低' in text or '越小' in text) and '7.6021' not in text
            else:
                assert answer['status'] == 'completed' and '< 7.6021' in answer['text'] and not state.receipts
    finally:
        registry.close()


def test_stale_quantity_finish_preserves_the_correction_for_the_current_goal():
    from tests.agent.test_activity_quantity_chat import interpret

    old_goal = 'IC50 是 40 nM，换算成 pIC50'
    current_goal = 'IC50 是 25 nM，换算成 pIC50'
    state = GoalState(old_goal)
    tools = Tools()
    tools.activity_available = False

    async def decide(request, index):
        if index == 1:
            assert request['query'] == old_goal
            state.revise(current_goal)
        else:
            assert request['query'] == current_goal
        if index < 3:
            return FinishDecision(version='1', action='finish', response_kind='chat',
                                  text='换算得 9.87654。', evidence_ids=[])
        return interpret(measurement={'quantity': 'IC50', 'reading': '25 nM', 'output': 'pIC50'})

    model = Model(decide)
    answer = asyncio.run(run(state, model, tools))
    assert state.model_requests == len(model.requests) == 4 and not tools.calls
    assert len(model.inputs) == 3 and model.requests[1]['original_message'] == current_goal
    assert model.requests[1]['revision_context']['previous_goals'] == [old_goal]
    assert answer['status'] == 'completed' and '7.6021' in answer['text'] and '9.87654' not in answer['text']


def test_goal_revision_to_a_concept_uses_only_the_new_question():
    from src.agent.tooling.factory import build_tool_registry
    from src.web.goal_tools import GoalTools
    from tests.agent.test_browser_evidence_followup import SyntheticActivity, prediction

    first = '预测 CCO 对 BuChE 的活性'
    concept = '改成只解释 pIC50 中的负号'
    explanation = '负号使浓度升高时 pIC50 下降。'
    state = GoalState(first)
    async def decide(request, n):
        assert request['query'] == (first if n == 1 else concept)
        assert set(request) == {'query', 'prediction_available'}
        if n == 1:
            return ToolDecision(version='1', action='tool', tool_name='interpret_activity',
                                arguments={'prediction': first}, purpose='请求新预测')
        return FinishDecision(version='1', action='finish', response_kind='chat',
                              text=explanation, evidence_ids=[])
    async def progress(revision, phase, *args):
        if revision == 1 and phase == 'observed':
            state.revise(concept)

    activity = SyntheticActivity([prediction('CCO', 4.3)])
    registry = build_tool_registry([activity])
    try:
        answer = asyncio.run(run(state, Model(decide), GoalTools(registry), progress))
        assert answer == {'status': 'completed', 'text': explanation}
        assert len(activity.calls) == len(state.receipts) == 1
        assert state.receipts[0]['revision'] == 1
    finally:
        registry.close()


@pytest.mark.parametrize('field', ['solubility', '水溶解度', 'Aqueous Solubility', 'Solubility_AqSolDB'])
def test_aliases_in_an_admet_projection_do_not_block_other_scientific_steps(field):
    from src.admet.predictor import ADMETPredictor
    from src.agent.tooling.factory import build_tool_registry
    from src.agent.tools.property_calculator import PropertyCalculator
    from src.web.goal_tools import GoalTools
    from test_admet_ai_integration import FakeBackend

    values = ['CCO', 'CCN']
    registry = build_tool_registry([PropertyCalculator(), ADMETPredictor(backend=FakeBackend())])
    async def decide(current, turn):
        if len(current['observations']) < 2:
            return plan(('property_calculator', {'smiles': values}),
                        ('admet_predictor', {'smiles': values, 'endpoints': [field]}))
        return finish(*(row['id'] for row in current['observations']))

    try:
        state = GoalState('比较 CCO、CCN 的分子量，并预测水溶解度。')
        result = asyncio.run(run(state, Model(decide), GoalTools(registry)))
        assert [r['tool_name'] for r in state.receipts] == ['property_calculator', 'admet_predictor']
        assert result['status'] == 'partial' and '未返回可用预测' in result['text']
        assert all(s in result['text'] for s in ['46.07', '45.08', '水溶解度'])
    finally:
        registry.close()


def test_bad_endpoint_gets_one_specific_repair_then_stops_without_scientific_dispatch():
    from src.admet.predictor import ADMETPredictor
    from src.agent.tooling.factory import build_tool_registry
    from src.web.goal_tools import GoalTools
    from test_admet_ai_integration import FakeBackend

    registry = build_tool_registry([ADMETPredictor(backend=FakeBackend())])
    async def decide(current, turn):
        return plan(('admet_predictor', {'smiles': ['CCO'], 'endpoints': ['UnrequestedPredictor']}))

    try:
        model = Model(decide)
        state = GoalState('请预测 CCO 的水溶解度。')
        answer = asyncio.run(run(state, model, GoalTools(registry), calls=6))
        assert len(model.inputs) == 2 and '端点' in model.inputs[1]['feedback']
        assert 'Solubility_AqSolDB' in model.inputs[1]['feedback']
        assert not state.receipts and answer['status'] != 'completed'
    finally:
        registry.close()


def test_goal_can_choose_an_admet_batch_after_an_observation_and_recheck_its_source():
    from src.admet.predictor import ADMETPredictor
    from src.agent.tooling.factory import build_tool_registry
    from src.agent.tools.property_calculator import PropertyCalculator
    from src.web.goal_tools import GoalTools
    from test_admet_ai_integration import FakeBackend

    backend = FakeBackend()
    registry = build_tool_registry([PropertyCalculator(), ADMETPredictor(backend=backend)])
    tools = GoalTools(registry)
    values = ['CCN', 'CCO']
    props = ('property_calculator', {'smiles': values})
    predict = ('admet_predictor', {'smiles': values})
    async def decide(current, turn):
        if turn == 1:
            assert predict[0] in current['catalog']
            return plan(props)
        if turn == 2:
            assert current['observations'][0]['facts'][0]['molecular_weight'] < 46
            return plan(predict)
        assert len(current['observations']) == 2
        return finish('r1', 'r2')

    async def inspect_previous(current, turn):
        records = current['observations']
        assert {row['tool_name'] for row in records} == {'property_calculator'}
        return plan(props) if turn == 1 else finish(records[0]['id'])

    try:
        state = GoalState('比较 CCN、CCO 的分子量，并给出它们的 ADMET 预测。')
        answer = asyncio.run(run(state, Model(decide, difference='none'), tools))
        assert answer['status'] == 'completed' and 'HIA_Hou' in answer['text']
        assert '0.91' in answer['text'] and 'ADMET-AI' not in answer['text']
        prediction = next(r for r in state.completed_observations.values() if r['tool_name'] == 'admet_predictor')
        assert prediction['facts'][0]['admet']['model_name'] == 'ADMET-AI'
        backend.weights_id = 'sha256:' + 'f' * 64
        next_state = GoalState('再看 CCN、CCO 的分子量。', previous=state.completed_observations)
        result = asyncio.run(run(next_state, Model(inspect_previous, difference='none'), tools))
        assert result['status'] == 'completed' and 'HIA_Hou' not in result['text']
        assert backend.calls == [(values, ['molecule-001', 'molecule-002'])]
    finally:
        registry.close()


@pytest.mark.parametrize('project', [False, True], ids=['legacy', 'pi-projection'])
def test_goal_keeps_literal_admet_endpoint_on_unfamiliar_phrasing(project):
    from src.web.goal_planning import _bind_plan, _checked_report
    from src.web.goal_tools import BoundStep
    name = 'Half_Life_Obach'
    query = 'CCO 做 ADMET，我只要 Half_Life_Obach'
    tools = Tools()
    tools.catalog = {'admet_predictor': {'endpoint_ids': [name]}}
    tools.bind = lambda tool, args, **_: BoundStep(tool, '1', json.dumps(args), json.dumps(args), json.dumps(args))
    params = {'smiles': ['CCO']}
    if project:
        params['endpoints'] = [name]
    steps, _ = _bind_plan(plan(('admet_predictor', params)), tools, [query], 4, query)
    assert steps[0].arguments == {'smiles': ['CCO']}
    for validity, expected in [('valid', 'completed'), ('absent', 'partial'), ('out_of_range', 'partial')]:
        fields = {} if validity == 'absent' else {name: dict(value=3.5, unit='hr',
            task_type='regression', source='admet_ai_model', validity=validity)}
        fields['Other'] = dict(value=0.7, unit='-', task_type='classification', source='admet_ai_model')
        rows = [dict(smiles='CCO', admet=dict(prediction_method='admet_ai', model_name='ADMET-AI',
                    model_version='1.4', endpoints=fields))]
        answer = _checked_report(steps, {steps[0].key: dict(facts=rows, ok=True, revision=1)}, query=query)
        assert answer['status'] == expected and name in answer['text'] and 'Other' not in answer['text']
        assert ('3.5' in answer['text']) == (validity == 'valid')


def test_another_admet_field_reads_the_same_verified_prediction():
    from src.admet.predictor import ADMETPredictor
    from src.agent.tooling.factory import build_tool_registry
    from src.web.goal_tools import GoalTools
    from test_admet_ai_integration import FakeBackend
    backend = FakeBackend()
    backend.endpoint_info = {key: {} for key in ('Half_Life_Obach', 'HIA_Hou')}
    registry = build_tool_registry([ADMETPredictor(backend=backend)])
    tools = GoalTools(registry)

    def decisions(key, ref):
        async def decide(current, turn):
            if turn == 1:
                return plan(('admet_predictor', {'smiles': ['CCO'], 'endpoints': [key],
                                                 'endpoint_refs': {key: ref}}))
            if turn == 2:
                assert current['plan'][0]['arguments']['endpoints'] == [key]
                # Naming the same physical operation again while planning the remaining
                # work does not withdraw the verified endpoint obligation.
                return plan(('admet_predictor', {'smiles': ['CCO']}))
            return finish(current['observations'][0]['id'])
        return Model(decide)

    try:
        state = GoalState('CCO 做 ADMET，我只要 Half_Life_Obach')
        first = asyncio.run(run(state, decisions('Half_Life_Obach', 'Half_Life_Obach'), tools))
        assert first['status'] == 'partial' and '未返回可用预测' in first['text']
        following = GoalState('CCO 的 ADMET 我改看从肠道吸收那一栏。', previous=state.completed_observations)
        second = asyncio.run(run(following, decisions('HIA_Hou', '从肠道吸收'), tools))
        assert second['status'] == 'completed' and 'HIA_Hou' in second['text'] and '0.91' in second['text']
        assert 'Half_Life_Obach' not in second['text'] and not following.receipts
        assert backend.calls == [(['CCO'], ['molecule-001'])]
    finally:
        registry.close()


@pytest.mark.parametrize('query,fields,quotes', [
    ('CCO 做 ADMET，只要 Half_Life_Obach。', ['HIA_Hou'], {}),
    ('CCO 做 ADMET，只看从肠道吸收的情况。', ['Imagined_Endpoint'], {'Imagined_Endpoint': '从肠道吸收'}),
    ('CCO 做 ADMET，只看从肠道吸收的情况。', ['HIA_Hou'], {'HIA_Hou': '这句话不在目标里'}),
    ('CCO 做 ADMET，不要 HIA_Hou 的结果。', ['HIA_Hou'], {'HIA_Hou': 'HIA_Hou'}),
])
def test_an_admet_projection_is_bound_before_scientific_dispatch(query, fields, quotes):
    from src.web.goal_planning import _bind_plan
    tools = Tools()
    tools.catalog = {'admet_predictor': {'endpoint_ids': ['HIA_Hou', 'Half_Life_Obach']}}
    with pytest.raises(ValueError):
        _bind_plan(plan(('admet_predictor', {'smiles': ['CCO'], 'endpoints': fields, 'endpoint_refs': quotes})),
                   tools, [query], 3, query)


@pytest.mark.parametrize('second,expected', [('valid', 'completed'), ('absent', 'partial'),
    ('out_of_range', 'partial'), ('calculated', 'partial')])
def test_goal_shows_the_requested_prediction_at_the_end_of_a_long_endpoint_table(second, expected):
    from src.web.goal_planning import _checked_report
    name = 'Solubility_AqSolDB'
    table = {f'Other_{i}': dict(value=i, unit='-', task_type='regression', source='admet_ai_model')
             for i in range(48)}
    endpoint = dict(value=-1.25, unit='log(mol/L)', task_type='regression', source='admet_ai_model')
    rows = []
    for smiles, state in [('CCN', 'valid'), ('CCO', second)]:
        endpoints = dict(table)
        if state != 'absent':
            endpoints[name] = dict(endpoint)
            if state == 'calculated':
                endpoints[name]['source'] = 'rdkit_calculation'
            elif state == 'out_of_range':
                endpoints[name]['validity'] = 'out_of_range'
        rows.append(dict(smiles=smiles, admet=dict(prediction_method='admet_ai', model_name='ADMET-AI',
            model_version='1.4.0', endpoints=endpoints)))
    step = SimpleNamespace(key='admet', tool_name='admet_predictor')
    record = {'facts': rows, 'ok': True, 'revision': 1}
    answer = _checked_report([step], {step.key: record}, query='请预测 CCN、CCO 的水溶解度。')
    assert answer['status'] == expected
    text = answer['text']
    assert '水溶解度' in text and '-1.25 (log(mol/L)' in text
    assert 'ADMET-AI' not in text and '1.4.0' not in text
    assert text.index('CCN') < text.index('CCO')
    assert 'Other_0' not in text and '见明细' not in text
    if second == 'out_of_range':
        assert '超出物理范围' in text
    elif second != 'valid':
        assert '未返回可用预测' in text


@pytest.mark.parametrize("repair", [False, True])
def test_goal_finish_covers_original_operations_even_when_model_omits_rules(repair):
    state = GoalState("计算 CCO 的性质，并检查 Lipinski。")
    tools = Tools()

    async def decide(payload, n):
        if n == 1:
            return plan(PROPERTY)
        if n == 3 and repair:
            assert "drug_likeness_assessment" in payload["feedback"]
            return plan(PROPERTY, RULES)
        return finish(*(r["id"] for r in payload["observations"]))

    answer = asyncio.run(run(state, Model(decide), tools, calls=4))
    assert tools.calls == ([PROPERTY, RULES] if repair else [PROPERTY])
    assert answer["status"] == ("completed" if repair else "partial")
    assert "verified property_calculator" in answer["text"]
    if not repair:
        assert "类药" in answer["text"]


@pytest.mark.parametrize("legacy,wrong_metric", [(False, False), (True, False), (False, True)])
def test_goal_logp_difference_uses_verified_unrounded_pair(legacy, wrong_metric):
    from rdkit import Chem
    from rdkit.Chem import Crippen
    batch = (PROPERTY[0], {"smiles": ["CCO", "CCN"]})
    rows = []
    for smiles in batch[1]["smiles"]:
        value = Crippen.MolLogP(Chem.MolFromSmiles(smiles))
        row = dict(smiles=smiles, logp=round(value, 3))
        if not legacy:
            row['raw_properties'] = {'logp': value}
        rows.append(row)
    tools = Tools()
    tools.execute_hook = lambda step: dict(ok=True, message='verified', facts=rows)
    async def decide(payload, n):
        if n == 1 or (wrong_metric and n == 2):
            proposed = plan(batch)
            key = 'mass_difference' if wrong_metric and n == 1 else 'logp_difference'
            proposed.arguments[key] = dict(subject='max', reference='min')
            return proposed
        return finish('r1')
    answer = asyncio.run(run(GoalState('计算 CCO 和 CCN 的 logP 差值。'), Model(decide, difference='logp'), tools))
    assert tools.calls == [batch] and ' Da' not in answer['text']
    if legacy:
        assert answer['status'] == 'partial' and '原始' in answer['text']
    else:
        assert answer['status'] == 'completed'
        assert '0.0336' in answer['text']


@pytest.mark.parametrize("choice,legacy", [(0, False), (1, False), (1, True)])
def test_ranked_lipinski_uses_raw_logp_when_display_values_tie(choice, legacy):
    from rdkit import Chem
    from rdkit.Chem import Crippen
    smiles = ['Cc1cc(O)cc(F)c1', 'CCc1cc(N)cc(OC)c1']
    state = GoalState('比较 ' + ' 和 '.join(smiles) + '，只对 logP 较高的候选检查 Lipinski。')
    state.rule_dependency = dict(field='logp', order='max', smiles=smiles)
    batch, rules = (PROPERTY[0], dict(smiles=smiles)), (RULES[0], dict(smiles=[smiles[choice]]))
    rows = [dict(smiles=s, logp=1.840, raw_properties={'logp': Crippen.MolLogP(Chem.MolFromSmiles(s))}) for s in smiles]
    if legacy:
        for row in rows:
            del row['raw_properties']
        rows[0]['logp'] = 1.83  # Distinct display values alone cannot authorize the rule check.
    tools = Tools()
    tools.execute_hook = lambda step: dict(ok=True, message='verified', facts=rows if step.tool_name == batch[0] else [])
    async def decide(payload, n):
        if n == 1:
            return plan(batch)
        return plan(batch, rules) if n == 2 else finish('r1', 'r2')
    answer = asyncio.run(run(state, Model(decide), tools))
    allowed = choice == 1 and not legacy
    assert tools.calls == ([batch, rules] if allowed else [batch])
    assert (answer['status'] == 'completed') == allowed


@pytest.mark.parametrize('query, field, expected', [
    ('列出 CCO 和 CCN 的 logP，表名叫“差值”。', 'logp', None),
    ('表名叫“差值”。列出 CCO 和 CCN 的分子量。', 'mw', None),
    ('列出 CCO 和 CCN 的分子量，不要计算分子量差值。', 'mw', None),
    ('列出 CCO 和 CCN 的 logP，并计算它们的分子量差值', 'logp', '0.99 Da'),
    ('列出 CCO 和 CCN 的分子量，并计算两者的 logP 差值', 'mw', '0.0336'),
    ('Show logP and the difference in molecular weight for CCO and CCN.', 'logp', '0.99 Da'),
    ('Show molecular weight and the difference in their logP for CCO and CCN.', 'mw', '0.0336'),
    ('请计算 CCO 和 CCN 的 logP 差值，不要计算分子量差值。', 'logp', '0.0336'),
    ('请列出 CCO、CCN 的 logP，两端隔多远？', 'logp', '0.0336'),
])
def test_difference_metric_binds_to_the_requested_measurement(query, field, expected):
    batch = (PROPERTY[0], {'smiles': ['CCO', 'CCN']})
    tools = Tools()
    tools.execute_hook = lambda step: dict(ok=True, message='verified', facts=[
        dict(smiles=s, molecular_weight=w, logp=round(v, 3), raw_properties={'logp': v})
        for s, w, v in [('CCO', 46.07, -.0014), ('CCN', 45.08, -.035)]])
    scope = {None: 'none', '0.99 Da': 'molecular_weight', '0.0336': 'logp'}[expected]
    async def decide(payload, n):
        if n == 2:
            assert not tools.calls and payload == {'goal': query, 'review_difference': True}
            return FinishDecision(version='1', action='finish', response_kind='chat',
                                  text=scope, evidence_ids=[])
        if payload['observations']:
            return finish('r1')
        assert not tools.calls and n in (1, 3)
        proposal = plan(batch)
        proposal.arguments['report'] = dict(metrics=[field])
        if n == 3:
            key = 'logp_difference' if scope == 'logp' else 'mass_difference'
            assert expected and key in payload['feedback'] and payload['goal'] == query
            proposal.arguments[key] = dict(subject=1, reference=2)
        return proposal

    model = Model(decide)
    result = asyncio.run(run(GoalState(query), model, tools, calls=4))
    assert result['status'] == 'completed' and tools.calls == [batch], result
    assert len(model.inputs) == (4 if expected else 3)
    assert ('0.0336' in result['text']) == (expected == '0.0336')
    assert ('0.99 Da' in result['text']) == (expected == '0.99 Da')


def test_negated_difference_is_not_required_and_cannot_be_added_to_the_plan():
    batch = (PROPERTY[0], {'smiles': ['CCO', 'CCN']})
    tools = Tools()
    async def decide(payload, n):
        if payload.get('review_difference'):
            assert not tools.calls
            return FinishDecision(version='1', action='finish', response_kind='chat', text='none', evidence_ids=[])
        if not payload['observations']:
            proposed = plan(batch)
            if n == 1:
                proposed.arguments['mass_difference'] = dict(subject=1, reference=2)
            return proposed
        return finish('r1')
    answer = asyncio.run(run(GoalState('列出 CCO 和 CCN 的分子量，不要计算分子量差值。'), Model(decide), tools))
    assert answer['status'] == 'completed' and tools.calls == [batch]
    assert '相差' not in answer['text']


def test_logp_selectors_must_resolve_to_two_different_rows():
    from src.web.goal_planning import _logp_pair
    rows = [dict(smiles=s, raw_properties={'logp': v}) for s, v in [('CCO', -.0014), ('CCN', -.035)]]
    assert _logp_pair(rows, dict(subject=1, reference='max')) is None
    rows[1]['raw_properties']['logp'] = rows[0]['raw_properties']['logp']
    assert _logp_pair(rows, dict(subject='min', reference='max')) == ('CCO', 'CCN', 0)


@pytest.mark.parametrize('field,order', [('molecular_weight', 'max'), ('logp', 'min')])
def test_ranked_logp_request_rejects_a_different_model_condition(field, order):
    from src.web.default_tool_selection import bind_rule_dependency
    subjects = {'smiles:1': 'CCO', 'smiles:2': 'CCN'}
    with pytest.raises(ValueError):
        bind_rule_dependency(dict(field=field, order=order, subject_ids=list(subjects)),
                             subjects, '比较 CCO、CCN，只对 logP 较高的候选检查 Lipinski')


def test_goal_requires_original_batch_and_the_requested_difference():
    for query, step, expected in [
        ("列出 CCO、CCN 的分子量", PROPERTY, "CCN"),
        ("比较 CCO、CCN 的分子量，相差多少 Da？",
         (PROPERTY[0], {"smiles": ["CCO", "CCN"]}), "差"),
    ]:
        async def decide(payload, n):
            if payload.get('review_difference'):
                return FinishDecision(version='1', action='finish', response_kind='chat',
                                      text='molecular_weight', evidence_ids=[])
            if not payload["observations"]:
                return plan(step)
            return finish(*(r["id"] for r in payload["observations"]))
        tools = Tools()
        answer = asyncio.run(run(GoalState(query), Model(decide), tools, calls=3))
        assert answer["status"] != "completed"
        assert expected in answer["text"]


@pytest.mark.parametrize('verb, compare', [
    ('比较', ['mw']), ('只列', []), ('不要比较，只列', []), ('判断孰轻孰重，列出', ['mw']),
])
def test_goal_shows_the_requested_metrics_and_comparison_first(verb, compare):
    state = GoalState(f"请{verb} CCO 和 CCN 的分子量，并检查这两个分子的 Lipinski 规则。")
    batch = {'smiles': ['CCO', 'CCN']}
    tools = Tools()
    def actual(step):
        rows = ([{'smiles': s, 'molecular_weight': mw, 'logp': 2.0} for s, mw in zip(batch['smiles'], (46.07, 45.08))]
                if step.tool_name == PROPERTY[0] else [{'smiles': s, 'lipinski_violations': 0} for s in batch['smiles']])
        return dict(ok=True, facts=rows, message='QED 和 Veber 以及其他未要求的指标。')
    tools.execute_hook = actual
    async def decide(payload, n):
        report = dict(metrics=['mw'], compare=compare, rules=['lipinski'])
        if n == 1:
            proposal = plan((PROPERTY[0], batch), (RULES[0], batch))
            proposal.arguments['report'] = report
            return proposal
        assert payload['report'] == report
        return plan((RULES[0], batch)) if n == 2 else finish('r1', 'r2')
    answer = asyncio.run(run(state, Model(decide, scope='all'), tools))
    assert answer['status'] == 'completed' and len(tools.calls) == 2
    assert all(s in answer['text'] for s in ('CCO', 'CCN', '46.07', '45.08', 'Lipinski'))
    assert 'QED' not in answer['text'] and 'Veber' not in answer['text']
    first = answer['text'].splitlines()[0]
    if compare:
        assert all(s in first for s in ('CCO', 'CCN', '重', '0.99 Da'))
    else:
        assert '0.99' not in answer['text']
    assert any('logp' in row for r in state.completed_observations.values() for row in r['facts'])


def test_goal_delivers_requested_property_threshold_from_raw_evidence():
    state = GoalState("计算 CCO 的分子量，判断分子量 < 46.07 Da。")
    tools = Tools()
    tools.execute_hook = lambda step: {"ok": True, "message": "CCO：46.07 Da", "facts": [
        {"smiles": "CCO", "molecular_weight": 46.07, "raw_properties": {"molecular_weight": 46.069}}]}
    async def decide(payload, n):
        if n == 1:
            assert payload['filter_message'] == state.goal and not tools.calls
            return ToolDecision(version='1', action='tool', tool_name='filter_intent', purpose='Report the bound',
                                arguments={'intent': 'other'})
        assert 'numeric_condition' not in payload
        return plan(PROPERTY) if not payload['observations'] else finish("r1")
    answer = asyncio.run(run(state, Model(decide), tools))
    assert answer["status"] == "completed"
    assert "| \x60CCO\x60 | 分子量 < 46.07 Da | 满足 |" in answer["text"]


def test_goal_keeps_a_verified_original_step_when_model_replans_only_remaining_work():
    state, tools = GoalState("计算 CCO 的性质并检查 Lipinski。"), Tools()
    async def decide(payload, n):
        if n < 3:
            return plan(PROPERTY if n == 1 else RULES)
        return finish("r1", "r2")
    answer = asyncio.run(run(state, Model(decide), tools, calls=3))
    assert answer["status"] == "completed"
    assert tools.calls == [PROPERTY, RULES]
    assert all("verified " + name in answer["text"] for name, _ in tools.calls)


@pytest.mark.parametrize("goal,second", [
    ("先给我 CCO 的相对质量，再按口服小分子常用的五项限制过一遍。", RULES),
    ("计算 CCO、CCN 的分子量，按原顺序逐项报告。", (PROPERTY[0], {"smiles": ["CCN"]})),
])
def test_goal_replans_remaining_work_and_cites_each_verified_subject(goal, second):
    state, tools = GoalState(goal), Tools()
    tools.execute_hook = lambda step: {"ok": True, "facts": [],
        "message": f"verified {step.tool_name} for {step.arguments['smiles'][0]}"}

    async def decide(payload, n):
        if n == 1:
            return plan(PROPERTY, second)
        if n == 2:
            assert [r["arguments"] for r in payload["observations"]] == [PROPERTY[1]]
            return plan(second)
        if n == 3:
            return finish("r2")
        assert "r1" in payload["feedback"]
        return finish("r1", "r2")

    answer = asyncio.run(run(state, Model(decide), tools, calls=4))
    assert answer["status"] == "completed"
    assert tools.calls == [PROPERTY, second]
    assert [r["arguments"] for r in state.completed_observations.values()] == [PROPERTY[1], second[1]]
    messages = [f"verified {name} for {args['smiles'][0]}" for name, args in tools.calls]
    assert answer["text"].index(messages[0]) < answer["text"].index(messages[1])


@pytest.mark.parametrize("chosen,valid", [("CCO", True), ("CCCO", False)])
def test_replan_can_propose_only_the_rule_for_the_observed_lighter_subject(chosen, valid):
    batch = (PROPERTY[0], {"smiles": ["CCCO", "CCO"]})
    rule = (RULES[0], {"smiles": [chosen]})
    state = GoalState("比较 CCCO 和 CCO，较轻的那个查 Lipinski。")
    state.rule_dependency = {"field": "molecular_weight", "order": "min", "smiles": batch[1]["smiles"]}
    tools = Tools()
    tools.execute_hook = lambda step: {"ok": True, "message": "verified", "facts": (
        [{"smiles": "CCCO", "molecular_weight": 60.1}, {"smiles": "CCO", "molecular_weight": 46.07}]
        if step.tool_name == PROPERTY[0] else [{"smiles": chosen, "lipinski_violations": 0}])}

    async def decide(payload, n):
        if n == 1:
            return plan(batch)
        if n == 2:
            assert payload["observations"][0]["facts"][1]["smiles"] == "CCO"
            return plan(rule)
        return finish("r1", "r2")

    answer = asyncio.run(run(state, Model(decide), tools, calls=3))
    assert tools.calls == ([batch, rule] if valid else [batch])
    assert (answer["status"] == "completed") == valid


@pytest.mark.parametrize("scope", ["ranked", "wrong_order", "all"])
def test_goal_verifies_the_rule_subjects_from_the_request_and_observed_batch(scope):
    query = ("比较 CCO 和 CCN 的分子量，然后对两个分子都检查 Lipinski。" if scope == "all" else
             "请先比较 CCO 和 CCN 的分子量，只对实算较轻的那个检查 Lipinski，告诉我检查的是谁。")
    state, tools = GoalState(query), Tools()
    batch = (PROPERTY[0], {"smiles": ["CCO", "CCN"]})
    only_ccn = (RULES[0], {"smiles": ["CCN"]})
    weights = {"CCO": 46.069, "CCN": 45.085}
    def verified(step):
        return {"ok": True, "message": "verified", "facts": [
            {"smiles": s, "molecular_weight": weights[s]} if step.tool_name == PROPERTY[0] else
            {"smiles": s, "lipinski_violations": 0} for s in step.arguments["smiles"]]}
    tools.execute_hook = verified

    async def decide(payload, n):
        if n == 1:
            proposal = plan(batch)
            if scope != "all":
                proposal.arguments["dependency"] = {
                    "field": "molecular_weight", "order": "max" if scope == "wrong_order" else "min",
                    "subject_ids": ["smiles:1", "smiles:2"]}
            return proposal
        if n == 2:
            return plan(only_ccn)
        return finish("r1", "r2")

    ranked = scope != 'all'
    model = Model(decide, scope='lightest' if ranked else 'all',
                  authorize_slots=permit_rank(query) if ranked else None)
    answer = asyncio.run(run(state, model, tools, calls=4 + int(ranked)))
    grants = [r['original_message'] for r in model.requests if 'subject_slots' in r]
    assert grants == ([query] if ranked else [])
    assert state.model_requests == len(model.requests)
    assert len(model.requests) - len(grants) <= 4 and len(model.inputs) <= 3
    if scope == "ranked":
        assert (answer["status"], tools.calls) == ("completed", [batch, only_ccn])
    elif scope == "wrong_order":
        assert answer["status"] != "completed" and not tools.calls
    else:
        assert answer["status"] == "partial" and tools.calls == [batch]


@pytest.mark.parametrize('revision', ['direct', 'echo_difference', 'early_finish', 'wrong_order', 'wrong_winner'])
def test_native_rank_goal_can_measure_before_binding_the_followup(revision):
    state = GoalState('请先比较 CCO 和 CCN 的分子量，只对实算较轻的那个检查 Lipinski，告诉我检查的是谁。')
    batch = (PROPERTY[0], {'smiles': ['CCO', 'CCN']})
    rules = (RULES[0], {'smiles': ['CCN']})
    tools = Tools()
    rows = [{'smiles': 'CCO', 'molecular_weight': 46.069}, {'smiles': 'CCN', 'molecular_weight': 45.085}]
    tools.execute_hook = lambda step: dict(ok=True, message='verified',
        facts=rows if step.tool_name == PROPERTY[0] else [{'smiles': 'CCN', 'lipinski_violations': 0}])

    async def decide(payload, n):
        if n == 1:
            proposal = plan(batch)
            proposal.arguments['mass_difference'] = {'subject': 'min', 'reference': 'max'}
            return proposal
        if n == 4 or n == 3 and revision in ('direct', 'echo_difference'):
            return finish('r1', 'r2')
        assert tools.calls == [batch] and payload['observations'][0]['facts'] == rows
        if revision == 'direct':
            return plan(rules)
        if revision == 'echo_difference':
            proposal = plan(rules)
            proposal.arguments['mass_difference'] = {'subject': 'min', 'reference': 'max'}
            return proposal
        if n == 2 and revision == 'early_finish':
            return finish('r1')
        if n == 3:
            assert payload['feedback']
        proposal = plan((RULES[0], {'smiles': ['CCO']}) if n == 2 and revision == 'wrong_winner' else rules)
        proposal.arguments['dependency'] = {'field': 'molecular_weight',
            'order': 'max' if n == 2 and revision == 'wrong_order' else 'min',
            'subject_ids': ['smiles:1', 'smiles:2']}
        return proposal

    model = Model(decide, scope='lightest', difference='molecular_weight', authorize_slots=permit_rank(state.goal))
    answer = asyncio.run(run(state, model, tools, calls=7))
    grants = [r['original_message'] for r in model.requests if 'subject_slots' in r]
    assert grants == [state.goal]
    assert [r['goal'] for r in model.requests if r.get('review_difference')] == [state.goal]
    assert state.model_requests == len(model.requests)
    assert len(model.requests) - len(grants) <= 6
    assert len(model.inputs) == (3 if revision in ('direct', 'echo_difference') else 4)
    assert (answer['status'], tools.calls) == ('completed', [batch, rules]), answer
    assert [r['id'] for r in state.completed_observations.values()] == ['r1', 'r2']
    assert '0.984 Da' in answer['text']


@pytest.mark.parametrize('fault', ['invalid_position', 'version_change', 'other_revision'])
def test_followup_difference_needs_a_current_batch_and_bounded_repair(fault):
    query = '比较 CCO 和 CCN 的分子量，给较轻的那个查 Lipinski。'
    batch = (PROPERTY[0], {'smiles': ['CCO', 'CCN']})
    state, tools = GoalState(query), Tools()
    rows = [{'smiles': 'CCO', 'molecular_weight': 46.069}, {'smiles': 'CCN', 'molecular_weight': 45.085}]
    tools.execute_hook = lambda step: dict(ok=True, message='checked', facts=rows)
    async def decide(payload, n):
        if n == 1:
            return plan(batch)
        if n == 2 and fault == 'version_change':
            tools.version += 1
        proposal = plan((RULES[0], {'smiles': ['CCN']}))
        proposal.arguments['mass_difference'] = {'subject': 3 if fault == 'invalid_position' else 1, 'reference': 2}
        return proposal
    async def progress(revision, phase, *args):
        if revision == 1 and phase == 'observed' and fault == 'other_revision':
            state.revise(query + ' 再说明比较结果。')
    def authorize(request):
        if state.revision == 1:
            assert not tools.calls
            return permit_rank(query)(request)
        assert fault == 'other_revision' and state.revision == 2 and tools.calls == [batch]
        return permit_rank(query + ' 再说明比较结果。')(request)
    model = Model(decide, scope='lightest', authorize_slots=authorize,
                  measurements=dict(metrics=['mw'], checks=[dict(tool=RULES[0], scope='lightest')]))
    answer = asyncio.run(run(state, model, tools, progress, calls=16))
    assert answer['status'] != 'completed' and tools.calls == [batch]
    # Authorize each revision independently. Neither approval extends the repair loop.
    revised = fault == 'other_revision'
    scopes = [r['original_message'] for r in model.requests if 'revision_context' in r]
    assert scopes == ([state.goal] if revised else [])
    approvals = [r for r in model.requests if 'subject_slots' in r]
    assert [r['original_message'] for r in approvals] == [query] + ([state.goal] if revised else [])
    assert [r['subject_slots'] for r in approvals] == [{'smiles:1': 'CCO', 'smiles:2': 'CCN'}] * state.revision
    assert all('lightest' in r['rule_selections'] and 'selection' not in r for r in approvals)
    assert state.model_requests == len(model.requests) == (9 if revised else 5)
    assert len(model.inputs) == 3
    assert len(model.requests) - len(approvals) == (7 if revised else 4)
    assert len(model.requests) - len(approvals) - len(scopes) <= 3 + state.revision + int(revised)


@pytest.mark.parametrize('case', ['lighter', 'heavier', 'wrong_row', 'tie', 'stale', 'wrong_order', 'ambiguous'])
def test_single_rule_proposal_can_bind_directly_to_the_published_rank_operand(case):
    tools = Tools()
    batch = {'smiles': ['CCO', 'CCN']}
    key = tools.bind(PROPERTY[0], batch, user_texts=batch['smiles']).key
    values = [dict(smiles=s, molecular_weight=w) for s, w in zip(batch['smiles'], (46, 46 if case == 'tie' else 45))]
    prior = {key: dict(tool_name=PROPERTY[0], arguments=batch, ok=True, facts=values, message='verified',
                      source_trace_id='published', source_evidence_id='original')}
    query = '只给较轻的那个查 Lipinski，另一个沿用刚才的结果，标出你选中了谁。'
    if case in ('heavier', 'ambiguous'):
        query = query.replace('较轻', '较重' if case == 'heavier' else '较高')
    state = GoalState(query, prior)
    order = batch['smiles'][::-1] if case == 'wrong_order' else batch['smiles']
    state.rank_subjects = {f'smiles:{i}': s for i, s in enumerate(order, 1)}
    if case == 'stale':
        tools.version += 1
    proposed = (RULES[0], {'smiles': ['CCO' if case in ('heavier', 'wrong_row') else 'CCN']})
    async def decide(payload, n):
        return plan(proposed) if n == 1 else finish('p1', 'r1')
    answer = asyncio.run(run(state, Model(decide, scope={'heavier': 'heaviest', 'ambiguous': 'clarify'}.get(case, 'lightest')), tools, calls=3))
    valid = case in ('lighter', 'heavier')
    assert (answer['status'] == 'completed') is valid
    assert tools.calls == ([proposed] if valid else [])
    if valid:
        assert state.completed_observations[key]['source_evidence_id'] == 'original'
        assert len(state.receipts) == 1


def test_goal_uses_the_replacement_batch_when_the_plan_requests_a_comparison():
    state, tools = GoalState("计算 CCO、CCN 的分子量，相差多少 Da？"), Tools()
    batch = (PROPERTY[0], {"smiles": ["CCO", "CCN"]})
    weights = {"CCO": 46.07, "CCN": 45.08}
    tools.execute_hook = lambda step: {"ok": True, "message": "verified", "facts": [
        {"smiles": s, "molecular_weight": weights[s]} for s in step.arguments["smiles"]]}

    async def decide(payload, n):
        if n == 1:
            return plan(PROPERTY)
        if n == 2:
            proposal = plan(batch)
            proposal.arguments["mass_difference"] = {"subject": 1, "reference": 2}
            return proposal
        return finish("r2")

    answer = asyncio.run(run(state, Model(decide, difference='molecular_weight'), tools, calls=4))
    assert answer["status"] == "completed" and "0.99 Da" in answer["text"]
    assert [r["arguments"] for r in state.completed_observations.values()] == [batch[1]]


def test_goal_binds_each_requested_operation_and_rejects_excluded_checks():
    from src.web.default_tool_selection import requested_goal_checks
    query = "计算 CCO、CCN 的性质，只检查 CCN 的 Lipinski。"
    assert requested_goal_checks(query) == {PROPERTY[0]: ["CCO", "CCN"], RULES[0]: ["CCN"]}
    assert requested_goal_checks("列出 CCO、CCN、CCO 的分子量")[PROPERTY[0]] == ["CCO", "CCN", "CCO"]
    state, tools = GoalState("计算 CCO 的性质，不用检查 Lipinski。"), Tools()
    async def decide(payload, n):
        if n <= 2:
            return plan(PROPERTY, RULES) if n == 1 else plan(PROPERTY)
        return finish("r1")
    result = asyncio.run(run(state, Model(decide), tools))
    assert tools.calls == [PROPERTY] and result["status"] == "completed"
    assert state.model_requests == 3


@pytest.mark.parametrize("fault", ["none", "guess_first", "wrong_winner", "short_batch", "tie", "early_finish",
                                   "echo_ids", "echo_smiles", "echo_literal_ids", "echo_wrong_order", "echo_wrong_subjects"])
def test_automatic_goal_binds_conditional_rules_to_verified_property_batch(fault):
    batch = ("property_calculator", {"smiles": ["CCCO", "CCO"]})
    winner = ("drug_likeness_assessment", {"smiles": ["CCO"]})
    state = GoalState("先比较 CCCO、CCO，只检查较轻那个的类药性")
    state.rule_dependency = {"field": "molecular_weight", "order": "min", "smiles": ["CCCO", "CCO"]}
    tools = Tools()
    def result(step):
        facts = [{"smiles": "CCCO", "molecular_weight": 46.07 if fault == "tie" else 60.10},
                 {"smiles": "CCO", "molecular_weight": 46.07}]
        return {"ok": True, "message": "verified", "facts": facts if step.tool_name == batch[0] else []}
    tools.execute_hook = result

    async def decide(payload, n):
        if fault == "guess_first":
            return plan(winner)
        if fault == "short_batch":
            return plan(PROPERTY)
        if fault.startswith("echo") and n <= 2:
            proposed = plan(batch) if n == 1 else plan(batch, winner)
            rule = dict(state.rule_dependency)
            if fault != "echo_smiles":
                structures = rule.pop("smiles")
                rule["subject_ids"] = structures if fault == "echo_literal_ids" else ["smiles:1", "smiles:2"]
            if fault == "echo_wrong_order":
                rule["order"] = "max"
            if fault == "echo_wrong_subjects":
                rule["subject_ids"].reverse()
            proposed.arguments["dependency"] = rule
            return proposed
        if n == 1:
            return plan(batch)
        if fault == "early_finish":
            return finish("r1")
        if fault == "wrong_winner":
            return plan(batch, ("drug_likeness_assessment", {"smiles": ["CCCO"]}))
        if n == 2 or fault == "tie":
            return plan(batch, winner)
        return finish("r1", "r2")

    answer = asyncio.run(run(state, Model(decide), tools, calls=5))
    if fault in ("none", "echo_smiles", "echo_ids", "echo_literal_ids"):
        assert answer["status"] == "completed" and tools.calls == [batch, winner]
    else:
        assert answer["status"] != "completed"
        assert tools.calls == ([] if fault in ("short_batch", "guess_first", "echo_wrong_order", "echo_wrong_subjects") else [batch])
        if fault.startswith("echo_"):
            assert "比较条件" in answer["text"]
    assert state.rule_dependency == {"field": "molecular_weight", "order": "min", "smiles": ["CCCO", "CCO"]}


@pytest.mark.parametrize('change', ['repeat', 'new_order', 'missing_order', 'wrong_order',
                                    'unrelated', 'all_properties', 'all_rules', 'end_ranking', 'guessed_subset'])
def test_ranked_rule_scope_follows_the_revised_goal(change):
    original = '比较 CCCO、CCO，只看较轻那个的类药性。'
    batch = ('property_calculator', {'smiles': ['CCCO', 'CCO']})
    heavy = ('drug_likeness_assessment', {'smiles': ['CCCO']})
    full_rules = ('drug_likeness_assessment', batch[1])
    revised = {'repeat': original, 'unrelated': '改为查 UniProt P06276。',
               'all_properties': '不再比较，只给全批性质。', 'all_rules': '不再比较，给全批做类药规则检查。',
               'end_ranking': '不要只看较轻的那个了，给全批做类药规则检查。',
               'guessed_subset': '不再比较，给全批做类药规则检查。'}.get(change, '改为只看较重那个的类药性。')
    state = GoalState(original)
    state.rule_dependency = {'field': 'molecular_weight', 'order': 'min', 'smiles': batch[1]['smiles']}
    tools = Tools()
    tools.execute_hook = lambda step: {'ok': True, 'tool_version': step.version, 'message': step.tool_name, 'facts': [
        {'smiles': 'CCCO', 'molecular_weight': 60.10}, {'smiles': 'CCO', 'molecular_weight': 46.07}
    ] if step.tool_name == batch[0] else []}
    events = []

    async def progress(revision, phase, message, tool=None):
        events.append((revision, phase, tool))
        if revision == 1 and phase == 'observed':
            state.revise(revised)

    async def decide(request, n):
        if n == 1:
            return plan(batch)
        if n == 2:
            if change == 'repeat':
                return plan(batch, heavy)
            if change == 'missing_order':
                return plan(heavy)
            step = {'all_properties': batch, 'all_rules': full_rules, 'end_ranking': full_rules,
                    'unrelated': TARGET}.get(change, heavy)
            proposal = plan(batch, step) if change in ('new_order', 'wrong_order') else plan(step)
            rule = {'field': 'molecular_weight', 'order': 'max' if change == 'new_order' else 'min',
                    'subject_ids': ['smiles:1', 'smiles:2']} if change in ('new_order', 'wrong_order') else None
            proposal.arguments['dependency'] = rule
            return proposal
        current_names = {'unrelated': [TARGET[0]], 'all_properties': [batch[0]],
                         'all_rules': [full_rules[0]], 'end_ranking': [full_rules[0]]}
        return finish(*(r['id'] for r in request['observations']
                        if r['tool_name'] in current_names.get(change, [batch[0], heavy[0]])))

    model = Model(decide, difference='none',
        measurements=dict(metrics=['mw'], checks=[dict(tool=RULES[0], scope='lightest')]),
        scope={'repeat': 'lightest', 'new_order': 'heaviest', 'wrong_order': 'heaviest',
        'missing_order': 'clarify'}.get(change, 'all'))
    if change == 'unrelated':
        model.revision_scope = dict(intent='lookup', accession='P06276', fields=['structures'])
    if change in ('new_order', 'wrong_order', 'all_rules', 'end_ranking', 'guessed_subset'):
        quote = '较重那个' if model.scope == 'heaviest' else '全批'
        model.revision_scope = dict(intent='operations', metrics=[], steps=[
            dict(text=revised, inputs=quote, permission='allow', tool=RULES[0], source=1, selection=model.scope)])
    if change == 'missing_order':
        model.revision_scope = dict(intent='clarify', question='请确认要按什么条件选择候选？')
    result = asyncio.run(run(state, model, tools, progress, calls=5))
    if model.revision_scope and model.revision_scope['intent'] == 'operations':
        reviews = [p for p in model.requests if 'revision_context' in p]
        assert len(reviews) == 2 and len(model.inputs) >= 2
        for p in reviews:
            assert p['original_message'] == revised
            assert p['revision_context']['verified_inputs'] == [dict(tool=batch[0], arguments=batch[1])]
    if change in ('repeat', 'missing_order', 'wrong_order', 'guessed_subset'):
        assert result['status'] != 'completed' and tools.calls == [batch]
    else:
        assert result['status'] == 'completed'
        expected = {'new_order': [heavy], 'all_rules': [full_rules], 'end_ranking': [full_rules],
                    'all_properties': [], 'unrelated': [TARGET]}
        assert tools.calls == [batch, *expected[change]]
        if change in ('new_order', 'all_properties'):
            assert (2, 'reused', batch[0]) in events


@pytest.mark.parametrize('corrected', [False, True])
def test_ranked_goal_repairs_only_one_consecutive_invalid_plan(corrected):
    batch = ('property_calculator', {'smiles': ['CCCO', 'CCO']})
    state = GoalState('比较 CCCO 和 CCO，再对较轻的候选查规则')
    state.rule_dependency = {'field': 'molecular_weight', 'order': 'min', 'smiles': batch[1]['smiles']}
    tools = Tools()
    tools.execute_hook = lambda step: {'ok': True, 'message': 'verified', 'facts': [
        {'smiles': 'CCCO', 'molecular_weight': 60.1}, {'smiles': 'CCO', 'molecular_weight': 46.07}
    ] if step.tool_name == batch[0] else []}

    async def decide(prompt, n):
        if not corrected or n in (1, 3):
            return plan()
        if n in (2, 4):
            assert 'Plan rejected' in prompt['feedback']
            return plan(batch) if n == 2 else plan(batch, RULES)
        return finish('r1', 'r2')

    answer = asyncio.run(run(state, Model(decide), tools))
    if corrected:
        assert answer['status'] == 'completed' and tools.calls == [batch, RULES]
    else:
        assert state.model_requests == 2 and not tools.calls
        assert answer['status'] == 'not_calculated' and '请' in answer['text']


@pytest.mark.parametrize('approved', [True, False])
def test_goal_revision_during_real_worker_reuses_only_shared_verified_inputs(approved):
    async def scenario():
        state = GoalState("compare CCO and look up P06276")
        tools = Tools()
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        events = []
        def actual(step):
            if step.tool_name == PROPERTY[0]:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(4)
            return {"ok": True, "message": f"verified {step.tool_name}",
                    "facts": [dict(smiles='CCO', molecular_weight=46.07)] if step.tool_name == PROPERTY[0] else []}
        tools.execute_hook = actual
        async def decide(payload, n):
            if n == 1:
                return plan(PROPERTY, TARGET)
            assert payload["goal"] == state.goal and payload["revision"] == 2
            if n == 2:
                assert payload["observations"][0]["facts"] == [dict(smiles='CCO', molecular_weight=46.07)]
                return plan(PROPERTY, RULES)
            return finish(*(r["id"] for r in payload["observations"]))
        async def progress(*event):
            events.append(event)
        reviewed = []

        def verify(original):
            reviewed.append(original)
            if not approved:
                return dict(intent='pause')
            return dict(intent='operations', metrics=['mw'], metric_refs={'mw': 'properties'},
                        steps=[dict(text=original, inputs='CCO', permission='allow', shared=True)],
                        actions={PROPERTY[0]: 'properties', RULES[0]: 'replace structure lookup with drug-likeness'})

        model = Model(decide, verify=verify, measurements=dict(metrics=['mw'], checks=[dict(tool=RULES[0], scope='all')]))
        task = asyncio.create_task(run(state, model, tools, progress))
        await asyncio.wait_for(entered.wait(), 3)
        assert state.revise("Keep CCO properties, replace structure lookup with drug-likeness.") == 2
        release.set()
        result = await task
        assert reviewed == [state.goal]
        if not approved:
            assert tools.calls == [PROPERTY]
            assert result['status'] != 'completed' and '暂停' in result['text']
            return
        assert tools.calls == [PROPERTY, RULES]
        assert result["status"] == "completed" and "99999" not in result["text"]
        assert "46.07" in result["text"] and "verified drug_likeness_assessment" in result["text"]
        assert any(e[0:2] == (2, "reused") and e[3] == PROPERTY[0] for e in events)
        assert not any(e[0:2] == (1, "observed") for e in events)
    asyncio.run(scenario())

def test_unfiltered_admet_goal_keeps_technical_sources_in_the_record():
    from src.web.goal_planning import _checked_report

    endpoint = dict(value=0.12, unit='-', task_type='classification', source='admet_ai_model')
    row = dict(smiles='CCO', admet=dict(model_name='ADMET-AI', model_version='1.4.0',
               prediction_method='admet_ai', endpoints={'DILI': endpoint}))
    step = SimpleNamespace(key='admet', tool_name='admet_predictor')
    record = {'facts': [row], 'ok': True, 'revision': 1}
    result = _checked_report([step], {step.key: record}, query='请预测 CCO 的 ADMET。')
    assert result['status'] == 'completed'
    assert 'DILI' in result['text'] and '0.12' in result['text']
    assert all(s not in result['text'] for s in ('ADMET-AI', '1.4.0', 'admet_ai_model', '查看明细'))
    assert row['admet']['model_version'] == '1.4.0'


def test_unfiltered_admet_plan_can_recover_from_invented_endpoint_filters():
    from src.web.goal_admet import EndpointProjectionError, plan_endpoints

    query = '请预测 CCO 的完整 ADMET 性质。'
    with pytest.raises(EndpointProjectionError, match='省略 endpoints 和 endpoint_refs'):
        plan_endpoints(query, ['DILI'], {}, {'DILI'})
    assert plan_endpoints(query, [], {}, {'DILI'}) == ((), ())


@pytest.mark.parametrize("wrapped_position", [False, True])
def test_followup_comparison_uses_the_new_order_and_rejects_missing_rows(wrapped_position):
    async def scenario():
        tools = Tools()
        weights = {"CCO": 46.07, "CCN": 45.08}
        tools.execute_hook = lambda step: {
            "ok": True, "message": "verified", "facts": [
                {"smiles": s, "molecular_weight": weights[s]} for s in step.arguments["smiles"]]}
        previous = {}
        for order in (["CCO", "CCN"], ["CCN", "CCO"]):
            state = GoalState("compare " + " ".join(order), previous)
            async def choose(payload, n):
                if n == 1:
                    return plan(("property_calculator", {"smiles": order}))
                return finish(next(r["id"] for r in payload["observations"] if r["arguments"]["smiles"] == order))
            assert (await run(state, Model(choose, difference='none'), tools))["status"] == "completed"
            previous = state.completed_observations
            assert [r["arguments"]["smiles"] for r in previous.values()] == [order]

        state = GoalState("compare candidate 2 to the lightest", previous)
        async def compare(payload, n):
            if payload.get("review_difference"):
                assert n == 3 and payload == {"review_difference": True, "goal": state.goal}
                return FinishDecision(version='1', action='finish', response_kind='chat',
                                      text='molecular_weight', evidence_ids=[])
            record, = payload["observations"]
            if n == 4:
                return finish(record["id"])
            proposal = plan(("property_calculator", record["arguments"]))
            position = 3 if n == 1 else 2
            proposal.arguments["mass_difference"] = {
                "subject": {"position": position} if wrapped_position else position, "reference": "min"}
            if n == 2:
                assert "rejected" in payload["feedback"]
            return proposal
        answer = await run(state, Model(compare), tools)
        assert answer["status"] == "completed"
        assert "CCO（46.07 Da）比 CCN（45.08 Da）重 0.99 Da" in answer["text"]
        assert len(tools.calls) == 2 and not state.receipts
    asyncio.run(scenario())


def test_new_batch_with_a_difference_still_displays_all_rows_in_input_order():
    from src.web.goal_planning import _checked_report
    step = SimpleNamespace(key="batch", tool_name="property_calculator")
    rows = [{"smiles": s, "molecular_weight": w} for s, w in [("CCN", 45.08), ("CCO", 46.07), ("C", 16.04)]]
    record = {"revision": 1, "ok": True, "facts": rows, "message": "CCN\nCCO\nC"}
    answer = _checked_report([step], {"batch": record}, difference={"subject": "max", "reference": "min"})
    assert answer["text"].startswith(record["message"] + "\n\n")
    assert "30.03 Da" in answer["text"]


@pytest.mark.parametrize('early,budget', [(True, 8), (False, 8), (False, 10)])
def test_late_plan_and_revision_during_running_notification_never_dispatch_old_work(early, budget):
    async def scenario():
        state = GoalState("look up P06276")
        tools = Tools()
        async def decide(payload, n):
            if 'subjects' in payload:
                args = (dict(metrics=['mw'], checks=[]) if state.revision == 2 else
                        dict(metrics=[], checks=[dict(tool=RULES[0], scope='all')]))
                return ToolDecision(version='1', action='tool', tool_name='plan_goal', purpose='scope', arguments=args)
            if n == 1:
                state.revise("compare CCO")
                return plan(TARGET)
            if n == (2 if early else 3):
                return plan(PROPERTY)
            if n == (3 if early else 5):
                return plan(RULES)
            return finish(payload["observations"][0]["id"])
        async def progress(rev, phase, message, tool=None):
            if rev == 2 and phase == "running":
                state.revise("check the CCO rules only")
        def verify(original):
            assert original == state.goal
            return (approval('CCO', 'mw') if state.revision == 2 else approval('CCO', tool=RULES[0]))(original)
        model = Model(decide, verify=verify)
        if early:
            model.revision_scope = verify
        result = await run(state, model, tools, progress, calls=budget)
        assert state.revision == 3 and len(model.requests) == state.model_requests == budget
        if early or budget == 10:
            assert tools.calls == [RULES] and result["status"] == "completed"
        else:
            assert not tools.calls and result['status'] == 'not_calculated' and '已用完' in result['text']
    asyncio.run(scenario())


def test_missing_and_unverified_evidence_cannot_finish_or_invent_science():
    async def scenario():
        state, tools = GoalState("compare CCO and then apply rules"), Tools()
        async def decide(payload, n):
            if n == 1:
                return plan(PROPERTY, RULES)
            if n == 2:
                return finish("unknown")
            return finish(payload["observations"][0]["id"])
        result = await run(state, Model(decide), tools, calls=3)
        assert result["status"] == "partial" and "99999" not in result["text"]
        assert tools.calls == [PROPERTY]
        assert [r['tool_name'] for r in state.completed_observations.values()] == ['property_calculator']
    asyncio.run(scenario())


def test_change_of_tool_version_requires_a_new_execution_before_finish():
    async def scenario():
        state, tools = GoalState("compare CCO"), Tools()
        async def decide(payload, n):
            if n == 1:
                return plan(PROPERTY)
            if n == 2:
                tools.version += 1
                return finish(payload["observations"][0]["id"])
            if n == 3:
                return plan(PROPERTY)
            return finish(payload["observations"][-1]["id"])
        result = await run(state, Model(decide), tools)
        assert result["status"] == "completed" and tools.calls == [PROPERTY, PROPERTY]
    asyncio.run(scenario())


def test_failed_check_does_not_become_evidence_or_repeat_on_unchanged_plan():
    async def scenario():
        state, tools = GoalState("compare CCO"), Tools()
        tools.execute_hook = lambda step: {"ok": False, "message": "工具没有返回可核验结果。", "facts": []}
        async def decide(payload, n):
            if n < 3:
                return plan(PROPERTY)
            return finish("r1")
        result = await run(state, Model(decide), tools, calls=3)
        assert result["status"] != "completed" and tools.calls == [PROPERTY]
        assert "99999" not in result["text"]
    asyncio.run(scenario())


@pytest.mark.parametrize("combined,budget", [(True, 3), (False, 4), (False, 3)])
def test_timeout_on_superseded_model_call_leaves_credit_for_current_goal(combined, budget):
    async def scenario():
        state, tools = GoalState("compare CCO"), Tools()
        async def decide(payload, n):
            if n == 1:
                state.revise("look up P06276")
                raise asyncio.TimeoutError
            if n == 2 and not combined:
                return plan(TARGET)
            return finish(payload["observations"][0]["id"])
        model = Model(decide)
        model.revision_scope = dict(intent='lookup', accession='P06276', fields=['structures'])
        if combined:
            model.revision_plan = plan(TARGET).arguments
        result = await run(state, model, tools, calls=budget)
        assert tools.calls == [TARGET] and state.sealed
        assert state.model_requests == len(model.requests) == budget
        assert [next(iter(r)) for r in model.requests] == ['goal', 'original_message', 'goal', 'goal'][:budget]
        assert model.requests[1]['original_message'] == state.goal
        if combined or budget == 4:
            assert result["status"] == "completed" and "已用完" not in result["text"]
        else:
            assert result["status"] == "partial" and "已用完" in result["text"]
    asyncio.run(scenario())


def test_official_pi_drives_the_whole_goal_until_verified_finish():
    async def scenario():
        state, tools = GoalState("compare CCO"), Tools()
        async def decide(payload, n):
            if n == 1:
                return plan(PROPERTY)
            return finish(payload["observations"][0]["id"])
        result = await run(state, Model(decide), tools)
        assert result["status"] == "completed" and tools.calls == [PROPERTY]
        assert len(state.receipts) == 1 and state.receipts[0]["id"] == "r1"
        assert state.sealed
        with pytest.raises(ValueError, match="goal_closed"):
            state.revise("late goal")
    asyncio.run(scenario())


@pytest.mark.parametrize("observed_value,expected", [(46.07, RULES), (150.0, TARGET)])
def test_observed_values_change_the_next_planned_check(observed_value, expected):
    async def scenario():
        state = GoalState("Check CCO; choose the follow-up based on its recorded molecular weight. UniProt P06276.")
        tools = Tools()
        tools.execute_hook = lambda step: dict(ok=True, facts={"molecular_weight": observed_value},
                                               message=f"verified {step.tool_name}")
        async def decide(payload, n):
            if n == 1:
                return plan(PROPERTY)
            if n == 2:
                mw = payload["observations"][0]["facts"]["molecular_weight"]
                return plan(PROPERTY, RULES if mw < 100 else TARGET)
            return finish(*(row["id"] for row in payload["observations"]))
        result = await run(state, Model(decide), tools)
        assert result["status"] == "completed"
        assert tools.calls == [PROPERTY, expected]
    asyncio.run(scenario())


def test_revision_cannot_cite_a_superseded_valid_result_in_final_answer():
    async def scenario():
        state, tools = GoalState("look up P06276 and check CCO"), Tools()
        async def decide(payload, n):
            if n == 1:
                return plan(TARGET, PROPERTY)
            if n == 2:
                return plan(PROPERTY)
            ids = [row["id"] for row in payload["observations"]]
            return finish(*ids) if n == 3 else finish(ids[-1])
        async def progress(revision, phase, message, tool=None):
            if revision == 1 and phase == "observed":
                state.revise("report CCO properties only")
        tools.execute_hook = lambda step: dict(ok=True, message=step.tool_name, facts=[
            dict(smiles='CCO', molecular_weight=46.07)] if step.tool_name == PROPERTY[0] else [])
        model = Model(decide, measurements=dict(metrics=['mw'], checks=[]), verify=approval('CCO', 'mw'))
        result = await run(state, model, tools, progress)
        assert result["status"] == "completed" and tools.calls == [TARGET, PROPERTY]
        assert "target_database_search" not in result["text"] and state.model_requests == len(model.requests) == 7
        assert [next(iter(r)) for r in model.requests] == [
            'goal', 'original_message', 'query', 'original_message', 'goal', 'goal', 'goal']
        assert model.requests[1]['original_message'] == model.requests[3]['original_message'] == state.goal
        assert model.inputs[-1]['feedback']
    asyncio.run(scenario())


def permit_table(query, selection='choose_later'):
    def verify(original):
        assert original == query
        from src.agent.planning.evaluation_request import report_clauses
        answer = dict(intent='authorize', metrics=['mw'], selection=selection, holds={},
                      work={'smiles:1': ['property_calculator'], 'smiles:2': ['property_calculator']})
        if clauses := report_clauses(original):
            answer['calculation'] = list(clauses)
        return answer
    return verify


def permit_rank(query, selection='lightest'):
    """Authorize just the stated two-row measurement and its separate selection criterion."""
    def authorize(request):
        assert request['original_message'] == query
        assert request['subject_slots'] == {'smiles:1': 'CCO', 'smiles:2': 'CCN'}
        assert selection in request['rule_selections'] and 'selection' not in request
        answer = permit_table(query, selection)(request['original_message'])
        if request.get('require_clause_ids'):
            assert answer['calculation'] == [int(i) for i in request['clauses']]
        else:
            answer.pop('calculation', None)
        return answer
    return authorize


def approval(inputs, *metrics, tool='property_calculator', **refs):
    def reply(original):
        return dict(intent='operations', metrics=list(metrics), steps=[
            dict(text=original, inputs=inputs, permission='allow', tool=tool)], **refs)
    return reply


def confirm_conversion(request, query, reading):
    assert set(request) == {'clauses', 'completed_conversion'}
    assert len(request['clauses']) == 3 and ''.join(request['clauses']) == query
    assert request['completed_conversion'] == dict(quantity='IC50', reading=reading, output='pIC50')
    return FinishDecision(version='1', action='finish', response_kind='chat', evidence_ids=[],
                          text=json.dumps(dict(operation='activity_predictor', roles=['converted', 'converted', 'task'])))


@pytest.mark.parametrize('query,keys', [
    ('请列出 CCO、CCN 的 logP，两端隔多远？', ['mass_difference']),
    ('请列出 CCO、CCN 的分子量，两端隔多远？', ['logp_difference']),
    ('请列出 CCO、CCN 的 logD，两端隔多远？', ['logp_difference']),
    ('请列出 CCO、CCN 的 logP，不要计算 logP 差值。', ['logp_difference']),
    ('列出 CCO、CCN 的 logP 和分子量，差值只给前一列。', ['mass_difference', 'logp_difference']),
])
def test_goal_difference_rejects_conflicting_columns_before_dispatch(query, keys):
    tools = Tools()
    async def decide(payload, n):
        proposed = plan((PROPERTY[0], {'smiles': ['CCO', 'CCN']}))
        for key in keys:
            proposed.arguments[key] = dict(subject=1, reference=2)
        return proposed
    result = asyncio.run(run(GoalState(query), Model(decide), tools, calls=2))
    assert tools.calls == [] and result['status'] != 'completed'


@pytest.mark.parametrize('query,key,review,expected', [
    ('列出 CCO、CCN 的 logP，两端隔多远？不要预测 ADMET。', 'logp_difference', 'logp', '0.0336'),
    ('不要做类药性检查。列出 CCO、CCN 的分子量，给出两数间距。', 'mass_difference', 'molecular_weight', '0.99 Da'),
    ('Show logP for CCO and CCN. How far apart are the readings? Do not run ADMET.', 'logp_difference', 'logp', '0.0336'),
    ('CCO 比 CCN 重多少？', 'logp_difference', 'molecular_weight', None),
    ('CCO 比 CCN 重多少？', 'mass_difference', 'molecular_weight', '0.99 Da'),
    ('列出 CCO、CCN 的 logP，别算这两个读数隔多远。', 'logp_difference', 'none', None),
    ('列出 CCO、CCN 的 logP，不要计算 logP 差值。', 'logp_difference', 'none', None),
    ('列出 CCO、CCN 的 logP，相差多少？不要预测 ADMET。', 'logp_difference', 'molecular_weight', None),
    ('列出 CCO、CCN 的 logP，相差多少？不要预测 ADMET。', 'logp_difference', 'unknown', None),
])
def test_difference_with_restrictions_or_implicit_column_requires_independent_scope(query, key, review, expected):
    batch = (PROPERTY[0], {'smiles': ['CCO', 'CCN']})
    tools = Tools()
    tools.execute_hook = lambda step: dict(ok=True, message='verified', facts=[
        dict(smiles=s, molecular_weight=w, logp=round(v, 3), raw_properties={'logp': v})
        for s, w, v in [('CCO', 46.07, -.0014), ('CCN', 45.08, -.035)]])
    reviews = []
    async def decide(payload, n):
        if payload.get('review_difference'):
            assert not tools.calls and payload == {'goal': query, 'review_difference': True}
            reviews.append(payload)
            return FinishDecision(version='1', action='finish', response_kind='chat', text=review, evidence_ids=[])
        if payload['observations']:
            return finish('r1')
        proposal = plan(batch)
        proposal.arguments[key] = dict(subject=1, reference=2)
        return proposal

    result = asyncio.run(run(GoalState(query), Model(decide), tools, calls=3))
    assert len(reviews) == 1, result
    assert tools.calls == ([batch] if expected else []), result
    if expected:
        assert result['status'] == 'completed' and expected in result['text'], result
    else:
        assert result['status'] != 'completed', result
