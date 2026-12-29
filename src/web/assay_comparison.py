"""Pi selects the comparison. Only source-bound target readings enter the arithmetic."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext
from fractions import Fraction
import re

from src.agent.contracts.decision import ClarifyDecision
from .activity_measurement import _OPERATOR, _POWERS, _READING, _RELATIONS, _UNITS, _OUTPUT_UNIT


PAIR_INSTRUCTION = """Interpret the current request, never answer with prose or compute a number.
Return one version "1" decision with action "tool", tool_name "interpret_activity", a short purpose
and arguments {"comparison":{"operation":"selectivity","first":"EGFR","second":"HER2"}}.
Use the user's actual target names. A and B may be compounds, not targets. prior_assay is the last
verified pair or unanswered affinity question from this session. Use it only for a continuation.
Choose operation by the user's goal, regardless of the order in which data are listed:
- selectivity: first is the intended target of interest, second is the off-target. Also for ranking
  compounds. Use the requested focus, not necessarily the first measurement.
- ratio: the user asks for first's reading divided by second's, including checking a claimed multiple.
- affinity: compare binding strength of first relative to second or assess an inference about binding.
- answer_previous: new Kd data to resolve an earlier affinity question. Keep its original target order.
- convert: show the same measurements in a requested unit, add "unit" copied exactly from this request.
For an implicit continuation, keep the pair unless asked to reverse it. Do not infer missing values.
Never output readings, numbers, a result or a formula. If the targets or direction are unclear,
use action "clarify" with missing_fields and question. If prior_assay has rows but no first or second,
no direction has been selected yet. Use the user's new choice to resolve it. For another topic,
two compounds on a single target, or additional independent work, use tool_name "existing_workflow"
and empty arguments. Do not grant execution authority from this context."""

_ID = r'(?<![A-Za-z0-9_-])[A-Za-z][A-Za-z0-9_-]{0,31}(?![A-Za-z0-9_-])'
_ENDPOINT = re.compile(r'(?<![a-z0-9_])(IC50|Kd)(?![a-z0-9_])', re.I)
_COMPOUND = re.compile(rf'(?:化合物|\bcompound)\s*({_ID})', re.I)
_LABEL = re.compile(rf'(?P<target>{_ID})\s*(?:的\s*)?(?:IC50|Kd)?\s*'
                    rf'(?:[:：=为是]\s*)?(?P<op>{_OPERATOR})?\s*$', re.I)
_FOLD = re.compile(r'(?<![\w.+-])(\d+(?:\.\d+)?)\s*(?:倍|[- ]?fold\b)', re.I | re.ASCII)
_MISSING = '无法确认当前会话中要比较的两个靶点，请提供各自的指标、读数、单位和测量条件。'


def pair_scope(query):
    """Offer the comparison contract for assay pairs, not every activity mention."""
    if not (_ENDPOINT.search(query) or re.search(r'亲和力|\baffinity\b', query, re.I)):
        return False
    if re.search(r'\bVina\b|kcal\s*/\s*mol', query, re.I):
        return False
    return bool(_FOLD.search(query) or sum(bool(m['unit']) for m in _READING.finditer(query)) >= 2)


def _bind_rows(query):
    """Bind adjacent label/value tokens. Never zip model names with values by position."""
    text = query.replace('−', '-')
    compounds = list(_COMPOUND.finditer(text))
    labels = [m[1] for m in compounds] or ['']
    if len(set(label.casefold() for label in labels)) != len(labels):
        return None
    rows = {label: {} for label in labels}
    names = {}
    for reading in _READING.finditer(text):
        if not reading['unit']:
            continue
        match = _LABEL.search(text[:reading.start()])
        if not match or _ENDPOINT.fullmatch(match['target']):
            return None
        target = names.setdefault(match['target'].casefold(), match['target'])
        index = sum(m.end() <= match.start() for m in compounds) - 1
        if compounds and index < 0:
            return None
        fields = rows[labels[index]]
        number = reading['number']
        if (target in fields or not re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d{1,2})?', number)
                or re.match(r'\s*(?:±|[-~–至]\s*\d)', text[reading.end():])):
            return None
        relation = _RELATIONS[match['op'].lower()] if match['op'] else '='
        if relation == '≈':
            return None
        fields[target] = dict(value=number, unit=_UNITS[reading['unit']], op=relation)
    if len(names) != 2 or any(len(row) != 2 for row in rows.values()):
        return None
    return rows


def _molar(reading):
    return Decimal(reading['value']).scaleb(_POWERS[reading['unit']])


def _display(value):
    return format(value, 'f') if -4 <= value.adjusted() <= 6 else format(value, 'g')


def interpret_comparison(query, proposal, prior, *, can_revise):
    from .activity_quantity import ActivityIntent, _unbound_prediction_inputs

    invalid = ActivityIntent(_MISSING, 'partial')

    clarifying = isinstance(proposal, ClarifyDecision)
    if not clarifying and (
            not isinstance(proposal, dict) or set(proposal) - {'first', 'second', 'operation', 'unit'}
            or proposal.get('operation') not in ('selectivity', 'ratio', 'affinity', 'answer_previous', 'convert')
            or not all(isinstance(proposal.get(key), str) and re.fullmatch(_ID, proposal[key])
                       for key in ('first', 'second'))):
        if can_revise:
            return 'Use comparison with operation, first and second only. Add unit only for convert.'
        return invalid
    operation = 'clarify' if clarifying else proposal['operation']
    endpoints = {m[1].upper() for m in _ENDPOINT.finditer(query)}
    if len(endpoints) > 1 or (not clarifying and operation != 'convert' and 'unit' in proposal):
        return invalid
    new_data = any(m['unit'] for m in _READING.finditer(query.replace('−', '-')))
    if new_data:
        rows = _bind_rows(query)
        if not rows or not endpoints:
            return invalid
        endpoint = 'IC50' if 'IC50' in endpoints else 'Kd'
        if any(_molar(item) <= 0 for row in rows.values() for item in row.values()):
            return ActivityIntent(f'{endpoint} 必须为正数，请核对测量值。', 'partial')
    else:
        rows = prior.get('rows', {})
        endpoint = prior.get('endpoint')
        if endpoints and endpoint and endpoint.upper() not in endpoints:
            return invalid
    compounds = {c.casefold() for c in _COMPOUND.findall(query)}
    if operation == 'answer_previous':
        if not new_data or endpoint != 'Kd' or not prior.get('affinity_question'):
            return invalid
        expected = {c.casefold() for c in prior.get('rows', {}) if c}
        if expected and compounds and compounds != expected:
            return invalid
    if not new_data and compounds and compounds != {c.casefold() for c in rows}:
        return invalid

    # Keep a neutral pair for clarification. No direction is inferred from the row order.
    names = {name.casefold(): name for name in next(iter(rows.values()), {})}
    identifiers = {name.casefold() for name in re.findall(_ID, query)}
    if not names:
        if clarifying or operation != 'affinity':
            return invalid
        names = {proposal[k].casefold(): proposal[k] for k in ('first', 'second')}
        if len(names) != 2 or not names.keys() <= identifiers:
            return invalid
    if any(name.casefold() not in names for _, name in _unbound_prediction_inputs(query, '', (), measured=True)):
        return invalid
    if clarifying:
        return ActivityIntent('请确认希望以哪个靶点为基准进行比较。', 'partial',
                              assay=dict(endpoint=endpoint, rows=rows))
    if {proposal[k].casefold() for k in ('first', 'second')} != names.keys():
        return invalid
    order = prior if operation == 'answer_previous' else proposal
    if operation == 'answer_previous' and {order[k].casefold() for k in ('first', 'second')} != names.keys():
        return invalid
    first, second = names[order['first'].casefold()], names[order['second'].casefold()]
    mentioned = names.keys() & identifiers
    if len(mentioned) == 1 and not (operation == 'selectivity' and first.casefold() in mentioned):
        return invalid
    record = dict(first=first, second=second, endpoint=endpoint, rows=rows)
    if operation == 'affinity' and endpoint != 'Kd':
        record['affinity_question'] = True
        if not rows:
            return ActivityIntent('请提供这两个靶点各自的测量值、指标和实验条件，才能核对亲和力。', 'partial', assay=record)
        return ActivityIntent('不能仅凭 IC50 比值确定结合亲和力相差多少。需要可比的直接结合实验。\n'
                              + _selectivity(rows, first, second), 'partial', assay=record)
    if not rows:
        return invalid
    if operation == 'convert':
        unit = proposal.get('unit')
        if unit not in [m[0] for m in _OUTPUT_UNIT.finditer(query)]:
            return invalid
        unit = _UNITS[unit]
        lines = []
        for compound, row in rows.items():
            for target, item in row.items():
                value = _molar(item).scaleb(-_POWERS[unit]).normalize()
                lines.append(f'{compound} {target} 的 {endpoint} {item["op"]} {_display(value)} {unit}'.strip())
        return ActivityIntent('\n'.join(lines), assay=record)
    if operation == 'selectivity' and endpoint == 'IC50':
        return ActivityIntent(_selectivity(rows, first, second), assay=record)
    if len(rows) != 1:
        return ActivityIntent('请指明要比较哪个化合物。', 'partial', assay=record)
    row, = rows.values()
    if any(item['op'] != '=' for item in row.values()):
        return ActivityIntent('读数包含界限，无法确认精确倍数。', 'partial', assay=record)
    a, b = _molar(row[first]), _molar(row[second])
    with localcontext() as ctx:
        ctx.prec = 6
        if operation == 'ratio':
            claims = _FOLD.findall(query)
            if len(claims) > 1:
                return invalid
            # A model can carry the previous order into a reversed question.
            # Check both exact fractions before rounding or publishing a direction.
            forward = Fraction(a) / Fraction(b)
            claim = Fraction(Decimal(claims[0])) if claims else None
            if claim == 1 / forward and forward != 1:
                first, second, a, b = second, first, b, a
                forward = 1 / forward
                record.update(first=first, second=second)
            note = ''
            if claim is not None and claim != 1 / forward:
                note = ('反向' if claim == forward else '两个方向都') + f'不是 {claims[0]} 倍。'
            return ActivityIntent(f'根据你提供的数据，{first} 的 {endpoint} ÷ {second} 的 {endpoint} = '
                                  f'{_display(a/b)} 倍。{second} 的 {endpoint} ÷ {first} 的 {endpoint} = '
                                  f'{_display(b/a)} 倍。{note}', assay=record)
        if endpoint != 'Kd' or operation not in ('affinity', 'answer_previous'):
            return invalid
        ratio = _display((b / a).normalize())
    direction = '较强' if a < b else '较弱'
    affinity = ('两者的结合亲和力相同' if a == b else
                f'{first} 的结合亲和力{direction}，为 {second} 的 {ratio} 倍')
    return ActivityIntent(f'按你提供的数据，{second} 的 Kd ÷ {first} 的 Kd = {ratio} 倍。'
                          f'若平衡结合实验条件可比，{affinity}。仍需核对实验方法、重复测量与不确定度。', assay=record)


def _selectivity(rows, target, other):
    if len(rows) == 1:
        row, = rows.values()
        if all(item['op'] == '=' for item in row.values()):
            with localcontext() as context:
                context.prec = 6
                ratio = _molar(row[other]) / _molar(row[target])
            return (f'根据你提供的实验数值，{other} 的 IC50 ÷ {target} 的 IC50 = {_display(ratio)} 倍。'
                    '该比值反映这两项测定的相对效力，解释时需确认测定方法和条件可比。'
                    'IC50 受实验条件影响，不能直接等同于结合亲和力，也不能单独证明体内选择性、安全性或临床疗效。'
                    '建议重复测量并报告剂量反应曲线和不确定度，结合相关脱靶谱、游离暴露和正交结合实验进一步验证。')
    comparisons = []
    for compound, row in rows.items():
        numerator, denominator = Fraction(_molar(row[other])), Fraction(_molar(row[target]))
        numerator_op = row[other]['op'].replace('=', '')
        denominator_op = row[target]['op'].replace('=', '')
        ratio = numerator / denominator
        if numerator_op and denominator_op:
            numerator_greater = numerator_op in ('>', '>=', '≥')
            denominator_greater = denominator_op in ('>', '>=', '≥')
            if numerator_greater == denominator_greater:
                comparisons.append((compound, None, None, False, False))
            else:
                strict = numerator_op in ('<', '>') or denominator_op in ('<', '>')
                comparisons.append((compound, ratio if numerator_greater else None,
                                    None if numerator_greater else ratio, strict, strict))
        elif numerator_op or denominator_op:
            op = numerator_op or denominator_op
            lower_bound = (op in ('>', '>=', '≥')) == bool(numerator_op)
            strict = op in ('<', '>')
            comparisons.append((compound, ratio if lower_bound else None,
                                None if lower_bound else ratio, strict, strict))
        else:
            comparisons.append((compound, ratio, ratio, False, False))
    lines = [f'按你提供的数值，选择性比值定义为 IC50({other}) / IC50({target})：']
    for name, lower, upper, lower_open, upper_open in comparisons:
        if lower is None and upper is None:
            lines.append(f'化合物 {name}：根据两个界限无法确定有效的单侧比值界限。')
            continue
        ratio = lower if lower is not None else upper
        with localcontext() as context:
            context.prec = 3
            context.rounding = ROUND_FLOOR if upper is None else ROUND_CEILING if lower is None else context.rounding
            rounded = Decimal(ratio.numerator) / Decimal(ratio.denominator)
        display = format(rounded, 'f') if -3 <= rounded.adjusted() <= 6 else str(rounded)
        operator = ('> ' if lower_open else '≥ ') if upper is None else (
            '< ' if upper_open else '≤ ') if lower is None else ''
        if lower is not None and upper is not None and Fraction(rounded) != ratio:
            operator = '约 '
        lines.append(f'化合物 {name}：{operator}{display} 倍。')
    winners = [candidate[0] for candidate in comparisons if candidate[1] is not None
               and all(other[2] is not None and
                       (candidate[1] > other[2] or
                        (candidate[1] == other[2] and (candidate[3] or other[4])))
                       for other in comparisons if other is not candidate)]
    if len(rows) == 1:
        lines.append('界限不能当作精确倍数。')
    elif len(winners) == 1:
        lines.append(f'在所给数据下，化合物 {winners[0]} 对 {target} 相对于 {other} 的选择性比值最高。')
    else:
        lines.append('根据这些数值或界限无法确定哪一个选择性比值最高。')
    lines.append('这是对用户提供数值的计算，并非活性预测；跨靶点比较仍需核对物种、'
                 '底物及测定条件、重复数据和不确定度，IC50 比值不能直接等同于结合亲和力比值。')
    return '\n'.join(lines)
