import pytest


@pytest.mark.parametrize(('source', 'sign'), [
    ('左栏是 12.5 nM，右栏是 IC50，中间写的是 <', '<'),
    ('右栏：12.5 nM，左栏：IC50，比较符为 <', '>'),
    ('right operand: IC50, operator: >=, left operand: 12.5 nM', '≥'),
])
def test_named_operands_bind_the_relation_independently_of_mention_order(source, sign):
    from src.web.activity_measurement import measurement_options
    query = source + '。请填写 pIC50。'
    answer, status = convert(query, '12.5 nM')
    assert status == 'completed' and f'pIC50 {sign} 7.9031' in answer
    assert measurement_options(query)['outputs'] == ['pIC50']


@pytest.mark.parametrize('source', [
    '左栏是 12.5 nM，右栏是 IC50，中间可能是 > 或 <',
    '左栏是 12.5 nM，另一项也是 13 nM，右栏是 IC50，比较符为 >',
    '左栏是 12.5 nM，右栏是 Ki，比较符为 <',
    '左栏不是 12.5 nM，右栏是 IC50，中间写的是 <',
])
def test_unresolved_layout_cannot_default_to_a_point_value(source):
    assert convert(source + '，请写 pIC50。', '12.5 nM')[1] != 'completed'


def test_model_can_correct_its_operand_direction_using_the_bound_source():
    from src.agent.contracts.decision import ToolDecision
    from src.web.activity_quantity import ActivityRequestReview
    source = '右栏：IC50，左栏：12.5 nM，比较符为 <。换算 pIC50。'
    proposal = ToolDecision(version='1', action='tool', tool_name='interpret_activity',
                            arguments={'measurement': dict(quantity='IC50', reading='<12.5 nM', output='pIC50')},
                            purpose='convert the supplied limit')
    review = ActivityRequestReview()
    correction = review.accept(proposal, source, can_revise=True)
    assert isinstance(correction, str)
    operand = review.revision_context()['measurement_options']['reading']
    assert operand == 'IC50 > 12.5 nM'
    args = {'measurement': {**proposal.arguments['measurement'], 'reading': operand}}
    answer = review.accept(proposal.model_copy(update={'arguments': args}), source, can_revise=False)
    assert answer.status == 'completed' and 'pIC50 < 7.9031' in answer.text


def convert(query, reading, output='pIC50', quantity='IC50'):
    from src.web.activity_measurement import convert_measurement

    return convert_measurement(query, quantity=quantity, reading=reading, output=output)


@pytest.mark.parametrize('reading', ['25 nM', '0.025 µM', '2.5e-8 M', '25 纳摩尔/升'])
def test_measured_concentrations_share_the_same_pic50(reading):
    text, status = convert(f'半数抑制浓度记成 {reading}，换成 pIC50 写多少？', reading)
    assert status == 'completed'
    assert all(word in text for word in ('7.6021', '0.025 μM', 'log', 'IC50'))


@pytest.mark.parametrize('operator,expected', [('大于', '<'), ('至少', '≤'), ('<', '>'), ('<=', '≥')])
def test_inequality_comes_from_the_original_even_if_the_model_only_quotes_the_number(operator, expected):
    text, status = convert(f'IC50 {operator} 25 nM，折合 pIC50 呢？', '25 nM')
    assert status == 'completed' and f'pIC50 {expected}' in text and '7.6021' in text
    assert 'pIC50 = 7.6021' not in text


def test_unit_conversion_preserves_bounds_while_inverse_log_reverses_them():
    text, status = convert('IC50 > 25 nM，换成 μM', '> 25 nM', 'μM')
    assert status == 'completed' and '> 0.025 μM' in text
    text, status = convert('pIC50 ≥ 7，用 nM 表示 IC50', '≥ 7', 'nM', 'pIC50')
    assert status == 'completed' and 'IC50 ≤' in text and '100 nM' in text


