"""Bind a requested descriptor extremum before reading or displaying any winner."""
import asyncio

from src.agent.contracts.decision import DecisionProtocolError
from src.system.redaction import contains_secret_material


_FIELD = {'mw': 'molecular_weight'}
CLARIFY_COMPARISON = '请确认要比较的性质和方向。需要从小到大，还是从大到小？如果只想列出数值，也可以直接说明。'


async def verify_extrema(model, mode, question, requests, *, reserve, timeout_seconds, max_tokens, input_budget, table=None):
    if not requests:
        return True
    if timeout_seconds <= 0 or contains_secret_material(question) or (reserve is not None and not reserve()):
        return False
    return await confirm_extrema(model, mode, question, requests, timeout_seconds=timeout_seconds,
                                 max_tokens=max_tokens, input_budget=input_budget, table=table)


async def confirm_extrema(model, mode, question, requests, *, timeout_seconds, max_tokens, input_budget, table=None):
    clauses = list(dict.fromkeys(r['request_ref'] for r in requests))
    reviews = await _review_extrema(model, mode, question, clauses, timeout_seconds=timeout_seconds,
                                   max_tokens=max_tokens, input_budget=input_budget, table=table)
    expected = [{'clause': clauses.index(r['request_ref']), 'field': r['field'], 'order': r['order']} for r in requests]
    # A second reading may list the two ends in either order.
    return reviews is not None and len(reviews) == len(expected) and all(r in expected for r in reviews)


def table_check_options(workflow, registry):
    """Only same-batch molecular checks. Ranked calls need an existing result validator."""
    from .default_tool_selection import measurement_check_options
    from .goal_tools import GoalTools
    table = workflow.table
    if workflow.inline or workflow.operands or not table.metrics:
        return {}
    catalog = GoalTools(registry).catalog
    if 'property_calculator' not in catalog:
        return {}
    return measurement_check_options(table.metrics, len(table.smiles.splitlines()), catalog, new_table=True)


_TABLE_WORK = (
    ' For additional read-only work use exactly {"operation":"plan_goal","checks":'
    '[{"tool":"<tool ID>","scope":"<allowed scope>"}]}. Map each extra clause, in order, to one distinct '
    'tool. Infer the analysis from its purpose even without a tool name. "all" requires the entire original '
    'batch. A ranked scope requests the single winner of the specified measurement. Never choose a row '
    'yourself. When the user wants the table now and will pick a row before a drug-likeness check, '
    'use just one check with scope "choose_later" for that entire instruction, even across clauses. '
    'Do not propose checks for examples, explanations, exclusions, previews, other deferrals, '
    'ambiguity or unrepresentable work.')


async def confirm_table_work(model, mode, question, clauses, options, **limits):
    prompt = ('Independently audit the complete user request. Return action "tool", tool_name '
              '"review_descriptor_display" with a purpose. Does the user request the property calculation '
              'AND an additional check now or after the user picks a row? Otherwise return empty arguments.' + _TABLE_WORK)
    return await _display_decision(model, mode, prompt, dict(question=question, clauses=clauses,
                                                            tools=options), **limits)


def _comparison(args, columns):
    if not isinstance(args, dict) or set(args) - {'order'} != {'compare'}:
        return None
    if 'order' in args and args['order'] not in ('asc', 'desc'):
        return None
    metrics = args['compare']
    if (isinstance(metrics, list) and metrics
            and all(type(m) is str and m in columns and m != 'formula' for m in metrics)
            and len(set(metrics)) == len(metrics)):
        return dict(args, compare=tuple(metrics))


_ORDER_REQUEST = (
    ' For a complete ordering of all original rows on a measured column also include "order":'
    '"asc" (smallest first) or "desc" (largest first). For several columns the same direction '
    'must apply to each independently. Omit order for a gap or plain comparison. Do not guess '
    'an unspecified direction or convert multi-criteria scoring or filtering into an ordering.')


async def confirm_comparison(model, mode, question, columns, **limits):
    """Identify an unconditional comparison independently, without showing the proposed columns."""
    prompt = ('Read the whole question independently. Return action "tool", tool_name '
              '"review_descriptor_display" and a purpose. Only for an immediate calculation of the '
              'given table for every input and an unsigned comparison across rows, return arguments '
              '{"compare":[column IDs to compare]}. A request for all differences includes every '
              'column. Omit columns requested for display only. Distinguish a hypothetical use or '
              'criterion from a prerequisite for doing the work. '
              'For deferral, unmet conditions, exclusions of rows, other tasks, values alone, a single winner, '
              'directed subtraction or ambiguity return {}. Never supply results.' + _ORDER_REQUEST)
    reply = await _display_decision(model, mode, prompt, dict(question=question, columns=columns), **limits)
    return _comparison(reply, columns)


