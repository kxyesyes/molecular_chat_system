"""Bind a model-proposed descriptor condition to this goal and verified tool facts."""
import re
from dataclasses import dataclass

from src.agent.contracts.descriptor_request import DRUG_LIKENESS_REQUEST
from src.agent.planning.request_parsing import positive_intent_text, request_clauses
from src.agent.property_constraints import check_reported_property_bounds, finite_number, ph_value_offsets


_METRICS = {
    'molecular_weight': (r'分子量|摩尔质量|molecular weight|\bMW\b', 'Da'),
    'logp': (r'log\s*p|亲脂性|亲油性', 'dimensionless'),
    'tpsa': (r'TPSA|极性表面积', 'Å²'),
    'qed': (r'QED', 'dimensionless'),
    'hba': (r'HBA|氢键受体', 'count'),
    'hbd': (r'HBD|氢键供体', 'count'),
}
_COMPARISON = re.compile(r'(>=|<=|[≥≤<>])\s*')
_NUMBER = re.compile(r'(?<![\w.\[\]%)])[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?!\d|\.\d)', re.ASCII)
_UNIT = re.compile(r'\s*([A-Za-zÅμµ]+(?:/[A-Za-z]+|[²2])?)')
_LITERAL_BEFORE = re.compile(rf'(?P<number>{_NUMBER.pattern})(?:{_UNIT.pattern})?\s*$', re.ASCII)
_REVERSE_OPERATOR = {'>': '<', '<': '>', '>=': '<=', '<=': '>='}
_COMPLEMENT = {'>': '<=', '>=': '<', '<': '>=', '<=': '>'}
_MATCH_ROLES = ({'matches': 'keep'}, {'matches': 'exclude'})
_ALLOWED_UNITS = {'Da': {'da', 'g/mol'}, 'Å²': {'å²', 'a2'}, 'count': set(), 'dimensionless': set()}
_PHYSICAL_UNITS = set().union(*_ALLOWED_UNITS.values())
_DATA_USE = {
    'allow_new': 'New measurements are allowed. Reuse verified rows unless a fresh run is independently authorized.',
    'records_only': 'The user explicitly restricts the entire answer to existing data. Leave gaps unfilled.',
    'refresh': 'The user explicitly requests fresh measurements even for existing rows.',
    'stored_properties': 'Only with apply. The user forbids measuring properties but orders a new rule check now.',
}


def _cutoff_numbers(query):
    """Keep original spans, excluding structure IDs and requests containing only run counts."""
    from src.agent.pdb_origin import entry_references
    from .repeat_evaluation import run_count_offsets

    numbers = list(_NUMBER.finditer(query))
    if not numbers:
        return []
    entries = {m.start(2): m for m in entry_references(query)}
    values = []
    for number in numbers:
        entry = entries.get(number.start())
        if entry:
            # A complete exponent or compact unit can also form a four-character
            # token. Keep even unsupported mass units for the unit check below.
            suffix = query[number.end():entry.end()].lower()
            if entry[1] or suffix and suffix not in _PHYSICAL_UNITS and suffix != 'kda':
                continue
        values.append(number)
    # Leave mixed quantities visible so a count cannot silently disappear
    # from a conditional plan that only supports a single measurement.
    counts = run_count_offsets(query)
    return [] if all(number.start() in counts for number in values) else values


def filter_clauses(query, numbers=None):
    """Give both readers the same unlabelled source when numbers span multiple clauses."""
    if len(numbers if numbers is not None else _cutoff_numbers(query)) > 1:
        clauses = request_clauses(query)
        if sum(bool(_cutoff_numbers(part)) for part in clauses) > 1:
            return clauses
    return ()


def eligible_prior_cutoff(part):
    """Keep inputs, other skills and restrictions out of historical comparisons."""
    from src.agent.scientific_session.web_requirements import named_analysis_tools
    from .compound_descriptor_goal import input_free_clause
    from .default_tool_selection import independent_descriptor_work

    return (len(_cutoff_numbers(part)) == 1 and input_free_clause(part)
            and independent_descriptor_work(part)
            and not set(named_analysis_tools(part)) - {'property_calculator'})


def _active_filter_text(clauses, prior):
    """Only entire superseded numeric clauses can be set aside, never inputs or restrictions."""
    if (not isinstance(prior, list) or not 0 < len(prior) < len(clauses)
            or any(type(i) is not int or not 1 <= i <= len(clauses) for i in prior)
            or prior != sorted(set(prior)) or not all(eligible_prior_cutoff(clauses[i - 1]) for i in prior)):
        return None
    text = ''.join(part for i, part in enumerate(clauses, 1) if i not in prior)
    return text if len(_cutoff_numbers(text)) == 1 else None


def _named_metrics(query):
    return {k for k, (pattern, _) in _METRICS.items() if re.search(pattern, query, re.I)}


def _physical_unit(query, numbers):
    return any((unit := _UNIT.match(query, n.end())) and unit[1].lower() in _PHYSICAL_UNITS for n in numbers)