@pytest.mark.parametrize('operator,normalized', [('<', '>'), ('>=', '≤'), ('≤', '≥')])
def test_operand_order_preserves_the_same_measurement_for_bare_or_normalized_quotes(operator, normalized):
    left = f'25 nM {operator} IC50'
    right = f'IC50 {normalized} 25 nM'
    expected, status = convert(right + '，换成 pIC50。', '25 nM')
    assert status == 'completed'
    for quote in ('25 nM', normalized + '25 nM', left):
        assert convert(left + '，换成 pIC50。', quote) == (expected, status)


def test_postfix_endpoint_also_binds_inverse_conversion_and_units():
    text, status = convert('7 < pIC50，改用 nM 表示 IC50。', '7', 'nM', 'pIC50')
    assert status == 'completed' and 'IC50 < 100 nM' in text
    text, status = convert('500 pM ≤ IC50，折合多少 nM？', '≥500 pM', 'nM')
    assert status == 'completed' and 'IC50 ≥ 0.5 nM' in text


@pytest.mark.parametrize('expression', [
    'IC50 ≠ 25 nM', 'IC50 != 25 nM', '25 nM ≪ IC50', '25 nM < Ki',
    'IC50 在 25 nM 以下', 'IC50 不足 25 nM',
])
def test_unverified_relation_cannot_turn_a_bound_into_a_point_estimate(expression):
    text, status = convert(expression + '，求 pIC50。', '25 nM')
    assert status != 'completed' or ('限值' in text and 'IC50 = 25' not in text)


def test_inconsistent_quoted_relation_is_rejected_in_both_orientations():
    for quote in ('<25 nM', '25 nM > IC50', '25 nM < Ki'):
        _, status = convert('25 nM < IC50，换成 pIC50。', quote)
        assert status != 'completed'


@pytest.mark.parametrize('query', ['10 < IC50 < 25 nM', '25 nM < IC50 < 100'])
def test_a_chained_interval_cannot_be_reduced_to_a_single_bound(query):
    assert convert(query + '，换成 pIC50。', '25 nM')[1] != 'completed'


def test_bound_keeps_the_original_endpoint_and_dimension():
    for expr in ('pIC50 > 25 nM', '25 nM < pIC50'):
        assert convert(expr + '，换成 pIC50。', '25 nM')[1] != 'completed'


@pytest.mark.parametrize('query,reading', [
    ('IC50 为 125 nM', '25 nM'), ('IC50 为 25 nM', '25 µM'),
    ('IC50 为 0.25 nM', '25 nM'), ('IC50 为 25 nM/kg', '25 nM'),
    ('实验 IC50 为 10–25 nM，换算一下', '25 nM'), ('实验 IC50 为 1,025 nM', '025 nM'),
    ('实验 IC50 为 25 nM，Ki 为 5 nM', '5 nM'),
])
def test_unbound_changed_or_ambiguous_measurements_cannot_yield_a_number(query, reading):
    _, status = convert(query, reading)
    assert status != 'completed'


@pytest.mark.parametrize('query,reading,quantity,output,reason', [
    ('IC50 为 0 nM', '0 nM', 'IC50', 'pIC50', '大于零'),
    ('IC50 为 -2 nM', '-2 nM', 'IC50', 'pIC50', '大于零'),
    ('IC50 报为 25，想得到 pIC50', '25', 'IC50', 'pIC50', '单位'),
    ('这份记录只写 IC50 为 25，折合成 pIC50 是多少？', 'IC50 为 25', 'IC50', 'pIC50', '摩尔浓度单位'),
    ('这份记录只写 IC50 为 25，折合成 pIC50 是多少？', 'IC50 = 25', 'IC50', 'pIC50', '摩尔浓度单位'),
    ('从 IC50 的定义算 pIC50', '50', 'pIC50', 'nM', '核对'),
    ('C1CCCC1 的 pIC50 对应多少 nM', '1', 'pIC50', 'nM', '核对'),
    ('实验 pIC50 为 1000，对应多少 nM', '1000', 'pIC50', 'nM', '范围'),
])
def test_missing_or_invalid_data_explains_the_limitation(query, reading, quantity, output, reason):
    text, status = convert(query, reading, output, quantity)
    assert status != 'completed' and reason in text


