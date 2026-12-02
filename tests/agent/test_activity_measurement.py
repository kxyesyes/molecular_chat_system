import pytest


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
