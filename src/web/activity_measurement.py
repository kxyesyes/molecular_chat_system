"""Convert an assay reading quoted from the current user message."""
from decimal import Decimal, InvalidOperation
import math
import re
import unicodedata


_POWERS = {'M': 0, 'mM': -3, 'μM': -6, 'nM': -9, 'pM': -12}
_UNITS = {unit: unit for unit in _POWERS}
_UNITS.update({'µM': 'μM', 'uM': 'μM', 'mol/L': 'M', 'mmol/L': 'mM',
               'μmol/L': 'μM', 'µmol/L': 'μM', 'umol/L': 'μM', 'nmol/L': 'nM', 'pmol/L': 'pM',
               '摩尔/升': 'M', '毫摩尔/升': 'mM', '微摩尔/升': 'μM', '纳摩尔/升': 'nM', '皮摩尔/升': 'pM'})
_UNIT = '|'.join(map(re.escape, sorted(_UNITS, key=len, reverse=True)))
_OUTPUT_UNIT = re.compile(rf'(?<![A-Za-z0-9_/µμ])(?:{_UNIT})(?![A-Za-z0-9_/·µμ])')
_NUMBER = rf'[+-]?(?:\d+(?:\.\d+|\.(?=\s*(?:{_UNIT}|[,，])))?|\.\d+)(?:[eE][+-]?\d+)?'
_VALUE_UNIT = rf'(?P<number>{_NUMBER})(?:\s*(?P<unit>{_UNIT}))?'
_READING = re.compile(rf'(?<![A-Za-z0-9_+.\-]){_VALUE_UNIT}(?![A-Za-z0-9_/·μµ]|\.[0-9])')
_RELATIONS = {
    'not less than': '≥', 'no less than': '≥', 'not greater than': '≤', 'no greater than': '≤',
    '>=': '≥', '≥': '≥', '大于等于': '≥', '不小于': '≥', '不低于': '≥', '至少': '≥', 'at least': '≥',
    '<=': '≤', '≤': '≤', '小于等于': '≤', '不大于': '≤', '不高于': '≤', '不超过': '≤', 'at most': '≤',
    '>': '>', '大于': '>', '高于': '>', '超过': '>', 'greater than': '>', 'above': '>',
    '<': '<', '小于': '<', '低于': '<', '不足': '<', 'less than': '<', 'below': '<',
    '=': '=', '＝': '=', '等于': '=', '为': '=', '是': '=', '记成': '=', 'is': '=', 'was': '=',
    ':': '=', '：': '=', '≈': '≈', '约为': '≈', '约': '≈',
}
_OPERATOR = '|'.join(map(re.escape, sorted(_RELATIONS, key=len, reverse=True)))
_BEFORE_NUMBER = re.compile(rf'({_OPERATOR})\s*$', re.I)
_QUOTED_READING = re.compile(rf'(?P<label>(?i:p?IC50))?\s*(?P<op>(?i:{_OPERATOR}))?\s*{_VALUE_UNIT}')
_ENDPOINT = re.compile(r'(?<![A-Za-z0-9_])(?:pIC50|IC50|EC50|Ki|Kd)(?![A-Za-z0-9_])', re.I)
_REVERSE = {'>': '<', '<': '>', '≥': '≤', '≤': '≥', '=': '=', '≈': '≈'}
_NUMBER_FIRST = re.compile(
    rf'(?P<reading>{_READING.pattern})\s*(?P<op>(?i:{_OPERATOR}))\s*(?P<label>(?i:{_ENDPOINT.pattern}))')
_NEXT_BOUND = re.compile(rf'\s*(?:{_OPERATOR})\s*{_NUMBER}', re.I)
_SIDE = re.compile(r'([左右])(?:栏|列|项|侧|操作数)|\b(left|right)\s+(?:column|operand|side)\b', re.I)
_RELATION_FIELD = re.compile(r'(?:比较符|运算符|中间|\boperator\b)\s*(?:写的|写作)?\s*(?:是|为|[:：=]|is)?'
                             r'\s*([<>]=?|[≤≥])(?=\s*(?:[,，;；。.!！?？\n]|$))', re.I)
