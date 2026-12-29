"""Display choices shared by planning and readback, never tool arguments."""
from decimal import Decimal
import operator
import re
from typing import NamedTuple


# Keep display context together when carrying an accepted batch across turns.
ACTIVITY_VIEW_FIELDS = (
    'activity_display_order', 'activity_ranking', 'activity_filter', 'activity_position', 'activity_conversion', 'activity_brief',
)


class ActivityRanking(NamedTuple):
    field: str
    label: str
    descending: bool

    @property
    def criterion(self):
        metric = self.field.removeprefix('predicted_')
        return f"consistent_valid_{metric}_{'descending' if self.descending else 'ascending'}"


ACTIVITY_RANKINGS = {
    f'{metric}_{direction}': ActivityRanking(field, label, direction == 'desc')
    for metric, field, label in (
        ('pic50', 'predicted_pIC50', '预测 pIC50 '),
        ('probability', 'activity_probability', '活性概率'),
    )
    for direction in ('asc', 'desc')
}

ACTIVITY_ORDER_GUIDE = (
    'For ranking consistent predictions set order to pic50_desc (strongest first), '
    'pic50_asc (weakest first), probability_desc (highest classification probability first) '
    'or probability_asc (lowest probability first). Do not interchange activity probability '
    'and predicted pIC50 or use another metric as a substitute. ')


ACTIVITY_FILTER_GUIDE = (
    'An optional display filter is allowed only AFTER evaluating the entire batch with unchanged '
    'model settings. To show only rows meeting one cutoff, include "filter" with exactly '
    '{"field":"probability" or "pic50","op":">" or ">=" or "<" or "<=","literal":"..."}. '
    'The field is the activity probability or predicted pIC50. Copy the exact numeric substring '
    'including a percent sign if present. Express the relation with the field on the left. '
    'Do not choose rows, change classification, change a model threshold or condition a tool call. '
    'Omit filter for an unfiltered table. Return {} for ambiguity or unsupported conditions. ')


_SCALAR = re.compile(r'(?<![A-Za-z0-9_.])[-+]?(?:\d+(?:\.\d+)?|\.\d+)(?:[ \t]*[%％])?(?!\d|\.\d)')
_OPERATORS = {'>': operator.gt, '>=': operator.ge, '<': operator.lt, '<=': operator.le}
_SYMBOL = re.compile(r'[<>]=?|[≥≤=]')
_REVERSED = {'>': '<', '>=': '<=', '<': '>', '<=': '>='}


def activity_literals(query, structures=()):
    """Numeric operands outside molecular fields and identifiers such as pIC50 and PDE5A."""
    for smi in sorted(set(structures), key=len, reverse=True):
        query = re.sub(r'(?<![A-Za-z0-9_])' + re.escape(smi) + r'(?![A-Za-z0-9_])', ' ', query)
    return list(_SCALAR.finditer(query))


class ActivityFilter(NamedTuple):
    metric: str
    op: str
    literal: str
    limit: Decimal

    @classmethod
    def bind(cls, spec, numbers):
        if (type(spec) is not dict or set(spec) != {'field', 'op', 'literal'} or not numbers or len(numbers) != 1
                or spec['field'] not in ('probability', 'pic50') or spec['op'] not in tuple(_OPERATORS)):
            return None
        number, = numbers
        literal = number[0]
        if spec['literal'] != literal or len(literal) > 24:
            return None
        tail = number.string[number.end():]
        if re.match(r'[A-Za-zµμ%％]|\s*(?:[µμmunp]?M(?:\b|(?=[\u4e00-\u9fff]))|[µμmunp]?mol/L|[\u4e00-\u9fff]?摩尔|[/×*^~～])', tail):
            return None
        percent = literal.endswith(('%', '％'))
        if percent and spec['field'] != 'probability':
            return None
        limit = Decimal(literal[:-1].strip()) / 100 if percent else Decimal(literal)
        if spec['field'] == 'probability' and not 0 <= limit <= 1:
            return None
        symbols = list(_SYMBOL.finditer(number.string))
        if symbols:
            symbol = symbols[0]
            op = {'≥': '>=', '≤': '<='}.get(symbol[0], symbol[0])
            if len(symbols) != 1 or op not in _OPERATORS:
                return None
            if symbol.start() >= number.end():
                op = _REVERSED[op]
            if op != spec['op']:
                return None
        return cls(spec['field'], spec['op'], literal, limit)

    def matches(self, row):
        field = 'predicted_pIC50' if self.metric == 'pic50' else 'activity_probability'
        return _OPERATORS[self.op](Decimal(str(row[field])), self.limit)

    def description(self):
        field = '预测 pIC50' if self.metric == 'pic50' else '活性概率'
        return f'{field} {self.op} {self.literal}'


# Display objects are existing report material, not permission to calculate a
# new endpoint. Match complete clauses; never discard these words globally.
_DISPLAY_ITEM_ZH = (
    r'(?:(?:所有|全部)\s*)?(?:原始(?:预测)?(?:结果|数据)|原始预测|'
    r'一致性(?:检查(?:结果)?)?|排除原因|预测分歧|单位|预测局限(?:性)?)'
)
_DISPLAY_ITEM_EN = (
    r'(?:(?:all|the)\s+)?(?:(?:raw|original)\s+(?:predictions?|results?|data)|'
    r'consistency(?:\s+checks?(?:\s+results)?)?|exclusion\s+reasons|prediction\s+disagreements)'
)
_PRESENTATION_CLAUSE = re.compile(
    r'(?:按可用结果给出比较|如果预测存在分歧请明确指出|(?:只|仅)比较这一项|'
    r'(?:并且?|请)?\s*(?:只|仅)输出工具结果|'
    r'(?:请\s*)?(?:只|仅)列出这(?:些|[一二三四五六七八九十两\d]+(?:个|项))指标|'
    r'按(?:可用且通过检查的证据|活性证据|预测\s*pIC50\s*降序)排序|'
    rf'(?:请\s*)?(?:保留|展示|显示|列出|提供)\s*{_DISPLAY_ITEM_ZH}'
    rf'(?:\s*(?:以及|和|与|及|、)\s*{_DISPLAY_ITEM_ZH})*|'
    rf'(?:please\s+)?(?:preserve|keep|show|display|include)\s+{_DISPLAY_ITEM_EN}'
    rf'(?:\s+and\s+{_DISPLAY_ITEM_EN})*)', re.I,
)


def without_comparison_presentation(text):
    """Return a parsing view, never a replacement for the original request."""
    # A dot within a disconnected SMILES is not a prose separator. Ambiguous
    # unspaced ASCII prose remains intact and fails closed.
    parts = re.split(r'([，,；;。!?！？\n]|\.(?=\s|$))', text)
    for index in range(0, len(parts), 2):
        if _PRESENTATION_CLAUSE.fullmatch(parts[index].strip()):
            parts[index] = ''
            # Retain the preceding separator, so unknown neighbours cannot
            # merge. Drop this clause's terminator to preserve an English
            # for-object sentence ending in one dot, not an invented '..'.
            if index + 1 < len(parts):
                parts[index + 1] = ''
    return ''.join(parts)
