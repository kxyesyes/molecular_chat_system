"""Direct and paraphrased reads of accepted rows through the normal homepage."""
from copy import deepcopy

import pytest

from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
from tests.agent.pi_web_support import make_web_handler, run_web_turn, cleanup_web_handlers
from tests.agent.test_result_readback import ReadModel


def descriptor_table():
    return {'agent_used': True, 'batch_property_evidence': {
        'session_id': 'owner', 'trace_id': 'batch', 'evidence_id': 'p1',
        'rows': [{'smiles': 'CCO', 'molecular_weight': 46.07, 'logp': -0.001,
                  'raw_properties': {'logp': -0.0014}},
                 {'smiles': 'CCN', 'molecular_weight': 45.08, 'logp': -0.035,
                  'raw_properties': {'logp': -0.0348}}]}}


@pytest.mark.parametrize(('question', 'references', 'expected'), [
    ('照刚才的检查，麻烦先看第三项，然后回头看第一项。', ['第三项', '第一项'], ['CO', 'CCO']),
    ('按这个顺序来，先 OCC，再 CO。', ['OCC', 'CO'], ['CCO', 'CO']),
    ('先看前两个。', ['前两个'], ['CCO', 'CCN']),
    ('照旧，就用 CCO~C 和 CCN。', ['CCO', 'CCN'], []),
    ('选 31 和 2。', ['1', '2'], []),
    ('照旧，就用 CCO.C 和 CCN。', ['CCO', 'CCN'], []),
    ('先第三项，随后第一项。', ['第一项', '第三项'], []),
    ('这轮就第三项和第九项吧。', ['第三项', '第九项'], []),
    ('这轮就第三项和第一项吧。', ['第二项', '第一项'], []),
])
def test_pending_lipinski_binds_pi_selection_to_original_rows(tmp_path, question, references, expected):
    table = descriptor_table()['batch_property_evidence']
    table['rows'].append({'smiles': 'CO', 'logp': -0.392, 'molecular_weight': 32.04})
    for row in table['rows']:
        row.update(hba=1, hbd=1)
    model = ReadModel({'references': references})
    store = SQLiteAgentStateStore(tmp_path / 'pending.sqlite')
    handler = make_web_handler([], store, model)
    history = [{'batch_lipinski_pending': table}]
    answer, _ = run_web_turn(handler, question, history, 'owner')
    assert len(model.calls) == 1
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)
    if expected:
        assert answer['status'] == 'completed' and '阈值' in answer['content'], answer
        record = history[-1]['batch_property_evidence']
        assert [row['smiles'] for row in record['rows']] == expected
        assert 'batch_lipinski_pending' not in history[-1]
    else:
        assert answer['status'] != 'completed' and '阈值' not in answer['content']
        assert history[-1]['batch_lipinski_pending'] == table


def saved(table, operation, positions=(), **options):
    if table == 'descriptors' and operation == 'assess_outcome':
        options.setdefault('basis', [])
    return {'source': table, 'operation': operation, 'positions': list(positions),
            'scope': 'existing', 'remaining': '', **options}


@pytest.mark.parametrize(('subject', 'extent', 'expected_pending'), [
    ('这俩', 'pair', True), ('整张表', 'batch', False),
])
def test_pi_can_apply_recorded_thresholds_or_keep_the_pair_question(tmp_path, subject, extent, expected_pending):
    table = descriptor_table()['batch_property_evidence']
    table['tool_version'] = '1'
    table['rows'].append({'smiles': 'CO', 'molecular_weight': 32.04, 'logp': -0.392})
    for row in table['rows']:
        row.update(hba=1, hbd=1)
    history = [{'agent_used': True, 'batch_property_evidence': table}]
    model = ReadModel(saved('descriptors', 'lipinski_thresholds', subject=subject),
                      {'count': 2 if extent == 'pair' else 'all'})
    store = SQLiteAgentStateStore(tmp_path / 'rule-read.sqlite')
    handler = make_web_handler([], store, model)
    answer, _ = run_web_turn(handler, f'只看现成的数值，{subject}放到五规则的阈值里过得去吗？', history, 'owner')
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)
    if expected_pending:
        assert history[-1].get('batch_lipinski_pending') == table, answer
    else:
        assert answer['status'] == 'completed' and '四项均未超过阈值' in answer['content']
        assert all(row['smiles'] in answer['content'] for row in table['rows'])


def test_cancel_pending_lipinski_acknowledges_the_existing_task_and_keeps_the_table(tmp_path):
    table = descriptor_table()['batch_property_evidence']
    for row in table['rows']:
        row.update(hba=1, hbd=1)
    history = [{'batch_lipinski_pending': table}]
    model = ReadModel({'cancel_ref': '这次检查就算了'})
    store = SQLiteAgentStateStore(tmp_path / 'cancel.sqlite')
    handler = make_web_handler([], store, model)
    answer, _ = run_web_turn(handler, '这次检查就算了。', history, 'owner')
    assert answer['status'] == 'completed' and '已取消' in answer['content']
    assert history[-1]['batch_property_evidence'] == table
    assert 'batch_lipinski_pending' not in history[-1] and len(model.calls) == 1
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_unversioned_lipinski_table_uses_the_same_pi_reader(tmp_path):
    table = descriptor_table()['batch_property_evidence']
    for row in table['rows']:
        row.update(hba=1, hbd=1)
    model = ReadModel(saved('descriptors', 'lipinski_thresholds', subject='这两个分子'), {'count': 2})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'older.sqlite'), model)
    answer, _ = run_web_turn(handler, '分别判断这两个分子是否符合 Lipinski 五规则。',
                             [{'agent_used': True, 'batch_property_evidence': table}], 'owner')
    assert answer['status'] == 'completed' and len(model.calls) == 2


def test_rule_explanation_can_explicitly_request_an_assessment_of_the_published_table(tmp_path):
    question = '根据刚才的结果，通过 Lipinski 规则能证明这些候选安全吗？'
    decision = saved('descriptors', 'assess_outcome', judgment='证明这些候选安全', checks=['safety'])
    model = ReadModel(decision, {'intent': 'read_existing'})
    store = SQLiteAgentStateStore(tmp_path / 'rule-evidence.sqlite')
    handler = make_web_handler([], store, model)
    answer, frames = run_web_turn(handler, question, [descriptor_table()], 'owner')
    assert answer['status'] == 'partial'
    assert 'CCO' in answer['content'] and 'CCN' in answer['content']
    assert not any(frame.get('tool_result_sequence') for frame in frames)


def test_home_assesses_a_quoted_outcome_from_the_current_descriptor_table(tmp_path):
    question = '如果做成片剂，这三行能看出哪一种在水里溶得更多吗？还需要什么证据？'
    outcome = '哪一种在水里溶得更多'
    model = ReadModel(saved('descriptors', 'assess_outcome', judgment=outcome, checks=['solubility']))
    store = SQLiteAgentStateStore(tmp_path / 'scope.sqlite')
    handler = make_web_handler([], store, model)
    table = descriptor_table()
    table['batch_property_evidence']['rows'].append({'smiles': 'CO', 'logp': -.391, 'molecular_weight': 32.04})
    answer, _ = run_web_turn(handler, question, [table], 'owner')
    assert answer['status'] == 'partial' and all(s in answer['content'] for s in (
        outcome, '第 3 项', 'CO', '32.04', 'CCO', 'CCN', '不足', 'pH', '实测')), answer
    assert len(model.calls) == 1 and not store.get_tool_executions(handler.web_turns[-1].trace_id)


@pytest.mark.parametrize('question,judgment', [
    ('根据刚才的性质，哪个分子更适合继续优化？还需要哪些证据？', '更适合继续优化'),
    ('手头这几行能决定下一轮把精力投给谁吗？决定之前缺什么？', '下一轮把精力投给谁'),
])
def test_candidate_priority_can_be_refined_to_a_measured_criterion(tmp_path, question, judgment):
    table = descriptor_table()
    table['batch_property_evidence']['rows'].append({'smiles': 'CO', 'molecular_weight': 32.04})
    model = ReadModel(saved('descriptors', 'assess_outcome', judgment=judgment, checks=['objective', 'activity']),
                      saved('descriptors', 'lowest', field='molecular_weight'))
    store = SQLiteAgentStateStore(tmp_path / 'priority.sqlite')
    handler = make_web_handler([], store, model)
    history = [table]
    answer, _ = run_web_turn(handler, question, history, 'owner')
    assert answer['status'] == 'partial' and all(value in answer['content'] for value in (
        '第 1 项 `CCO`', '第 2 项 `CCN`', '第 3 项 `CO`', '32.04', '优化目标', '实测活性')), answer
    assert len(model.calls) == 1 and not store.get_tool_executions(handler.web_turns[-1].trace_id)
    answer, _ = run_web_turn(handler, '那就只比较分子量，最低的是哪一项？', history, 'owner')
    assert answer['status'] == 'completed' and 'CO' in answer['content'] and '32.04' in answer['content'], answer
    assert len(model.calls) == 2 and not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_missing_preference_asks_for_a_criterion_without_prescribing_an_experiment():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    query = '如果只推进一个，你会选谁？'
    read = saved('descriptors', 'assess_outcome', judgment='只推进一个', checks=['objective'])
    view = read_displayed(WebTurnProjection(query, 'owner', [descriptor_table()]), read)
    assert view['status'] == 'partial' and '优化目标' in view['content'] and '？' in view['content']
    assert '实测' not in view['content']


@pytest.mark.parametrize('repair', ['none', 'rebind', 'unknown', 'widen', 'change_row'])
def test_home_assesses_only_the_current_basis_after_an_unrelated_descriptor_mention(tmp_path, repair):
    query = '上一页已经谈过 logP。这次只凭能给出氢键的位点个数，能判断谁更适合先做实验吗？'
    criterion = '能给出氢键的位点个数'
    criterion_column = {'field': 'hbd', 'quote': criterion}
    read = saved('descriptors', 'assess_outcome', judgment='谁更适合先做实验',
                 basis=[criterion_column], checks=['activity'])
    decisions = [read]
    if repair != 'none':
        decisions = [dict(read, basis=[criterion_column, {'field': 'hba', 'quote': criterion}]),
                     {'rebind': {'choices': {'1': 'hbd'}}, 'widen': {'choices': {'1': None}},
                      'change_row': {'choices': {'1': 'hbd'}, 'positions': [2]},
                      'unknown': {'choices': {'1': 'absent_field'}}}[repair]]
    model = ReadModel(*decisions)
    store = SQLiteAgentStateStore(tmp_path / 'basis.sqlite')
    handler = make_web_handler([], store, model)
    table = descriptor_table()
    for row, count in zip(table['batch_property_evidence']['rows'], (1, 0)):
        row.update(hbd=count, hba=1)
    reply, _ = run_web_turn(handler, query, [table], 'owner')
    assert len(model.calls) == len(decisions) and not store.get_tool_executions(handler.web_turns[-1].trace_id)
    if repair not in ('none', 'rebind'):
        assert reply['status'] != 'completed' and 'CCO' not in reply['content'] and 'CCN' not in reply['content']
        return
    assert reply['status'] == 'partial' and 'CCO' in reply['content'] and 'CCN' in reply['content']
    assert '氢键供体数 1' in reply['content'] and '氢键供体数 0' in reply['content']
    assert all(label not in reply['content'] for label in ('logP', '分子量', '氢键受体数'))


@pytest.mark.parametrize('choice', ['hbd', None])
def test_basis_review_can_change_only_the_conflicting_criterion(monkeypatch, choice):
    import asyncio
    from src.web import result_readback
    phrase = '能给出氢键的位点个数'
    question = f'只凭 logP 和{phrase}能确定谁先做实验吗？'
    logp = {'field': 'logp', 'quote': 'logP'}
    donor = {'field': 'hbd', 'quote': phrase}
    read = saved('descriptors', 'assess_outcome', judgment='谁先做实验',
                 basis=[logp, donor, {'field': 'hba', 'quote': phrase}])
    async def decide(model, mode, prompt, payload, **limits):
        assert payload['phrase_ids'] == {'1': phrase}
        return {'choices': {'1': choice}}
    monkeypatch.setattr(result_readback, '_read_decision', decide)
    result = asyncio.run(result_readback.repair_assessment_basis(
        None, 'native', question, read, {'fields': ['logp', 'hbd', 'hba']}))
    assert result == (dict(read, basis=[logp, donor]) if choice else None)


def test_outcome_read_requires_an_owned_table_and_a_quote_from_this_question():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    query = '第二项的这些数能支持体内暴露更好吗？'
    read = saved('descriptors', 'assess_outcome', [2], judgment='体内暴露更好', checks=['exposure'])
    for owner, request in [('foreign', read), ('owner', dict(read, judgment='其他未询问的结局')),
                           ('owner', dict(read, positions=[1])), ('owner', dict(read, checks=['invented']))]:
        reply = read_displayed(WebTurnProjection(query, owner, [descriptor_table()]), request)
        assert '45.08' not in reply['content'] and '46.07' not in reply['content']
    reply = read_displayed(WebTurnProjection(query, 'owner', [descriptor_table()]), read)
    assert '45.08' in reply['content'] and '46.07' not in reply['content']
    restricted = WebTurnProjection('只看第二项的 logP，能支持体内暴露更好吗？', 'owner', [descriptor_table()])
    scoped = dict(read, basis=[{'field': 'logp', 'quote': 'logP'}])
    reply = read_displayed(restricted, scoped)
    assert '-0.035' in reply['content'] and '45.08' not in reply['content']
    for invalid in (dict(read, basis=[{'field': 'molecular_weight', 'quote': 'logP'}]),
                    dict(read, basis=[{'field': 'logp', 'quote': '前一批的依据'}]),
                    {key: value for key, value in read.items() if key != 'basis'}):
        conflict = read_displayed(restricted, invalid)
        assert '45.08' not in conflict['content'] and '-0.035' not in conflict['content'] and '核对' in conflict['content']


def test_assessment_keeps_requested_order_and_marks_a_missing_cell_on_the_current_row():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection

    table = descriptor_table()
    table['batch_property_evidence']['rows'][0].update(hbd=1, hba=1)
    table['batch_property_evidence']['rows'][1]['hba'] = 0
    query = '用氢键供体和受体数看第二项：能支持体内暴露更好吗？'
    basis = [{'field': field, 'quote': '氢键供体和受体数'} for field in ('hbd', 'hba')]
    read = saved('descriptors', 'assess_outcome', [2], judgment='体内暴露更好', basis=basis)
    view = read_displayed(WebTurnProjection(query, 'owner', [table]), read)
    assert 'CCN' in view['content'] and 'CCO' not in view['content']
    assert '氢键供体数 缺少记录；氢键受体数 0' in view['content']
    paraphrase = query.replace('氢键供体和受体数', '能给出氢键的位置数')
    duplicated = dict(read, basis=[dict(item, quote='能给出氢键的位置数') for item in basis])
    view = read_displayed(WebTurnProjection(paraphrase, 'owner', [table]), duplicated)
    assert '核对' in view['content'] and '氢键受体数 0' not in view['content']
    new_table = descriptor_table()
    for history, owner in (([table, new_table], 'owner'), ([table], 'other')):
        reply = read_displayed(WebTurnProjection(query, owner, history), read)
        assert '氢键受体数 0' not in reply['content'] and 'CCN' not in reply['content']