# A model cannot relabel a measurement symbol or a spelled-out physical unit as prose.
# Recognizing an incompatible unit here never adds it to the supported dimensions.
_MEASUREMENT_WORD = re.compile(
    r'(?:[fpnumcdhk]?(?:g|l|m|s|da|mol|cal|j|hz)|amu|ppm|ppb|'
    r'(?:femto|pico|nano|micro|milli|centi|deci|kilo)?'
    r'(?:grams?|lit(?:er|re)s?|met(?:er|re)s?|seconds?|daltons?|moles?|molar|joules?|calories?)|'
    r'angstroms?|percent)', re.I)


def _following_word(token):
    """A separated prose word can be quoted independently by the reviewer and planner."""
    if not token or token.start() == token.start(1):
        return None
    word = token[1]
    if (not word.isascii() or not word.isalpha() or word.lower() in _PHYSICAL_UNITS
            or _MEASUREMENT_WORD.fullmatch(word)):
        return None
    return word


def _unit_metrics(unit):
    return {key for key, (_, expected) in _METRICS.items() if unit.lower() in _ALLOWED_UNITS[expected]}


def _report_column(metric):
    return 'mw' if metric == 'molecular_weight' else metric


def _reviewed_field(query, field, direction, subjects, previous, rule_ref):
    """Bind Pi's choice to the actual predicate, independently of the planner and displayed columns."""
    from src.agent.contracts.property_ranking_request import supported_columns
    from .default_tool_selection import selection_subjects

    numbers = _cutoff_numbers(query)
    if len(numbers) != 1:
        raise ValueError('请给出单个明确的阈值。')
    number, = numbers
    if field is None:
        # Earlier reviews may only supply a literal operand or a physical unit.
        # Never borrow an unrelated column from a display request or another clause.
        offset = 0
        for clause in request_clauses(query):
            offset += len(clause)
            if number.start() < offset:
                if named := _named_metrics(clause):
                    return named
                break
        if _physical_unit(query, numbers):
            return _named_metrics(query) & _unit_metrics(_UNIT.match(query, number.end())[1])
        raise ValueError('请说明用于筛选的性质。')

    # Validate the descriptor separately from the reviewed follow-up rule.
    measure = query.replace(rule_ref, ' ', 1) if isinstance(rule_ref, str) and rule_ref else query
    if not supported_columns(measure, structures=subjects):
        raise ValueError('本轮包含无法核验的筛选指标。')
    quote = direction.get('quote') if isinstance(direction, dict) else None
    named = set()
    if isinstance(quote, str) and quote and quote in query:
        named = _named_metrics(quote) | _adjacent_metrics(query[:query.index(quote)])
    if field == 'previous':
        if not isinstance(previous, GoalCondition) or previous.smiles != tuple(subjects):
            raise ValueError('当前候选没有可沿用的筛选指标。')
        if (not isinstance(quote, str) or quote not in query or named
                or not query.index(quote) <= number.start() < number.end() <= query.index(quote) + len(quote)):
            raise ValueError('请指出本轮修改的阈值。')
        return {previous.metric}
    if (not isinstance(field, dict) or set(field) != {'metric', 'quote'}
            or not isinstance(field['metric'], str) or field['metric'] not in _METRICS):
        raise ValueError('请说明用于筛选的性质。')
    ref = field['quote']
    if (not isinstance(ref, str) or not ref.strip() or ref not in measure or not any(c.isalpha() for c in ref)
            or _NUMBER.search(ref) or DRUG_LIKENESS_REQUEST.search(ref) or selection_subjects(ref, for_read=True)
            or ref.strip().casefold() in _PHYSICAL_UNITS or len(request_clauses(ref)) != 1):
        raise ValueError('筛选指标必须对应本轮原文中的性质。')
    if _COMPARISON.search(query):
        named = _named_metrics(ref)
    elif not isinstance(quote, str) or ref not in quote:
        raise ValueError('请在筛选条件中明确对应的性质。')
    if named - {field['metric']}:
        raise ValueError('筛选条件中的指标与模型选择不一致。')
    return {field['metric']}


def needs_direction_read(query):
    return bool(_cutoff_numbers(query) and not _COMPARISON.search(query))


_DIRECTION = (
    'Find the values that SURVIVE the entire request. For a discarded group use its complement. '
    'Check below, equal to, and above the cutoff independently. Include equality exactly when a value '
    'at the cutoff survives. Choose <, <=, > or >= relative to the cutoff for the retained rows. '
    'Quote the complete comparison verbatim including the number and any exclusion. '
    'If multiple properties appear, include only the filtered property in that quote. '
    'Use inherit only for an unchanged direction when editing the cutoff alone. '
    'For an ambiguous relation, multiple conditions, a range or an expression, clarify.')


@dataclass(frozen=True)
class DeferredRuleCheck:
    """An explicit selection on a verified property table, without a numeric predicate."""
    smiles: tuple[str, ...]
    targets: tuple[str, ...]
    action: str = 'select'
    pending_action: str | None = 'drug_likeness_assessment'

    def selected(self, rows):
        if tuple(row.get('smiles') for row in rows) == self.smiles:
            return list(self.targets)
        return None