async def requested_display(model, mode, question, workflow, allow_discussion=False, options=None,
                            allow_columns=False, **limits):
    clauses = workflow.unassigned
    if workflow.operands:
        return await review_subtraction(model, mode, question, workflow, **limits)
    available = {_FIELD.get(m, m) for m in workflow.table.metrics}
    reviews = await _review_extrema(model, mode, question, clauses, metrics=workflow.table.metrics,
                                    inline=workflow.inline, allow_discussion=allow_discussion, options=options,
                                    allow_columns=allow_columns, **limits)
    if reviews in ('discuss', 'select_columns') or isinstance(reviews, dict) and 'checks' in reviews:
        return reviews
    values = ()
    if isinstance(reviews, dict) and 'values' in reviews:
        values, reviews = reviews['values'], reviews['extrema']
    if isinstance(reviews, dict) and 'compare' in reviews:
        # The columns requested for display need not be the ones to compare.
        # Independently check the comparison against the full question before dispatch.
        return _comparison(reviews, workflow.table.metrics)
    if isinstance(reviews, dict):
        from .compound_descriptor_goal import interpretation_matches, valid_interpretations
        kinds = reviews['interpretations']
        discussion = '。'.join(clauses)
        focus = reviews.get('focus_metric')
        if valid_interpretations(kinds) and interpretation_matches(
                question, discussion, workflow.table, kinds, focus_metric=focus):
            return {'discussion': discussion, 'interpretations': tuple(kinds), 'focus_metric': focus}
        return None
    if not reviews and not values:
        return reviews
    requests = []
    for item in reviews:
        clause = clauses[item['clause']]
        field, order = item['field'], item['order']
        if field not in available:
            return None
        requests.append(dict(field=field, order=order, request_ref=clause))
    return {'values': values, 'extrema': requests} if values else requests


async def verify_display_columns(model, mode, columns, clauses, **limits):
    # Verify the extra requirements independently of the proposed presentation.
    from .result_readback import _read_decision
    prompt = ('给定一张只含 SMILES 和 columns 所列字段的表。核对原文每条附加要求能否仅靠展示这张表完整满足。'
              '先识别它涉及的全部科学量，再比对字段；mw 是分子量。保留原表全部数值、使每个分子和数值一一对应、'
              '按输入顺序分行排列属于展示。任何新增数据、额外性质、计算、解释、条件、暂不执行或不确定之处，'
              '即使要放入表内，也不能算作只展示。选择 action "tool", tool_name "classify_instructions", '
              'purpose 简述需要的数据，arguments 为 {"items":[{"source":"原句","kind":"display 或 other"}]}，'
              '按顺序原样抄写每个分句，纯展示用 display，其余用 other。')
    payload = dict(unassigned_clauses=clauses, columns=columns)
    reply = await _read_decision(model, mode, prompt, payload, review_tool='classify_instructions', **limits)
    return reply == {'items': [dict(source=clause, kind='display') for clause in clauses]}


async def review_subtraction(model, mode, question, workflow, confirm=False, **limits):
    from .property_comparison import subtraction_rows
    from .scientific_obligations import explicit_descriptor_metrics
    clause, = workflow.unassigned
    metrics = explicit_descriptor_metrics(clause) or workflow.table.metrics
    if 'formula' in metrics or not set(metrics) <= set(workflow.table.metrics):
        return None
    prompt = ('Review the requested calculation using action "tool", tool_name "review_descriptor_display". '
              'Only for a directed difference across the two referenced rows, return exactly these arguments: '
              '{"operation":"subtract","minuend":A,"subtrahend":B,"metrics":columns}. '
              'A and B are original one-based row numbers, A minus B, even if B was mentioned first. '
              'For a change subtract the baseline from the final value. Copy the supplied column IDs. '
              'For ambiguity, an absolute gap, a restriction on inputs or another action return {}. '
              'Never return values or compute an answer.')
    if confirm:
        prompt = ('Independently identify the baseline and final row for the whole request. '
                  'Do not interpret a range, a subset to calculate, a mere comparison or absolute distance '
                  'as a directed change. Reject any additional calculation or unknown quantity. ') + prompt
    data = await _display_decision(model, mode, prompt, dict(question=question, clause=clause,
        rows=workflow.operands, columns=metrics), **limits)
    if (not isinstance(data, dict) or set(data) != {'operation', 'minuend', 'subtrahend', 'metrics'}
            or data['operation'] != 'subtract' or not isinstance(data['metrics'], list)
            or not all(isinstance(m, str) for m in data['metrics'])
            or sorted(data['metrics']) != sorted(metrics)):
        return None
    roles = data['minuend'], data['subtrahend']
    if not all(type(i) is int for i in roles):
        return None
    try:
        pair = subtraction_rows(clause, len(workflow.table.smiles.splitlines()), workflow.operands, roles,
                                reviewed=True)
    except ValueError:
        return None
    return {'compare': tuple(metrics), 'subtract': pair} if pair else None