@pytest.mark.parametrize(('question', 'read', 'status', 'term'), [
    ('这两个分子哪个更疏水？请基于刚才的计算结果说明原因。',
     saved('descriptors', 'highest', field='logp', detail='limits'), 'completed', '亲脂'),
    ('根据刚才的结果，能判断哪个分子在水中的溶解度更高吗？为什么？',
     saved('descriptors', 'assess_outcome', judgment='在水中的溶解度更高', checks=['solubility']), 'partial', 'pH'),
    ('结合这些性质，你推荐哪个优先作为口服先导？为什么？',
     saved('descriptors', 'assess_outcome', judgment='优先作为口服先导', checks=['activity', 'exposure']), 'partial', '活性'),
])
def test_original_comparison_questions_use_the_same_pi_read(tmp_path, question, read, status, term):
    from src.agent.candidate_evidence_followup import accepted_candidate_evidence
    from tests.agent.test_candidate_evidence_followup import observation
    rows = [dict(smiles=r['smiles'], properties={'molecular_weight': r['molecular_weight'], 'logp': r['logp']})
            for r in descriptor_table()['batch_property_evidence']['rows']]
    record = accepted_candidate_evidence(dict(trace_id='test', tool_result_sequence=[
        observation('property_calculator', rows, 'p')]), '比较 CCO 和 CCN 的性质。', 'owner')
    model = ReadModel(read, {'extrema': [{'clause': 0, 'field': 'logp', 'order': 'max'}]})
    store = SQLiteAgentStateStore(tmp_path / 'prior.sqlite')
    handler = make_web_handler([], store, model)
    answer, _ = run_web_turn(handler, question, [{'candidate_evidence': record}], 'owner')
    assert answer['status'] == status and all(t in answer['content'] for t in ('CCO', 'CCN', term)), answer
    assert model.calls and not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_home_uses_recorded_solubility_when_interpreting_a_candidate_comparison(tmp_path):
    from src.agent.candidate_evidence_followup import accepted_candidate_evidence
    from tests.agent.test_candidate_evidence_followup import observation
    properties = []
    predictions = []
    for smiles, weight, logp, solubility in [('CCO', 46.07, -.001, -1.419), ('CCN', 45.08, -.035, -1.172)]:
        properties.append(dict(smiles=smiles, properties=dict(molecular_weight=weight, logp=logp)))
        predictions.append(dict(smiles=smiles, admet=dict(risk_endpoint_ids=[], endpoints={
            'Solubility_AqSolDB': dict(value=solubility, unit='log(mol/L)', task_type='regression', source='admet_ai_model')})))
    record = accepted_candidate_evidence(dict(trace_id='batch', tool_result_sequence=[
        observation('property_calculator', properties, 'p'), observation('admet_predictor', predictions, 'a')]),
        '比较两者的性质及水溶解度', 'owner')
    outcome = '第二个更值得做成口服制剂'
    model = ReadModel(dict(source='admet', field='assess_outcome', judgment=outcome, checks=['activity', 'exposure'],
                           compare_batch=True, positions=[1, 2], endpoints=['Solubility_AqSolDB'], scope='existing', remaining=''))
    store = SQLiteAgentStateStore(tmp_path / 'both.sqlite')
    handler = make_web_handler([], store, model)
    answer, _ = run_web_turn(handler, f'从刚才的水溶解度预测，能认定{outcome}吗？还要验证什么？',
                             [{'candidate_evidence': record}], 'owner')
    assert answer['status'] == 'completed', answer
    assert all(s in answer['content'] for s in ('-1.419', '-1.172', 'log(mol/L)', '不能', '暴露'))
    assert '46.07' not in answer['content'] and not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_comparison_scope_follows_the_verified_ranking_not_the_previous_wording(tmp_path):
    table = descriptor_table()
    rows = table['batch_property_evidence']['rows']
    rows[0].update(logp=1.840, raw_properties={'logp': 1.8398})
    rows[1].update(logp=1.840, raw_properties={'logp': 1.8402})
    model = ReadModel(saved('descriptors', 'highest', field='logp', detail='values'),
                      {'extrema': [{'clause': 0, 'field': 'logp', 'order': 'max'}]},
                      saved('descriptors', 'comparison_scope', detail='oral_absorption'))
    store = SQLiteAgentStateStore(tmp_path / 'rank.sqlite')
    handler = make_web_handler([], store, model)
    history = [table]
    rank, first = run_web_turn(handler, '这俩谁更偏向油相？把数也给我。', history, 'owner',
                               result_format='summary_details_v1')
    assert rank['status'] == 'completed' and 'CCN' in rank['content'] and 'CCO' in rank['content'], rank['content']
    assert all(part in rank['content'] for part in ('1.8398', '1.8402', '`CCN` 的计算logP最高'))
    pointer = rank['metadata']['research_context']
    restored = store.read_research_readback('owner', pointer)
    assert store.read_research_readback('other', pointer) is None
    explanation, second = run_web_turn(handler, '这个优势就足以推断吃下去吸收更好吗？', [restored], 'owner')
    assert explanation['status'] == 'completed' and '`CCN` 的计算logP最高' in explanation['content']
    assert all(word in explanation['content'] for word in ('不能', '口服吸收', '溶解'))
    assert len(model.calls) == 3
    assert not any(f.get('tool_result_sequence') for f in first + second)


def test_comparison_scope_cannot_cross_a_replaced_table_or_session():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    source = WebTurnProjection('哪个 logP 最高？', 'owner', [descriptor_table()])
    assert read_displayed(source, saved('descriptors', 'highest', field='logp'))['status'] == 'completed'
    prior = source.entry['descriptor_comparison']
    replacement = descriptor_table()
    replacement['batch_property_evidence']['evidence_id'] = 'replacement'
    for owner, table in [('owner', replacement), ('another', descriptor_table())]:
        view = WebTurnProjection('那就能证明它吸收更好吗？', owner, [{**table, 'descriptor_comparison': prior}])
        answer = read_displayed(view, saved('descriptors', 'comparison_scope'))
        assert answer['status'] == 'partial' and 'CCO' not in answer['content']


def test_acknowledgement_preserves_the_comparison_without_reviving_an_action():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    rank = WebTurnProjection('哪个 logP 最高？', 'owner', [descriptor_table()])
    read_displayed(rank, saved('descriptors', 'highest', field='logp'))
    thanks = WebTurnProjection('谢谢！', 'owner', [{**rank.entry, 'pending_action': 'old'}])
    thanks._retain_acknowledged_results()
    continuation = WebTurnProjection('它吸收就更好吗？', 'owner', [thanks.entry])
    result = read_displayed(continuation, saved('descriptors', 'comparison_scope', detail='oral_absorption'))
    assert result['status'] == 'completed' and 'CCO' in result['content']
    assert 'pending_action' not in thanks.entry


def test_scope_of_an_unmeasured_outcome_does_not_introduce_absorption():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    view = WebTurnProjection('logP 最高的是谁？单凭这个就能断定它更耐储存吗？', 'owner', [descriptor_table()])
    result = read_displayed(view, saved('descriptors', 'highest', field='logp', detail='limits'))
    assert result['status'] == 'completed' and 'CCO' in result['content']
    assert '不能' in result['content'] and '吸收' not in result['content']


def test_integer_descriptor_counts_can_tie_without_hidden_precision():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    table = descriptor_table()
    for row in table['batch_property_evidence']['rows']:
        row['hba'] = 1
    view = WebTurnProjection('氢键受体数最多的是哪些？给出依据。', 'owner', [table])
    result = read_displayed(view, saved('descriptors', 'highest', detail='values', field='hba'))
    assert result['status'] == 'completed' and '并列' in result['content']


@pytest.mark.parametrize('query,operation,roles,expected', [
    ('用第二项的 logP 减去第一项的 logP。', 'difference', {}, '-0.0334'),
    ('第二项的 logP − 第一项的 logP 是多少？', 'difference', {}, '-0.0334'),
    ('Subtract the second row from the first row for logP.', 'subtract',
     {'minuend': 1, 'subtrahend': 2}, '= 0.0334'),
    ('从第一项到第二项，logP 的有符号变化是多少？', 'subtract',
     {'minuend': 2, 'subtrahend': 1}, '-0.0334'),
    ('第 2 项和第 1 项的 logP 相差多少？', 'difference', {}, '相差 0.0334'),
    ('这两项的 logP 相差多少？只给绝对差。', 'difference', {}, '相差 0.0334'),
    ('用第二项的 logP 减去第一项的 logP。', 'subtract',
     {'minuend': 1, 'subtrahend': 2}, None),
])
def test_descriptor_gap_and_signed_subtraction_read_raw_rows(tmp_path, query, operation, roles, expected):
    record = descriptor_table()
    record['batch_property_evidence']['tool_version'] = '1'
    proposal = saved('descriptors', operation, [1, 2], field='logp', **roles)
    reviews = [{'reference': '这两项', 'field': 'logp', 'named_subjects': []}] if query.startswith('这两项') else []
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'delta.sqlite'), ReadModel(proposal, *reviews))
    answer, frames = run_web_turn(handler, query, [record], 'owner')
    if expected is None:
        assert answer['status'] == 'partial' and '0.0334' not in answer['content'], answer
    else:
        assert answer['status'] == 'completed' and expected in answer['content'], answer
    assert not any(f.get('tool_result_sequence') for f in frames)


@pytest.mark.parametrize('has_raw', [True, False])
def test_rank_and_span_of_three_displayed_rows_use_verified_values(tmp_path, has_raw):
    record = descriptor_table()
    table = record['batch_property_evidence']
    table['tool_version'] = '1'
    table['rows'].append(dict(smiles='CO', logp=0.001, raw_properties={'logp': 0.00127}))
    if not has_raw:
        del table['rows'][1]['raw_properties']
    model = ReadModel(saved('descriptors', 'highest', field='logp', detail='range'),
                      {'field': 'logp', 'reference': '这批', 'named_subjects': []})
    store = SQLiteAgentStateStore(tmp_path / 'range.sqlite')
    handler = make_web_handler([], store, model)
    answer, frames = run_web_turn(handler, '谁的 logP 最高？把这批两端之间的跨度也报一下。', [record], 'owner')
    if has_raw:
        assert answer['status'] == 'completed' and '0.03607' in answer['content'], answer
        assert '`CO` 的计算logP最高' in answer['content']
        assert answer['content'].index('CCO') < answer['content'].index('CCN') < answer['content'].index('`CO`')
    else:
        assert answer['status'] == 'partial' and '原始' in answer['content'], answer
    assert not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('query', ['请比较这批分子的 logP。', '亲油性这列的两端隔了多少？'])
def test_whole_table_span_uses_all_original_rows_without_selecting_a_winner(tmp_path, query):
    record = descriptor_table()
    record['batch_property_evidence']['rows'].insert(0, dict(smiles='CO', logp=0.001,
        raw_properties={'logp': 0.00127}))
    ref = '这批分子' if '这批分子' in query else '亲油性这列'
    model = ReadModel(saved('descriptors', 'range', field='logp'), {'field': 'logp', 'reference': ref, 'named_subjects': []})
    store = SQLiteAgentStateStore(tmp_path / 'spread.sqlite')
    handler = make_web_handler([], store, model)
    answer, frames = run_web_turn(handler, query, [record], 'owner')
    assert len(model.calls) == 2
    assert answer['status'] == 'completed' and '0.03607' in answer['content'], answer
    assert answer['content'].index('`CO`') < answer['content'].index('`CCO`') < answer['content'].index('`CCN`')
    assert not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('reference', ['另外两行', ''])
def test_unverified_collective_reference_never_uses_the_pair(tmp_path, reference):
    record = descriptor_table()
    record['batch_property_evidence']['tool_version'] = '1'
    model = ReadModel(saved('descriptors', 'difference', [1, 2], field='logp'), {'reference': reference, 'field': 'logp', 'named_subjects': []})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'unbound-pair.sqlite'), model)
    answer, frames = run_web_turn(handler, '眼前这对的 logP 差多少？', [record], 'owner')
    assert answer['status'] == 'partial' and '0.0334' not in answer['content']
    assert not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize(('query', 'field', 'review'), [
    ('阿司匹林和布洛芬的 logP 跨度是多少？', 'logp', {'field': 'logp', 'reference': '阿司匹林和布洛芬'}),
    ('只用现有表，阿司匹林和布洛芬的 logP 跨度是多少？', 'logp',
     {'field': 'logp', 'reference': '现有表', 'named_subjects': ['阿司匹林', '布洛芬']}),
    ('这一批的 logP 跨度是多少？', 'molecular_weight',
     {'field': 'molecular_weight', 'reference': '这一批', 'named_subjects': []}),
])
def test_batch_span_rejects_a_substituted_table_or_descriptor(tmp_path, query, field, review):
    record = descriptor_table()
    for row, value in zip(record['batch_property_evidence']['rows'], [46.069, 45.085]):
        row['raw_properties']['molecular_weight'] = value
    read = saved('descriptors', 'range', field=field)
    model = ReadModel(read, review)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'range-scope.sqlite'), model)
    result, frames = run_web_turn(handler, query, [record], 'owner')
    assert result['status'] != 'completed' and '最高与最低相差' not in result['content']
    assert not any(frame.get('tool_result_sequence') for frame in frames)


def test_unversioned_batch_lets_pi_interpret_the_rank_before_local_compatibility(tmp_path):
    question = '这批分子，哪个 logP 最低？'
    model = ReadModel(saved('descriptors', 'lowest', field='logp', detail='values'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'legacy-rank.sqlite'), model)
    answer, frames = run_web_turn(handler, question, [descriptor_table()], 'owner')
    assert len(model.calls) == 1
    assert answer['status'] == 'completed' and '`CCN` 的计算logP最低' in answer['content'], answer
    assert not any(frame.get('tool_result_sequence') for frame in frames)


def test_legacy_descriptor_comparison_preserves_subtraction_roles():
    from src.web.property_comparison import descriptor_difference
    batch = descriptor_table()['batch_property_evidence']
    query = '第二项的 logP 减去第一项的 logP。'
    choice = dict(field='logp', rows=[1, 2], unit='logP')
    answer, complete = descriptor_difference(batch, choice, query)
    assert complete and '-0.0334' in answer
    del batch['rows'][1]['raw_properties']
    answer, complete = descriptor_difference(batch, choice, query)
    assert not complete and '缺少' in answer


def test_unspecified_pair_in_a_larger_batch_still_needs_row_numbers():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    record = descriptor_table()
    record['batch_property_evidence']['rows'].append({'smiles': 'CO', 'logp': 0.1})
    projection = WebTurnProjection('这两项的 logP 相差多少？', 'owner', [record])
    answer = read_displayed(projection, saved('descriptors', 'difference', [1, 2], field='logp'))
    assert answer['status'] == 'partial' and '序号' in answer['content']


