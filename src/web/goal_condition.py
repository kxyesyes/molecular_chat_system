"""Bind a model-proposed descriptor condition to this goal and verified tool facts."""
import json
import re
from dataclasses import dataclass

from src.agent.contracts.decision import FinishDecision, ToolDecision, decode_protocol_json
from src.agent.planning.request_parsing import positive_intent_text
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
    '>=': r'>=|≥|至少|达到|不低于|不小于|大于等于|大于或等于|at least',
    '<=': r'<=|≤|至多|不超过|不高于|不大于|小于等于|小于或等于|at most',
    '>': r'>|大于|高于|超过|greater than|more than|above|over',
    '<': r'<|小于|低于|less than|below|under',
}
_COMPARISON = re.compile('(?:' + '|'.join(f'(?P<op{i}>{expr})'
                         for i, expr in enumerate(_COMPARATORS.values())) + r')\s*(?:为\s*)?', re.I)
_NUMBER = re.compile(r'(?<![\w.])[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?!\d|\.\d)', re.ASCII)
_UNIT = re.compile(r'\s*([A-Za-zÅμµ]+(?:/[A-Za-z]+|[²2])?)')
_LITERAL_BEFORE = re.compile(rf'(?P<number>{_NUMBER.pattern})(?:{_UNIT.pattern})?\s*$', re.ASCII)
_REVERSE_OPERATOR = {'>': '<', '<': '>', '>=': '<=', '<=': '>='}
_ALLOWED_UNITS = {'Da': {'da', 'g/mol'}, 'Å²': {'å²', 'a2'}, 'count': set(), 'dimensionless': set()}
EXISTING_ONLY = re.compile(r'(?:只|仅)(?:根据|用|使用|看)(?:已有|现有|刚才|上轮)|'
                           r'不要重算|不要重新计算|\b(?:only (?:use|using) (?:existing|previous)|without recalculating)\b', re.I)
_RULE = re.compile(r'Lipinski|五规则|类药|drug.likeness|rule of five', re.I)
_PREVIEW = re.compile(r'(?:会|能|要)?选(?:中|出)?(?:哪些|哪几个|谁)|只(?:想|需)?(?:知道|列出|看).*?(?:候选|符合)|'
                      r'which .*?(?:would|qualif)|(?:不要|别|不用|无需)(?:做|执行|运行|检查|再查)', re.I)


def needs_direction_read(query):
    return bool(_NUMBER.search(query) and not _COMPARISON.search(query))


async def read_direction(provider, query, timeout, input_limit):
    """Interpret unfamiliar wording without showing the planner's guess or the old direction."""
    instruction = (
        'Interpret only the comparison direction of a single descriptor against a single numeric cutoff '
        'in this user message. Return a MedChat version 1 decision, action "tool", tool_name "read_direction", '
        'arguments {"operator":"<","quote":"verbatim comparison including its number"}, and a short purpose. '
        'Choose operator from <, <=, >, >=, inherit. '
        'For a stated comparison quote its relation and numeric cutoff together, and express descriptor '
        'relative to cutoff. Use inherit only when the user requests keeping the direction or changing '
        'only the cutoff; quote that instruction. If unclear, multiple conditions, a range, an expression, '
        'or no comparison, use action "clarify". This decision only interprets the wording.')
    response = await provider.request([{'role': 'user', 'content': json.dumps({'query': query}, ensure_ascii=False)}],
        timeout, system_message={'role': 'system', 'content': instruction}, temperature=0, max_tokens=250,
        input_budget={'max_chars': input_limit, 'history_max_chars': 0, 'history': []})
    decision = response.decision
    if response.success and isinstance(decision, ToolDecision) and decision.tool_name == 'read_direction':
        return decision.arguments
    if response.success and isinstance(decision, FinishDecision) and decision.response_kind == 'chat' and not decision.evidence_ids:
        try:
            return decode_protocol_json(decision.text, max_bytes=2048, max_depth=2)
        except ValueError:
            pass
    return None


def preview_requested(query):
    return bool(_PREVIEW.search(query))


