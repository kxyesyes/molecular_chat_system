"""Bind the user's assay data before answering an interpret_activity proposal."""
from decimal import Decimal, InvalidOperation, localcontext
import re

from .activity_measurement import _BEFORE_NUMBER, _NUMBER, _POWERS, _READING, _RELATIONS, _UNIT, _UNITS


KI_INSTRUCTION = """Choose one version "1" MedChat decision with action "tool" and a short purpose.
The query is the latest message. prior_assay contains only the user's verified inputs from this ongoing
consultation. For questions about IC50 and Ki, use tool_name "interpret_activity" and arguments containing
a single object ki. Required keys inside ki: operation (string) and reuse (boolean).
Set reuse to true for any continuation of prior_assay, including questions about what is missing,
corrections, or supplying another parameter without restating the measurement. This also applies to
explanations. Use false when prior_assay is empty or the user switches to a different assay.
Choose operation "explain" for equivalence, requirements or limitations. Choose "estimate" for a numerical
result, including when the user supplies missing conditions for it. For mechanism quote verbatim the
user's explicit assumption of reversible competitive
inhibition in this message if present, otherwise use an empty string. The server binds the measurements.
A request to proceed, compute or correct a value means estimate even if data are missing.
Ordinary assignments are bound automatically. When measurement_options are present, identify which
option assigns the user's actual value, including corrections. In ki.readings map each confirmed field to
its integer option id, for example {"km":1}. Never rewrite a quote or supply a number, unit or formula.
Do not add fields outside ki. Do not select a negated, hypothetical alternative or an unknown reading.
Example continuation: {"version":"1","action":"tool","tool_name":"interpret_activity","purpose":"check assay","arguments":{"ki":{"operation":"estimate","reuse":true,"mechanism":""}}}.
Never infer numbers. Do not assume a mechanism from a question. For a different task, another conversion,
or additional independent tasks use tool_name "existing_workflow" with empty arguments."""


# These match labelled measurements, independently of word order or the requested operation.
_FIELD = re.compile(r'(?P<ic50>(?<![a-z0-9_])IC(?:50|₅₀)|半数抑制浓度)|'
                    r'(?P<substrate>\[S\]|底物(?:浓度)?|\bsubstrate(?: concentration)?\b)|'
                    r'(?P<km>(?<![a-z0-9_])K_?m(?![a-z]))', re.I)
_VALUE = re.compile(rf'\s*(?:为|是|等于|[:：=＝]|\bis\b|\bwas\b)?\s*'
                    rf'(?P<number>{_NUMBER})\s*(?P<unit>{_UNIT})(?![a-zA-Z0-9_/·µμ])')
_UNSUPPORTED = re.compile(r'不可逆|非竞争|反竞争|混合型|并非|不符合|不是|'
                          r'\b(?:not|irreversible|non[- ]?competitive|uncompetitive|mixed)\b', re.I)
_LABELS = {'ic50': 'IC50', 'km': 'Km', 'substrate': '底物浓度 [S]'}


def bound_assay_inputs(query, inputs):
    """Validate the model's field references against labelled, unit-bearing readings."""
    if not isinstance(inputs, dict) or not inputs:
        return False
    bound = {}
    for label in _FIELD.finditer(query):
        if not _VALUE.match(query, label.end()):
            continue
        if label.lastgroup in bound:
            return False
        bound[label.lastgroup] = label.group()
    return bound == inputs


def measurement_links(query):
    """Offer only unambiguous source spans. The model decides if they assert a value."""
    text = query.replace('−', '-')
    labels = list(_FIELD.finditer(text))
    values = [m for m in _READING.finditer(text) if m['unit']]
    links = []
    for i, label in enumerate(labels):
        if _VALUE.match(text, label.end()):
            continue
        end = labels[i + 1].start() if i + 1 < len(labels) else len(text)
        matches = [m for m in values if label.end() <= m.start() < end]
        if len(matches) != 1:
            continue
        value, = matches
        relation = _BEFORE_NUMBER.search(text[:value.start()])
        if relation and _RELATIONS[relation[1].lower()] != '=':
            continue
        links.append((label, value))
    return links


def _readings(query, choices, *, estimating, prior):
    if not isinstance(choices, dict):
        return None
    selected = {}
    if choices:
        links = measurement_links(query)
        for key, index in choices.items():
            if type(index) is not int or not 1 <= index <= len(links):
                return None
            label, value = links[index - 1]
            if key != label.lastgroup:
                return None
            selected[label.start()] = value
    readings = {}
    text = query.replace('−', '-')
    used = set()
    for label in _FIELD.finditer(text):
        key = label.lastgroup
        value = _VALUE.match(text, label.end()) or selected.get(label.start())
        if not value:
            if estimating and (key in prior or re.match(r'\s*(?:为|是|[:：=＝])?\s*[<>≤≥~约≈+−\d.-]', text[label.end():])):
                return None
            continue
        if key in readings or re.match(r'\s*(?:±|[-~–至]\s*\d)', text[value.end():]):
            return None
        used.add(value.span('number'))
        readings[key] = value['number']
        readings['unit' if key == 'ic50' else key + '_unit'] = _UNITS[value['unit']]
    if estimating and any(m['unit'] and m.span('number') not in used for m in _READING.finditer(text)):
        return None
    return readings