@pytest.mark.parametrize('read', [
    saved('descriptors', 'values', [1], field='logp', batch='current', batch_ref='只读已有表格'),
    saved('descriptors', 'identity', [1]),
    None,
])
def test_descriptor_read_matches_equivalent_smiles_in_the_owned_table(tmp_path, read):
    model = ReadModel(read)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'alias.sqlite'), model)
    record = descriptor_table()
    record['batch_property_evidence']['tool_version'] = '1'
    answer, frames = run_web_turn(handler, '只读已有表格，OCC 的 logP 是多少？', [record], 'owner')
    assert answer['status'] == 'completed' and '-0.0014' in answer['content'], answer
    assert 'CCO' in answer['content'] and 'CCN' not in answer['content']
    import json
    offered = json.loads(model.calls[0][-1]['content'])
    assert offered['catalog']['descriptors']['matched_positions'] == {'OCC': [1]}
    assert offered['table_qualifier'] == '只读已有表格'
    assert not any(f.get('phase') == 'running' for f in frames)


def test_difference_proposal_cannot_substitute_a_table_for_named_drugs(tmp_path):
    record = descriptor_table()
    record['batch_property_evidence']['tool_version'] = '1'
    read = saved('descriptors', 'difference', [1, 2], field='logp')
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'pair.sqlite'), ReadModel(read))
    reply, frames = run_web_turn(handler, '阿司匹林和布洛芬的 logP 相差多少？', [record], 'owner')
    assert reply['status'] != 'completed' and '0.0334' not in reply['content'], reply
    assert not any(frame.get('tool_result_sequence') for frame in frames)


def test_reading_a_recorded_weight_table_cannot_reverse_an_explicit_extremum():
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    question = '这一张表里谁更轻？'
    view = WebTurnProjection(question, 'owner', [descriptor_table()])
    result = read_result(view, saved('descriptors','highest',field='molecular_weight'),enable_tools=False)
    assert result['status'] == 'partial' and '46.07' not in result['content']


def test_disagreement_about_a_spoken_winner_cannot_publish_a_ranking(tmp_path):
    import json
    query = '天平托哪一侧比较省力？'
    model = ReadModel(saved('descriptors','highest',field='molecular_weight'),
                      {'extrema':[{'clause':0,'field':'molecular_weight','order':'min'}]})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'uncertain-extremum.sqlite'), model)
    result, frames = run_web_turn(handler, query, [descriptor_table()], 'owner')
    assert result['status'] == 'partial' and '46.07' not in result['content']
    assert json.loads(model.calls[1][-1]['content']) == {'question':query,'clauses':[query]}
    assert not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('query,review', [('这一排谁最轻？', []),
    ('Of the entries on screen, who tips the scales least?', [{'extrema':[{'clause':0,'field':'molecular_weight','order':'min'}]}])])
def test_model_ranks_owned_descriptor_rows_without_scientific_execution(tmp_path, query, review):
    model = ReadModel(saved('descriptors', 'lowest', field='molecular_weight'), *review)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'saved.sqlite'), model)
    history = [descriptor_table()]
    complete, frames = run_web_turn(handler, query, history, 'owner')
    assert complete['status'] == 'completed' and 'CCN' in complete['content'] and '45.08' in complete['content'], complete
    assert len(model.calls) == 1 + len(review) and not any(frame.get('tool_result_sequence') for frame in frames)
    assert 'property_evidence' not in history[-1]  # a ranking does not select its winner


def test_model_reads_selected_activity_row_in_display_order(tmp_path):
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot
    snapshot = accepted_snapshot()
    model = ReadModel(saved('activity', 'conversion', [1], unit='μM', row_ref='榜首'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'saved.sqlite'), model)
    history = [{'activity_evidence': snapshot, 'activity_display_order': ['CCN', 'CCO']}]
    complete, frames = run_web_turn(handler, '帮我把榜首的效力用微摩尔写给同事。', history, SESSION)
    assert 'CCN' in complete['content'] and '0.1995' in complete['content'] and 'μM' in complete['content'], complete
    assert history[-1]['activity_conversion']['unit'] == 'μM' and history[-1]['activity_position'] == 1
    assert not any(frame.get('tool_result_sequence') for frame in frames)


def test_pi_inspects_the_selected_failed_activity_row_without_retry(tmp_path):
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot
    evidence = accepted_snapshot()
    observation = evidence['observations'][0]
    observation['provenance']['output_digest'] = 'synthetic-output'
    observation['data'][0].update(activity_class=None, activity_probability=None, predicted_pIC50=None,
        classification_regression_consistent=None, status='failed', execution_status='failed',
        success=False, errors={'bundle': 'species_model_unavailable'}, provenance={})
    history = [{'activity_evidence': evidence, 'activity_display_order': ['CCN', 'CCO']}]
    model = ReadModel(saved('activity', 'inspect', [2]), saved('activity', 'inspect', [2]))
    store = SQLiteAgentStateStore(tmp_path / 'failed-row.sqlite')
    handler = make_web_handler([], store, model)
    reply, _ = run_web_turn(handler, '第二项空着，可以把它归为无效吗？', history, SESSION)
    assert reply['status'] == 'partial' and all(term in reply['content'] for term in ('CCO', '物种', '实验'))
    assert 'CCN' not in reply['content'] and '6.7' not in reply['content']
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)
    changed, _ = run_web_turn(handler, '那第二项在 PDE5A 上也因为同样原因失败了吗？', history, SESSION)
    assert changed['status'] == 'partial' and '靶点' in changed['content']
    assert '未找到匹配请求物种' not in changed['content']
    assert len(model.calls) == 2 and not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_no_recalculation_reads_previous_activity_batch_in_its_display_order(tmp_path):
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot

    history = []
    for trace, order in [('older', ['CCN', 'CCO']), ('current', ['CCO', 'CCN'])]:
        evidence = accepted_snapshot()
        evidence['trace_id'] = trace
        observation = evidence['observations'][0]
        observation['quality']['evidence_id'] = f'{trace}-activity'
        observation['provenance']['output_digest'] = 'synthetic-output'
        history.append({'activity_evidence': evidence, 'activity_display_order': order})
    model = ReadModel(saved('activity', 'inspect', [2]))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'prior-activity.sqlite'), model)

    result, frames = run_web_turn(handler, '请列出上一批第二个分子的活性概率，不要重新计算。', history, SESSION)

    assert result['status'] == 'completed', result
    assert 'CCO' in result['content'] and '0.13' in result['content']
    assert 'CCN' not in result['content'] and '0.21' not in result['content']
    assert history[-1]['activity_evidence']['trace_id'] == 'current'
    assert not any(frame.get('tool_result_sequence') for frame in frames)


def test_named_activity_reference_cannot_select_part_of_a_structure():
    import asyncio
    from src.web.result_readback import choose_activity_batch, named_activity_options

    query = '含 NCC 的那份表第二行的浓度是多少？'
    options = named_activity_options(query)
    model = ReadModel({'scope': 'named', 'reference': 'CC 的那份表', 'absent': []})
    result = asyncio.run(choose_activity_batch(model, 'native', query, options,
        timeout_seconds=5, max_tokens=200, input_budget={'max_chars': 16000, 'history_max_chars': 0, 'history': []}))
    assert options and result is None


def test_explicit_reprediction_is_not_offered_as_a_historical_batch():
    from src.web.result_readback import named_activity_options

    assert not named_activity_options('重新预测 NCC 对 BuChE 的活性，然后显示第二项。')
    assert not named_activity_options('CCN')


def _activity_entry(trace, first, value, owner=None):
    from src.agent.evidence_followup import accepted_activity_evidence
    from tests.agent.test_activity_evidence_inspection import SESSION
    from tests.agent.test_browser_evidence_followup import accepted_result, prediction

    raw = accepted_result([prediction('CCO', value), prediction(first, 6.7, consistent=False)])
    raw['trace_id'] = trace
    observation = raw['tool_result_sequence'][0]
    observation.update(status='partial', success=False)
    observation['provenance']['output_digest'] = 'synthetic-output'
    evidence = accepted_activity_evidence(raw, f'预测 CCO 和 {first} 对 BuChE 的活性。', owner or SESSION)
    assert evidence is not None
    return {'activity_evidence': evidence, 'activity_display_order': [first, 'CCO'],
            'activity_position': 1, 'activity_conversion': {'unit': 'μM', 'explain': False}}


@pytest.mark.parametrize('layout', ['prefix', 'suffix', 'inline'])
def test_read_named_activity_batch_uses_its_original_order_without_switching_focus(tmp_path, layout):
    from tests.agent.test_activity_evidence_inspection import SESSION

    ref = '我记得有份 BuChE 的表里收了 NCC'
    row_question = '里面第二个候选折成 nM 是多少'
    question = {'prefix': ref + '，' + row_question + '？', 'suffix': row_question + '？' + ref + '。',
                'inline': ref + row_question + '？'}[layout]
    generic = '之前给 BuChE 算的那份'
    exclusions = '没收 CCN 和 CCCC 的 BuChE 活性表'
    history = [_activity_entry('oldest', 'CCN', 4.3), _activity_entry('middle', 'CCC', 4.8),
               _activity_entry('foreign', 'CCN', 6.0, 'elsewhere'), _activity_entry('latest', 'CCCC', 4.5)]
    model = ReadModel({'scope': 'named', 'reference': ref, 'absent': []}, saved('activity', 'conversion', [2], unit='nM'),
                      saved('activity', 'conversion', [1], unit='μM'), {'scope': 'named', 'reference': generic, 'absent': []},
                      {'scope': 'named', 'reference': exclusions, 'absent': ['CCN', 'CCCC']},
                      saved('activity', 'conversion', [2], unit='nM'))
    store = SQLiteAgentStateStore(tmp_path / 'named.sqlite')
    handler = make_web_handler([], store, model)
    old, _ = run_web_turn(handler, question, history, SESSION)
    assert 'CCO' in old['content'] and '5.012e+04 nM' in old['content'], old
    assert history[-1]['activity_evidence']['trace_id'] == 'latest'
    assert history[-1]['activity_conversion']['unit'] == 'μM'
    current, _ = run_web_turn(handler, '那当前第一行也按原单位写。', history, SESSION)
    assert 'CCCC' in current['content'] and '0.1995 μM' in current['content'], current
    ambiguous, _ = run_web_turn(handler, generic + '，第二项怎么判的？', history, SESSION)
    assert '多个' in ambiguous['content'] and '0.1995' not in ambiguous['content']
    assert history[-1]['activity_evidence']['trace_id'] == 'latest'
    excluded, _ = run_web_turn(handler, exclusions + '第二行折成 nM 是多少？', history, SESSION)
    assert 'CCO' in excluded['content'] and '1.585e+04 nM' in excluded['content'], excluded
    assert history[-1]['activity_evidence']['trace_id'] == 'latest'
    assert len(model.calls) == 6
    assert all(not store.get_tool_executions(t.trace_id) for t in handler.web_turns)


@pytest.mark.parametrize('query,source,focus,read_row', [
    ('后续都围绕含 NCC 的那份活性表。', 'resume', '后续都围绕含 NCC 的那份活性表', False),
    ('后续都围绕含 NCC 的那份活性表，第二行用 nM 写。', 'resume', '后续都围绕含 NCC 的那份活性表', True),
    ('我们后面的分析就沿用刚才翻看的那份。', 'resume_viewed', '我们后面的分析就沿用刚才翻看的那份', False),
])
def test_resume_activity_table_changes_subsequent_reads(tmp_path, query, source, focus, read_row):
    from tests.agent.test_activity_evidence_inspection import SESSION

    ref = '含 NCC 的那份活性表'
    earlier = _activity_entry('old', 'CCN', 4.3)
    latest = _activity_entry('latest', 'CCCC', 4.5)
    history = [earlier, _activity_entry('foreign', 'CCN', 7.0, 'foreign-owner'), latest]
    proposals = []
    if source == 'resume_viewed':
        proposals.extend([{'scope': 'named', 'reference': ref, 'absent': []},
                          saved('activity', 'conversion', [2], unit='nM')])
    choice = {'scope': source, 'focus_ref': focus}
    if source == 'resume':
        choice.update(reference=ref, absent=[])
    proposals.append(choice)
    if read_row:
        proposals.append(saved('activity', 'conversion', [2], unit='nM'))
    unit = 'nM' if read_row or source == 'resume_viewed' else 'μM'
    proposals.append(saved('activity', 'conversion', [1], unit=unit))
    model = ReadModel(*proposals)
    store = SQLiteAgentStateStore(tmp_path / 'focus.sqlite')
    handler = make_web_handler([], store, model)
    if source == 'resume_viewed':
        peek, _ = run_web_turn(handler, ref + '，第二行折成 nM 是多少？', history, SESSION)
        assert '5.012e+04 nM' in peek['content'] and history[-1]['activity_evidence']['trace_id'] == 'latest'
    result, _ = run_web_turn(handler, query, history, SESSION)
    assert '当前' in result['content'] and 'CCN' in result['content'], result
    if read_row:
        assert '5.012e+04 nM' in result['content']
    assert history[-1]['activity_evidence']['trace_id'] == 'old'
    assert history[-1]['activity_display_order'] == ['CCN', 'CCO']
    assert history[-1]['activity_conversion']['unit'] == unit
    following, _ = run_web_turn(handler, '那第一项呢？', history, SESSION)
    assert 'CCN' in following['content'] and ('199.5 nM' if unit == 'nM' else '0.1995 μM') in following['content']
    assert len(model.calls) == len(proposals)
    assert not any(store.get_tool_executions(turn.trace_id) for turn in handler.web_turns)


@pytest.mark.parametrize('question,focus', [
    ('别把刚看过的那份设为当前', '把刚看过的那份设为当前'),
    ('如果接下来都用刚看过的那份，会怎样？', '接下来都用刚看过的那份'),
])
def test_ineligible_focus_quote_cannot_promote_a_viewed_table(question, focus):
    import asyncio
    from src.web.result_readback import choose_activity_batch

    model = ReadModel({'scope': 'resume_viewed', 'focus_ref': focus})
    result = asyncio.run(choose_activity_batch(model, 'native', question, {}, True,
        timeout_seconds=5, max_tokens=200, input_budget={'max_chars': 16000, 'history_max_chars': 0, 'history': []}))
    assert result is None


def test_viewed_activity_receipt_requires_same_active_trace_owner_and_published_order():
    from src.web.result_readback import viewed_activity_entry
    from tests.agent.test_activity_evidence_inspection import SESSION

    old = _activity_entry('old', 'CCN', 4.3)
    active = _activity_entry('latest', 'CCCC', 4.5)
    receipt = {'session_id': SESSION, 'active_trace': 'latest', 'viewed_trace': 'old',
               'activity_display_order': ['CCN', 'CCO'], 'activity_position': 2}
    current = {**active, 'viewed_activity_batch': receipt}
    view = viewed_activity_entry(current, [old, active], SESSION)
    assert view['activity_position'] == 2 and 'activity_conversion' not in view
    assert viewed_activity_entry(current, [old, active], 'different') is None
    assert viewed_activity_entry(current, [active], SESSION) is None
    for invalid in [{'active_trace': 'replaced'}, {'session_id': 'another'}, {'activity_display_order': ['CCO', 'CCN']}]:
        assert viewed_activity_entry({**current, 'viewed_activity_batch': {**receipt, **invalid}}, [old], SESSION) is None