async def _display_decision(model, mode, prompt, payload, *, timeout_seconds, max_tokens, input_budget):
    if contains_secret_material(payload['question']):
        return None
    from .result_readback import _read_decision
    try:
        return await asyncio.wait_for(_read_decision(model, mode, prompt, payload,
            review_tool='review_descriptor_display', timeout_seconds=timeout_seconds,
            max_tokens=min(max_tokens, 350), input_budget=input_budget), timeout_seconds)
    except (asyncio.TimeoutError, DecisionProtocolError):
        return None


async def _review_extrema(model, mode, question, clauses, *, timeout_seconds, max_tokens, input_budget, table=None,
                          metrics=(), inline=False, allow_discussion=False, options=None, allow_columns=False):
    from .displayed_science import FIELDS
    prompt = ('Independently interpret the original question. Choose action "tool", tool_name '
              '"review_descriptor_display", with a short purpose and arguments containing "extrema", an array. '
              'Each requested comparison identifying a winner contributes one object with exactly three keys: '
              '"clause" (zero-based index in clauses), "field" (one of ' + ', '.join(FIELDS) + '), and '
              '"order" ("max" for the greatest value or "min" for the least). This is an intent review; '
              'never return a molecule, row, measurement, or scientific answer. An if-clause can state the '
              'criterion for selecting a row: include it when the question asks which candidate meets that '
              'criterion. If doing the work depends on approval or an unmet prerequisite, return {}. '
              'A hypothetical statement about a candidate does not itself ask for a winner. '
              'Do not reduce a full ordering to a winner or a table of values. '
              'For filtering by a threshold or screening for other criteria return {}. '
              'For calculated logP, more hydrophobic means higher logP and less hydrophobic means lower logP. '
              'Read exclusions and corrections in context. A discarded extreme is not the requested one. '
              'Do not infer a direction from column names or conventional sorting. If the criterion conflicts '
              'with the requested property or units, return {}. A single clause can request several distinct '
              'extremes; repeat its index for each. Use the original clause order. When no winner is requested '
              'or the comparison is '
              'excluded or ambiguous return an empty array.')
    if metrics:
        prompt += (' For display requests account for every zero-based clause index. '
                   'For each clause that only supplies inputs, specifies columns, or requests their display, '
                   'put its integer index in an additional "values" array, e.g. [0,1]. '
                   'For a single clause requesting only the original table use {"extrema":[],"values":[0]}. '
                   'An additional measurement or a new calculation cannot be a display instruction. '
                   'Never put column IDs or objects in values. A clause requesting a winner belongs '
                   'only in extrema, even if it also requests values. For unsupported work, '
                   'an unsupported metric or unresolved structure, return {}.')
    if metrics and not inline:
        from .compound_descriptor_goal import INTERPRETATION_GUIDE
        prompt += (' Only if ALL extra clauses ask to interpret the requested calculation, '
                   'add an array "interpretations" alongside empty "extrema". ' + INTERPRETATION_GUIDE +
                   'For an unsupported task, condition, unsupported measurement or ambiguity, '
                   'return {"extrema":[]} without interpretations.')
    payload = dict(question=question, clauses=clauses)
    if options:
        import json
        prompt += _TABLE_WORK + ' Available tools and scopes: ' + json.dumps(options, ensure_ascii=False)
    if metrics:
        payload['columns'] = metrics
        prompt += (' For an unsigned comparison across rows including absolute differences, '
                   'return only {"extrema":[],"compare":[column IDs to compare]}. The IDs must be '
                   'from columns. Include all columns unless a subset is requested for comparison. '
                   'Use this only when the table and that comparison cover the entire request, '
                   'including any input clause. Never use it for a winner, signed subtraction, '
                   'values alone, extra work, or a prerequisite on execution.' + _ORDER_REQUEST)
    if table:
        payload['table'] = dict(row_count=len(table['rows']), fields=table['fields'])
        prompt += (' This question concerns the provided table. Resolve indirect references by scientific '
                   'meaning. LogP measures partitioning between an organic phase and water, with larger '
                   'values indicating greater affinity for the organic phase. Identify the requested '
                   'direction even when the same clause asks for the supporting values or implications. '
                   'No actual row contents or numerical results are needed to decide the direction.')
    single_review = not metrics and not table and len(clauses) == 1
    if single_review:
        prompt += (' To check the direction, imagine values of 2 and 5. If both would be equally valid '
                   'first entries, return an empty array. Consider the whole question, including metaphors.')
    if allow_columns:
        prompt += (' If the user describes columns by meaning or names a property only for a separate '
                   'general explanation alongside a calculation for all supplied molecules, return exactly '
                   '{"operation":"select_columns"} for independent tool and field selection. Never use it '
                   'for ranking, conditions, unsupported quantities, discussion alone or other work.')
    if allow_discussion:
        prompt += (' Read the entire question first. If the molecules or comparison only illustrate '
                   'a concept and no actual values, checks or winner are requested, return exactly '
                   '{"operation":"discuss"}. Do not use this for ambiguity or for interpreting a new calculation.')
    data = await _display_decision(model, mode, prompt, payload, timeout_seconds=timeout_seconds,
                                   max_tokens=max_tokens, input_budget=input_budget)
    if options and isinstance(data, dict) and data.get('operation') == 'plan_goal':
        from .default_tool_selection import valid_measurement_checks
        checks = data.get('checks')
        if (set(data) != {'operation', 'checks'} or not valid_measurement_checks(checks, options)
                or not checks or len(checks) != len(clauses) and checks[0]['scope'] != 'choose_later'):
            return None
        return data
    if allow_columns and data == {'operation': 'select_columns'}:
        return 'select_columns'
    if allow_discussion and data == {'operation': 'discuss'}:
        return 'discuss'
    if single_review and isinstance(data, dict) and set(data) == {'field', 'direction'}:
        data = {'extrema': [dict(clause=0, field=data['field'], order=data['direction'])]}
    values = []
    if metrics and isinstance(data, dict) and 'compare' in data:
        if data.get('extrema') != [] or set(data) - {'order'} != {'extrema', 'compare'}:
            return None
        return {key: value for key, value in data.items() if key != 'extrema'}
    if inline or metrics and isinstance(data, dict) and 'values' in data:
        if not isinstance(data, dict) or set(data) - {'values'} != {'extrema'}:
            return None
        values = data.get('values', [])
        if not isinstance(values, list) or not all(type(v) is int for v in values):
            return None
        data = {'extrema': data['extrema']}
    if (metrics and isinstance(data, dict) and set(data) - {'focus_metric'} == {'extrema', 'interpretations'}
            and data['extrema'] == []):
        return data
    if not isinstance(data, dict) or set(data) != {'extrema'} or not isinstance(data['extrema'], list):
        return None
    reviews = data['extrema']
    for item in reviews:
        if isinstance(item, dict) and item.get('field') == 'mw':
            item['field'] = _FIELD['mw']
        if (not isinstance(item, dict) or set(item) != {'clause', 'field', 'order'}
                or type(item['clause']) is not int or not 0 <= item['clause'] < len(clauses)
                or not isinstance(item['field'], str) or item['field'] not in FIELDS
                or item['order'] not in ('min', 'max')):
            return None
    if len({(r['clause'], r['field'], r['order']) for r in reviews}) != len(reviews):
        return None
    if inline or metrics and (reviews or values):
        indices = [item['clause'] for item in reviews]
        # A request may ask for both the values and an extremum in one clause.
        if (len(set(values)) != len(values) or indices != sorted(indices)
                or set(values).union(indices) != set(range(len(clauses)))):
            return None
    if values and not inline:
        return {'values': tuple(clauses[i] for i in sorted(values)), 'extrema': reviews}
    return reviews