@pytest.mark.parametrize('operator,expected', [('不低于', '≤'), ('不高于', '≥'), ('为', '='), ('＝', '=')])
def test_quote_can_include_the_original_comparator(operator, expected):
    text, status = convert(f'实验 IC50 {operator} 25 nM。', f'{operator} 25 nM')
    assert status == 'completed' and f'pIC50 {expected} −log' in text


def test_explicit_raw_endpoint_cannot_be_renamed_by_model():
    text, status = convert('IC50 报为 25，换成 pIC50。', '25', 'M', 'pIC50')
    assert status == 'partial' and '单位' in text
    text, status = convert('Ki 为 25 nM，能从这里得到 pIC50 吗？', '25 nM')
    assert status != 'completed' and 'Ki' in text


@pytest.mark.parametrize('query,reading,quantity,output', [
    ('IC50 为 25 nM，求 pIC50', '25 nM', 'IC50', 'mM'),
    ('IC50 为 25 nM，求 pIC50', '25 nM', 'IC50', 'nM'),
    ('IC50 为 25 nM，换成 μM', '25 nM', 'IC50', 'pIC50'),
    ('pIC50=7，换成 nM', '7', 'pIC50', 'μM'),
    ('pIC50=7，换成 nM', '7', 'pIC50', 'IC50'),
])
def test_proposal_cannot_replace_the_requested_unit(query, reading, quantity, output):
    text, status = convert(query, reading, output, quantity)
    assert status == 'partial' and '单位' in text


@pytest.mark.parametrize('query,output,expected', [
    ('pIC50=7，改用 nmol/L 表示', 'nM', '100 nM'),
    ('用 µM 表示 pIC50=7', 'μM', '0.1 μM'),
    ('pIC50=7 的时候 IC50 是多少', 'M', '1e-07 M'),
])
def test_target_unit_accepts_canonical_equivalents_and_default_molar(query, output, expected):
    text, status = convert(query, '7', output, 'pIC50')
    assert status == 'completed' and expected in text


@pytest.mark.parametrize('reading', ['>25 nM', 'IC50 > 25 nM', 'IC50>25nM', '>25.0 nmol/L'])
def test_semantically_equal_extraction_uses_the_original_inequality(reading):
    text, status = convert('半数抑制浓度大于 25 nM，计算 pIC50。', reading)
    assert status == 'completed' and 'pIC50 < 7.6021' in text


@pytest.mark.parametrize('reading', ['<25 nM', 'IC50≥25nM', 'IC50>25μM', 'pIC50>25nM',
                                     '>25.0000000000000001nM', 'IC50>5 nM'])
def test_normalized_extraction_cannot_change_the_raw_measurement(reading):
    _, status = convert('IC50 大于 25 nM，计算 pIC50。', reading)
    assert status != 'completed'


def test_unicode_negative_concentration_cannot_be_read_as_positive():
    text, status = convert('测得 IC50 为 −25 nM，求 pIC50。', '-25 nM')
    assert status == 'rejected' and '大于零' in text
    _, status = convert('测得 IC50 为 −25 nM，求 pIC50。', '25 nM')
    assert status != 'completed'


def test_unicode_minus_in_exponent_binds_the_entire_scientific_notation():
    query = 'IC50 为 2.5e−8 M，求 pIC50。'
    text, status = convert(query, '2.5e-8 M')
    assert status == 'completed' and '7.6021' in text
    _, status = convert(query, '8 M')
    assert status != 'completed'


@pytest.mark.parametrize('query,expected', [
    ('测得的是 IC50 大于 25 nM。对应的 pIC50 边界怎么写？', 'pIC50 < 7.6021'),
    ('我的检测记录是 IC50 < 100 nM。放到负对数标度上，应该报哪一边的界限？', 'pIC50 > 7.0000'),
    ('这份实验把半数抑制浓度记成 25 nM，换成 pIC50 写多少？', '7.6021'),
    ('实验 IC50 大于 25 nM，换算成 pIC50', 'pIC50 < 7.6021'),
    ('实验记录里写的是 25 nM < IC50。对应的 pIC50 边界怎么写？', 'pIC50 < 7.6021'),
])
def test_recovers_a_single_measured_scalar_or_bound(query, expected):
    from src.web.activity_measurement import recover_single_conversion

    text, status = recover_single_conversion(query, '据此 pIC50 = 9.987。')
    assert status == 'completed' and expected in text
    assert '9.987' not in text