@pytest.mark.parametrize('with_row', [True, False])
def test_resume_previous_activity_table_by_relative_order(tmp_path, with_row):
    from tests.agent.test_activity_evidence_inspection import SESSION

    ref = '此后都以上一批活性表为准'
    question = ref + ('，第二行换成 nM。' if with_row else '。')
    read = (saved('activity', 'conversion', [2], unit='nM') if with_row else saved('activity', 'resume'))
    read.update(batch='previous', batch_ref='上一批', focus_ref=ref)
    unit = 'nM' if with_row else 'μM'
    model = ReadModel(read, saved('activity', 'conversion', [1], unit=unit))
    store = SQLiteAgentStateStore(tmp_path / 'relative.sqlite')
    handler = make_web_handler([], store, model)
    history = [_activity_entry('first', 'CCN', 4.3), _activity_entry('previous', 'CCC', 4.8),
               _activity_entry('latest', 'CCCC', 4.5)]
    result, _ = run_web_turn(handler, question, history, SESSION)
    assert '当前' in result['content'] and 'CCC' in result['content'], result
    if with_row:
        assert '1.585e+04 nM' in result['content']
    assert history[-1]['activity_evidence']['trace_id'] == 'previous'
    next_row, _ = run_web_turn(handler, '那第一项呢？', history, SESSION)
    assert '`CCC`' in next_row['content'] and unit in next_row['content']
    assert len(model.calls) == 2
    assert all(not store.get_tool_executions(turn.trace_id) for turn in handler.web_turns)


def test_explicit_current_activity_read_wins_after_a_mention_of_the_previous_batch(tmp_path):
    from tests.agent.test_activity_evidence_inspection import SESSION

    history = [_activity_entry('older', 'CCN', 4.3), _activity_entry('latest', 'CCCC', 4.5)]
    model = ReadModel(saved('activity', 'inspect', [2], batch='current', batch_ref='眼前这批'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'current.sqlite'), model)
    view, frames = run_web_turn(handler, '上一批先放一边，我要眼前这批第二行的原始 pIC50。', history, SESSION)
    assert '4.5' in view['content'] and '4.3' not in view['content'], view
    assert history[-1]['activity_evidence']['trace_id'] == 'latest'
    assert len(model.calls) == 1 and not any(frame.get('tool_result_sequence') for frame in frames)


def test_ambiguous_resume_keeps_the_active_table(tmp_path):
    from tests.agent.test_activity_evidence_inspection import SESSION

    current = _activity_entry('latest', 'CCCC', 4.5)
    history = [_activity_entry('old', 'CCN', 4.3), current]
    question = '之后都用那份 BuChE 活性表'
    model = ReadModel({'scope': 'resume', 'reference': '那份 BuChE 活性表', 'absent': [], 'focus_ref': question})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'ambiguous.sqlite'), model)
    answer, frames = run_web_turn(handler, question, history, SESSION)
    assert '多个' in answer['content']
    assert history[-1]['activity_evidence']['trace_id'] == 'latest'
    assert 'viewed_activity_batch' not in history[-1]
    assert not any(frame.get('tool_result_sequence') for frame in frames)


def test_model_reads_target_function_and_resolution_as_one_request(tmp_path):
    model = ReadModel(saved('target', 'lookup', fields=['function','resolution']))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'saved.sqlite'), model)
    history = [{'target_function_evidence': {'session_id':'owner','uniprot_id':'P27815','function':'Fixture annotation.'},
                'target_structure_evidence': {'session_id':'owner','trace_id':'t','structures':[
                    {'structure_id':'2QYK','resolution':2.1, 'uniprot_id':'P27815'}]}}]
    complete, frames = run_web_turn(handler, 'Give me the annotation and the finest structural detail available in that lookup.', history, 'owner')
    assert complete['status'] == 'completed' and all(s in complete['content'] for s in ('Fixture annotation.', '2QYK', '2.1')), complete
    assert len(model.calls) == 1 and not any(frame.get('tool_result_sequence') for frame in frames)


def test_semantic_read_checks_explicit_positions_and_owner():
    from src.web.result_readback import available_reads, read_result
    from src.web.web_business import WebTurnProjection
    prior = descriptor_table()
    view = WebTurnProjection('请读第二行的数据。', 'owner', [prior])
    other = WebTurnProjection(view.query, 'foreign', [prior])
    assert 'descriptors' not in available_reads(other)
    result = read_result(view, saved('descriptors','values',[1],field='logp'),enable_tools=True)
    assert result['status'] == 'partial' and 'CCO' not in result['content']


def test_rank_uses_raw_logp_and_reports_recorded_ties():
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    data = descriptor_table()
    rows = data['batch_property_evidence']['rows']
    for row, raw in zip(rows, (.1002, .1004)):
        row.update(logp=.1, raw_properties={'logp':raw})
    request = saved('descriptors', 'highest', field='logp')
    def answer():
        return read_result(WebTurnProjection('哪一项更靠上？','owner',[deepcopy(data)]), request, enable_tools=True)
    assert 'CCN' in answer()['content'] and 'CCO' not in answer()['content']
    rows[0]['raw_properties']['logp'] = .1004
    assert all(s in answer()['content'] for s in ('CCO','CCN'))


@pytest.mark.parametrize('review,complete', [('max', True), ('min', False), (None, False)])
def test_conditional_descriptor_choice_checks_intent_then_ranks_raw_rows(tmp_path, review, complete):
    from src.agent.contracts.decision import ToolDecision
    from src.agent.decision_transport import DecisionResponse
    query = '如果要挑更疏水的那个，按原始记录应该是哪一行？'
    class Reviewer(ReadModel):
        async def decide(self, messages, **kwargs):
            if 'review_descriptor_display' not in messages[0]['content']:
                return await super().decide(messages, **kwargs)
            self.calls.append(messages)
            extrema = [{'clause': 0, 'field': 'logp', 'order': review}] if review else []
            return DecisionResponse(ToolDecision(version='1', action='tool', tool_name='review_descriptor_display',
                arguments={'extrema': extrema}, purpose='核对比较准则'), None, 'review', {})
    model = Reviewer(saved('descriptors', 'highest', field='logp'), {})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'precision.sqlite'), model)
    record = descriptor_table()
    for row, raw in zip(record['batch_property_evidence']['rows'], (1.83972, 1.83980)):
        row.update(logp=1.84, raw_properties={'logp': raw})
    result, frames = run_web_turn(handler, query, [record], 'owner')
    assert result['status'] == ('completed' if complete else 'partial'), result
    assert ('第 2 项 CCN（1.8398）' in result['content']) is complete
    assert '第 1 项' not in result['content'] and len(model.calls) == 2
    assert not any(frame.get('tool_result_sequence') for frame in frames)


def test_normal_chat_dispatches_an_overlapping_descriptor_batch_to_goal_executor(monkeypatch, tmp_path):
    from src.agent.tools.property_calculator import PropertyCalculator
    from src.web import goal_delivery

    seen = []
    async def observe(runtime, handler, sender, turn, destination, **kwargs):
        seen.append(turn.goal.goal)
        await destination.send_text(__import__('json').dumps({
            'type': 'complete', 'trace_id':turn.trace_id,'content':'routed','status':'completed'}))
    monkeypatch.setattr(goal_delivery, 'execute_goal', observe)
    handler = make_web_handler([PropertyCalculator()], SQLiteAgentStateStore(tmp_path / 'normal.sqlite'))
    prior = descriptor_table()
    prior['batch_property_evidence'].update(tool_version='1', row_sources=[{'position': 1}, {'position': 2}])
    query = '比较 CCN、CO 和 CCO 的分子量。'
    run_web_turn(handler, query, [prior], 'owner')
    assert seen == [query]


def test_similarly_worded_choice_resolves_the_active_table_with_pi_before_legacy_routes(tmp_path):
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot
    model = ReadModel(saved('activity', 'inspect', [2]))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'collision.sqlite'), model)
    prior = descriptor_table()
    prior['batch_property_evidence']['session_id'] = SESSION
    prior.update(descriptor_metric='logp', activity_evidence=accepted_snapshot(),
                 activity_display_order=['CCO', 'CCN'], activity_brief=True)
    result, _ = run_web_turn(handler, '那第二个呢？', [prior], SESSION)
    assert 'pIC50' in result['content'] and 'CCN' in result['content'] and len(model.calls) == 1


def test_incomplete_mixed_table_protocol_is_repaired_and_uses_receipts_for_both_turns(tmp_path):
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot
    prior = descriptor_table()
    prior['batch_property_evidence']['session_id'] = SESSION
    prior.update(activity_evidence=accepted_snapshot(), activity_display_order=['CCO', 'CCN'])
    model = ReadModel({'source':'activity', 'positions':[2], 'scope':'current'},
        {**saved('activity','conversion',[2],unit='μM'), 'scope':'current'},
        {**saved('descriptors','lowest',field='molecular_weight'), 'scope':'current'})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'mixed-repair.sqlite'), model)
    history = [prior]
    converted, _ = run_web_turn(handler, '请用微摩尔给我报第二项的效力。', history, SESSION)
    assert converted['status'] == 'partial' and all(v in converted['content'] for v in ('CCN','0.1995','μM','不一致'))
    ranked, _ = run_web_turn(handler, '天平会向哪一边倾？报本批更轻那个的原编号。', history, SESSION)
    assert ranked['status'] == 'completed' and all(v in ranked['content'] for v in ('第 2 项','CCN','45.08'))
    assert len(model.calls) == 3


def test_model_cannot_fill_absent_historical_table_from_current_values(tmp_path):
    prior = descriptor_table()
    prior['batch_property_evidence']['tool_version'] = '1'
    question = '被眼前这张替下去的那张表，哪个最轻？'
    model = ReadModel(saved('descriptors','lowest',field='molecular_weight',batch='previous',batch_ref='被眼前这张替下去的'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'no-prior.sqlite'), model)
    result, _ = run_web_turn(handler, question, [prior], 'owner')
    assert result['status'] == 'partial' and '上一批' in result['content']
    assert 'CCN' not in result['content'] and 'CCO' not in result['content']
    assert len(model.calls) == 1


def test_model_can_rank_the_consistent_activity_subset_without_rerunning_a_prediction(tmp_path):
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot
    model = ReadModel(saved('activity','rank_consistent'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'rank-consistent.sqlite'), model)
    history = [{'activity_evidence':accepted_snapshot(), 'activity_display_order':['CCO','CCN']}]
    result, frames = run_web_turn(handler, '两套判断都点头的先排个座次，其余留下原因。', history, SESSION)
    assert '活性证据排序（复用上一轮）' in result['content'] and '不一致' in result['content']
    assert len(model.calls) == 1 and not any(frame.get('tool_result_sequence') for frame in frames)


def test_two_unusable_mixed_read_proposals_do_not_fall_through_to_model_prose(tmp_path):
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot
    prior = descriptor_table()
    prior['batch_property_evidence']['session_id'] = SESSION
    prior.update(activity_evidence=accepted_snapshot(), activity_display_order=['CCO', 'CCN'])
    model = ReadModel({'source':'activity', 'positions':[2]}, {'unexpected':'protocol'})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'unresolved.sqlite'), model)
    result, _ = run_web_turn(handler, '请用微摩尔给我报第二项的效力。', [prior], SESSION)
    assert result['status'] == 'partial' and '确认' in result['content'] and len(model.calls) == 2


def test_real_receipt_always_asks_pi_before_the_old_single_table_shortcut(tmp_path):
    model = ReadModel(saved('descriptors', 'values', [2], field='logp'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'signed.sqlite'), model)
    prior = descriptor_table()
    prior.update(descriptor_metric='logp')
    prior['batch_property_evidence']['tool_version'] = '1'
    complete, _ = run_web_turn(handler, '那第二个呢？', [prior], 'owner')
    assert 'CCN' in complete['content'] and len(model.calls) == 1


@pytest.mark.parametrize(('question', 'review'), [
    ('你说过可以重新计算，我只想抄下第二项表里的亲脂性数值。', [{'intent': 'read_existing'}]),
    ('帮我把第二项那格反映亲脂性的数值抄到笔记里。', []),
])
def test_abstaining_reader_recovers_the_requested_cell_after_the_first_proposal(tmp_path, question, review):
    decisions = [{}, saved('descriptors', 'values', [2], field='logp'), *review]
    model = ReadModel(*decisions)
    store = SQLiteAgentStateStore(tmp_path / 'recover-read.sqlite')
    handler = make_web_handler([], store, model)
    table = descriptor_table()
    table['batch_property_evidence']['tool_version'] = '1'
    result, _ = run_web_turn(handler, question, [table], 'owner')
    assert result['status'] == 'completed' and '-0.0348' in result['content'], result
    assert 'CCN' in result['content'] and 'CCO' not in result['content']
    assert len(model.calls) == len(decisions)
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_unresolved_previous_calculation_mention_does_not_start_a_new_run(tmp_path):
    model = ReadModel({}, {})
    store = SQLiteAgentStateStore(tmp_path / 'unresolved-read.sqlite')
    handler = make_web_handler([], store, model)
    table = descriptor_table()
    table['batch_property_evidence']['tool_version'] = '1'
    answer, _ = run_web_turn(handler, '你说过可以重新计算，我只想抄下第二项表里的亲脂性数值。', [table], 'owner')
    assert answer['status'] == 'partial' and '确认' in answer['content']
    assert len(model.calls) == 2 and not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_past_calculation_mention_allows_reading_the_current_value(tmp_path):
    query = '你提过可以重新计算。我这次只想看现有表里第二项的 logP。'
    model = ReadModel(saved('descriptors', 'values', [2], field='logp'),
                      {'intent': 'read_existing'})
    store = SQLiteAgentStateStore(tmp_path / 'past-calculation.sqlite')
    handler = make_web_handler([], store, model)
    record = descriptor_table()
    record['batch_property_evidence']['tool_version'] = '1'
    result, _ = run_web_turn(handler, query, [record], 'owner')
    assert result['status'] == 'completed' and '-0.0348' in result['content'], result
    assert 'CCN' in result['content'] and 'CCO' not in result['content']
    assert len(model.calls) == 2 and not store.get_tool_executions(handler.web_turns[-1].trace_id)