def _rule_inputs(query, rule_ref):
    """Bind the operands of Pi's quoted rule independently of the criterion's spelling."""
    from .default_tool_selection import selection_subjects

    def structures(text):
        slots = selection_subjects(text, strict=True)
        if any(not key.startswith('smiles:') for key in slots):
            raise ValueError
        return list(slots.values())

    rows = structures(query)
    if not rule_ref:
        return rows, []
    clauses = request_clauses(query)
    rule = [c for c in clauses if rule_ref in c]
    if len(rule) != 1:
        raise ValueError
    measured = structures(''.join(c for c in clauses if c not in rule))
    if not measured:
        return rows, []
    mentioned = structures(rule[0])
    if set(measured) != set(rows):
        raise ValueError
    return measured, mentioned


@dataclass(frozen=True)
class FilterReview:
    intent: str
    direction: dict | None = None
    display_fields: tuple[str, ...] = ()
    data_use: str | None = None
    pending: DeferredRuleCheck | None = None
    rule_ref: str | None = None
    field: dict | str | None = None
    additional_checks: tuple[tuple[str, tuple[str, ...]], ...] = ()
    prose_after_threshold: str | None = None
    prior_cutoffs: tuple[int, ...] = ()
    table_request: dict | None = None
    measurement_rows: tuple[str, ...] = ()

    def origin_measurements(self, query, catalog):
        """Freeze the new work only after the review of the complete original message."""
        from src.agent.contracts.descriptor_request import explicit_descriptor_metrics
        from src.agent.contracts.property_ranking_request import supported_columns
        from .default_tool_selection import MolecularScope

        if self.measurement_rows:
            rows, mentioned = list(self.measurement_rows), []
        else:
            rows, mentioned = _rule_inputs(query, self.rule_ref)
        if (not rows or not set(explicit_descriptor_metrics(query)) <= set(self.display_fields)
                or not supported_columns(query, structures=rows)):
            raise ValueError
        checks = {'property_calculator': rows} if self.display_fields else {}
        if self.intent == 'apply':
            checks['drug_likeness_assessment'] = mentioned or rows
        if not checks or not checks.keys() <= catalog.keys():
            raise ValueError
        return MolecularScope(query, checks, tuple(request_clauses(query)), metrics=self.display_fields)


def _additional_inputs(query):
    """Offer only literal operands. A topic or identifier never orders an operation."""
    from .default_tool_selection import literal_goal_subjects
    subjects = literal_goal_subjects(query)
    inputs = {}
    for tool, prefix in (('target_database_search', 'uniprot:'), ('admet_predictor', 'smiles:')):
        slots = {k: v for k, v in subjects.items() if k.startswith(prefix)}
        if slots:
            inputs[tool] = slots
    return inputs


def _bind_additional_checks(query, inputs, checks):
    from src.agent.scientific_session.web_requirements import validate_prediction_controls
    if not isinstance(checks, dict) or not checks or checks.keys() - inputs.keys():
        raise ValueError
    bound = []
    for tool, keys in checks.items():
        offered = inputs[tool]
        if not keys or not isinstance(keys, list) or keys != [k for k in offered if k in keys]:
            raise ValueError
        if tool == 'admet_predictor':
            # Only the single descriptor comparison will be bound independently
            # before dispatch. All other prediction settings must still pass.
            if len(_cutoff_numbers(query)) != 1:
                raise ValueError
            validate_prediction_controls(query, 'admet_assessment', reviewed_comparison=True)
        bound.append((tool, tuple(offered[key] for key in keys)))
    return tuple(bound)


def _revisable_check(previous):
    # A deferred subset without a condition grants nothing for a new selection.
    return (isinstance(previous, GoalCondition)
            and 'drug_likeness_assessment' in (previous.pending_action, previous.action))


def same_filter_subjects(query, previous, referenced=()):
    """A new list or a different order cannot inherit a prior selection."""
    from .default_tool_selection import selection_subjects
    explicit = selection_subjects(positive_intent_text(query), referenced_smiles=referenced)
    rows = tuple(v for k, v in explicit.items() if k.startswith('smiles:'))
    return not rows or rows == previous.smiles


def _reviewed_columns(query, reply, previous, numbers):
    """Only the filter column and columns supported by the original request may be shown."""
    from .scientific_obligations import requested_descriptor_metrics

    fields = set(requested_descriptor_metrics(query))
    column = None
    if 'field' in reply:
        field = reply['field']
        if field == 'previous' and isinstance(previous, GoalCondition):
            column = _report_column(previous.metric)
        elif (isinstance(field, dict) and isinstance(field.get('metric'), str)
                and field['metric'] in _METRICS):
            column = _report_column(field['metric'])
        else:
            return None
    elif len(numbers) == 1 and (unit := _UNIT.match(query, numbers[0].end())):
        physical = _unit_metrics(unit[1])
        if len(physical) == 1:
            column = _report_column(next(iter(physical)))
    if 'display_fields' not in reply:
        if len(fields) > 1 or column and fields - {column}:
            return None
        return (column,) if column else ()
    display = reply['display_fields']
    if (not isinstance(display, list) or not display or column and column not in display
            or any(not isinstance(key, str) or key not in fields and key != column for key in display)
            or len(set(display)) != len(display)):
        return None
    return tuple(display)


