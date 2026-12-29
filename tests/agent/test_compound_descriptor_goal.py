import json

import pytest

from src.agent.contracts.decision import FinishDecision, ToolDecision
from src.agent.persistence import SQLiteAgentStateStore
from src.agent.planning.request_parsing import request_clauses
from src.agent.tools import DrugLikenessAssessment, PropertyCalculator
from src.web.compound_descriptor_goal import CompoundDescriptorGoal
from tests.agent.pi_web_support import make_web_handler, run_web_turn
from tests.agent.test_goal_planning import Model, PROPERTY, RULES, controlled_scheduler, finish, plan


def read_proposal(request, read_first):
    clauses = request.get('work_clauses') or request['clauses']
    indexes = [1 if read_first else len(clauses)]
    return FinishDecision(version='1', action='finish', response_kind='chat', evidence_ids=[],
                          text=json.dumps(dict(operation='descriptor_origin', fields=['logp'], source_clauses=indexes)))


def filter_review(quote, preview=False, source=None):
    args = dict(intent='preview', data_use='allow_new')
    if source:
        args['source_quote'] = source
    if quote:
        args['direction'] = dict(operator='>', quote=quote)
    else:
        args['display_fields'] = ['mw']
    if not preview:
        args.update(intent='apply', rule_ref='Lipinski', execution_request='查')
    return ToolDecision(version='1', action='tool', tool_name='filter_intent',
                        arguments=args, purpose='Read the request independently')


@pytest.mark.parametrize('first,through', [('work', 3), ('read', 3), ('work', 1), ('read', 0),
                                            ('read', 4), ('either', 1), ('read', True)])
def test_invalid_spans_never_authorize_a_tool(first, through):
    clauses = ['上轮数据是从哪里来的？', '先算 CCO 分子量，', '超过 40 Da 才查 Lipinski。', '先别执行。']
    with pytest.raises(ValueError):
        CompoundDescriptorGoal.bind(dict(operation='descriptor_origin', fields=['logp'], first=first, through=through), clauses)


@pytest.mark.parametrize('indexes', [[3, 4], [4]])
def test_a_single_cut_keeps_the_transition_between_reverse_order_requests(indexes):
    question = '先算 CCO 的分子量，若大于 40 Da 就检查它的 Lipinski 规则。还有，上一轮那个 logP 是实验测量还是结构估算？'
    clauses = request_clauses(question)
    parts = CompoundDescriptorGoal.bind(dict(operation='descriptor_origin', fields=['logp'],
                                            source_clauses=indexes), clauses)
    assert parts.work_clause + parts.read_clause == question
    assert 'CCO' in parts.work_clause and 'logP' in parts.read_clause


def test_origin_reports_only_requested_fields_present_for_the_same_molecule():
    record = dict(canonical_smiles='CCCO', logp=0.389)
    request = CompoundDescriptorGoal('OCCC 的上轮结果有何依据？', '...', ('molecular_weight',), True)
    text, verified = request.origin(record)
    assert not verified and '缺少' in text and 'logP' not in text
    request = CompoundDescriptorGoal('CCN 的旧记录从哪里来？', '...', ('logp',), True)
    text, verified = request.origin(record)
    assert not verified and '0.389' not in text