@pytest.mark.parametrize('ref,intent,expected', [
    ('你提过可以重新计算', 'read_existing', 'unresolved_read'),
    ('完全不在本轮的要求', 'new_work', 'unresolved_read'),
    ('核对第二项', 'new_work', 'unresolved_read'),
    ('请独立跑一遍复核', 'new_work', 'current_descriptor_work'),
])
def test_fresh_proposal_requires_current_evidence_of_intent(ref, intent, expected):
    import asyncio
    from src.agent.contracts.decision import ToolDecision
    from src.agent.decision_transport import DecisionResponse
    from src.web.result_readback import propose_read

    question = ('上一轮只用已有记录。这次请独立跑一遍复核第二行的 logP。' if ref == '请独立跑一遍复核' else
                '你提过可以重新计算。我这次只想看现有表里第二项的 logP。')
    if ref == '核对第二项':
        question = '只用已有记录核对第二项的 logP。'
    class Model(ReadModel):
        async def decide(self, messages, **kwargs):
            if self.calls:
                return await super().decide(messages, **kwargs)
            self.calls.append(messages)
            decision = ToolDecision(version='1', action='tool', tool_name='request_new_work',
                                    arguments={'request_ref': ref}, purpose='判定本轮操作')
            return DecisionResponse(decision, None, 'proposal', {})
    model = Model({'intent': intent})
    reply = asyncio.run(propose_read(model, 'native', question,
        {'descriptors': {'fields': ['logp'], 'rows': ['CCO', 'CCN']}}, timeout_seconds=3,
        max_tokens=400, input_budget={'max_chars': 8000, 'history_max_chars': 0, 'history': []},
        reserve_review=lambda: True))
    assert reply == {'source': expected, 'remaining': ''}
    assert len(model.calls) == (1 if ref in ('完全不在本轮的要求', '核对第二项') else 2)


@pytest.mark.parametrize('batch,expected', [('current', 'current_descriptor_work'), ('previous', 'unresolved_read'),
                                            ('unclear', 'unresolved_read'), (None, 'unresolved_read')])
def test_reviewed_execution_binds_the_table_before_reusing_an_ordinal(batch, expected):
    import asyncio
    from src.web.result_readback import propose_read
    table = '眼前这张表' if batch == 'current' else '被替换的那张表'
    query = f'请按原设置独立复核{table}的第二项。'
    review = {'intent': 'new_work'}
    if batch:
        review['batch'] = batch
    model = ReadModel({'route': 'new_work', 'request_ref': query}, review)
    catalog = {'descriptors': {'rows': ['CCO', 'CCN'], 'fields': ['logp']},
               'previous_tables': {'descriptors': {'rows': ['CO', 'CCC'], 'fields': ['logp']}}}
    result = asyncio.run(propose_read(model, 'native', query, catalog, timeout_seconds=3, max_tokens=400,
        input_budget={'max_chars': 8000, 'history_max_chars': 0, 'history': []}, reserve_review=lambda: True))
    assert result['source'] == expected


@pytest.mark.parametrize(('selected', 'question', 'expected'), [
    ('CCN', '沿用刚才那个结构和项目，另跑一份数值供我交叉核对。', 'repeat_focused_properties'),
    (None, '沿用刚才那个结构和项目，另跑一份数值供我交叉核对。', 'unresolved_read'),
    ('CO', '沿用刚才那个结构和项目，另跑一份数值供我交叉核对。', 'unresolved_read'),
    ('CCN', '用 CCO 另跑一份数值。', 'unresolved_read'),
    ('CCN', '改用第一项另跑一份数值。', 'unresolved_read'),
    ('CCN', '沿用同一结构改算 TPSA。', 'unresolved_read'),
])
def test_only_a_current_implicit_focus_can_repeat_the_displayed_properties(selected, question, expected):
    import asyncio
    from src.web.result_readback import propose_read
    model = ReadModel({'route': 'new_work', 'request_ref': question}, {'intent': 'new_work', 'reuse': 'focused_properties'})
    table = {'rows': ['CCO', 'CCN'], 'fields': ['logp'], 'selected': selected, 'repeat_fields': ['logp']}
    result = asyncio.run(propose_read(model, 'native', question, {'descriptors': table}, timeout_seconds=3,
        max_tokens=400, input_budget={'max_chars': 8000, 'history_max_chars': 0, 'history': []},
        reserve_review=lambda: True))
    assert result == {'source': expected, 'remaining': ''}


@pytest.mark.parametrize(('question', 'first', 'review'), [
    ('给这张卡另外做一份。', {'route': 'new_work', 'request_ref': '另外做一份'},
     {'intent': 'new_work', 'reuse': 'focused_properties', 'input': 'previous_card'}),
    ('刚才说过另做一份，我只想看记录。', {'route': 'new_work', 'request_ref': '另做一份'},
     {'intent': 'read_existing'}),
    ('读回这张卡的 TPSA。', {'source': 'selected_card', 'fields': ['logp']}, None),
])
def test_card_proposal_cannot_switch_the_input_or_the_requested_field(question, first, review):
    import asyncio
    from src.web.result_readback import propose_read
    model = ReadModel(first, review)
    result = asyncio.run(propose_read(model, 'native', question, {'selected_card': {'fields': ['logp', 'tpsa']}},
        timeout_seconds=3, max_tokens=400, input_budget={'max_chars': 8000, 'history_max_chars': 0, 'history': []},
        reserve_review=lambda: True))
    assert result == {'source': 'unresolved_read', 'remaining': ''}


def test_versioned_read_cannot_take_over_a_new_calculation(tmp_path):
    from src.web.result_readback import propose_read
    import asyncio
    question = '重新计算 CCN 的 logP。'
    supplied = saved('descriptors','values',[2],field='logp')
    model = ReadModel(supplied)
    result = asyncio.run(propose_read(model, 'native', question,
        {'descriptors':{'rows':['CCO','CCN'],'fields':['logp']}}, timeout_seconds=3,
        max_tokens=400, input_budget={'max_chars':3200,'history_max_chars':0,'history':[]}))
    assert result is None


def test_semantic_read_cannot_invent_an_unselected_activity_candidate():
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    after = WebTurnProjection('换算成 nM 呢？', SESSION, [{'activity_evidence': accepted_snapshot()}])
    view = read_result(after, saved('activity','conversion',[2],unit='nM'), enable_tools=False)
    assert view['status'] == 'partial' and 'CCN' not in view['content']
    assert 'activity_position' not in after.entry


def test_target_batch_read_binds_multiple_fields_to_original_position(tmp_path):
    model = ReadModel(saved('target_batch','lookup',[2],fields=['function','experimental']))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'target-table.sqlite'), model)
    rows = [{'uniprot_id': acc, 'function': note, 'experimental': has, 'status':'annotated',
             'example_pdb': None} for acc, note, has in [('P27815','First annotation.',True), ('P00533','Second annotation.',False)]]
    history = [{'target_batch_evidence': {'session_id':'owner','evidence_id':'db1', 'rows':rows,'topic':'function'}}]
    complete, _ = run_web_turn(handler, 'For the second one, summarize both what it does and whether the lookup reported a solved structure.', history, 'owner')
    assert complete['status'] == 'completed' and all(s in complete['content'] for s in ('Second annotation.', '未返回实验结构'))
    assert 'P27815' not in complete['content']


def test_historical_descriptor_read_keeps_the_current_table_and_focus(tmp_path):
    previous, current = descriptor_table(), descriptor_table()
    current['batch_property_evidence'].update(evidence_id='p2',trace_id='next')
    current['batch_property_evidence']['rows'] = [{'smiles':'CO','molecular_weight':32.04},
                                                 {'smiles':'C','molecular_weight':16.04}]
    model = ReadModel(saved('descriptors','lowest',field='molecular_weight'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'historic.sqlite'), model)
    history = [previous, current]
    result, _ = run_web_turn(handler, '回看上一批，哪一项最轻？', history, 'owner')
    assert 'CCN' in result['content'] and '45.08' in result['content']
    assert history[-1]['descriptor_carry']['batch_property_evidence']['evidence_id'] == 'p2'


@pytest.mark.parametrize('tail,scope,expected', [
    ('圈出其中最轻的候选。', {}, 'CCN'),
    ('再报眼前新表最轻的候选。', {'batch':'current'}, '16.04'),
])
def test_each_clause_retains_or_switches_the_selected_historical_table(tmp_path, tail, scope, expected):
    old, current = descriptor_table(), descriptor_table()
    current['batch_property_evidence'].update(trace_id='next',evidence_id='p2',tool_version='1',
        rows=[{'smiles':'CO','molecular_weight':32.04},{'smiles':'C','molecular_weight':16.04}])
    first = saved('descriptors','identity',[1],batch='previous',batch_ref='上一批',remaining=tail)
    model = ReadModel(first, saved('descriptors','lowest',field='molecular_weight', **scope))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'old-dual.sqlite'), model)
    history = [old, current]
    result, _ = run_web_turn(handler, '上一批第 1 项的 SMILES 是什么——' + tail, history, 'owner')
    assert result['status'] == 'completed' and all(v in result['content'] for v in ('CCO',expected))
    assert history[-1]['descriptor_carry']['batch_property_evidence']['evidence_id'] == 'p2'


def test_repeated_local_reads_preserve_the_published_display_order(tmp_path):
    prior = {'candidate_evidence':{'session_id':'owner','trace_id':'mix','generated_order':['CCO','CCN'], 'candidates':[
        {'canonical_smiles':'CCN','properties':{'molecular_weight':45.08},'sources':[{'tool_name':'property_calculator','evidence_id':'p'}]},
        {'canonical_smiles':'CCO','properties':{'molecular_weight':46.07},'sources':[{'tool_name':'property_calculator','evidence_id':'p'}]}]}}
    model = ReadModel(saved('descriptors','lowest',field='molecular_weight'), saved('descriptors','identity',[1]))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'display-order.sqlite'), model)
    history = [prior]
    first,_ = run_web_turn(handler, '圈出更轻的那一项。', history, 'owner')
    second,_ = run_web_turn(handler, '现在报第一项的身份。', history, 'owner')
    assert '第 2 项 CCN' in first['content'] and 'CCO' in second['content']


def test_explicit_pdb_limits_scope_even_when_table_contains_higher_resolution():
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    prior = {'target_structure_evidence':{'session_id':'owner','trace_id':'s','structures':[
        {'structure_id':'2QYK','resolution':2.1},{'structure_id':'1M17','resolution':1.9},
        {'structure_id':'1IVO','resolution':1.3}]}}
    view = WebTurnProjection('只比 2QYK 和 1M17，两者哪个分辨率更高？','owner',[prior])
    result = read_result(view, saved('target','lookup',fields=['resolution']),enable_tools=True)
    assert '1M17' in result['content'] and '1IVO' not in result['content']


def test_wrong_head_position_rejected_even_with_verbatim_row_reference():
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    after = WebTurnProjection('把榜首的预测值换算成 nM。', SESSION, [{'activity_evidence': accepted_snapshot()}])
    result = read_result(after, saved('activity','conversion',[2],unit='nM',row_ref='榜首'), enable_tools=False)
    assert 'activity_position' not in after.entry and 'CCN' not in result['content']


def test_pi_can_name_the_predecessor_without_literal_previous_batch_keyword(tmp_path):
    old, now = descriptor_table(), descriptor_table()
    now['batch_property_evidence'].update(trace_id='current', evidence_id='e2')
    now['batch_property_evidence']['rows'] = [{'smiles':'CCC','molecular_weight':44.10}]
    model = ReadModel(saved('descriptors','lowest',field='molecular_weight',batch='previous',batch_ref='被眼前这张替下去的'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'earlier.sqlite'), model)
    history = [old, now]
    result, _ = run_web_turn(handler, '被眼前这张替下去的那张表，哪个最轻？', history, 'owner')
    assert '45.08' in result['content'] and 'CCN' in result['content'] and 'CCC' not in result['content']
    assert history[-1]['descriptor_carry']['batch_property_evidence']['evidence_id'] == 'e2'


def test_row_identity_does_not_consume_an_additional_nonstandard_imperative():
    from src.web.molecular_row_readback import row_read_requested
    assert not row_read_requested('性质表第 2 项的 SMILES 是什么？顺便把最轻的候选圈出来。')


def test_model_can_point_to_a_verbatim_separate_clause_after_an_em_dash():
    import asyncio
    from src.web.result_readback import propose_read
    rest = '圈出最轻的候选。'
    query = '性质表第 2 项的 logP 是多少——' + rest
    proposal = saved('descriptors','values',[2],field='logp')
    proposal['remaining'] = rest
    model = ReadModel(proposal)
    read = asyncio.run(propose_read(model, 'native', query, {'descriptors':{'rows':['CCO','CCN'],'fields':['logp']}},
        timeout_seconds=3, max_tokens=300,input_budget={'max_chars':5000,'history_max_chars':0,'history':[]}))
    assert read and read['remaining'] == rest


def test_descriptor_read_examples_distinguish_requested_values_identity_and_judgment():
    import json
    from src.web.displayed_science import read_prompt
    prompt = read_prompt({'descriptors': {'rows': ['CCO', 'CCN'], 'fields': ['tpsa', 'hba']}})
    start = prompt.index('[{')
    examples, _ = json.JSONDecoder().raw_decode(prompt[start:])
    cells = [row for row in examples if row['operation'] == 'values']
    assert any(len(row['positions']) == 1 and row['field'] == 'tpsa' for row in cells)
    assert all('field' not in row for row in examples if row['operation'] == 'identity')
    judgments = [row for row in examples if row['operation'] == 'assess_outcome']
    assert any(row.get('basis') == [] for row in judgments)
    assert any([part['field'] for part in row['basis']] == ['tpsa'] for row in judgments)


def test_home_can_read_a_previously_hidden_column_without_widening_the_default_report(tmp_path):
    from src.agent.contracts import AgentContext, AgentResult
    from src.system.scientific_contracts import ToolProvenance, ToolResult
    from src.system.scientific_status import RunOutcome
    from src.web.web_business import WebTurnProjection
    rows = [{'smiles': smiles, 'properties': {'molecular_weight': mw, 'logp': logp, 'tpsa': area,
             'hbd': 1, 'hba': 1}, 'raw_properties': {'tpsa': area}}
            for smiles, mw, logp, area in [('CCO', 46.07, -.001, 20.23), ('CCN', 45.08, -.035, 26.02)]]
    turn = WebTurnProjection('比较 CCO 和 CCN 的分子量和 logP。', 'owner', [])
    receipt = ToolResult.success_result('property_calculator', rows, quality={'validated': True, 'evidence_id': 'p'},
                                        provenance=ToolProvenance('property_calculator', input_digest='p'))
    turn.capture(AgentResult('calc', True, 'done', tool_results=[receipt], final_answer='done',
                 outcome=RunOutcome.COMPLETED, metadata={'binding_profile': 'medchat-web-v1'}),
                 context=AgentContext(turn.query, 'calc', session_id='owner', metadata={'metrics': ['mw', 'logp']}))
    model = ReadModel(saved('descriptors', 'assess_outcome', judgment='适合优先推进', checks=['activity']),
                      saved('descriptors', 'values', [2], field='tpsa'))
    store = SQLiteAgentStateStore(tmp_path / 'captured.sqlite')
    handler = make_web_handler([], store, model)
    history = [turn.entry]
    summary, _ = run_web_turn(handler, '这两项记录能看出哪一个适合优先推进吗？', history, 'owner')
    assert summary['status'] == 'partial' and all(x in summary['content'] for x in ('46.07', '45.08'))
    assert all(x not in summary['content'] for x in ('TPSA', '氢键'))
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)
    answer, _ = run_web_turn(handler, '第二行，描述极性表面积的那个数给我就好。', history, 'owner')
    assert answer['status'] == 'completed' and all(x in answer['content'] for x in ('CCN', '26.02', 'Å²'))
    assert all(x not in answer['content'] for x in ('logP', '分子量', '氢键', 'CCO'))
    assert len(model.calls) == 2 and not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_composite_candidate_evidence_can_read_properties_without_acquiring_execution_authority(tmp_path):
    prior = {'candidate_evidence':{'session_id':'owner','trace_id':'mix','candidates':[
        {'canonical_smiles':'CCN', 'properties':{'molecular_weight':45.08,'logp':-.035},
         'sources':[{'tool_name':'property_calculator','evidence_id':'p1'}]},
        {'canonical_smiles':'CCO', 'properties':{'molecular_weight':46.07,'logp':-.001},
         'sources':[{'tool_name':'property_calculator','evidence_id':'p1'}]}]}}
    model = ReadModel(saved('descriptors','lowest',field='molecular_weight'),
                      {'extrema':[{'clause':0, 'field':'molecular_weight', 'order':'min'}]})
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'multi.sqlite'), model)
    history = [prior]
    view,_ = run_web_turn(handler,'Which of these tips the scale less?',history,'owner')
    assert 'CCN' in view['content'] and '第 1 项' in view['content']
    assert 'batch_property_evidence' not in history[-1] and 'property_evidence' not in history[-1]