async def review_filter_action(model, mode, query, previous, allow_chat=False, allow_explanation=False,
                               table_checks=None, *, prior_read=None, permission=None, **limits):
    """Review intent and natural language direction without access to the planner's guess."""
    from .result_readback import CHAT_INSTRUCTION, CHAT_ROUTES, _read_decision
    if previous and not same_filter_subjects(query, previous):
        previous = None
    payload = {'filter_message': query, 'current_filter': vars(previous) if previous else None}
    instruction = (
        'Return one MedChat tool decision named filter_intent. Copy the arguments template of one '
        'allowed_intents entry. Fill its placeholders and omit optional fields unless requested. '
        'Read the ENTIRE filter_message. '
        'Screening by a cutoff selects rows in table order. Use other for ranking without a cutoff, '
        'a different quantity, or a separate non-filter task. Choose clarify if selection also requires '
        'a separate ranking or an unsupported operation. Never infer a new measurement from a topic alone. '
        'Separate selecting rows from checking rules. Making a shortlist now with a check postponed '
        'requires defer. Performing the rule check now on a subset requires apply. '
        'For execution_request copy the shortest imperative verb or verb phrase VERBATIM from '
        'filter_message as one continuous substring, preserving word order. A single verb is enough. '
        'It must order the rule check now. Never use a request to '
        'list or select, a condition, a number or a tool name alone. Eligibility questions, acknowledgements '
        'and previous messages grant no permission. Do not call scientific tools.')
    if prior_read:
        payload['original_message'] = prior_read.original_message
        instruction += (' Read the FULL original_message. In source_quote copy the question about the origin '
                        'of an earlier result verbatim. Honor restrictions on new work anywhere in the message. '
                        'Choose clarify if that question is absent or the work is unclear. Use filter_message '
                        'only to quote the new predicates and any execution request.')
    intents = {
        'preview': 'Only identify qualifying rows and keep any current pending check.',
        'defer': 'Identify matches now and leave the requested rules check for later.',
        'other': ('Another task, explanation, ordinary calculation or a different batch. This includes '
                  'a per-row report of whether each input meets bounds, with no selection or follow-up check.'),
        'clarify': 'The scope or permission is unclear.',
    }
    numbers = _cutoff_numbers(query)
    numeric = bool(numbers)
    clauses = filter_clauses(query, numbers)
    independent = bool(prior_read and not numeric)
    instruction += (' Check for any pause, including restrictions outside the comparison. For a global '
                    'pause or unclear scope choose clarify. A limited check never permits another tool. '
                    'Use records_only when existing results may be read but not recomputed.')
    word = _following_word(_UNIT.match(query, numbers[0].end())) if len(numbers) == 1 else None
    if clauses:
        payload['filter_clauses'] = clauses
        instruction += (
            ' For a filter with ONE current cutoff, use prior_cutoffs to identify complete clauses '
            'describing only obsolete thresholds or past examples. Give their one-based integer IDs '
            'in source order. Never set aside a current condition, input, limitation, task or run count. '
            'If more than one condition applies or their roles are unclear, clarify. Use only the current '
            'comparison for direction, field and permission. If ordinary English prose immediately follows '
            'its number without a unit, include that exact first word as prose_after_threshold. '
            'Omit this key otherwise. Never discard a unit.')
    elif word:
        payload['word_after_threshold'] = word
        instruction += (
            ' Decide whether word_after_threshold starts ordinary prose following a number without a written '
            'unit. Only in that case copy the exact word into prose_after_threshold. For an unknown unit, '
            'an expression or an unclear boundary choose clarify.')
    inputs = _additional_inputs(query) if numeric else {}
    if inputs:
        payload['additional_inputs'] = inputs
        instruction += (' For preview, defer or apply only, if the user ALSO orders an independent lookup '
                        'or ADMET prediction NOW, add "additional_checks": {"tool from additional_inputs": '
                        '["slot key", ...]} in input order. Omit for context, examples or an earlier task. '
                        'Do not infer additional work from identifiers or topic names. If a separate operation '
                        'depends on the selection or is not supported here, clarify instead.')
    if numeric:
        from typing import get_args
        from src.agent.contracts.descriptor_request import Metric
        payload['available_metrics'] = {key: unit for key, (_, unit) in _METRICS.items()}
        payload['available_fields'] = list(get_args(Metric))
        instruction += (
            ' Identify the filter operand by meaning, independently of background and display columns. '
            'For field use {"metric":"key from available_metrics","quote":"verbatim property in the comparison"}. '
            'Use the same format for named and informal properties. Include those words inside the '
            'comparison quote for a natural language cutoff. For an inequality quote the actual operand. '
            'Only omit field if the physical unit alone identifies the metric. Never infer it from a number, '
            'a property mentioned elsewhere or the name of a rule. Clarify unknown or ambiguous quantities. '
            'For display_fields give the filter metric and any other properties explicitly requested for '
            'display using available_fields, with mw for molecular_weight. Omit background columns.')
        if isinstance(previous, GoalCondition):
            instruction += (' Use the string "previous" for field only if the user keeps the same metric '
                            'of current_filter without naming it again.')
    if independent:
        from typing import get_args
        from src.agent.contracts.descriptor_request import Metric
        payload['available_fields'] = list(get_args(Metric))
        intents['measure'] = 'Calculate properties only, with no requested drug-likeness check.'
        intents['preview'] = 'Calculate properties now but do not run or retain a discussed rule check.'
        intents['defer'] = ('Postpone the requested rule check. For deferred_smiles copy only the '
                            'literal structures for that check, in measurement order. Clarify if ambiguous.')
        instruction += (
            ' For independent new work use measure for properties alone, apply for a requested rule '
            'check now, preview or defer for a postponed check. Include display_fields with every '
            'requested property ID from available_fields in order, including informal descriptions. '
            'Exclude fields mentioned only in the source question. Use [] only for a rule check alone. '
            'For an unresolved dependency, prohibition on calculation or another operation choose clarify.')
    prior_check = _revisable_check(previous)
    if numeric:
        intents['preview'] = 'Select with the current condition only. Do not keep a follow-up check.'
        if prior_check:
            intents['defer'] = ('Revise the selection and keep the earlier rule check for later. Use for a '
                                'cutoff edit within the same conditional task unless the check was dropped. '
                                'Choose preview for a new shortlist alone, or when the user drops the old check.')
    if numeric and allow_explanation:
        intents['explain'] = ('Explain the principle only. Even with concrete examples the user wants no '
                              'calculation, no interpretation of a prior record and no selection or rule check.')
    if numeric or prior_read:
        intents['apply'] = 'Perform the requested rules check now, respecting any selection condition.'
        instruction += (' A rule check means testing drug-likeness criteria, not just selecting by a property. '
                        'If rule_ref is offered, copy the exact name or description of the drug-likeness '
                        'test from the current message. Omit the execution verb and cutoff. Without a '
                        'requested test choose preview for a shortlist. A rule mentioned as background, an '
                        'example or a project label is not a request to check it now or later. '
                        'Only defer can create a new pending check. Never infer a check from a cutoff alone.')
    if previous:
        if previous.pending_action:
            intents['cancel'] = 'Discard the pending check.'
            from .repeat_evaluation import allows_single_run
            if not numeric and allows_single_run(query, 1):
                intents['confirm'] = 'Explicitly perform the outstanding check on the unchanged selection now.'
        if possible_table_cutoff(query):
            # An abstention must not silently answer a revised comparison with the old selection.
            del intents['other']
            intents['inspect'] = 'Explain the existing results without applying a new or reversed condition.'
    if table_checks:
        from .default_tool_selection import TABLE_CHECK_GUIDE, displayed_work_context
        checks, competing = table_checks
        payload.update(available_checks=checks, **displayed_work_context(query, competing=competing))
        intents['table_check'] = ('All numeric comparisons belong to the past. The user orders a new '
                                  'check on the current table with NO current cutoff.')
        instruction += (' Only for table_check, mark the obsolete comparison clauses in background_clauses. '
                        'Never treat an active or unclear condition as background.' + TABLE_CHECK_GUIDE)
    if allow_chat:
        intents.update(dict.fromkeys(CHAT_ROUTES, 'Conversation only.'))
        instruction += CHAT_INSTRUCTION

    if numeric or independent:
        payload['data_options'] = _DATA_USE
        instruction += (' Decide data_use separately from the rule check. First consider whether the user '
                        'expressly wants a fresh run even for known molecules (refresh). For a limit on new '
                        'calculations use records_only or stored_properties. Otherwise choose allow_new, including '
                        'for a new shortlist, a deferred check, or a request to fill gaps without redoing old rows.')
    read_relation = needs_direction_read(query)
    if read_relation or clauses:
        payload['allowed_operators'] = list(_REVERSE_OPERATOR)
        instruction += ' For a comparison in words, choose from allowed_operators. ' + _DIRECTION
        if isinstance(previous, GoalCondition):
            payload['allowed_operators'].insert(0, 'inherit')
            payload['direction_options'] = {
                'cutoff_only': {'operator': 'inherit', 'quote': '<verbatim edit including the new number>'},
                'new_comparison': {'operator': ' | '.join(_REVERSE_OPERATOR), 'quote': '<verbatim comparison>'},
            }
            instruction += (' For a revised filter, decide FIRST whether filter_message states a relation '
                            'between a molecule and the cutoff. If it only edits the cutoff and asks which '
                            'rows qualify, copy direction_options.cutoff_only into direction. Do not compare '
                            'the new number with the old number to infer a direction. Only copy new_comparison '
                            'when the current wording actually specifies a relation. Never execute a prior '
                            'rule check just because a cutoff changed.')
    if numeric and not read_relation:
        instruction += (
            ' For an inequality symbol use only matches for direction. Decide what should '
            'happen to rows that satisfy the literal inequality exactly as written. Equality matches only a non-strict inequality. '
            'Set direction.matches to "keep" if those rows should survive, "exclude" if the user wants '
            'the other rows. Do not reverse the operands or supply an operator. Clarify if ambiguous.')
    options = {name: [key for key in _DATA_USE if key != 'stored_properties' or name == 'apply']
               for name in ('apply', 'preview', 'defer')}
    if 'measure' in intents:
        options['measure'] = options['preview']
    choices = {}
    for name, meaning in intents.items():
        arguments = {'intent': name}
        if name == 'table_check':
            arguments.update(checks=[{'tool': '<tool ID>', 'scope': '<scope>'}],
                             background_clauses=['<obsolete clause IDs>'])
        if name in ('apply', 'confirm'):
            arguments['execution_request'] = '<verbatim verb from filter_message>'
        if name == 'apply' or (name == 'defer' and not prior_check and (numeric or prior_read)):
            arguments['rule_ref'] = '<verbatim drug-likeness criterion>'
        if name in options:
            if prior_read:
                arguments['source_quote'] = '<verbatim question about the prior result>'
            if independent:
                arguments['display_fields'] = ['<requested field ids>']
                if name == 'defer':
                    arguments['deferred_smiles'] = ['<literal SMILES>']
            if numeric or independent:
                arguments['data_use'] = ' | '.join(options[name])
            if numeric:
                arguments['field'] = {'metric': '<key from available_metrics>', 'quote': '<verbatim property>'}
                arguments['display_fields'] = ['<requested field ids>']
                if word:
                    arguments['prose_after_threshold'] = '<verbatim word>'
                if clauses:
                    arguments['prior_cutoffs'] = ['<obsolete numeric clause IDs>']
                if clauses and not read_relation:
                    arguments['direction'] = '<operator and quote for words, or matches for a symbol>'
                elif read_relation:
                    arguments['direction'] = ('<copy one object from direction_options>'
                        if 'direction_options' in payload else
                        {'operator': 'one of allowed_operators', 'quote': '<verbatim comparison>'})
                else:
                    arguments['direction'] = {'matches': 'keep | exclude'}
        choices[name] = {'meaning': meaning, 'arguments': arguments}
    payload['allowed_intents'] = choices
    reply = await _read_decision(model, mode, instruction, payload, review_tool='filter_intent', **limits)
    intent = reply.get('intent') if isinstance(reply, dict) else None
    if not isinstance(intent, str) or intent not in choices:
        return None
    if permission and intent != 'preview':
        return None
    if intent == 'table_check':
        # This only proposes work. The normal table binder checks every argument,
        # obtains an independent reading and validates the original receipts.
        if not reply.get('background_clauses'):
            return None
        return FilterReview(intent, table_request={k: v for k, v in reply.items() if k != 'intent'})
    expected = set(choices[intent]['arguments'])
    prior_cutoffs = ()
    if clauses and intent in options:
        query = _active_filter_text(clauses, reply.get('prior_cutoffs'))
        if not query:
            return None
        prior_cutoffs = tuple(reply['prior_cutoffs'])
        numbers = _cutoff_numbers(query)
        read_relation = needs_direction_read(query)
        word = _following_word(_UNIT.match(query, numbers[0].end()))
        if word:
            expected.add('prose_after_threshold')
    additional = ()
    if 'additional_checks' in reply:
        if intent not in options:
            return None
        try:
            additional = _bind_additional_checks(query, inputs, reply['additional_checks'])
        except ValueError:
            return None
    optional = {'field', 'display_fields'} & expected
    if reply.keys() - {'additional_checks'} - optional != expected - optional:
        return None
    if 'prose_after_threshold' in reply and reply['prose_after_threshold'] != word:
        return None
    # A non-filter report must not bypass the conditional check and
    # dispatch a named rules tool unconditionally.
    if intent == 'other' and numeric and DRUG_LIKENESS_REQUEST.search(query):
        return None
    if 'source_quote' in reply:
        source = reply['source_quote']
        if not isinstance(source, str) or not any(c.isalpha() for c in source) or source not in prior_read.source_request:
            return None
    if 'execution_request' in reply:
        words = reply['execution_request']
        if (not isinstance(words, str) or not words.strip() or words not in query
                or words not in positive_intent_text(query) or DRUG_LIKENESS_REQUEST.fullmatch(words.strip())
                or _NUMBER.search(words) or len(request_clauses(words)) != 1):
            return None
    rule_ref = reply.get('rule_ref')
    if 'rule_ref' in reply:
        from src.agent.scientific_session.web_requirements import named_analysis_tools
        from .default_tool_selection import selection_subjects
        if (not isinstance(rule_ref, str) or not any(c.isalpha() for c in rule_ref)
                or rule_ref not in positive_intent_text(query) or len(request_clauses(rule_ref)) != 1
                or rule_ref.strip().lower() in _PHYSICAL_UNITS or _NUMBER.search(rule_ref)
                or 'execution_request' in reply and not any(
                    c.isalpha() for c in reply['execution_request'].replace(rule_ref, ''))
                or any(re.fullmatch(pattern, rule_ref.strip(), re.I) for pattern, _ in _METRICS.values())
                or set(named_analysis_tools(rule_ref)) - {'drug_likeness_assessment'}
                or selection_subjects(rule_ref, for_read=True)):
            return None
    display = ()
    if independent and intent in options:
        fields = reply.get('display_fields')
        if (not isinstance(fields, list) or not fields and intent != 'apply'
                or any(m not in payload['available_fields'] for m in fields) or len(set(fields)) != len(fields)):
            return None
        display = tuple(fields)
    if numeric and intent in options:
        display = _reviewed_columns(query, reply, previous, numbers)
        if display is None:
            return None
    direction = reply.get('direction')
    if 'direction' in reply:
        if read_relation:
            if not isinstance(direction, dict) or direction.get('operator') not in payload['allowed_operators']:
                return None
        elif direction not in _MATCH_ROLES:
            return None
    use = reply.get('data_use')
    if 'data_use' in reply and use not in options[intent]:
        return None
    measurement_rows = ()
    if permission:
        if (additional or use != 'allow_new' or not numeric or display != permission.metrics
                or permission.measure not in query or permission.condition not in query):
            return None
        measurement_rows = permission.smiles
    pending = None
    if 'deferred_smiles' in reply:
        targets = reply['deferred_smiles']
        try:
            measured, mentioned = _rule_inputs(query, rule_ref)
        except ValueError:
            return None
        if (not isinstance(targets, list) or not targets or targets != [s for s in measured if s in targets]
                or mentioned and set(targets) != set(mentioned)):
            return None
        pending = DeferredRuleCheck(tuple(measured), tuple(targets))
    return FilterReview(intent, direction, display, use, pending, rule_ref, reply.get('field'),
                        additional_checks=additional, prose_after_threshold=reply.get('prose_after_threshold'),
                        prior_cutoffs=prior_cutoffs, measurement_rows=measurement_rows)