async def review_filter_action(model, mode, query, previous, **limits):
    """Classify the whole turn. The model cannot supply a tool, rows or an edited predicate."""
    from .result_readback import _read_decision
    payload = {'filter_message': query, 'current_filter': vars(previous) if previous else None}
    instruction = (
        'Interpret the entire message about a molecular descriptor filter. Return action tool, '
        'tool_name filter_intent, arguments {"intent":"..."} with no other fields. '
        'defer: preview matching rows now and postpone the associated rules check for later. '
        'preview: only show matches now, retaining any existing pending action. confirm: explicitly perform the outstanding '
        'check on the unchanged selection now. Only use confirm for an unqualified affirmative instruction, '
        'never for a question, example, negation, new subject or changed condition. cancel: discard the '
        'pending check. other: a new batch, an ordinary calculation, an explanation, or another task. '
        'If scope or permission is unclear use clarify. A numeric filter with instructions to wait is a '
        'preview or defer even if it names the eventual tool. Do not execute anything.')
    reply = await _read_decision(model, mode, instruction, payload, review_tool='filter_intent', **limits)
    if isinstance(reply, dict) and set(reply) == {'intent'} and reply['intent'] in (
            'preview', 'defer', 'confirm', 'cancel', 'other', 'clarify'):
        return reply['intent']
    return None