def interpret_ki(query, request, prior, *, can_revise):
    from .activity_quantity import ActivityIntent, _unbound_prediction_inputs
    invalid = ActivityIntent('请核对同一测定的 IC50、底物浓度和 Km，分别标明数值和单位。', 'partial')
    if (not isinstance(request, dict) or set(request) - {'operation', 'reuse', 'mechanism', 'readings'}
            or request.get('operation') not in ('explain', 'estimate') or type(request.get('reuse')) is not bool):
        if can_revise:
            return 'Inside ki use only operation, reuse, mechanism and optional readings. No separate numbers.'
        return invalid
    mechanism = request.get('mechanism', '')
    if not isinstance(mechanism, str) or mechanism not in query:
        return invalid
    if any(_unbound_prediction_inputs(query, '', (), measured=True)):
        return ActivityIntent('请分开确认实验数据换算和独立的分子预测请求。', 'partial')
    readings = _readings(query, request.get('readings', {}), estimating=request['operation'] == 'estimate',
                         prior=prior if request['reuse'] else {})
    if readings is None and can_revise and not request.get('readings') and measurement_links(query):
        return ('One or more readings are unbound. Select the offered measurement_options in ki.readings '
                'by field and integer id, for example {"km":1}. No text or measurements as values.')
    if readings is None or request['reuse'] and not prior:
        return invalid
    # A replacement IC50 cannot silently borrow conditions from another measurement.
    replaced = 'ic50' in readings and 'ic50' in prior
    record = dict(prior) if request['reuse'] and not replaced else {}
    record.update(readings)
    if _UNSUPPORTED.search(query):
        record.pop('competitive', None)
    elif (re.search(r'可逆|\breversible\b', mechanism, re.I)
          and re.search(r'竞争|\bcompetitive\b', mechanism, re.I)):
        record['competitive'] = True
    for key in _LABELS:
        if key in record:
            unit = 'unit' if key == 'ic50' else key + '_unit'
            number = record[key]
            if (not isinstance(number, str) or not re.fullmatch(_NUMBER, number)
                    or len(number) > 40 or not isinstance(record.get(unit), str) or record[unit] not in _UNITS):
                return invalid
            try:
                value = Decimal(number)
            except InvalidOperation:
                return invalid
            if abs(value.adjusted()) > 100:
                return invalid
            record[unit] = _UNITS[record[unit]]
            if value < 0 or key != 'substrate' and value == 0:
                return ActivityIntent('IC50 和 Km 必须为正，底物浓度不能为负。请核对数据。', 'partial')
    missing = [label for key, label in _LABELS.items() if key not in record]
    if record.get('competitive') is not True:
        missing.append('可逆竞争性抑制的适用前提')
    if request['operation'] == 'explain' or missing:
        explanation = request['operation'] == 'explain'
        text = '不能直接将 IC50 当作 Ki。' if explanation else ''
        if 'ic50' in record:
            text += f"已记录 IC50 为 {record['ic50']} {record['unit']}。"
        if missing:
            text += '还需确认' + '、'.join(missing) + '。'
        return ActivityIntent(text + _IC50_KI_CONDITIONS, 'completed' if explanation else 'partial', assay=record)
    return ActivityIntent(_estimate_ki(record), assay=record)


_IC50_KI_CONDITIONS = (
    '在可逆、竞争性抑制且满足适用的平衡或稳态条件时，'
    'Cheng–Prusoff 关系为 Ki = IC50 / (1 + [S]/Km)。'
    '需要同一测定条件下的底物浓度 [S] 和 Km，并确认竞争性机制。'
    '紧密结合、底物耗竭或时间依赖性等情况可能使简单换算不适用。'
    '缺少这些条件时不能确定 Ki。')


def _estimate_ki(inputs):
    ic50_text, ic50_unit = inputs['ic50'], inputs['unit']
    ic50 = Decimal(ic50_text)
    substrate = Decimal(inputs['substrate']).scaleb(_POWERS[inputs['substrate_unit']])
    km = Decimal(inputs['km']).scaleb(_POWERS[inputs['km_unit']])
    with localcontext() as ctx:
        ctx.prec = 6
        ratio = substrate / km
        ki = ic50 / (1 + ratio)
    display = format(ki, 'f') if 0 < ki.as_tuple().exponent and ki.adjusted() < 3 else format(ki, '.3g')
    return (f"按你提供的假设，IC50 = {ic50_text} {ic50_unit}，"
            f"底物浓度 = {inputs['substrate']} {inputs['substrate_unit']}，"
            f"Km = {inputs['km']} {inputs['km_unit']}。"
            f"[S]/Km = {ratio:.3g}，Ki = IC50 / (1 + [S]/Km) ≈ {display} {ic50_unit}。"
            '数值最多显示三位有效数字，实验不确定度未提供。'
            '这是基于用户假设的估算，尚需独立实验测定。'
            '竞争性机制及适用的平衡或稳态条件需核实，紧密结合、底物耗竭或时间依赖性可能使该关系不适用。')
