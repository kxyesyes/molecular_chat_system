"""Interpret a complete row selection against an already displayed table."""
import re


ORDINAL = r'(?:[0-9]+|[一二三四五六七八九十百]+)'
_DIGITS = {digit: value for value, digit in enumerate('一二三四五六七八九', 1)}
_ROW_UNIT = r'(?:行|个(?:分子|候选)?)'
_EN_ORDINALS = ('first', 'second', 'third', 'fourth', 'fifth', 'sixth', 'seventh', 'eighth', 'ninth', 'tenth')
_EN_ORDINAL = '|'.join(_EN_ORDINALS)
_ROW_TOKEN = (rf'(?:(?:倒数\s*)?第\s*{ORDINAL}(?:\s*[、,，和与及到至-]\s*(?:第\s*)?{ORDINAL})*\s*'
              rf'(?:个|项|行|种)(?:分子|候选)?|\b(?:the\s+(?:{_EN_ORDINAL})\b(?:\s+(?:one|molecule|row|candidate))?'
              rf'|(?:{_EN_ORDINAL})\s+(?:one|molecule|row|candidate)\b|row\s+\d+\b))')
_PREDICTION_ROW = re.compile(_ROW_TOKEN, re.I)
_ROW_SUBTRACTION = re.compile(rf'(?P<left>{_ROW_TOKEN})\s*(?:减去?|[−-]|\bminus\b)\s*(?P<right>{_ROW_TOKEN})', re.I)
_NEGATION = r'(?:不要|不用|无需|别|不)\s*(?:再)?'
_NEGATIVE_ACTION = rf'{_NEGATION}\s*(?:预测|计算|评估|跳过|排除)'
_ROW_LABELS = re.compile(rf'{_ROW_TOKEN}(?:\s*(?:[、,，和与及到至-]|and|to)\s*{_ROW_TOKEN})*', re.I)
_ROW_SELECTION = re.compile(
    rf'(?P<exclude>(?:除(?:了)?|排除|跳过|{_NEGATIVE_ACTION}|\bexcept(?: for)?\b|\bexcluding\b)\s*)?'
    rf'(?P<rows>{_ROW_LABELS.pattern})'
    rf'(?P<skip>\s*(?:也|都|先|暂时)?(?:除外|以外|之外|跳过|排除|{_NEGATIVE_ACTION}))?', re.I)
_REMAINDER = r'(?:剩下|剩余|其余|余下|其他|其它)(?:的)?'
_PREDICT_REMAINDER = re.compile(
    rf'\s*[,，;；。]\s*(?:请|只|仅|再|都|对)*\s*(?:(?:预测|计算|评估)\s*{_REMAINDER}|'
    rf'{_REMAINDER}(?:候选|分子)?(?:都|再)?(?:预测|计算|评估))')
_ROW = re.compile(
    rf'(?:(?:不好意思|抱歉|说错了)[，,]\s*)?'
    rf'(?:不是\s*第\s*{ORDINAL}\s*{_ROW_UNIT}\s*[，,]\s*(?:而)?是\s*)?'
    rf'(?:其实)?(?:那|请|帮我)?'
    rf'(?:我指的是|我想看的是|改看|换成|看一下|看看|看)?\s*'
    rf'(?:(?:(?P<backwards>倒数\s*)?第\s*(?P<number>{ORDINAL})\s*|(?P<relative>最后一|上一|下一))'
    rf'{_ROW_UNIT}|(?:(?:刚才)?(?:这|那)两个(?:分子)?(?:里|中)[，,]?\s*)?'
    rf'(?P<other>另一{_ROW_UNIT}|剩下的?那{_ROW_UNIT})(?:的情况)?|(?P<current>它))(?:呢)?[。？?]?\s*')


def ordinal_number(number):
    if number.isascii():
        return int(number) if len(number) <= 2 else 0
    if number in _DIGITS:
        return _DIGITS[number]
    tens, separator, ones = number.partition('十')
    if separator and (not tens or tens in _DIGITS) and (not ones or ones in _DIGITS):
        return _DIGITS.get(tens, 1) * 10 + _DIGITS.get(ones, 0)
    return 0