@pytest.mark.parametrize('query', [
    'IC50 为 25 nM。为什么 pIC50 随浓度升高而降低？',
    'IC50 为 25 nM。为什么 pIC50 越高越好？',
    'IC50 大于 25 nM。请问为何 pIC50 越高越好？',
    'IC50 大于 25 nM。pIC50 为什么是无量纲的？',
    'IC50 > 25 nM. Why is pIC50 dimensionless?',
    'IC50 为 25 nM。别换算成 pIC50；只解释为什么是反向的。',
    'IC50 为 25 nM。不要写 pIC50 边界。',
    'IC50 为 25 nM。对应的 pIC50 边界怎么写？同时预测 CCO 对 BuChE 的活性。',
    'IC50 为 25 nM。计算 pIC50 并拟写一份采购单。',
    '请评估治疗方案。IC50 大于 25 nM，对应的 pIC50 边界怎么写？',
    'IC50 为 25 nM 和 50 nM。对应的 pIC50 界限是多少？',
    'IC50 为 25，求 pIC50 数值。',
    'Ki 为 25 nM。对应的 pIC50 是多少？',
    '实验测得 IC50 为 25 nM。检测表也有 pIC50 这一栏。',
    '实验测得 IC50 为 25 nM。请给 pIC50 量表取个名字。',
    '实验测得 IC50 为 25 nM。对应的 pIC50 边界有可引用的文献吗？',
])
def test_recovery_leaves_extra_tasks_and_unbound_requests_to_the_caller(query):
    from src.web.activity_measurement import recover_single_conversion

    assert recover_single_conversion(query, '据此 pIC50 = 9.987。') is None


@pytest.mark.parametrize('draft', ['文献有 7 项。', 'pIC50 与浓度相关，有 7 项研究。',
                                    'pIC50 = 7，另一个 pIC50 = 8。'])
def test_recovery_needs_a_single_typed_output_in_the_model_proposal(draft):
    from src.web.activity_measurement import recover_single_conversion

    assert recover_single_conversion('IC50 = 25 nM，换算成 pIC50', draft) is None

@pytest.mark.parametrize('relation,expected', [('not less than', '≤'), ('no greater than', '≥'),
                                              ('not greater than', '≥'), ('no less than', '≤')])
def test_negated_english_limit_preserves_inclusive_bound(relation, expected):
    answer, status = convert(f'IC50 is {relation} 25 nM; convert to pIC50', '25 nM')
    assert status == 'completed' and f'pIC50 {expected} 7.6021' in answer


def test_conversion_delivers_each_requested_unit():
    answer, status = convert('pIC50=7，请分别换算成 nM 和 μM。', '7', 'nM', 'pIC50')
    assert status == 'completed' and '100 nM' in answer and '0.1 μM' in answer


def test_multiunit_conversion_respects_excluded_output():
    answer, status = convert('IC50 is 25 nM, report μM only, not pM.', '25 nM', 'μM')
    assert status == 'completed' and '0.025 μM' in answer and 'pM' not in answer


def test_statistical_qualifier_is_not_a_measurement_limit():
    _, status = convert('IC50 is not significantly less than 25 nM; convert to pIC50.', '25 nM')
    assert status == 'partial'


@pytest.mark.parametrize('query', ['pIC50=7 和 pIC50=8，请分别换算成 nM。',
                                   'pIC50 分别为 7 和 8，请换算成 nM。'])
def test_one_selected_scalar_cannot_complete_a_multiple_reading_conversion(query):
    answer, status = convert(query, '7', 'nM', 'pIC50')
    assert status == 'partial' and '读数' in answer
