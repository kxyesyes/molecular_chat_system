"""Bind a model-proposed descriptor condition to this goal and verified tool facts."""
import re
from dataclasses import dataclass

from src.agent.property_constraints import check_reported_property_bounds, finite_number


_METRICS = {
    'molecular_weight': (r'分子量|摩尔质量|molecular weight|\bMW\b', 'Da'),
    'logp': (r'log\s*p|亲脂性|亲油性', 'dimensionless'),
    'tpsa': (r'TPSA|极性表面积', 'Å²'),
    'qed': (r'QED', 'dimensionless'),
    'hba': (r'HBA|氢键受体', 'count'),
    'hbd': (r'HBD|氢键供体', 'count'),
}
_COMPARATORS = {
    '>=': r'>=|≥|至少|不低于|大于等于|大于或等于|at least',
    '<=': r'<=|≤|至多|不超过|小于等于|小于或等于|at most',
    '>': r'>|大于|高于|超过|greater than|above|over',
    '<': r'<|小于|低于|less than|below|under',
}
_COMPARISON = re.compile('|'.join(f'(?P<op{i}>{expr})' for i, expr in enumerate(_COMPARATORS.values())), re.I)
_NUMBER = re.compile(r'(?<![\w.])[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?![\d.])', re.ASCII)
_UNIT = re.compile(r'\s*([A-Za-zÅμµ]+(?:/[A-Za-z]+|[²2])?)')
_ALLOWED_UNITS = {'Da': {'da', 'g/mol'}, 'Å²': {'å²', 'a2'}, 'count': set(), 'dimensionless': set()}
EXISTING_ONLY = re.compile(r'(?:只|仅)(?:根据|用|使用|看)(?:已有|现有|刚才|上轮)|'
                           r'不要重算|不要重新计算|\b(?:only (?:use|using) (?:existing|previous)|without recalculating)\b', re.I)
_RULE = re.compile(r'Lipinski|五规则|类药|drug.likeness|rule of five', re.I)
_PREVIEW = re.compile(r'(?:会|能|要)?选(?:中|出)?(?:哪些|哪几个|谁)|只(?:想|需)?(?:知道|列出|看).*?(?:候选|符合)|'
                      r'which .*?(?:would|qualif)|(?:不要|别|不用|无需)(?:做|执行|运行|检查|再查)', re.I)


def threshold_request(query, previous=None):
    """Route numeric conditional work to Pi before the flat scientific plan dispatches."""
    if not _NUMBER.search(query):
        return False
    conditional = re.search(r'如果|若|达到|才|就查|只对|仅对|满足|符合|\b(?:if|only|when|provided)\b', query, re.I)
    return bool((_RULE.search(query) and conditional) or
                (previous and (conditional or _PREVIEW.search(query) or
                               re.search(r'阈值|门槛|改成|改为|threshold', query, re.I))))


@dataclass(frozen=True)
class GoalCondition:
    metric: str
    operator: str
    threshold: float
    unit: str
    action: str
    smiles: tuple

    @classmethod
    def bind(cls, proposal, query, subjects, previous=None):
        if not isinstance(proposal, dict) or set(proposal) != {'metric', 'operator', 'threshold', 'unit', 'action', 'smiles'}:
            raise ValueError('请明确用于筛选候选的性质、阈值和后续操作。')
        metric, op, limit = (proposal[k] for k in ('metric', 'operator', 'threshold'))
        mentioned = {k for k, (pattern, _) in _METRICS.items() if re.search(pattern, query, re.I)}
        operators = {tuple(_COMPARATORS)[m.lastindex - 1] for m in _COMPARISON.finditer(query)}
        numbers = [m for m in _NUMBER.finditer(query) if finite_number(limit) and float(m[0]) == limit]
        if (type(metric) is not str or metric not in _METRICS or proposal['unit'] != _METRICS[metric][1]
                or metric not in (mentioned or {previous.metric if previous else None})
                or type(op) is not str or op not in _COMPARATORS
                or {op} != (operators or {previous.operator if previous else None})
                or not numbers
                or not subjects or proposal['smiles'] != list(subjects)):
            raise ValueError('所提条件与本轮的性质、比较符、数值或候选清单不一致。')
        for number in numbers:
            unit = _UNIT.match(query, number.end())
            if unit and unit[1].lower() not in _ALLOWED_UNITS[proposal['unit']] | {'then', 'only', 'check', 'for', 'and'}:
                raise ValueError('请确认阈值所用单位。')
        preview = bool(_PREVIEW.search(query))
        action = proposal['action']
        if (action not in ('select', 'drug_likeness_assessment') or preview and action != 'select'
                or action == 'select' and not preview and _RULE.search(query)
                or action == 'drug_likeness_assessment' and not (_RULE.search(query) or previous and previous.action == action)):
            raise ValueError('请确认是只查看符合条件的候选，还是实际检查类药规则。')
        return cls(metric, op, limit, proposal['unit'], action, tuple(subjects))

    def selected(self, rows):
        """None means insufficient evidence; an empty list is a verified empty selection."""
        if [row.get('smiles') for row in rows] != list(self.smiles):
            return None
        bound = dict(metric=self.metric, operator=self.operator, threshold=self.threshold, unit=self.unit)
        selected = []
        for row in rows:
            check, = check_reported_property_bounds([bound], {'properties': row, 'raw_properties': row.get('raw_properties')})
            if check['satisfied'] is None:
                return None
            if check['satisfied']:
                selected.append(row['smiles'])
        return selected