def _row_selections(query):
    """Check the scope of each exclusion before offering any row to a tool."""
    matches = list(_ROW_SELECTION.finditer(query))
    for match in matches:
        before, after = (match[name].strip() if match[name] else '' for name in ('exclude', 'skip'))
        if not (before or after):
            continue
        # “除了第二个以外” is one exclusion. “跳过第二个以外的” and
        # independent exclusions have different scope and need clarification.
        if (len(matches) != 1 or before and after and not (
                before in ('除', '除了') and after in ('以外', '之外', '除外'))
                or re.search(_NEGATION + r'\s*(?:跳过|排除)', before + after)
                or re.search(_NEGATION + r'\s*$', query[:match.start()])):
            raise ValueError('prediction_row_clarification_required')
        if (re.search(_NEGATIVE_ACTION, before + after)
                and not _PREDICT_REMAINDER.match(query, match.end())):
            raise ValueError('prediction_row_clarification_required')
    return matches


def _literal_positions(expression, labels):
    """Parse a written row ID or range, without interpreting its role in a request."""
    positions = []
    end = 0
    for row in _PREDICTION_ROW.finditer(expression):
        token = row[0]
        numbers = [ordinal_number(n) for n in re.findall(ORDINAL, token)]
        if not numbers:
            word = re.search(_EN_ORDINAL, token, re.I)[0].lower()
            numbers = [_EN_ORDINALS.index(word) + 1]
        if token.startswith('倒数'):
            if not all(1 <= n <= len(labels) for n in numbers):
                return [0]
            numbers = [labels[-n] for n in numbers]
        elif not all(n in labels for n in numbers):
            return [0]
        connector = expression[end:row.start()].strip().lower()
        if connector in ('到', '至', '-', 'to'):
            numbers.insert(0, positions.pop())
        if connector in ('到', '至', '-', 'to') or re.search('[到至-]', token):
            if len(numbers) != 2 or numbers[0] > numbers[1]:
                return [0]
            numbers = range(numbers[0], numbers[1] + 1)
        positions.extend(numbers)
        end = row.end()
    return positions


def literal_row_numbers(text, count):
    """Numbers for cross-checking model proposals, never an inclusion or exclusion decision."""
    labels = range(1, count + 1)
    return [n for match in _ROW_LABELS.finditer(text) for n in _literal_positions(match[0], labels)]


def _selected_positions(match, count, ordinals=None):
    """Resolve one complete row expression against the original display."""
    labels = range(1, count + 1) if ordinals is None else ordinals
    positions = _literal_positions(match['rows'], labels)
    if 0 in positions:
        return [0]
    if match['exclude'] or match['skip']:
        return [i for i in labels if i not in positions] or [0]
    return positions


def descriptor_positions(query, count, *, ordinals=None):
    return [n for match in _row_selections(query) for n in _selected_positions(match, count, ordinals)]


def arithmetic_positions(query, count):
    """Keep separately written operands distinct from a range selecting tool inputs."""
    matches = _row_selections(query)
    if any(match['exclude'] or match['skip'] for match in matches):
        raise ValueError('ambiguous_arithmetic_operands')
    return tuple(i for match in matches for row in _PREDICTION_ROW.finditer(match['rows'])
                 for i in descriptor_positions(row[0], count))


def row_reference_spans(query, count):
    """Pair each row selection with the text up to the next selection."""
    selections = list(_row_selections(query))
    for index, match in enumerate(selections):
        end = selections[index + 1].start() if index + 1 < len(selections) else len(query)
        yield _selected_positions(match, count, None), query[match.end():end]


def literal_row_list(value, count):
    """Only accept a complete, positive selection, never part of a longer request."""
    if value in ('前两个', '前两种', '前两行'):
        return [1, 2]
    match = _ROW_SELECTION.fullmatch(value)
    if match and not match['exclude'] and not match['skip']:
        return _selected_positions(match, count)
    # The general selector represents positions from the end as 倒数第N.
    if '最后一' in value:
        parts = re.split(r'\s*[和与、]\s*', value)
        if all(re.fullmatch(rf'(?:第{ORDINAL}|最后一){_ROW_UNIT}', p) for p in parts):
            return [displayed_row_position(p, count=count) for p in parts]
    return None