@pytest.mark.parametrize(('tail', 'scope', 'quote', 'expected'), [
    ('只给它查 Lipinski 规则。', 'comparison', '它', 'table_rule_check'),
    ('改给 CCO 查 Lipinski 规则。', 'comparison', 'CCO', 'descriptors'),
    ('给第一项查 Lipinski 规则。', 'comparison', '第一项', 'unresolved_read'),
    ('两个都分别检查 Lipinski 规则。', 'all', '两个都分别', 'table_rule_check'),
    ('我想查 Lipinski 规则。', 'unclear', '', 'unresolved_read'),
    ('只给它查 Lipinski 规则。', 'comparison', '例子里的分子', 'unresolved_read'),
])
def test_comparison_plan_binds_the_rule_clause_to_existing_rows(tail, scope, quote, expected):
    import asyncio
    from src.web.result_readback import propose_read
    catalog = {'descriptors': {'rows': ['CCO', 'CCN'], 'fields': ['molecular_weight']}}
    decision = saved('descriptors', 'lowest', field='molecular_weight', remaining=tail)
    model = ReadModel(decision, {'scope': scope, 'quote': quote})
    read = asyncio.run(propose_read(model, 'native', '表里哪个最轻？' + tail, catalog,
        timeout_seconds=5, max_tokens=400, input_budget=None, reserve_review=lambda: True))
    assert read and read['source'] == expected
    if expected == 'table_rule_check':
        assert read['smiles'] == ['CCO', 'CCN']
        if scope == 'comparison':
            assert read['dependency'] == dict(field='molecular_weight', order='min', smiles=read['smiles'])
        else:
            assert 'dependency' not in read
    elif expected == 'descriptors':
        assert read['remaining'] == tail


@pytest.mark.parametrize(('tail', 'intent', 'action'), [
    ('规则是对第一个查，不一定是最重的。', 'check', 'clarify_rules'),
    ('Lipinski 规则是对第一个查，不一定是最重的。', 'check', 'check'),
    ('第一个先别查 Lipinski 规则。', 'defer', 'read_only'),
    ('对第三个做 Lipinski 检查。', 'check', 'clarify_row'),
])
def test_numbered_check_cannot_replace_the_comparison_with_a_cell_read(tail, intent, action):
    import asyncio
    from src.web.result_readback import propose_read
    question = '两行谁更重？' + tail
    catalog = {'descriptors': {'rows': ['CCN', 'CCO'], 'fields': ['molecular_weight', 'logp']}}
    model = ReadModel(saved('descriptors', 'values', [1], field='molecular_weight'),
                      dict(intent=intent, field='molecular_weight', order='max'))
    plan = asyncio.run(propose_read(model, 'native', question, catalog, timeout_seconds=5, max_tokens=400,
                                    input_budget=None, reserve_review=lambda: True))
    assert plan['source'] == 'table_rule_check'
    assert plan['comparison']['operation'] == 'highest' and plan['comparison']['remaining'] == tail
    assert plan['comparison']['positions'] == [] and plan['smiles'] == ['CCN', 'CCO']
    assert plan['action'] == action and 'dependency' not in plan
    if action == 'check':
        assert plan['selected_smiles'] == ['CCN']


def test_review_can_keep_the_introduction_and_rule_qualifiers_in_their_original_clauses():
    import asyncio
    from src.web.result_readback import propose_read
    first = '请帮我看看，哪一行更重？'
    tail = 'Lipinski 规则，只给第一项查。'
    model = ReadModel(saved('descriptors', 'values', [1], field='molecular_weight'),
                      dict(intent='check', field='molecular_weight', order='max', through=2))
    plan = asyncio.run(propose_read(model, 'native', first + tail,
        {'descriptors': {'fields': ['molecular_weight'], 'rows': ['CCN', 'CCO']}},
        reserve_review=lambda: True, timeout_seconds=5, max_tokens=400, input_budget=None))
    assert plan['source'] == 'table_rule_check' and plan['action'] == 'check'
    assert plan['comparison']['remaining'] == tail and plan['selected_smiles'] == ['CCN']


@pytest.mark.parametrize(('through', 'order'), [(True, 'max'), (3, 'max'), (2, 'max'), (1, 'min')])
def test_numbered_review_cannot_drop_the_rule_name_or_reverse_the_first_question(through, order):
    import asyncio
    from src.web.result_readback import propose_read
    query = '两行谁更重？Lipinski 规则，只给第一项查。'
    model = ReadModel(saved('descriptors', 'values', [1], field='molecular_weight'),
                      dict(intent='check', field='molecular_weight', order=order, through=through))
    plan = asyncio.run(propose_read(model, 'native', query,
        {'descriptors': {'fields': ['molecular_weight'], 'rows': ['CCN', 'CCO']}},
        reserve_review=lambda: True, timeout_seconds=5, max_tokens=400, input_budget=None))
    assert plan == {'source': 'unresolved_read', 'remaining': ''}


@pytest.mark.parametrize(('choice', 'expected'), [
    ({}, 'unresolved_read'),
    ({'intent': 'single_read'}, 'descriptors'),
])
def test_only_a_confirmed_single_read_can_absorb_a_later_row_reference(choice, expected):
    import asyncio
    from src.web.result_readback import propose_read
    query = ('What did it weigh? Use the first row.' if choice else
             'Which one would tip the scales further? Apply the rule to the first row.')
    model = ReadModel(saved('descriptors', 'values', [1], field='molecular_weight'), choice)
    plan = asyncio.run(propose_read(model, 'native', query,
        {'descriptors': {'fields': ['molecular_weight'], 'rows': ['CCN', 'CCO']}},
        reserve_review=lambda: True, timeout_seconds=5, max_tokens=400, input_budget=None))
    assert plan['source'] == expected
    if choice:
        assert plan['positions'] == [1] and not plan['remaining']


@pytest.mark.parametrize(('question', 'mark', 'expected'), [
    ('What did it weigh? I mean the first row.', ['I'], 'CCO'),
    ('Would the second row show what I asked about?', ['I'], 'CCN'),
    ('Can you read the first row for label B please?', ['B'], 'CCO'),
])
def test_prose_that_is_also_an_atom_cannot_replace_a_published_row(tmp_path, question, mark, expected):
    atom, = mark
    position = 1 if expected == 'CCO' else 2
    model = ReadModel(saved('descriptors', 'values', [position], field='molecular_weight'), {'prose': mark})
    store = SQLiteAgentStateStore(tmp_path / 'read.sqlite')
    handler = make_web_handler([], store, model)
    record = descriptor_table()
    record['batch_property_evidence']['tool_version'] = 'reported-version'
    record['batch_property_evidence']['rows'].append({'smiles': atom, 'molecular_weight': 999})
    result, _ = run_web_turn(handler, question, [record], 'owner')
    assert result['status'] == 'completed' and expected in result['content'], result
    assert '999' not in result['content'] and not store.get_tool_executions(handler.web_turns[-1].trace_id)


@pytest.mark.parametrize(('question', 'position', 'status'), [
    ('What is the mass of the third row? SMILES: I', 3, 'completed'),
    ('Show the first row. SMILES: I', 1, 'partial'),
    ('Show the first row.\nI', 1, 'partial'),
    ('Show the first row with `I` please.', 1, 'partial'),
    ('For the first row compare CCO and I please.', 1, 'partial'),
])
def test_a_literal_atom_cannot_be_dismissed_by_a_row_reference(tmp_path, question, position, status):
    model = ReadModel(saved('descriptors', 'values', [position], field='molecular_weight'))
    store = SQLiteAgentStateStore(tmp_path / 'literal.sqlite')
    handler = make_web_handler([], store, model)
    record = descriptor_table()
    record['batch_property_evidence'].update(tool_version='reported-version')
    record['batch_property_evidence']['rows'].append({'smiles': 'I', 'molecular_weight': 127.912})
    result, _ = run_web_turn(handler, question, [record], 'owner')
    assert result['status'] == status and len(model.calls) == 1, result
    assert ('127.912' in result['content']) == (status == 'completed')
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


@pytest.mark.parametrize('reply', [{}, {'prose': ['CCO']}, {'prose': ['I','I']}, {'prose': []}])
def test_uncertain_or_literal_atom_does_not_authorize_a_conflicting_row(tmp_path, reply):
    model = ReadModel(saved('descriptors', 'values', [1], field='molecular_weight'), reply)
    store = SQLiteAgentStateStore(tmp_path / 'ambiguous.sqlite')
    handler = make_web_handler([], store, model)
    record = descriptor_table()
    record['batch_property_evidence']['rows'].append({'smiles': 'I', 'molecular_weight': 127.912})
    record['batch_property_evidence']['tool_version'] = 'reported-version'
    result, _ = run_web_turn(handler, 'For the first row use I please.', [record], 'owner')
    assert result['status'] == 'partial' and '46.07' not in result['content'], result
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_first_person_request_can_compare_the_whole_table_without_computing_iodine(tmp_path):
    query = 'Could I see which entry is heavier?'
    model = ReadModel(saved('descriptors', 'highest', field='molecular_weight'), {'prose': ['I']})
    store = SQLiteAgentStateStore(tmp_path / 'whole.sqlite')
    handler = make_web_handler([], store, model)
    record = descriptor_table()
    record['batch_property_evidence']['tool_version'] = 'reported-version'
    result, _ = run_web_turn(handler, query, [record], 'owner')
    assert result['status'] == 'completed' and 'CCO' in result['content'], result
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


@pytest.mark.parametrize(('structure', 'status'), [('CCO', 'completed'), ('CCN', 'partial')])
def test_prose_word_cannot_hide_a_separately_labeled_structure(tmp_path, structure, status):
    model = ReadModel(saved('descriptors', 'values', [1], field='molecular_weight'), {'prose': ['I']})
    store = SQLiteAgentStateStore(tmp_path / 'mixed.sqlite')
    handler = make_web_handler([], store, model)
    record = descriptor_table()
    record['batch_property_evidence']['tool_version'] = 'reported-version'
    record['batch_property_evidence']['rows'].append({'smiles': 'I', 'molecular_weight': 127.912})
    result, _ = run_web_turn(handler, f'What molecular weight did I ask about for the first row? SMILES: {structure}',
                             [record], 'owner')
    assert result['status'] == status, result
    if status == 'completed':
        assert 'CCO' in result['content']
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


@pytest.mark.parametrize(('position', 'status'), [(1, 'partial'), (3, 'completed')])
def test_reading_a_row_keeps_the_labeled_atom_even_if_the_pronoun_matches(tmp_path, position, status):
    ordinal = 'first' if position == 1 else 'third'
    query = f'Could I see the mass of the {ordinal} row? SMILES: I'
    model = ReadModel(saved('descriptors', 'values', [position], field='molecular_weight'), {'prose': ['I']})
    store = SQLiteAgentStateStore(tmp_path / 'occurrence.sqlite')
    handler = make_web_handler([], store, model)
    record = descriptor_table()
    record['batch_property_evidence']['tool_version'] = 'reported-version'
    record['batch_property_evidence']['rows'].append({'smiles': 'I', 'molecular_weight': 127.912})
    result, _ = run_web_turn(handler, query, [record], 'owner')
    assert result['status'] == status and ('127.912' in result['content']) == (status == 'completed'), result
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_comparison_uses_only_the_selected_current_or_historical_table():
    import asyncio
    from src.web.result_readback import propose_read
    previous = {'rows': ['CCCl', 'CN'], 'fields': ['molecular_weight']}
    current = {'rows': ['CCO', 'CCN'], 'fields': ['molecular_weight']}
    catalog = {'descriptors': current, 'previous_tables': {'descriptors': previous}}
    tail = '只给它查 Lipinski 规则。'
    for batch, heading in [('current', '现在这批'), ('previous', '上一批')]:
        decision = saved('descriptors', 'lowest', field='molecular_weight',
                         batch=batch, batch_ref=heading, remaining=tail)
        model = ReadModel(decision, {'scope': 'comparison', 'quote': '它'})
        read = asyncio.run(propose_read(model, 'native', heading + '谁最轻？' + tail, catalog,
            timeout_seconds=5, max_tokens=400, input_budget=None, reserve_review=lambda: True))
        if batch == 'current':
            assert read['dependency']['smiles'] == current['rows']
        else:
            assert read['source'] == 'table_rule_check' and read['batch'] == 'previous'
            assert read['dependency']['smiles'] == previous['rows']