@pytest.mark.parametrize('work,read_first,threshold,check_rules,preview,old_owner', [
    ('另外算一下 CCO 的分子量，超过 500 Da 才查它的 Lipinski 规则。', True, 500, False, False, 'owner'),
    ('计算 CCO 的分子量，超过 40 Da 才查它的 Lipinski 规则。', False, 40, True, False, 'owner'),
    ('计算 CCO 的分子量和 Lipinski，两项都查。', False, None, True, False, 'owner'),
    ('计算 CCO 的分子量，若超过 40 Da 才查 Lipinski。只告诉我会不会查，规则先别执行。', True, 40, False, True, 'owner'),
    ('计算 CCO 的分子量，若超过 40 Da 才查 Lipinski。只告诉我会不会查，规则先别执行。', False, 40, False, True, 'owner'),
    ('另算 CCO 的分子量，超过 40 Da 才查 Lipinski。', True, 40, True, False, 'foreign'),
])
def test_report_delivers_stored_source_and_independent_executed_goal(
        tmp_path, monkeypatch, work, read_first, threshold, check_rules, preview, old_owner):
    calls = []
    async def decide(request, n):
        if 'offered_count' in request:
            assert request == {'request': query, 'offered_count': 2}
            return FinishDecision(version='1', action='finish', response_kind='chat',
                                  text='other', evidence_ids=[])
        if 'filter_message' in request:
            assert request['original_message'] == query
            return filter_review(f"超过 {threshold} Da" if threshold else None, preview, source=question)
        if 'clauses' in request or 'work_clauses' in request:
            return read_proposal(request, read_first)
        observations = request.get('observations', [])
        if not observations:
            proposal = plan(PROPERTY) if threshold else plan(PROPERTY, RULES)
            if threshold:
                proposal.arguments['condition'] = dict(metric='molecular_weight', operator='>', threshold=threshold,
                    unit='Da', action='select' if preview else 'drug_likeness_assessment')
            return proposal
        if check_rules and len(observations) == 1:
            return plan(PROPERTY, RULES)
        return finish(*(row['id'] for row in observations if row.get('id')))

    model = Model(decide)
    store = SQLiteAgentStateStore(tmp_path / 'state.sqlite')
    handler = make_web_handler([PropertyCalculator(), DrugLikenessAssessment()], store, model)
    registry = handler.agent_system.tool_registry
    for name in ('property_calculator', 'drug_likeness_assessment'):
        adapter = registry.resolve(name)
        invoke = adapter.execute
        def observe(arguments, *, _invoke=invoke, _name=name, **kwargs):
            calls.append((_name, arguments['query']))
            return _invoke(arguments, **kwargs)
        monkeypatch.setattr(adapter, 'execute', observe)
    old = dict(session_id=old_owner, trace_id='old', evidence_id='old-evidence',
               canonical_smiles='CCCO', molecular_weight=60.1, logp=0.3887)
    history = [{'agent_used': True, 'property_evidence': old}]
    question = '刚才那个 logP 是怎么算出来的？'
    query = question + work if read_first else work + '另外，' + question
    result, frames = run_web_turn(handler, query, history, 'owner')
    assert calls == [('property_calculator', 'CCO')] + ([('drug_likeness_assessment', 'CCO')] if check_rules else [])
    assert result['status'] == ('completed' if old_owner == 'owner' else 'partial'), result
    content = result['content']
    assert '46.07' in content and 'CCO' in content
    if old_owner == 'owner':
        assert 'CCCO' in content and 'RDKit' in content and '估算' in content
        assert (content.index('RDKit') < content.index('46.07')) == read_first
    else:
        assert '无法核对' in content and 'CCCO' not in content
    if threshold:
        assert ('没有符合' if threshold == 500 else '符合条件') in content
    if preview:
        assert '未执行' in content
    assert next(frame['final_answer'] for frame in frames if frame['type'] == 'agent_result') == content


def test_failed_rule_keeps_both_verified_descriptor_results(tmp_path, monkeypatch):
    async def decide(request, n):
        if 'filter_message' in request:
            return filter_review('超过 45 Da', source='上一轮的油水分配读数依据什么？')
        if 'clauses' in request:
            return read_proposal(request, False)
        observations = request.get('observations', [])
        if not observations:
            proposal = plan(PROPERTY)
            proposal.arguments['condition'] = dict(metric='molecular_weight', operator='>', threshold=45,
                                                    unit='Da', action='drug_likeness_assessment')
            return proposal
        if len(observations) == 1:
            return plan(PROPERTY, RULES)
        return finish(*(row['id'] for row in observations if row.get('id')))

    rule = DrugLikenessAssessment()
    attempted = []
    def unavailable(smiles):
        attempted.append(smiles)
        return None
    monkeypatch.setattr(rule, 'assess_drug_likeness', unavailable)
    handler = make_web_handler([PropertyCalculator(), rule], SQLiteAgentStateStore(tmp_path/'fail.sqlite'), Model(decide))
    history = [{'agent_used': True, 'property_evidence': dict(
        session_id='owner', trace_id='old', evidence_id='verified', canonical_smiles='CCCO', logp=.389, molecular_weight=60.1)}]
    result, _ = run_web_turn(handler, '请计算 CCO 的相对分子质量。若超过 45 Da 就检查 Lipinski。'
                             '上一轮的油水分配读数依据什么？', history, 'owner')
    assert result['status'] == 'partial'
    assert all(word in result['content'] for word in ('RDKit', 'CCCO', '46.07', 'CCO 的 Lipinski 规则检查未完成', '失败'))
    assert attempted == ['CCO']


def test_explicit_goal_can_read_a_verified_single_descriptor_and_check_only_new_subject(tmp_path, monkeypatch):
    from src.web.decision_runtime import _Turn
    from src.web.goal_planning import GoalState

    original = _Turn.__init__
    def goal_start(self, payload, **kwargs):
        original(self, payload, **kwargs)
        # Mirror goal_start admission in the WebSocket reader.
        self.goal = GoalState(payload['message'])
    monkeypatch.setattr(_Turn, '__init__', goal_start)
    async def decide(request, n):
        if 'filter_message' in request:
            return filter_review('超过 500 Da', source='之前的数据用了什么方法估算亲脂性？')
        if 'clauses' in request:
            assert request['previous_descriptor_record']['smiles'] == 'CCCO'
            return read_proposal(request, True)
        observations = request['observations']
        if observations:
            return finish(*(row['id'] for row in observations))
        if 'CCCO' in request['goal']:
            return plan((PROPERTY[0], {'smiles': ['CCCO']}))
        proposal = plan(PROPERTY)
        proposal.arguments['condition'] = dict(metric='molecular_weight', operator='>', threshold=500,
                                                unit='Da', action='drug_likeness_assessment')
        return proposal

    handler = make_web_handler([PropertyCalculator(), DrugLikenessAssessment()],
                               SQLiteAgentStateStore(tmp_path / 'goal.sqlite'), Model(decide))
    history = []
    seed, _ = run_web_turn(handler, '请计算 CCCO 的分子量和 logP。', history, 'owner', type='goal_start')
    assert seed['status'] == 'completed'
    result, frames = run_web_turn(handler, '之前的数据用了什么方法估算亲脂性？再算 CCO 的分子量，'
                                  '若超过 500 Da，再查 Lipinski。', history, 'owner', type='goal_start')
    assert result['status'] == 'completed'
    assert all(word in result['content'] for word in ('RDKit', 'CCCO', '46.07', '跳过'))
    assert [f['tool'] for f in frames if f.get('phase') == 'observed'] == ['property_calculator']