def literal_ordinal(value):
    """Return an absolute ID for a single quoted ordinal, independent of table size."""
    word = value.strip().casefold()
    if word in _EN_ORDINALS:
        return _EN_ORDINALS.index(word) + 1
    if _PREDICTION_ROW.fullmatch(word) and not word.startswith('倒数'):
        labels = re.findall(ORDINAL, word)
        if len(labels) == 1:
            return ordinal_number(labels[0])
        if match := re.search(_EN_ORDINAL, word, re.I):
            return _EN_ORDINALS.index(match[0]) + 1
    return None


def literal_row_position(value, count):
    """Accept a standalone table key without interpreting the surrounding conversation."""
    if re.fullmatch(ORDINAL, value):
        return ordinal_number(value)
    if _PREDICTION_ROW.fullmatch(value):
        positions = literal_row_numbers(value, count)
        return positions[0] if len(positions) == 1 else 0


def separate_row_subtraction(query, count):
    """Bind literal row arithmetic independently of any other row references in the request."""
    directions = set()

    def bind(match):
        left, right = (descriptor_positions(match[side], count) for side in ('left', 'right'))
        if len(left) != 1 or len(right) != 1 or not (left[0] and right[0]):
            raise ValueError('invalid_subtraction_row')
        directions.add((left[0], right[0]))
        return ' '

    rest = _ROW_SUBTRACTION.sub(bind, query)
    if len(directions) > 1:
        raise ValueError('multiple_subtraction_directions')
    return rest, next(iter(directions), None)


def has_prediction_row(query):
    return _PREDICTION_ROW.search(query) is not None


def prediction_operation_text(query):
    """Row exclusions limit the inputs, independently of prohibitions on tools."""
    try:
        matches = _row_selections(query)
    except ValueError:
        return None
    for match in reversed(matches):
        query = query[:match.start()] + match['rows'] + query[match.end():]
    return query


def references_previous_rows(query):
    """A reference to an older table cannot inherit the current literal list."""
    return bool(re.search(r'上一批|上次|上表(?!现)|前面那|之前的|\bprevious\b', query, re.I))


def prediction_list_indices(query, smiles):
    """Resolve an ordinal subject following a complete list of validated structures."""
    matches = _row_selections(query)
    if not matches:
        return range(len(smiles))
    separator = r'\s*(?:[、,，;；]|和|与|及|\band\b|\n)\s*'
    listing = separator.join(map(re.escape, smiles))
    selection = matches[0]
    lead = query[:selection.start()]
    # A different list, a separate operation, or an unidentified comparison
    # operand cannot inherit the numbering of the literal list in this turn.
    if (len(matches) != 1 or not re.search(listing + r'[\s,，;；:：。]*(?:(?:中|里|的|请|仅|只|帮我|看|预测|分析|评估|对比|比较|对|从|'
                      r'can|will|does|would|only|please|predict|compare|for)\s*)*$', lead, re.I)
            or references_previous_rows(query)
            or not (selection['exclude'] or selection['skip']) and re.search(
                r'(?:其[他它余]|另[一外])(?:的|个|种|分子|候选)|\b(?:other|remaining)\b', query, re.I)):
        raise ValueError('prediction_row_clarification_required')
    positions = _selected_positions(selection, len(smiles))
    if 0 in positions:
        raise ValueError('prediction_row_clarification_required')
    return [n - 1 for n in positions]


def bind_descriptor_ordinals(query, row_smiles, count):
    """Substitute only the numbered structures resolved from the displayed table."""
    return _ROW_SELECTION.sub(lambda m: ' ' + '、'.join(
        row_smiles[str(n)] for n in _selected_positions(m, count)) + ' ', query)


def displayed_row_position(query, current=None, *, count=None):
    """Return a one-based position, including out-of-range requests, or None for another intent."""
    reply = query.strip()
    if count is not None and re.fullmatch(ORDINAL, reply):
        return ordinal_number(reply)
    match = _ROW.fullmatch(reply)
    if not match:
        return None
    if match['number']:
        position = ordinal_number(match['number'])
        if match['backwards']:
            return count + 1 - position if count is not None and 1 <= position <= count else 0
        return position
    if match['other']:
        return 3 - current if count == 2 and current in (1, 2) else 0
    if match['current']:
        return current
    if match['relative'] == '最后一':
        return count
    if current is None:
        return 0
    return current + (1 if match['relative'] == '下一' else -1)