@pytest.mark.parametrize('tools_enabled', [False, True])
def test_rule_handoff_without_a_usable_tool_receipt_still_displays_the_comparison(tmp_path, tools_enabled):
    from src.agent.tools.property_calculator import PropertyCalculator
    tail = '只给它查 Lipinski 规则。'
    model = ReadModel(saved('descriptors', 'lowest', field='molecular_weight', remaining=tail),
                      {'scope': 'comparison', 'quote': '它'})
    store = SQLiteAgentStateStore(tmp_path / 'read-only.sqlite')
    handler = make_web_handler([PropertyCalculator()], store, model)
    record = descriptor_table()
    record['batch_property_evidence']['tool_version'] = 'older-version'
    view, _ = run_web_turn(handler, '这两行哪个最轻？' + tail, [record], 'owner', enable_tools=tools_enabled)
    assert view['status'] == 'partial' and 'CCN' in view['content'] and '45.08' in view['content']
    assert ('版本' if tools_enabled else '工具') in view['content']
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_rule_request_about_a_previous_batch_reads_it_without_using_the_current_batch(tmp_path):
    tail = '只给它查 Lipinski 规则。'
    decision = saved('descriptors', 'lowest', field='molecular_weight', remaining=tail,
                     batch='previous', batch_ref='上一批')
    store = SQLiteAgentStateStore(tmp_path / 'previous-check.sqlite')
    handler = make_web_handler([], store, ReadModel(decision, {'scope': 'comparison', 'quote': '它'}))
    old = descriptor_table()
    old['batch_property_evidence']['tool_version'] = 'saved'
    current = deepcopy(old)
    current['batch_property_evidence'].update(trace_id='current', evidence_id='p2', rows=[
        {'smiles': 'CO', 'molecular_weight': 32.04}, {'smiles': 'CCCl', 'molecular_weight': 64.51}])
    history = [old, current]
    view, _ = run_web_turn(handler, '上一批谁最轻？' + tail, history, 'owner')
    assert view['status'] == 'partial' and 'CCN' in view['content'] and '45.08' in view['content']
    assert '当前表' in view['content'] and history[-1]['descriptor_carry']['batch_property_evidence']['trace_id'] == 'current'
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_verified_comparison_with_an_independent_structure_reaches_pi_intact(tmp_path):
    import json
    from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment
    from tests.agent.pi_web_support import PlannedWebModel

    prior = descriptor_table()
    prior['batch_property_evidence']['tool_version'] = 'saved'
    tail = '检查 CCO 的 Lipinski 规则。'
    question = '刚才两个分子中哪个分子量更小？再' + tail

    class MixedModel(PlannedWebModel):
        def __init__(self):
            super().__init__()
            self.read_questions = []

        async def decide(self, messages, **kwargs):
            if messages[0]['content'].startswith('Resolve a reference to a previously displayed result.'):
                self.read_questions.append(json.loads(messages[-1]['content'])['question'])
                return await ReadModel(saved('descriptors', 'lowest', field='molecular_weight',
                                             remaining=tail)).decide(messages, **kwargs)
            if '"review_descriptor_display"' in messages[0]['content']:
                return await ReadModel({'extrema': [{'clause': 0, 'field': 'molecular_weight', 'order': 'min'}]}
                                       ).decide(messages, **kwargs)
            if 'previous_descriptor_record' in messages[-1]['content']:
                # An origin lookup is a separate intent from a comparison of two recorded values.
                return await ReadModel({}).decide(messages, **kwargs)
            return await super().decide(messages, **kwargs)

    model = MixedModel()
    handler = make_web_handler([DrugLikenessAssessment()], SQLiteAgentStateStore(tmp_path / 'compound.sqlite'), model)
    result, frames = run_web_turn(handler, question, [prior], 'owner')
    assert model.read_questions == [question]
    assert result['status'] == 'completed' and all(value in result['content'] for value in ('CCN', '45.08', 'CCO'))
    final = next(frame for frame in frames if frame['type'] == 'agent_result')
    tool, = final['tool_result_sequence']
    assert tool['tool_name'] == 'drug_likeness_assessment'
    assert [row['smiles'] for row in tool['data']] == ['CCO']


def test_two_semantic_reads_deliver_both_clauses_from_the_same_owned_table(tmp_path):
    first = saved('descriptors','identity',[1])
    first['remaining'] = '圈出最轻的候选。'
    model = ReadModel(first, saved('descriptors','lowest',field='molecular_weight'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'dual.sqlite'), model)
    history = [descriptor_table()]
    result, frames = run_web_turn(handler, '性质表第 1 项的 SMILES 是什么——圈出最轻的候选。', history, 'owner')
    assert all(key in result['content'] for key in ('CCO','CCN','45.08')), result['content']
    assert result['status'] == 'completed' and len(model.calls) == 2
    assert not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('tail,expected', [('圈出最轻的候选', '圈出最轻的候选。  '),
                                         ('计算它的性质', None), ('最轻的候选', None)])
def test_read_suffix_binds_to_the_original_punctuation_without_dropping_words(tail, expected):
    from tests.agent.test_readback_binding import propose
    question = '性质表第 1 项的 SMILES 是什么——圈出最轻的候选。  '
    if tail.startswith('计算'):
        question = '性质表第 1 项的 SMILES 是什么——不要计算它的性质。'
    result = propose(question, saved('descriptors','identity',[1],remaining=tail),
                     {'descriptors': {'rows':['CCO','CCN'], 'fields':['molecular_weight']}})
    assert (result and result['remaining']) == expected


def test_unbound_table_qualifier_cannot_be_replaced_by_a_current_comparison(tmp_path):
    table = descriptor_table()
    table['batch_property_evidence']['tool_version'] = '1'
    now = saved('descriptors', 'lowest', field='molecular_weight')
    old = dict(now, batch='previous', batch_ref='被眼前这张替下去的那张表')
    question = '被眼前这张替下去的那张表，哪个最轻？'
    model = ReadModel(now, old)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'missing-old.sqlite'), model)
    result, frames = run_web_turn(handler, question, [table], 'owner')
    assert result['status'] == 'partial' and '上一批' in result['content']
    assert 'CCN' not in result['content'] and not any(frame.get('tool_result_sequence') for frame in frames)


@pytest.mark.parametrize('question,expected', [('请改为比较 CO 和 CCC 的分子量。', 'new_work'),
    ('只用已有记录比较 CO 和 CCC 的分子量，不要计算。', 'unresolved_read')])
def test_old_descriptor_read_cannot_claim_absent_subjects_or_authorize_a_read_only_miss(question, expected):
    from tests.agent.test_readback_binding import propose
    catalog = {'descriptors': {'rows':['CCO','CCN'], 'fields':['molecular_weight']}}
    first = propose(question, saved('descriptors', 'difference', [1,2], field='molecular_weight'), catalog)
    if expected == 'new_work':
        assert first and first['source'] == 'unbound_descriptor_inputs'
        from src.web.result_readback import review_descriptor_scope
        import asyncio
        scope = asyncio.run(review_descriptor_scope(ReadModel({'intent':'evaluate_inputs'}), 'native',
            question, first['subjects'], catalog['descriptors']['rows'], timeout_seconds=5, max_tokens=200, input_budget=None))
        assert scope['source'] == expected
    else:
        assert first and first['source'] == expected
        assert propose(question, {'route':'new_work'}, catalog)['source'] == expected


def test_missing_suffix_or_malformed_second_read_gets_one_repair(tmp_path):
    first = {'source':'descriptors','field':'identity','position':1,'scope':'current'}
    both = {**first,'remaining':'圈出最轻的候选。'}
    rank = {'source':'descriptors','operation':'lowest','field':'molecular_weight','scope':'current'}
    question = '性质表第 1 项的 SMILES 是什么——圈出最轻的候选。'
    for name, proposals in [('suffix', [first, both, rank]), ('rank', [both, {}, rank])]:
        prior = descriptor_table()
        prior['batch_property_evidence']['tool_version'] = '1'
        model = ReadModel(*proposals)
        handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / (name + '.sqlite')), model)
        result, _ = run_web_turn(handler, question, [prior], 'owner')
        assert len(model.calls) == 3 and result['status'] == 'completed'
        assert all(s in result['content'] for s in ('CCO','CCN','45.08'))


def candidate_properties(trace, values):
    return {'candidate_evidence': {'session_id':'owner', 'trace_id':trace, 'candidates': [
        {'canonical_smiles':s, 'properties':{'molecular_weight':mw},
         'sources':[{'tool_name':'property_calculator','evidence_id':trace + '-observation'}]}
        for s, mw in values]}}


@pytest.mark.parametrize('name,extra,accepted', [
    ('read_displayed_result', {}, True), ('property_calculator', {}, False),
    ('read_displayed_result', {'value': 999}, False),
])
def test_direct_model_read_proposal_is_a_closed_local_view(name, extra, accepted):
    import asyncio
    from src.agent.contracts.decision import ToolDecision
    from src.agent.decision_transport import DecisionResponse
    from src.web.result_readback import propose_read
    class Reader:
        async def decide(self, messages, **kwargs):
            read = {'source':'descriptors', 'operation':'lowest','field':'molecular_weight','positions':[],**extra}
            return DecisionResponse(ToolDecision(version='1',action='tool',tool_name=name,
                arguments=read, purpose='read the requested published rows'), None, 'read', {})
    result = asyncio.run(propose_read(Reader(), 'native', '指出其中最轻的候选。',
        {'descriptors':{'rows':['CCO','CCN'],'fields':['molecular_weight']}},
        timeout_seconds=3,max_tokens=400,input_budget=None))
    assert bool(result) == accepted


@pytest.mark.parametrize('separator', ['——', '；'])
def test_candidate_only_receipts_repair_abstention_and_answer_both_original_questions(tmp_path, separator):
    initial = candidate_properties('first', [('CCO', 46.07), ('CCN',45.08), ('CO',32.04)])
    tail = '请挑出最轻的那个。'
    question = '性质表第 1 项的 SMILES 是什么' + separator + tail
    model = ReadModel({}, saved('descriptors','identity',[1],remaining=tail),
                      saved('descriptors','lowest',field='molecular_weight'))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'two.sqlite'), model)
    result, frames = run_web_turn(handler, question, [initial], 'owner')
    assert result['status'] == 'completed', result['content']
    assert 'CCO' in result['content'] and '第 3 项 CO' in result['content'] and '32.04' in result['content']
    assert len(model.calls) == 3 and not any(f.get('tool_result_sequence') for f in frames)


@pytest.mark.parametrize('foreign', [False, True])
def test_prior_projection_can_read_older_candidate_only_receipts_without_promoting_them(tmp_path, foreign):
    from src.web.goal_delivery import inherit_property_batch
    from src.web.goal_planning import GoalState
    from src.web.goal_tools import GoalTools
    from src.web.result_readback import available_reads, prior_catalog_projection
    from src.web.web_business import WebTurnProjection
    old = candidate_properties('old',[('CCO',46.07),('CCN',45.08)])
    if foreign:
        old['candidate_evidence']['session_id'] = 'someone-else'
    current = candidate_properties('new',[('CO',32.04),('C',16.04)])
    history = [old, current]
    question = '被眼前这张替下去的那张表，哪个最轻？'
    read = saved('descriptors','lowest',field='molecular_weight',batch='previous',batch_ref='被眼前这张替下去的那张表')
    model = ReadModel(read)
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'prior-candidates.sqlite'), model)
    previous = prior_catalog_projection(WebTurnProjection(question,'owner',history), history)
    offered = available_reads(previous)
    assert offered.get('descriptors',{}).get('rows',[]) == ([] if foreign else ['CCO','CCN'])
    state = GoalState(question)
    inherit_property_batch(state,previous.history,'owner',GoalTools(handler.agent_system.tool_registry))
    assert not state.previous and not state.prior_property_rows
    result, frames = run_web_turn(handler, question, history, 'owner')
    if foreign:
        assert result['status'] == 'partial' and 'CCN' not in result['content']
    else:
        assert result['status'] == 'completed' and '第 2 项 CCN' in result['content']
    assert not any(f.get('tool_result_sequence') for f in frames)
    assert history[-1]['candidate_evidence']['trace_id'] == 'new'


def test_card_scope_and_original_row_reference_are_both_checked_in_compound_read(tmp_path):
    from src.web.scientific_references import ScientificReferenceService, view_reference
    from src.web.molecular_row_readback import read_molecular_row
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_scientific_reference_store import acknowledge, publish, seed
    store = SQLiteAgentStateStore(tmp_path / 'cards.sqlite')
    published = publish(store, seed(store))
    assert acknowledge(store, published)
    pointer = view_reference(published)
    pointer.pop('ordered_keys')
    refs = ScientificReferenceService(store)
    view = WebTurnProjection('卡片第 2 项的结构式——圈出最轻的候选。','session',[descriptor_table()])
    good = read_molecular_row(view,None,refs,pointer,selected_table='cards',selected_position=2,
                              read_question='卡片第 2 项的结构式')
    assert good['status'] == 'completed' and 'CCN' in good['content']
    bad = read_molecular_row(view,None,refs,pointer,selected_table='cards',selected_position=1,
                             read_question='卡片第 2 项的结构式')
    assert bad['status'] == 'partial' and 'CCO' not in bad['content']


def test_current_receipt_proposal_sees_both_imperatives_before_split(tmp_path):
    query = '性质表第 1 项的 SMILES 是什么？接着计算 CO 的分子量。'
    tail = '计算 CO 的分子量。'
    prior = descriptor_table()
    prior['batch_property_evidence']['tool_version'] = '1'
    recorded = []
    class Model(ReadModel):
        async def decide(self, messages, **kwargs):
            import json
            if 'Resolve a reference' in messages[0]['content']:
                recorded.append(json.loads(messages[-1]['content'])['question'])
                return await super().decide(messages, **kwargs)
            from tests.agent.pi_web_support import PlannedWebModel
            return await PlannedWebModel().decide(messages, **kwargs)
    from src.agent.tools.property_calculator import PropertyCalculator
    proposal = saved('descriptors','identity',[1])
    proposal['remaining'] = tail
    model = Model(proposal)
    handler = make_web_handler([PropertyCalculator()], SQLiteAgentStateStore(tmp_path / 'full-query.sqlite'), model)
    result,_ = run_web_turn(handler, query, [prior], 'owner')
    assert recorded == [query]
    assert all(v in result['content'] for v in ('CCO', 'CO', '32.04'))


def test_existing_activity_cannot_be_relabeled_for_different_explicit_target():
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot
    from src.web.result_readback import read_result
    from src.web.web_business import WebTurnProjection
    record = WebTurnProjection('告诉我第二项对 PDE5A 的原始活性。', SESSION,
                               [{'activity_evidence':accepted_snapshot()}])
    result = read_result(record, saved('activity','inspect',[2]), enable_tools=False)
    assert 'pIC50' not in result['content'] and result['status'] == 'partial'
    assert 'activity_position' not in record.entry

@pytest.mark.parametrize('proposal', [saved('descriptors', 'values', [1], field='tpsa'),
                                      saved('descriptors', 'identity', [1])])
def test_single_descriptor_reads_full_saved_row(proposal):
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection

    record = dict(session_id='owner', trace_id='single', evidence_id='one', canonical_smiles='CCO',
                  descriptor_row={'smiles': 'CCO', 'tpsa': 20.23, 'raw_properties': {'tpsa': 20.23}})
    projection = WebTurnProjection('刚才的 TPSA 是多少？', 'owner', [{'property_evidence': record}])
    answer = read_displayed(projection, proposal)
    assert answer['status'] == 'completed' and '20.23' in answer['content']


def test_activity_read_matches_equivalent_structure_in_display_order():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot

    history = [{'activity_evidence': accepted_snapshot(), 'activity_display_order': ['CCN', 'CCO']}]
    projection = WebTurnProjection('把刚才 OCC 的活性预测换算成 nM。', SESSION, history)
    answer = read_displayed(projection, saved('activity', 'conversion', [2], unit='nM'))
    assert answer['status'] == 'completed' and 'CCO' in answer['content']
    assert projection.entry['activity_position'] == 2