_CHECK = '请核对要换算的实验读数，包括原始数值、单位和不等号。'
_RANGE = '换算结果超出当前数值表示范围，请核对原始读数。'


def has_concentration_reading(query: str) -> bool:
    return any(match['unit'] for match in _READING.finditer(query.replace('−', '-')))


def _endpoint_first(text):
    """Normalize a numerical comparator by operand identity before binding its value."""
    sides = list(_SIDE.finditer(text))
    if sides and re.search(r'[<>≤≥]', text) and not _NUMBER_FIRST.search(text):
        # Some assay sheets name the two operands separately. Only explicit
        # column labels, a single relation field and complete scalar/endpoint
        # tokens form a bound. Preserve all other fields for normal checking.
        relations = list(_RELATION_FIELD.finditer(text))
        if relations or len(sides) >= 2 and not re.search(rf'(?:{_ENDPOINT.pattern})\s*[<>≤≥]', text, re.I):
            if len(sides) != 2 or len(relations) != 1 or len(re.findall(r'[<>≤≥]', text)) != 1:
                return None
            operands = {}
            spans = []
            for side in sides:
                key = 'left' if (side[1] or side[2]).casefold() in ('左', 'left') else 'right'
                token = re.match(rf'\s*(?:[:：=]|是|为|is\b)?\s*({_ENDPOINT.pattern}|{_READING.pattern})'
                                 r'(?=\s*(?:[,，;；。.!！?？\n]|$))', text[side.end():], re.I)
                if not token or key in operands:
                    return None
                operands[key] = token[1]
                spans.append((side.start(), side.end() + token.end()))
            relation, = relations
            spans.append(relation.span())
            for start, end in sorted(spans, reverse=True):
                text = text[:start] + ' ' + text[end:]
            if _READING.search(text) or sum(bool(_ENDPOINT.fullmatch(v)) for v in operands.values()) != 1:
                return None
            text = f"{operands['left']} {relation[1]} {operands['right']}，{text}"
    reverse = _NUMBER_FIRST.search(text)
    if not reverse:
        return text
    before, after = text[:reverse.start()], text[reverse.end():]
    prior = _BEFORE_NUMBER.search(before)
    if (_NEXT_BOUND.match(after) or prior and _RELATIONS[prior[1].lower()] in ('>', '<', '≤', '≥')):
        return None  # A single reading cannot represent a chained interval.
    relation = _REVERSE[_RELATIONS[reverse['op'].lower()]]
    return f'{before}{reverse["label"]} {relation} {reverse["reading"]}{after}'


_SOURCE_IC50 = re.compile(r'(?<![A-Za-z0-9_])IC(?:50|₅₀)(?![A-Za-z0-9_])|半数抑制浓度', re.I)
_PIC50_SCALE = re.compile(r'(?<![A-Za-z0-9_])pIC(?:50|₅₀)(?![A-Za-z0-9_])|负对数(?:标度|尺度)?', re.I)
_PROPOSED_PIC50 = re.compile(
    rf'(?<![A-Za-z0-9_])pIC(?:50|₅₀)\s*(?:{_OPERATOR})\s*(?:{_NUMBER}|[-−]\s*log(?:10|₁₀)?\s*[(（])', re.I)


def _requested_outputs(text, source):
    from src.agent.planning.request_parsing import positive_intent_text
    text = positive_intent_text(text)
    text = re.sub(r'\b(?:not|except)\s+(?:in\s+)?(?:' + _UNIT + r'|pIC50)\b', '', text)
    outputs = list(dict.fromkeys(_UNITS[u] for u in _OUTPUT_UNIT.findall(text)))
    if source and _PIC50_SCALE.search(text):
        outputs.append('pIC50')
    return outputs