def possible_table_cutoff(query, *, allow_implicit=False):
    """Offer numeric descriptor questions to Pi, leaving row identifiers to the row reader."""
    from .molecular_row_readback import has_row_reference
    # Keep explicit rule requests under review, even for unsupported conditions.
    rule = DRUG_LIKENESS_REQUEST.search(query)
    excluded = set() if rule else ph_value_offsets(query)
    numbers = [n for n in _cutoff_numbers(query) if n.start() not in excluded]
    if not numbers:
        return False
    if _physical_unit(query, numbers):
        return True
    if has_row_reference(query):
        return False
    if rule or _COMPARISON.search(query) or _named_metrics(query):
        return True
    if not allow_implicit:
        return False
    # Bare ordinals, output sizes and repetition counts have their own
    # readers. They cannot supply a new property threshold.
    from src.agent.contracts.generation_request import GenerationRequestError, molecular_batch_operand
    from .activity_quantity import review_activity_request

    if not any(not re.match('[a-zA-Z]', query[n.end():])
               and any(c.isalpha() for c in query[:n.start()] + query[n.end():]) for n in numbers):
        return False
    try:
        batch = molecular_batch_operand(request_clauses(query))
    except GenerationRequestError:
        # Batch size belongs to design admission. An invalid size is not a cutoff.
        return False
    return not batch and not review_activity_request(query)