def test_preview_only_runs_the_proposed_property_step_if_model_labels_the_hypothetical_rule_as_execution(tmp_path):
    async def decide(request, n):
        if 'filter_message' in request:
            return filter_review('高于 40 Da', preview=True, source='之前的 logP 取自什么方法？')
        if 'clauses' in request:
            return read_proposal(request, True)
        if request['observations']:
            return finish(*(row['id'] for row in request['observations']))
        # Captured on the explicit homepage goal: the proposed physical step was correct.
        action = plan(PROPERTY)
        action.arguments['condition'] = dict(metric='molecular_weight', operator='>', threshold=40, unit='Da',
                                             action='drug_likeness_assessment')
        return action
    handler = make_web_handler([PropertyCalculator(), DrugLikenessAssessment()],
                               SQLiteAgentStateStore(tmp_path / 'preview.sqlite'), Model(decide))
    history = [{'property_evidence': dict(canonical_smiles='CCCO', trace_id='old', evidence_id='ev',
                                          session_id='owner', logp=0.389, molecular_weight=60.1)}]
    result, frames = run_web_turn(handler, '之前的 logP 取自什么方法？先算 CCO 分子量，高于 40 Da 时才检查 Lipinski。'
                                  '只告诉我会不会查，规则先别执行。', history, 'owner')
    assert result['status'] == 'completed'
    assert all(word in result['content'] for word in ('RDKit', '46.07', 'CCO', '未执行'))
    assert [f['tool'] for f in frames if f.get('phase') == 'observed'] == ['property_calculator']


@pytest.mark.parametrize('indexes', [
    [], [0], [5], [True], ['1'], [2, 1], [1, 3], [1, 1], [1, 2, 3, 4], [2], [3], [1, 2, 3],
])
def test_invalid_source_indexes_never_authorize_a_tool(indexes):
    clauses = ['上轮数据是从哪里来的？', '先算 CCO 分子量，', '超过 40 Da 才查 Lipinski。', '先别执行。']
    with pytest.raises(ValueError):
        CompoundDescriptorGoal.bind(dict(operation='descriptor_origin', fields=['logp'], source_clauses=indexes), clauses)


@pytest.mark.parametrize('query', [
    '刚才那个 logP 是怎么算出来的？计算 CCO 的分子量，若超过 40 Da 才查 Lipinski。只告诉我会不会查，先别执行。',
    '计算 CCO 的分子量，若超过 40 Da 才查 Lipinski。只告诉我会不会查，先别执行。另外，刚才那个 logP 是怎么算出来的？',
    '之前的 logP 取自什么方法？另外，CCO 分子量高于 40 Da 时才检查 Lipinski。只告诉我会不会查，规则先别执行。',
])
def test_preview_without_new_measurement_authority_never_uses_fresh_tools(tmp_path, query, monkeypatch):
    async def decide(request, n):
        if 'filter_message' in request:
            assert request['original_message'] == query
            response = filter_review('高于 40 Da' if query.startswith('之前') else '超过 40 Da',
                                     preview=True, source=source)
            response.arguments['data_use'] = 'records_only'
            return response
        if 'clauses' in request or 'work_clauses' in request:
            return read_proposal(request, query.startswith(source))
        return plan(PROPERTY, RULES)

    source = '之前的 logP 取自什么方法？' if query.startswith('之前') else '刚才那个 logP 是怎么算出来的？'
    store = SQLiteAgentStateStore(tmp_path / 'held.sqlite')
    handler = make_web_handler([PropertyCalculator(), DrugLikenessAssessment()], store, Model(decide))
    def forbidden(*args, **kwargs):
        pytest.fail('preview may not start fresh measurements or rule checks')
    for tool in ('property_calculator', 'drug_likeness_assessment'):
        monkeypatch.setattr(handler.agent_system.tool_registry.resolve(tool), 'execute', forbidden)
    history = [{'property_evidence': dict(canonical_smiles='CCCO', trace_id='old', evidence_id='ev',
                                         session_id='owner', logp=0.389, molecular_weight=60.1)}]
    result, frames = run_web_turn(handler, query, history, 'owner')
    assert not any(f.get('phase') in ('observed', 'running') or f.get('tool_result_sequence') for f in frames)
    assert '46.07' not in result['content']