def measurement_options(query, *, allow_scalar=False):
    """Present a single explicitly labelled operand to Pi without choosing a user operation."""
    from src.agent.planning.request_parsing import positive_intent_text
    text = _endpoint_first(positive_intent_text(query).replace('−', '-'))
    if text is None:
        return None
    readings = list(_READING.finditer(text))
    if len(readings) != 1:
        return None
    reading, = readings
    prefix = text[:reading.start()]
    relation = _BEFORE_NUMBER.search(prefix)
    left = (prefix[:relation.start()] if relation else prefix).rstrip()
    label = re.search(_ENDPOINT.pattern + r'(?:\s+(?:is|was))?$', left, _ENDPOINT.flags)
    if label is None:
        return None
    quantity = {'ic50': 'IC50', 'pic50': 'pIC50'}.get(label[0].split()[0].casefold())
    unit = _UNITS.get(reading['unit'])
    if quantity is None or (quantity == 'IC50') != bool(unit):
        return None
    rest = text[:label.start()] + ' ' + text[reading.end():]
    outputs = _requested_outputs(rest, unit)
    op = _RELATIONS[relation[1].casefold()] if relation else '='
    if not outputs and not (allow_scalar and op in ('=', '≈')):
        return None
    return dict(quantity=quantity, reading=f'{quantity} {op} {reading[0]}', unit=unit, outputs=outputs)


def _coordinated_request(text):
    """Do not treat a recovered scalar as evidence for an additional task."""
    return bool(re.search(r'(?<=\S)\s*(?:、|然后|随后|最后|接着|同时|并|再|先|请|\b(?:please|and|then)\b)',
                          text.strip(), re.I))


def inverse_log_background(query, *, quote=None):
    """Verify one background measurement and a separate comparison of the two scales."""
    from src.agent.planning.request_parsing import request_clauses
    from .decision_request import _RISK_SCAN

    parts = request_clauses(query)
    sources = [i for i, part in enumerate(parts) if _READING.search(part.replace('−', '-'))]
    if len(sources) != 1 or sources[0] not in (0, len(parts) - 1):
        return False
    background = parts.pop(sources[0])
    basis = measurement_options(query)
    if (not basis or basis['quantity'] != 'IC50' or basis['outputs'] != ['pIC50']
            or _PIC50_SCALE.search(background) or not _SOURCE_IC50.search(background)):
        return False
    question = ''.join(parts).strip().rstrip('，,;；。.!！?？').strip()
    if not question or len(_PIC50_SCALE.findall(question)) != 1:
        return False
    if quote is not None:
        # The proposal must cover everything outside the source, in either order.
        if not isinstance(quote, str) or quote.strip().rstrip('，,;；。.!！?？').strip() != question:
            return False
    else:
        # A malformed numeric finish cannot supply an operation. Limit its
        # qualitative fallback to the two explicitly identified dimensions.
        def concentration(part):
            return _SOURCE_IC50.search(part) or '浓度' in part or 'concentration' in part.casefold()
        if (not concentration(question) or _coordinated_request(question)
                or any(not (_PIC50_SCALE.search(part) or concentration(part)) for part in parts)):
            return False
    remainder = _SOURCE_IC50.sub(' ', _PIC50_SCALE.sub(' ', _READING.sub(' ', query.replace('−', '-'))))
    return not (_OUTPUT_UNIT.search(remainder) or any(
        token.lastgroup != 'boundary' for token in _RISK_SCAN.finditer(remainder.casefold())))


def recover_single_conversion(query: str, proposed_text: str) -> tuple[str, str] | None:
    """A repeated typed scalar is an operation proposal. Only the user's reading supplies its value."""
    from src.agent.activity_evidence_inspection import ACTIVITY_EXPLANATION
    from src.agent.contracts.concept_request import is_concept_explanation
    from src.agent.planning.request_parsing import _CLAUSE_END, positive_intent_text
    from src.agent.scientific_session.web_requirements import external_operation_requested, named_analysis_tools
    from .decision_request import _EXPLAIN, _RISK_SCAN

    if len(_PROPOSED_PIC50.findall(proposed_text.replace('−', '-'))) != 1:
        return None
    query = _endpoint_first(query.strip().replace('−', '-'))
    if query is None:
        return None
    readings = list(_READING.finditer(query))
    if len(readings) != 1 or not readings[0]['unit'] or positive_intent_text(query) != query:
        return None
    operand = readings[0]
    premise = query[:operand.start()]
    request = query[operand.end():].strip(' ,，;；。.')
    scale = _PIC50_SCALE.search(request)
    if (len(_SOURCE_IC50.findall(premise)) != 1 or re.search(_CLAUSE_END, premise)
            or not scale or _PIC50_SCALE.search(request, scale.end()) or _OUTPUT_UNIT.search(request)):
        return None
    # An explicitly named output can end a command. A longer tail must be a
    # single question, with no independent coordinated request or subject.
    if request[scale.end():].strip() and not request.endswith(('?', '？')):
        return None
    if (re.search(r'[;；。!?！？\n]', request.rstrip('?？'))
            or _coordinated_request(request)
            or ACTIVITY_EXPLANATION.search(request) or is_concept_explanation(request) or _EXPLAIN.match(request)):
        return None
    other = request[:scale.start()] + ' ' + request[scale.end():]
    if (_ENDPOINT.search(other) or external_operation_requested(query)
            or named_analysis_tools(other) or any(token.lastgroup in {'asset', 'nominal'}
                for token in _RISK_SCAN.finditer(other.casefold()))):
        return None
    return convert_measurement(query, quantity='IC50', reading=operand[0], output='pIC50')


