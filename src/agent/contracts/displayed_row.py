"""Interpret a complete row selection against an already displayed table."""
import re


ORDINAL = r'(?:[0-9]+|[一二三四五六七八九十百]+)'
_DIGITS = {digit: value for value, digit in enumerate('一二三四五六七八九', 1)}
_ROW_UNIT = r'(?:行|个(?:分子|候选)?)'
_DESCRIPTOR_ROWS = re.compile(rf'第\s*({ORDINAL}(?:\s*[、,，和与及]\s*{ORDINAL})*)\s*(?:个|项|行)')
_EN_ORDINALS = ('first', 'second', 'third', 'fourth', 'fifth', 'sixth', 'seventh', 'eighth', 'ninth', 'tenth')
_EN_ORDINAL = '|'.join(_EN_ORDINALS)
_PREDICTION_ROW = re.compile(
    rf'第\s*(?P<zh>{ORDINAL}(?:\s*[、,，和与及到至-]\s*{ORDINAL})*)\s*(?:个|项|行|种)(?:分子|候选)?'
    rf'|\b(?:the\s+(?P<en>{_EN_ORDINAL})\b(?:\s+(?:one|molecule|row|candidate))?'
    rf'|(?P<noun>{_EN_ORDINAL})\s+(?:one|molecule|row|candidate)\b|row\s+(?P<index>\d+)\b)', re.I)
_ROW = re.compile(
    rf'(?:(?:不好意思|抱歉|说错了)[，,]\s*)?'
    rf'(?:不是\s*第\s*{ORDINAL}\s*{_ROW_UNIT}\s*[，,]\s*(?:而)?是\s*)?'
    rf'(?:其实)?(?:那|请|帮我)?'
    rf'(?:我指的是|我想看的是|改看|换成|看一下|看看|看)?\s*'
    rf'(?:(?:第\s*(?P<number>{ORDINAL})\s*|(?P<relative>最后一|上一|下一))'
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


def descriptor_positions(query):
    return [ordinal_number(n) for group in _DESCRIPTOR_ROWS.findall(query) for n in re.findall(ORDINAL, group)]


def has_prediction_row(query):
    return _PREDICTION_ROW.search(query) is not None


def prediction_list_indices(query, smiles):
    """Resolve an ordinal subject following a complete list of validated structures."""
    matches = list(_PREDICTION_ROW.finditer(query))
    if len(smiles) < 2 or not matches:
        return range(len(smiles))
    separator = r'\s*(?:[、,，;；]|和|与|及|\band\b|\n)\s*'
    listing = separator.join(map(re.escape, smiles))
    lead = query[:matches[0].start()]
    # A different list, a separate operation, or an unidentified comparison
    # operand cannot inherit the numbering of the literal list in this turn.
    if (not re.search(listing + r'[\s,，;；:：。]*(?:(?:中|里|的|请|仅|只|帮我|看|预测|分析|评估|对比|比较|对|从|'
                      r'can|will|does|would|only|please|predict|compare|for)\s*)*$', lead, re.I)
            or re.search(r'上一批|上次|上表(?!现)|前面那|之前的|(?:其[他余]|另[一外])(?:的|个|种|分子|候选)|'
                         r'\b(?:previous|other|remaining)\b', query, re.I)):
        raise ValueError('prediction_row_clarification_required')
    indexes = []
    previous_end = matches[0].start()
    for match in matches:
        between = query[previous_end:match.start()].strip().lower()
        if between and not re.fullmatch(r'[、,，和与及到至-]|and|to', between, re.I):
            raise ValueError('prediction_row_clarification_required')
        if group := match['zh']:
            numbers = [ordinal_number(n) for n in re.findall(ORDINAL, group)]
        elif match['index']:
            numbers = [ordinal_number(match['index'])]
        else:
            numbers = [_EN_ORDINALS.index((match['en'] or match['noun']).lower()) + 1]
        if any(not 1 <= n <= len(smiles) for n in numbers):
            raise ValueError('prediction_row_clarification_required')
        if between in ('到', '至', '-', 'to'):
            numbers.insert(0, indexes.pop() + 1)
        if between in ('到', '至', '-', 'to') or group and re.search('[到至-]', group):
            if len(numbers) != 2 or numbers[0] > numbers[1]:
                raise ValueError('prediction_row_clarification_required')
            numbers = range(numbers[0], numbers[1] + 1)
        indexes.extend(n - 1 for n in numbers)
        previous_end = match.end()
    return indexes


def bind_descriptor_ordinals(query, row_smiles):
    """Substitute only the numbered structures resolved from the displayed table."""
    return _DESCRIPTOR_ROWS.sub(lambda m: ' ' + '、'.join(
        row_smiles[str(ordinal_number(n))] for n in re.findall(ORDINAL, m[1])) + ' ', query)


def displayed_row_position(query, current=None, *, count=None):
    """Return a one-based position, including out-of-range requests, or None for another intent."""
    reply = query.strip()
    if count is not None and re.fullmatch(ORDINAL, reply):
        return ordinal_number(reply)
    match = _ROW.fullmatch(reply)
    if not match:
        return None
    if match['number']:
        return ordinal_number(match['number'])
    if match['other']:
        return 3 - current if count == 2 and current in (1, 2) else 0
    if match['current']:
        return current
    if match['relative'] == '最后一':
        return count
    if current is None:
        return 0
    return current + (1 if match['relative'] == '下一' else -1)