def threshold_request(query, previous=None, *, filter_reply=None):
    """Route numeric conditional work to Pi before the flat scientific plan dispatches."""
    if not _NUMBER.search(query):
        return False
    if previous and filter_reply in ('preview', 'defer', 'confirm'):
        # Even an unfamiliar edit must bind its literal before reusing the selection.
        return True
    conditional = re.search(r'如果|若|达到|才|就查|只对|仅对|满足|符合|的(?:分子|候选)?\s*(?:做|查|检查|评估)|'
                            r'\b(?:if|only|when|provided)\b', query, re.I)
    if not conditional and _RULE.search(query) and any(
            _NUMBER.match(query, match.end()) or _LITERAL_BEFORE.search(query[:match.start()])
            for match in _COMPARISON.finditer(query)):
        # A bound on a real candidate must be interpreted before a flat plan
        # could dispatch the rule. Pi proposes the dependency; bind() verifies it.
        from .default_tool_selection import selection_subjects
        if previous or selection_subjects(query):
            return True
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
    pending_action: str | None = None

    @classmethod
    def bind(cls, proposal, query, subjects, previous=None, *, infer_dimension=False, property_only=False,
             direction=None, preview_intent=None):
        fields = {'metric', 'operator', 'threshold', 'unit', 'action'}
        if not isinstance(proposal, dict) or proposal.keys() - {'smiles'} != fields:
            raise ValueError('请明确用于筛选候选的性质、阈值和后续操作。')
        echo = proposal.get('smiles', list(subjects))
        if isinstance(echo, str):
            echo = [echo]
        if not subjects or echo != list(subjects):
            raise ValueError('计划中的候选与当前清单或展示顺序不一致。')
        metric, op, limit = (proposal[k] for k in ('metric', 'operator', 'threshold'))
        mentioned = {k for k, (pattern, _) in _METRICS.items() if re.search(pattern, query, re.I)}
        operators = list(_COMPARISON.finditer(query))
        if len(operators) > 1:
            raise ValueError('本轮有多个比较条件，请说明要按哪个条件筛选。')
        if operators:
            comparison, = operators
            operator = tuple(_COMPARATORS)[comparison.lastindex - 1]
            prefix = query[:comparison.start()].rstrip()
            negation = re.search(r'(?:没有|并非|不是|并不|不|\bnot|\bno)$', prefix, re.I)
            if negation:
                operator = {'>': '<=', '>=': '<', '<': '>=', '<=': '>'}[operator]
                prefix = prefix[:negation.start()].rstrip()
            # When the user names several descriptors, the one immediately
            # qualifying the comparator identifies the actual filter.
            direct = {k for k, (pattern, _) in _METRICS.items() if re.search(f'(?:{pattern})$', prefix, re.I)}
            number = _NUMBER.match(query, comparison.end())
            if number is None:
                # Bind the quantity on either side; a reversed presentation
                # changes the operator on the descriptor, never the threshold.
                literal = _LITERAL_BEFORE.search(prefix)
                right = query[comparison.end():]
                direct = {k for k, (pattern, _) in _METRICS.items()
                          if re.match(rf'(?:{pattern})(?=$|[\s，,。；;！？!?])'
                                      r'(?!\s*[+*/×÷–—~～-])', right, re.I)}
                if not literal or len(direct) != 1 or re.search(r'[+*/–—~～至到-]\s*$', prefix[:literal.start()]):
                    raise ValueError('请给出带有明确比较对象的单个阈值。')
                number = _NUMBER.match(query, literal.start('number'))
                operator = _REVERSE_OPERATOR[operator]
            mentioned = direct or mentioned
        else:
            numbers = list(_NUMBER.finditer(query))
            number = numbers[0] if len(numbers) == 1 else None
            operator = None
            if isinstance(direction, dict) and set(direction) == {'operator', 'quote'}:
                quote = direction['quote']
                if isinstance(quote, str) and quote.strip() and quote in query:
                    if direction['operator'] == 'inherit' and previous and previous.smiles == tuple(subjects):
                        operator = previous.operator
                    elif number and (quoted_number := _NUMBER.search(quote)) and quoted_number[0] == number[0]:
                        quoted_unit = _UNIT.match(quote, quoted_number.end())
                        end = quoted_unit.end() if quoted_unit else quoted_number.end()
                        if (quote[:quoted_number.start()] + quote[end:]).strip():
                            operator = direction['operator']
            if operator not in ('<', '<=', '>', '>=') or operator != op:
                raise ValueError('请确认本轮筛选方向，是小于、不超过、大于还是至少达到门槛。')
        unit = _UNIT.match(query, number.end()) if number else None
        if infer_dimension and not mentioned and unit:
            # An explicit mass or area unit identifies exactly one supported dimension.
            # Counts and dimensionless scores still require a named descriptor.
            mentioned = {key for key, (_, expected) in _METRICS.items()
                         if unit[1].lower() in _ALLOWED_UNITS[expected]}
        if (type(metric) is not str or metric not in _METRICS or proposal['unit'] != _METRICS[metric][1]
                or (mentioned or {previous.metric if previous else None}) != {metric}
                or op != operator or op not in _COMPARATORS
                or not number or not finite_number(limit) or float(number[0]) != limit):
            raise ValueError('所提条件与本轮的性质、比较符、数值或候选清单不一致。')
        if unit and unit[1].lower() not in _ALLOWED_UNITS[proposal['unit']] | {'then', 'only', 'check', 'for', 'and'}:
            raise ValueError('请确认阈值所用单位。')
        if re.match(r'\s*(?:[+\-*/–—~～]|到\s*\d|至\s*\d)', query[unit.end() if unit else number.end():]):
            raise ValueError('请给出单个明确的阈值。')
        named_rule = bool(_RULE.search(query))
        prohibited = named_rule and not _RULE.search(positive_intent_text(query))
        preview = preview_intent in ('preview', 'defer') or prohibited or preview_requested(query)
        action = proposal['action']
        if preview and (property_only or preview_intent) and action == 'drug_likeness_assessment':
            # The proposed step measures the filter; the user's preview bounds any later rule check.
            action = 'select'
        if (action not in ('select', 'drug_likeness_assessment') or preview and action != 'select'
                or action == 'select' and not preview and named_rule
                or action == 'drug_likeness_assessment' and not (named_rule or previous and previous.action == action)):
            raise ValueError('请确认是只查看符合条件的候选，还是实际检查类药规则。')
        pending = None
        prior_check = previous and (previous.pending_action or previous.action == 'drug_likeness_assessment')
        if preview and (not prohibited or preview_intent == 'defer') and (named_rule or prior_check):
            pending = 'drug_likeness_assessment'
        return cls(metric, op, limit, proposal['unit'], action, tuple(subjects), pending)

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