def convert_measurement(query: str, *, quantity: str, reading: str, output: str) -> tuple[str, str]:
    text, status = review_measurement(query, quantity=quantity, reading=reading, output=output)
    return text, 'partial' if status == 'unbound' else status


def review_measurement(query: str, *, quantity: str, reading: str, output: str) -> tuple[str, str]:
    """Bind the entire number and unit before using the model's requested conversion."""
    if not all(isinstance(field, str) for field in (query, quantity, reading, output)):
        return _CHECK, 'unbound'
    query = _endpoint_first(query.replace('−', '-'))
    reading = _endpoint_first(reading.strip().replace('−', '-'))
    if query is None or reading is None:
        return _CHECK, 'unbound'
    proposal = _QUOTED_READING.fullmatch(reading)
    label = 'pic50' if quantity == 'pIC50' else 'ic50'
    if not proposal or proposal['label'] and proposal['label'].lower() != label:
        return _CHECK, 'unbound'
    candidates = list(_READING.finditer(query))
    if quantity == 'pIC50' and len(candidates) > 1:
        return '有多个可能的读数，请明确本次要换算的 pIC50。', 'partial'
    if sum(bool(item['unit']) for item in candidates) > 1:
        return '有多个浓度读数，请明确要换算的是哪一项 IC50。', 'partial'
    quoted = []
    for match in candidates:
        before = query[:match.start()]
        relation = _BEFORE_NUMBER.search(before)
        # Unknown comparisons must not silently become scalar observations.
        # A point value can be supplied bare or with an explicit assignment.
        left = (before[:relation.start()] if relation else before).rstrip()
        right = query[match.end():].lstrip()
        if ((left and (unicodedata.category(left[-1]) == 'Sm' or left.endswith(('!', '不', '未'))))
                or re.search(r'\b(?:not|no)\b[^,，;；.!?。！？\n]*$', left, re.I)
                or (right and (unicodedata.category(right[0]) == 'Sm' or right.startswith(('以上', '以下', '!='))))):
            continue
        if not relation:
            clause = re.split(r'[，,；;。!?！？\n]', before)[-1]
            labels = list(_ENDPOINT.finditer(clause))
            if labels and clause[labels[-1].end():].strip():
                continue
        op = _RELATIONS[relation[1].lower()] if relation else '='
        if (_UNITS.get(proposal['unit']) != _UNITS.get(match['unit'])
                or proposal['op'] and _RELATIONS[proposal['op'].lower()] != op):
            continue
        try:
            if Decimal(proposal['number']) != Decimal(match['number']):
                continue
        except InvalidOperation:
            return _RANGE, 'partial'
        if re.search(r'[0-9]\s*[,，–—~～至到-]\s*$', before) or re.match(
                r'\s*(?:[,，]\d|[–—~～至到-]\s*[0-9])', query[match.end():]):
            continue
        quoted.append((match, op))
    if len(quoted) != 1:
        return _CHECK, 'unbound'

    match, op = quoted[0]
    source = _UNITS.get(match['unit'])
    clause = re.split(r'[，,；;。!?！？\n]', query[:match.start()])[-1]
    labels = _ENDPOINT.findall(clause)
    if label_after := _ENDPOINT.match(query[match.end():].lstrip()):
        labels.append(label_after[0])
    endpoint = labels[-1].lower() if labels else ''
    if endpoint == 'pic50' and source is not None:
        return 'pIC50 没有浓度单位，请核对原始指标。', 'partial'
    if endpoint in ('ec50', 'ki', 'kd'):
        return f'该读数标为 {labels[-1]}。换算 pIC50 需要 IC50 测量值和浓度单位。', 'partial'
    if quantity == 'pIC50':
        if endpoint == 'ic50' and not source:
            return '该读数标为 IC50，请提供它的摩尔浓度单位。', 'partial'
        if source is not None:
            return 'pIC50 没有浓度单位，请核对原始指标。', 'partial'
    elif quantity == 'IC50' or quantity in _UNITS:
        if source is None:
            return '请提供原始 IC50 的摩尔浓度单位，例如 nM 或 μM。', 'partial'
        if quantity in _UNITS and _UNITS[quantity] != source:
            return _CHECK, 'unbound'
    else:
        return _CHECK, 'unbound'

    value = float(match['number'])
    if not math.isfinite(value) or (value == 0 and re.search('[1-9]', match['number'].lower().split('e')[0])):
        return _RANGE, 'partial'
    if source is not None and value <= 0:
        return 'IC50 必须大于零才能换算，请核对实验读数。', 'rejected'
    # Remove the bound input: its unit alone cannot authorize an output unit.
    rest = query[:match.start()] + ' ' + query[match.end():]
    unit_question = '请核对要换算到的目标单位或 pIC50。'
    targets = _requested_outputs(rest, source)
    # A quoted output endpoint can use its one explicit unit. A model-supplied
    # endpoint absent from the request must not stand in for the requested unit.
    if output == 'IC50' and source is None and _SOURCE_IC50.search(rest) and len(targets) == 1:
        proposed = targets[0]
    else:
        proposed = 'M' if output == 'IC50' else _UNITS.get(output, output)
    if targets and proposed not in targets:
        return unit_question, 'unbound'
    if not targets and not (source and proposed == 'pIC50' or not source and proposed == 'M'):
        return unit_question, 'unbound'
    answers = []
    for target in targets or [proposed]:
        display_unit = output if target == proposed and output in _UNITS else target
        answer, status = _format_conversion(match['number'], value, source, op, target, display_unit)
        if status != 'completed':
            return answer, status
        answers.append(answer)
    return '\n'.join(answers), 'completed'