def threshold_request(query, previous=None, *, filter_reply=None, referenced=False):
    """A reviewed numeric condition needs binding even on a previously unfiltered table."""
    if filter_reply in ('preview', 'defer', 'apply', 'confirm'):
        return bool(_cutoff_numbers(query))
    if filter_reply == 'other' or not possible_table_cutoff(query, allow_implicit=True):
        return False
    from .default_tool_selection import selection_subjects
    return bool(previous or referenced or any(k.startswith('smiles:') for k in selection_subjects(query)))


def _adjacent_metrics(prefix):
    return {key for key, (pattern, _) in _METRICS.items() if re.search(f'(?:{pattern})$', prefix.rstrip(), re.I)}


def _reviewed_cutoff(query, direction, mentioned, previous, subjects):
    """Bind the review to one literal and the property it qualifies in the current request."""
    if not isinstance(direction, dict) or set(direction) != {'operator', 'quote'}:
        raise ValueError('请确认本轮的筛选方向。')
    quote = direction['quote']
    numbers = _cutoff_numbers(query)
    if len(numbers) != 1 or not isinstance(quote, str) or not quote.strip() or quote not in query:
        raise ValueError('请给出和本轮条件对应的单个阈值。')
    number, = numbers
    operator = direction['operator']
    start = query.index(quote)
    unit = _UNIT.match(query, number.end())
    end = unit.end() if unit else number.end()
    # A bare quantity cannot establish either a direction or permission to reuse one.
    if quote.strip().strip('.,，。!?！？') in query[number.start():end]:
        raise ValueError('请确认本轮的筛选方向。')
    if operator == 'inherit':
        if not isinstance(previous, GoalCondition) or previous.smiles != tuple(subjects):
            raise ValueError('当前候选没有可沿用的筛选条件。')
        operator = previous.operator
    elif not (start <= number.start() < number.end() <= start + len(quote)):
        raise ValueError('请同时指出筛选方向和阈值。')
    if len(mentioned) > 1:
        # The comparison span may start immediately after its subject.
        quoted = {key for key in mentioned if re.search(_METRICS[key][0], quote, re.I)}
        mentioned = quoted or _adjacent_metrics(query[:start])
        if len(mentioned) != 1:
            raise ValueError('请明确阈值对应的性质。')
    return number, operator, mentioned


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
    def bind(cls, proposal, query, subjects, previous=None, *, infer_dimension=False,
             direction=None, preview_intent=None, rule_ref=None, field=None, display_fields=(),
             prose_after_threshold=None, prior_cutoffs=()):
        fields = {'metric', 'operator', 'threshold', 'unit', 'action'}
        if prior_cutoffs:
            fields.add('prior_cutoffs')
            ids = proposal.get('prior_cutoffs') if isinstance(proposal, dict) else None
            if ids != list(prior_cutoffs) or not (query := _active_filter_text(filter_clauses(query), ids)):
                raise ValueError('请确认本轮使用的筛选条件。')
        if prose_after_threshold is not None:
            fields.add('prose_after_threshold')
        if not isinstance(proposal, dict) or proposal.keys() - {'smiles'} != fields:
            raise ValueError('请明确用于筛选候选的性质、阈值和后续操作。')
        echo = proposal.get('smiles', list(subjects))
        if isinstance(echo, str):
            echo = [echo]
        if not subjects or echo != list(subjects):
            raise ValueError('计划中的候选与当前清单或展示顺序不一致。')
        metric, op, limit = (proposal[k] for k in ('metric', 'operator', 'threshold'))
        mentioned = _reviewed_field(query, field, direction, subjects, previous, rule_ref)
        operators = list(_COMPARISON.finditer(query))
        if len(operators) > 1:
            raise ValueError('本轮有多个比较条件，请说明要按哪个条件筛选。')
        if operators:
            comparison, = operators
            operator = {'≤': '<=', '≥': '>='}.get(comparison[1], comparison[1])
            prefix = query[:comparison.start()].rstrip()
            if direction not in _MATCH_ROLES:
                raise ValueError('请明确保留还是排除满足该不等式的候选。')
            # When the user names several descriptors, the one immediately
            # qualifying the comparator identifies the actual filter.
            direct = _adjacent_metrics(prefix)
            number = _NUMBER.match(query, comparison.end())
            if number and isinstance(field, dict) and (
                    not prefix.endswith(field['quote']) or direct and direct != mentioned):
                raise ValueError('请明确比较符左侧的筛选性质。')
            if number is None:
                # Bind the quantity on either side; a reversed presentation
                # changes the operator on the descriptor, never the threshold.
                literal = _LITERAL_BEFORE.search(prefix)
                right = query[comparison.end():]
                patterns = ({field['metric']: re.escape(field['quote'])} if isinstance(field, dict)
                            else {key: pattern for key, (pattern, _) in _METRICS.items()})
                direct = {k for k, pattern in patterns.items()
                          if re.match(rf'(?:{pattern})(?=$|[\s，,。；;！？!?])'
                                      r'(?!\s*[+*/×÷–—~～-])', right, re.I)}
                if not literal or len(direct) != 1 or re.search(r'[+*/–—~～至到-]\s*$', prefix[:literal.start()]):
                    raise ValueError('请给出带有明确比较对象的单个阈值。')
                number = _NUMBER.match(query, literal.start('number'))
                operator = _REVERSE_OPERATOR[operator]
            # Normalize the literal comparison before applying the reviewed
            # selection. The planner must independently agree on the retained set.
            if direction['matches'] == 'exclude':
                operator = _COMPLEMENT[operator]
            mentioned = direct or mentioned
        else:
            number, operator, mentioned = _reviewed_cutoff(query, direction, mentioned, previous, subjects)
        unit = _UNIT.match(query, number.end()) if number else None
        if infer_dimension and not mentioned and unit:
            # An explicit mass or area unit identifies exactly one supported dimension.
            # Counts and dimensionless scores still require a named descriptor.
            mentioned = _unit_metrics(unit[1])
        if not isinstance(op, str) or op != operator or op not in _REVERSE_OPERATOR:
            raise ValueError('筛选方向不一致。请分别核对小于、等于和大于阈值的候选是否保留，按保留范围填写比较符。')
        if (type(metric) is not str or metric not in _METRICS or proposal['unit'] != _METRICS[metric][1]
                or (mentioned or {previous.metric if isinstance(previous, GoalCondition) else None}) != {metric}
                or display_fields and _report_column(metric) not in display_fields
                or not number or number.start() in ph_value_offsets(query)
                or number.span() not in {n.span() for n in _cutoff_numbers(query)}
                or not finite_number(limit) or float(number[0]) != limit):
            raise ValueError('所提条件与本轮的性质、比较符、数值或候选清单不一致。')
        if prose_after_threshold is not None:
            if not (_following_word(unit) == prose_after_threshold == proposal['prose_after_threshold']):
                raise ValueError('请确认阈值后的文字是否为单位。')
        elif unit and unit[1].lower() not in _ALLOWED_UNITS[proposal['unit']]:
            raise ValueError('请确认阈值所用单位。')
        if re.match(r'\s*(?:[+\-*/–—~～]|到\s*\d|至\s*\d)', query[unit.end() if unit else number.end():]):
            raise ValueError('请给出单个明确的阈值。')
        # A matching label is neither approval nor a promise. The independent
        # review grounds the operation and the planner must agree to execute it.
        rule = 'drug_likeness_assessment'
        if rule_ref is not None and (preview_intent not in ('apply', 'defer')
                                     or not isinstance(rule_ref, str) or not rule_ref.strip()
                                     or rule_ref not in positive_intent_text(query)):
            raise ValueError('请明确本轮要求的类药规则检查。')
        action = proposal['action']
        pending = None
        if preview_intent in ('preview', 'defer') and action in ('select', rule):
            action = 'select'
            if preview_intent == 'defer':
                if not rule_ref and not (_revisable_check(previous) and previous.smiles == tuple(subjects)):
                    raise ValueError('请说明需要稍后执行的检查。')
                pending = rule
        elif not (preview_intent == 'apply' and action == rule and rule_ref
                  or preview_intent is None and action == 'select'):
            raise ValueError('请确认是只查看符合条件的候选，还是实际检查类药规则。')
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