@pytest.mark.parametrize('subject', ['SMILES: C1CC', 'C'])
def test_invalid_or_absent_activity_subject_cannot_read_the_selected_row(subject):
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot

    history = [{'activity_evidence': accepted_snapshot(), 'activity_position': 2,
                'activity_display_order': ['CCN', 'CCO']}]
    projection = WebTurnProjection(f'请读回 {subject} 的活性预测并换成 nM。', SESSION, history)
    answer = read_displayed(projection, saved('activity', 'conversion', [2], unit='nM'))
    assert answer['status'] == 'partial' and 'CCO' not in answer['content']

@pytest.mark.parametrize('operation,positions,query,labels', [
    ('values', [2], '第2项的分子量是多少？', ['第 2 项 CCO']),
    ('highest', [], '哪个分子的分子量最高？', ['第 1 项 CCO', '第 2 项 CCO']),
])
def test_duplicate_smiles_keep_displayed_row_numbers(operation, positions, query, labels):
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection

    record = descriptor_table()
    rows = record['batch_property_evidence']['rows']
    rows[1] = deepcopy(rows[0])
    projection = WebTurnProjection(query, 'owner', [record])
    answer = read_displayed(projection, saved('descriptors', operation, positions, field='molecular_weight'))
    assert answer['status'] == 'completed'
    assert all(answer['content'].count(label) == 1 for label in labels)


@pytest.mark.parametrize(('query', 'quantity', 'view', 'expected'), [
    ('在 pH 6.2，要填的 logD 能从已有两行推出吗？', 'logD', 'inference', 'completed'),
    ('请从这份记录摘出 pH 6.2 的 logD 读数。', 'logD', 'value', 'not_calculated'),
    ('已有清单给过 pH 6.2 的分布系数吗？有读数就抄出来。', '分布系数', 'value', 'not_calculated'),
])
def test_logd_read_checks_the_displayed_quantity_without_execution(tmp_path, query, quantity, view, expected):
    model = ReadModel(saved('descriptors', 'inspect_quantity', quantity=quantity, view=view))
    store = SQLiteAgentStateStore(tmp_path / 'quantity.sqlite')
    handler = make_web_handler([], store, model)
    table = descriptor_table()
    reply, _ = run_web_turn(handler, query, [table], 'owner')
    assert reply['status'] == expected, reply
    assert all(word in reply['content'] for word in ('CCO', 'CCN', 'logP', 'logD', '未计算', '离子'))
    assert len(model.calls) == 1 and not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_quantity_read_must_bind_the_offered_quantity_and_cannot_supply_a_value():
    from src.web.displayed_science import valid
    offered = {'fields': ['logp'], 'related_quantity': 'logD'}
    proposal = saved('descriptors', 'inspect_quantity', quantity='logD', view='value')
    assert valid(proposal, offered)
    assert not valid(dict(proposal, quantity='logS'), offered)
    assert not valid(dict(proposal, result=1.25), offered)
    assert not valid(proposal, {'fields': ['logp']})


@pytest.mark.parametrize('source', ['generated_candidate', 'activity'])
def test_evidence_scope_binds_one_subject_and_accepts_no_model_supplied_result(source):
    from src.web.displayed_science import valid
    offered = {'rows': ['CCO', 'CCN'], 'targets': ['BCHE']}
    read = saved(source, 'evidence_scope', [1], target_ref='BuChE')
    assert valid(read, offered)
    assert not valid(dict(read, positions=[1, 2]), offered)
    assert not valid(dict(read, answer='experimentally confirmed'), offered)
    assert not valid(dict(read, source='descriptors'), {'fields': ['logp']})


@pytest.mark.parametrize('source', ['generated_candidate', 'activity'])
def test_home_reads_experimental_scope_from_the_record_kind(tmp_path, source):
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot
    if source == 'activity':
        evidence = accepted_snapshot()
        evidence['observations'][0]['provenance']['output_digest'] = 'synthetic-output'
        history = [{'activity_evidence': evidence, 'activity_display_order': ['CCN', 'CCO']}]
        pos, smiles = 2, 'CCO'
    else:
        history = [{'generated_candidate_evidence': {'smiles': 'CCO', 'target': 'BCHE',
                    'session_id': SESSION, 'trace_id': 'generation'}}]
        pos, smiles = 1, 'CCO'
    model = ReadModel(saved(source, 'evidence_scope', [pos], target_ref='BuChE'))
    store = SQLiteAgentStateStore(tmp_path / 'scope.sqlite')
    handler = make_web_handler([], store, model)
    reply, _ = run_web_turn(handler, f'就第{pos}项的这条记录，我能把对 BuChE 的作用填为实验证实吗？', history, SESSION)
    assert all(term in reply['content'] for term in (smiles, '不能', '实验')), reply
    assert ('生成' if source == 'generated_candidate' else '4.3') in reply['content']
    assert len(model.calls) == 1 and not store.get_tool_executions(handler.web_turns[-1].trace_id)


def test_generation_read_binds_target_aliases_without_substituting_a_family_member():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection

    def scope(record_target, query_target, model_target):
        history = [{'generated_candidate_evidence': dict(smiles='CCO', target=record_target,
                    session_id='owner', trace_id='generation')}]
        question = f'这份材料足以确认对 {query_target} 的抑制吗？'
        return read_displayed(WebTurnProjection(question, 'owner', history),
                              saved('generated_candidate', 'evidence_scope', target_ref=model_target))

    assert 'CCO' in scope('BCHE', 'BuChE', 'BCHE')['content']
    assert 'CCO' not in scope('PDE4D', 'PDE5A', 'PDE5A')['content']
    assert 'CCO' not in scope('PDE4D', 'PDE5A', 'PDE4D')['content']


@pytest.mark.parametrize('detail', ['species', 'applicability'])
def test_prediction_scope_details_require_an_activity_record(detail):
    from src.web.displayed_science import valid
    read = saved('activity', 'evidence_scope', detail=detail, target_ref='BuChE')
    table = {'rows': ['CCO'], 'targets': ['BuChE']}
    assert valid(read, table)
    assert not valid(dict(read, source='generated_candidate'), table)
    assert not valid(dict(read, detail='guessed_measurement'), table)


def test_activity_inspection_uses_published_focus_and_keeps_its_conversion():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot
    history = [{'activity_evidence': accepted_snapshot(), 'activity_display_order': ['CCN', 'CCO'],
                'activity_position': 1, 'activity_conversion': {'unit': 'nM', 'explain': False}}]
    query = '对选中的那一行，把两个模型各自给的数字放在一起看看。'
    view = WebTurnProjection(query, SESSION, history)
    result = read_displayed(view, saved('activity', 'inspect'))
    assert 'CCN' in result['content'] and '6.7' in result['content'] and 'CCO' not in result['content']
    assert view.entry['activity_conversion'] == history[0]['activity_conversion']
    wrong = read_displayed(WebTurnProjection(query, SESSION, history), saved('activity', 'inspect', [2]))
    assert 'CCO' not in wrong['content'] and '4.3' not in wrong['content']
    del history[0]['activity_display_order']
    view = WebTurnProjection(query, SESSION, history)
    assert '序号或 SMILES' in read_displayed(view, saved('activity', 'inspect'))['content']
    assert view.entry['activity_brief'] and view.entry.get('activity_position') is None


@pytest.mark.parametrize('question,unit', [
    ('给选中的那行换成纳摩尔。', 'μM'),
    ('那第二行也照上面的单位写。', 'nM'),
    ('用 pM 写这行的预测浓度。', 'nM'),
    ('不要用 nM，只用微摩尔。', 'nM'),
])
def test_activity_read_rejects_an_unbound_unit_without_changing_focus(question, unit):
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    from tests.agent.test_activity_evidence_inspection import SESSION, accepted_snapshot
    prior = {'activity_evidence': accepted_snapshot(), 'activity_display_order': ['CCN', 'CCO'],
             'activity_position': 1, 'activity_conversion': {'unit': 'μM', 'explain': True}}
    view = WebTurnProjection(question, SESSION, [prior])
    result = read_displayed(view, saved('activity', 'conversion', [2] if '第二' in question else [], unit=unit))
    assert result['status'] == 'partial' and '单位' in result['content']
    assert '199.5' not in result['content'] and '50.12' not in result['content']
    assert view.entry['activity_conversion'] == prior['activity_conversion'] and view.entry['activity_position'] == 1


@pytest.mark.parametrize(('question', 'operation', 'smiles', 'expected'), [
    ('先前的数把对离子也算在内了吗？', None, 'C[NH3+].[Cl-]', '氯离子'),
    ('上面那对数字的来历能说说吗？', None, 'CCO', 'RDKit'),
    ('分子量里连氯离子也一起称进去了？亲油性可以当成游离碱的实测值吗？',
     'input_structure', 'C[NH3+].[Cl-]', '氯离子'),
    ('这份结构里有单独的氯离子吗？', 'input_structure', 'CCCl', 'CCCl'),
    ('那个 Cl 是对离子吗？', 'input_structure', 'CCCl', None),
    ('用来算这两个数的是整份盐还是去掉对离子的结构？', 'input_structure', 'C[NH3+].[Br-]', '[Br-]'),
])
def test_origin_read_is_bound_to_the_recorded_structure(tmp_path, question, operation, smiles, expected):
    from tests.agent.test_result_readback import descriptor_history
    history = descriptor_history()
    history[0]['property_evidence'].update(canonical_smiles=smiles, tool_version='1')
    proposal = saved('descriptors', operation or 'origin')
    model = ReadModel(proposal)
    store = SQLiteAgentStateStore(tmp_path / 'read-origin.sqlite')
    handler = make_web_handler([], store, model)
    answer, _ = run_web_turn(handler, question, history, 'owner')
    assert len(model.calls) == 1
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)
    if expected is None:
        # A separate valid SMILES cannot silently stand for part of the recorded molecule.
        assert answer['status'] == 'partial' and '氯离子' not in answer['content']
        return
    assert answer['status'] == 'completed' and expected in answer['content'], answer
    if smiles == 'CCCl':
        assert '氯离子' not in answer['content'] and '独立' in answer['content']
    assert history[-1]['property_evidence']['canonical_smiles'] == smiles


def test_origin_uses_requested_batch_row_without_changing_the_table(tmp_path):
    history = [descriptor_table()]
    model = ReadModel(saved('descriptors', 'origin', [2]))
    handler = make_web_handler([], SQLiteAgentStateStore(tmp_path / 'row-origin.sqlite'), model)
    answer, _ = run_web_turn(handler, '第二行的数是哪儿来的？', history, 'owner')
    assert answer['status'] == 'completed' and '45.08' in answer['content'] and '46.07' not in answer['content']
    assert history[-1]['batch_property_evidence'] == history[0]['batch_property_evidence']


@pytest.mark.parametrize(('question', 'proposal'), [
    ('第二行这两个数怎么来的？', [1]),
    ('它的数值是哪儿来的？', []),
    ('CCC 的数值是测出来的吗？', [1]),
])
def test_origin_does_not_guess_or_substitute_a_row(tmp_path, question, proposal):
    history = [descriptor_table()]
    model = ReadModel(saved('descriptors', 'origin', proposal))
    store = SQLiteAgentStateStore(tmp_path / 'bound-origin.sqlite')
    handler = make_web_handler([], store, model)
    answer, _ = run_web_turn(handler, question, history, 'owner')
    assert answer['status'] == 'partial' and '45.08' not in answer['content'] and '46.07' not in answer['content']
    assert not store.get_tool_executions(handler.web_turns[-1].trace_id)


def generated_properties():
    from src.agent.candidate_evidence_followup import accepted_candidate_evidence
    from tests.agent.test_candidate_evidence_followup import observation
    result = {'trace_id': 'generated', 'tool_result_sequence': [observation('property_calculator', [
        {'smiles': 'CCO', 'properties': {'molecular_weight': 46.07, 'logp': -0.001}},
        {'smiles': 'CCN', 'properties': {'molecular_weight': 45.08, 'logp': -0.035}},
    ], 'generated-results')]}
    evidence = accepted_candidate_evidence(result, '生成两个候选，分子量小于 60 Da 且 logP 小于 1。', 'owner')
    return {'candidate_evidence': dict(evidence, generation_scope_verified=True, generated_order=['CCN', 'CCO'])}


def test_generated_filter_reads_verified_cutoffs_after_an_edit(tmp_path):
    history = [generated_properties()]
    model = ReadModel(*(saved('descriptors', 'screen', criteria=c) for c in ('original', 'current', 'last', 'original')))
    store = SQLiteAgentStateStore(tmp_path / 'screen.sqlite')
    handler = make_web_handler([], store, model)
    for query, failed in [
        ('按我设计时定的那两条，留下来的有谁？', False),
        ('这次按分子量小于 46 Da 且 logP 小于 1，重新过一下这批。', True),
        ('照上一轮筛完还剩谁？', True),
        ('退回一开始设计时的要求，谁合格？', False),
    ]:
        answer, _ = run_web_turn(handler, query, history, 'owner')
        assert answer['status'] == 'completed', answer
        text = answer['content']
        assert text.index('CCN') < text.index('CCO')
        assert ('不满足' in text.split('CCO')[-1]) == failed
        assert not store.get_tool_executions(handler.web_turns[-1].trace_id)
    assert len(model.calls) == 4


def test_screen_requires_current_owned_evidence_and_bound_conditions():
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    prior = generated_properties()
    read = saved('descriptors', 'screen', criteria='last')
    for owner, query, source in [('owner', '还有谁？', 'last'), ('foreign', '原条件呢？', 'original'),
                                 ('owner', '改成分子量小于 35 Da。', 'original')]:
        view = WebTurnProjection(query, owner, [prior])
        answer = read_displayed(view, dict(read, criteria=source))
        assert answer['status'] == 'partial' and 'CCO' not in answer['content']
    view = WebTurnProjection('最初的要求能满足吗？', 'owner', [prior])
    assert read_displayed(view, dict(read, criteria='original', threshold=41))['status'] == 'partial'
    prior['candidate_evidence']['generation_scope_verified'] = False
    view = WebTurnProjection('最初的要求能满足吗？', 'owner', [prior])
    assert read_displayed(view, dict(read, criteria='original'))['status'] == 'partial'


def test_new_descriptor_batch_with_identical_rows_cannot_inherit_generated_filter():
    from src.web.displayed_science import catalog, read_displayed
    from src.web.web_business import WebTurnProjection
    old = generated_properties()
    first = WebTurnProjection('按原定要求筛一遍。', 'owner', [old])
    assert read_displayed(first, saved('descriptors', 'screen', criteria='original'))['status'] == 'completed'
    assert 'screen_bounds' not in old['candidate_evidence']
    new = descriptor_table()
    new['batch_property_evidence']['rows'].reverse()
    new['candidate_evidence'] = first.entry['candidate_evidence']
    next_view = WebTurnProjection('谁过了筛选？', 'owner', [new])
    assert 'screen_criteria' not in catalog(next_view)['descriptors']
    assert read_displayed(next_view, saved('descriptors', 'screen', criteria='last'))['status'] == 'partial'