def _format_conversion(number, value, source, op, target, display_unit):
    bounded = op in ('<', '>', '≤', '≥')
    if target == 'pIC50' and source is not None:
        power = _POWERS[source]
        pic50 = -math.log10(value) - power
        micromolar = value * 10 ** (power + 6)
        equivalent = (f'（IC50 {op} {micromolar:.8g} μM）' if source != 'μM'
                      and math.isfinite(micromolar) and micromolar > 0 else '')
        formula = f'−log₁₀({number} × 10^{power})'
        conclusion = (f'pIC50 {_REVERSE[op]} {pic50:.4f}（近似界值）。原始读数只给出限值，精确测量值未知。'
                      if bounded else f'结果约为 {pic50:.4f}。')
        return (f'您提供的 IC50 {op} {number} {source}{equivalent}。'
                f'按 pIC50 = −log₁₀(IC50 / mol·L⁻¹)，pIC50 {_REVERSE[op]} {formula}，'
                f'{conclusion}'), 'completed'

    if source is None:
        exponent = -value - _POWERS[target]
        if not -323 <= exponent <= 308:
            return _RANGE, 'partial'
        result = 10 ** exponent
        note = '（换算限值，精确测量值未知）' if bounded else ''
        return (f'您提供的 pIC50 {op} {number}。按 IC50（M）= 10^(−pIC50)，'
                f'IC50 {_REVERSE[op]} {result:.8g} {display_unit}{note}。'), 'completed'
    result = value * 10 ** (_POWERS[source] - _POWERS[target])
    if not math.isfinite(result) or result <= 0:
        return _RANGE, 'partial'
    return f'您提供的 IC50 {op} {number} {source}，换算后 IC50 {op} {result:.8g} {display_unit}。', 'completed'
