"""Bind ADMET read operations to accepted rows in their original display order."""
from __future__ import annotations

import math
import re
from decimal import Decimal
from itertools import groupby

from .contracts.descriptor_request import ENDPOINT_ALIASES


_ENDPOINT = re.compile(r'[A-Za-z0-9_-]{1,100}')
EXTREMA = ('highest', 'lowest')
PAIR_DIFFERENCES = ('subtract', 'absolute_difference')
CONTEXT_READS = ('assess_safety', 'assess_experiment')
PRIORITY_READS = ('assess_priority', 'assess_priority_basis', 'assess_joint', *CONTEXT_READS)
ASSESSMENTS = ('assess_outcome', *PRIORITY_READS)
RISK_READ_ARGUMENTS = (
    'For the overall risk flags, use {"source":"admet","field":"risk_flags","positions":[],'
    '"endpoints":[],"subject_ref":"","scope":"existing","remaining":""}. '
    'risk_positions identifies rows with a saved summary. Copy any compound name in the question '
    'verbatim into subject_ref. Leave it empty for pronouns, SMILES or endpoint names. '
    'Do not provide flags, scores or thresholds. ')
SUMMARY_FIELDS = ('invalid_endpoints', 'risk_flags')
MODEL_SOURCE_ARGUMENTS = (
    'If the user explicitly requests the identity or release of the predictor that produced the '
    'displayed results use field model_source when that is the entire question, including consistency '
    'across the batch. Use endpoints:[] when no column is named. For a combined request add '
    'model_source_ref quoting the request verbatim to the requested read. An explanation and '
    'the identity of its producer are ONE read with remaining:"". Never repeat the quote as a task. '
    'Omit this argument for an explanation of a score, its uncertainty or a reference to a model '
    'without asking its identity. Do not supply model names, versions or training data. ')

ENDPOINT_READ_ARGUMENTS = (
    'For unavailable or physically invalid predictions select field "invalid_endpoints", endpoints:[], '
    'and the requested row positions in order. This lists invalid outputs, not flags for adverse risk. '
    'For what one or more columns mean, their limitations, or whether the numbers are measured '
    'quantities, percentages or calibrated human probabilities use field "explain" with ALL '
    'relevant endpoint IDs and remaining:"". '
    'Verify quoted numbers. Never copy numeric values into arguments. '
    'Before submitting, check these independent arguments even for a difference or a sort. '
    'If only the requested numbers are wanted or the user declines a winner, ADD "values_only":true '
    'to suppress extrema. For raw or unrounded numbers ADD "full_precision":true. '
    'For field value with a subset of rows, ADD "selection_ref" quoting the phrase selecting '
    'the rows by name, position or location in the list. ')
READ_FIELDS = (*SUMMARY_FIELDS, 'model_source', 'screening', 'value', 'compare', 'explain', *EXTREMA, *PAIR_DIFFERENCES, *ASSESSMENTS)
_CLASSIFICATION_READ = (
    'Use explain for the meaning, units and limitations of a score. For interpreting a risk flag '
    'or drawing an inference about harm from a classification score, use screening '
    'with two required additional arguments: inference and subject_ref. Set inference to ONE string: '
    '"probability" for event rate or confidence, "outcome" for whether harm is certain or ruled out, '
    'or "validation" whenever the user asks how to verify it, even together with a safety claim. '
    'Asking about the recorded score, threshold and what the same '
    'result implies is ONE screening read, including validation, with remaining:"". '
    'Always fill subject_ref for these inferences. Copy the compound name verbatim from ANY part of '
    'the question, including the proposed outcome. If no drug name occurs use subject_ref:"". '
    'Pronouns, row numbers, SMILES and endpoint names do not count as compound names. '
    'Only if the user explicitly labels a cutoff or compares a score against a numeric boundary, '
    'copy just its numeric token verbatim as a string in cutoff_ref. Do not put the observed score, '
    'an event rate or an inferred default in cutoff_ref. A reported score by itself ALWAYS has cutoff_ref:"". '
)
SINGLE_READ_ARGUMENTS = (
    'For a single compound, choose the ONE field that covers the whole user message. '
    'Consider every sentence, including those preceding the request for numbers. '
    'For a joint conclusion about several predictions use field "assess_outcome" with judgment '
    '(quote the exact outcome phrase from the user). It includes ALL scores. A request for '
    'measurements and whether they prove a claim about this compound, in either order, is one '
    'assess_outcome with remaining:"". Reserve remaining for INDEPENDENT tasks. '
    'Use "value" only for numbers alone, "explain" for meanings, "screening" for recorded '
    'cutoffs, hit status or implications of one risk score. '
    + _CLASSIFICATION_READ +
    'Return {"source":"admet","field":"...","positions":[1],"endpoints":[],"scope":"existing","remaining":""} '
    'with the extra keys required by that field. Include all named column IDs, EVEN absent ones for a missing '
    'data report. Never silently drop a column, substitute another, or invent a comparison partner. '
    'Use focus for omitted selections only. '
    'Include endpoint_refs for indirect criteria, mapping endpoint ID to exact user phrase. '
    'Never provide values, hits or conclusions. '
)
_READ_HEADER = (
    '{"source":"admet","field":"...","positions":[],"endpoints":[],'
    '"scope":"existing","remaining":""}. Return the matching field, exact endpoint IDs and '
    '1-based positions in the requested table display order; the server supplies the values. '
)
READ_ARGUMENTS = (
    _READ_HEADER +
    'For a pair difference, positions may be [] when no display order is specified and the pair is uniquely '
    'identified by the arithmetic roles or by the only two rows. '
    'Choose value for numbers alone (including missing columns), explain for meanings. '
    'A value read never includes comparisons. For relative magnitude or ties choose compare. '
    'For which row has the largest or smallest value use field "highest" or "lowest" respectively, '
    'with one endpoint. Supply the complete set to search (positions:[] for all), never guess the winner. '
    'For a ranked list use compare. ALWAYS include directions, one per column. A single '
    'numeric sort requires directions:["higher"] (largest first) or ["lower"] (smallest first). '
    'Resolve corrections by the final requested order. If keeping or reversing an order, use '
    'previous_operation.directions and the focused endpoint to compute the new direction. '
    'Never reverse row IDs in place of sorting the values. Use ["unspecified"] to compare in the '
    'specified row order, even when identifying the larger value. '
    'For a follow-up about an implied outcome of the focused row, use assess_outcome with judgment, '
    'positions:[] and endpoints:[] to inherit focus. For a singular reference after ranking use '
    'leading_positions. If asking about the group supply all requested positions. '
    'Use screening for the recorded cutoff, whether a row crossed it, or its distance from the line. '
    'This checks each requested endpoint against its own original threshold, never a second candidate. '
    'It includes the score and hit status. Do not supply values, thresholds or hits. '
    + _CLASSIFICATION_READ +
    'A question asking what decision the evidence supports is an ADMET read, even if every value is known. '
    'For a batch use assess_safety for conclusions about human safety or clinical use, '
    'assess_experiment for whether existing predictions support deciding what to test next or what '
    'evidence is missing. Include the requested endpoints, or inherit the last displayed criteria. '
    'These are single interpretations including limitations. Do not add judgment or a separate task. '
    'For other actual outcomes choose assess_outcome with judgment, a short verbatim outcome phrase. '
    'When several criteria should hold SIMULTANEOUSLY, use assess_joint with directions, '
    'even if the question says prioritize, screen or rank. This compares all criteria without weights. '
    'Never treat mention order as priority. Use assess_priority only for a single criterion or '
    'explicit precedence (one criterion breaks ties on another). Use assess_priority_basis only '
    'to discuss whether priorities can be inferred. Use all intended endpoint IDs '
    'and add directions in the same order ("higher" or "lower" only for an expressed preference, '
    '"unspecified" otherwise). If the user limits the basis of the judgment to one endpoint, use only it. '
    'Never add a desirable endpoint as if the user had requested it. Do not propose scores or conclusions. '
    'For each endpoint described indirectly, include endpoint_refs, an object mapping its ID to the '
    'verbatim words naming that criterion. An outcome being judged is not an extra requested predictor. '
    'Decide how many orderings are requested. A single list ordered by primary and secondary keys '
    'requires assess_priority with directions. For joint preferences without precedence choose '
    'assess_joint, including when changing from ordered to equal criteria. If explicitly keeping '
    'the same directions copy previous_operation.directions aligned to the focused endpoint IDs. '
    'Only for independent per-column lists or a single numeric ordering use compare: lower for ascending '
    'and higher for descending. Include every requested row using original positions, never pre-sort them. '
    'Keeping original row numbers is part of this same operation; leave remaining empty. '
    'Ordering alone never asks for subtraction. If the user wants the gap as well as the winner, '
    'choose a difference field: it already returns the winner. For a numeric read that also asks '
    'for interpretation, meaning or causes, add include_explanation:true. Do not drop either request. '
    'For signed change, choose subtract and add two named integer row references to this JSON: '
    'minuend (the value from which another is taken, the final value for a change) and '
    'subtrahend (the amount taken away, the starting value for a change). '
    'The server calculates minuend minus subtrahend. Assign the roles by meaning independently of '
    'which row is mentioned or displayed first. Leave uncertain roles null. Each endpoint in this read '
    'uses the same two roles; leave them null if the requested directions differ across endpoints. '
    'Resolve row, endpoint and operation independently. Use focus only for omitted selections. '
    'When a new endpoint replaces the previous one, select only the new endpoint, even for the same '
    'operation. Return endpoints:[] for an implicit continuation. previous_operation is historical: reuse it only '
    'when the current question also omits the action. An explicit new request replaces that operation. '
    'Include all positions for the whole batch. '
    'Leave ambiguous singular references empty. Never turn a rerun or a new molecule into a read. '
    'One read can cover a numerical comparison AND its implications. Before choosing the field, '
    'check both parts independently: any request for the numerical gap between two scores needs '
    'absolute_difference (subtract when signed); if asked what the scores prove, ALSO include judgment '
    'quoting the exact outcome phrase from the user. assess_outcome alone does not give a gap. '
    'With both parts, return ONE difference field with judgment, remaining:"". '
    'Do not write any answer in arguments. '
    'For classification questions about several rows of the SAME endpoint, choose one screening read '
    'covering all requested rows. If any clause asks about an event rate, use inference:"probability" '
    'which also covers certainty of harm or safety. Set subject_ref and cutoff_ref to strings, "" if absent. '
    'A reported score is an observation. A number used as a boundary for a comparison is a cutoff. '
    'Copy that boundary into cutoff_ref even when another row reports a score. '
    'The server checks the numbers against each original row. ')

# The consultation path can quote a simple record. Detailed operations are
# resolved separately by read_displayed_result before entering general chat.
READ_INSTRUCTION = (
    'For a simple ADMET read, return finish/chat with text containing only ' + _READ_HEADER +
    'Use value for scores, explain for interpretation, screening for recorded thresholds. '
    'Use admet_reads.focus only for an implicit reference. Do not guess missing columns or row IDs. '
    'Within a finish/chat proposal remaining is always "". '
    + ENDPOINT_READ_ARGUMENTS + RISK_READ_ARGUMENTS
)


# A score and an event rate can occur together. A percentage is never a raw
# predictor score. Exclude embedded identifiers, including molecular ring numbers.
_SCORE = re.compile(r'(?<![A-Za-z0-9_.])[+-]?(?:\d*\.\d+|[01])(?:[eE][+-]?\d+)?(?![A-Za-z0-9_]|\.\d|\s*[%％])')


def score_references(question):
    from .contracts.displayed_row import _PREDICTION_ROW
    from .property_constraints import ph_value_offsets
    text = _PREDICTION_ROW.sub(' ', question)
    conditions = ph_value_offsets(text)
    return [match[0] for match in _SCORE.finditer(text) if match.start() not in conditions]


def screening_references(question, row_count, positions, endpoints, cutoff_ref):
    """Bind verbatim score and cutoff tokens to explicit rows, never to model ordering."""
    from .contracts.displayed_row import row_reference_spans

    numbers = score_references(question)
    if cutoff_ref and cutoff_ref not in numbers:
        raise ValueError('请核对问题中引用的筛查阈值。')
    if not numbers:
        return {}
    ambiguous = '请分别确认引用分数对应的候选和端点。'
    if len(positions) == 1 or row_count == 1:
        groups = {positions[0] if positions else 1: numbers}
    else:
        groups = {}
        for rows, fragment in row_reference_spans(question, row_count):
            tokens = score_references(fragment)
            if not tokens:
                continue
            if len(rows) != 1 or rows[0] not in positions or rows[0] in groups:
                raise ValueError(ambiguous)
            groups[rows[0]] = tokens
        # Unowned tokens and repeated cutoff literals cannot be assigned
        # safely from one cutoff_ref. Pi can instead split the claims.
        if sum(map(len, groups.values())) != len(numbers) or numbers.count(cutoff_ref) > 1:
            raise ValueError(ambiguous)

    result = {}
    for position, tokens in groups.items():
        cutoff = None
        if cutoff_ref in tokens:
            tokens.remove(cutoff_ref)
            cutoff = float(cutoff_ref)
        if tokens and (len(tokens) != 1 or len(endpoints) != 1):
            raise ValueError(ambiguous)
        result[position] = (float(tokens[0]) if tokens else None, cutoff)
    return result


def valid_admet_read(read):
    return (set(read) - {'selection_ref', 'pronoun_ref', 'inference', 'subject_ref', 'cutoff_ref',
                         'minuend', 'subtrahend', 'full_precision', 'values_only',
                         'include_explanation', 'model_source_ref', 'judgment', 'directions', 'endpoint_refs'}
            == {'source', 'field', 'positions', 'endpoints', 'scope', 'remaining'}
            and read['source'] == 'admet' and read['field'] in READ_FIELDS
            and ('selection_ref' not in read or read['field'] == 'value' and isinstance(read['selection_ref'], str)
                 and 0 < len(read['selection_ref'].strip()) <= 100 and bool(read['positions']))
            and ('pronoun_ref' not in read or read['pronoun_ref'] == 'I')
            and ('inference' not in read or read['field'] == 'screening'
                 and read['inference'] in ('outcome', 'probability', 'validation') and 'subject_ref' in read)
            and ('cutoff_ref' not in read or 'inference' in read and isinstance(read['cutoff_ref'], str)
                 and len(read['cutoff_ref']) <= 40
                 and (not read['cutoff_ref'] or _SCORE.fullmatch(read['cutoff_ref']) is not None))
            and (read['field'] not in SUMMARY_FIELDS or read['endpoints'] == [])
            and (read['field'] != 'risk_flags' or 'subject_ref' in read)
            and ('subject_ref' not in read or read['field'] in ('screening', *SUMMARY_FIELDS, 'value')
                 and isinstance(read['subject_ref'], str) and read['subject_ref'] == read['subject_ref'].strip()
                 and len(read['subject_ref']) <= 80)
            and ('judgment' not in read or read['field'] in ('assess_outcome', 'compare', *EXTREMA, *PAIR_DIFFERENCES)
                 and isinstance(read['judgment'], str) and 0 < len(read['judgment']) <= 180)
            and ('directions' not in read or read['field'] in ('compare', *PRIORITY_READS)
                 and isinstance(read['directions'], list) and isinstance(read['endpoints'], list)
                 and len(read['directions']) == len(read['endpoints'])
                 and all(d in ('higher', 'lower', 'unspecified') for d in read['directions']))
            and all(read.get(role) is None or type(read[role]) is int for role in ('minuend', 'subtrahend'))
            and all(type(read.get(option, False)) is bool
                    for option in ('include_explanation', 'full_precision', 'values_only'))
            and ('model_source_ref' not in read or isinstance(read['model_source_ref'], str)
                 and 0 < len(read['model_source_ref'].strip()) <= 180)
            and read['scope'] in ('current', 'existing') and isinstance(read['remaining'], str)
            and isinstance(read['positions'], list) and all(type(i) is int for i in read['positions'])
            and isinstance(read['endpoints'], list)
            and all(isinstance(key, str) and _ENDPOINT.fullmatch(key) for key in read['endpoints'])
            and ('endpoint_refs' not in read or isinstance(read['endpoint_refs'], dict) and all(
                key in read['endpoints'] and isinstance(term, str) and 0 < len(term.strip()) <= 180
                for key, term in read['endpoint_refs'].items())))


_KNOWN = {
    'DILI': ('classification', '药物性肝损伤', '-'),
    'hERG': ('classification', 'hERG 通道阻断', '-'),
    'BBB_Martins': ('classification', '血脑屏障通透性', '-'),
    'Bioavailability_Ma': ('classification', '口服生物利用度', '-'),
    'Solubility_AqSolDB': ('regression', '水溶解度', 'log(mol/L)'),
    'Half_Life_Obach': ('regression', '半衰期', 'hr'),
}


_CLASSIFICATION_LIMITS = {
    'BBB_Martins': '该分数不代表实测通透率，也不能直接推断人体脑暴露。'
                   '本次未评估模型适用域，需结合转运体信息和血脑屏障相关实验核实。',
    'Bioavailability_Ma': '该分数不能直接当作口服生物利用度百分比，实际生物利用度需由药代实验测定。',
}


def _rows(evidence, session_id):
    if (not session_id or not isinstance(evidence, dict) or evidence.get('session_id') != session_id
            or not evidence.get('trace_id')):
        return []
    rows = evidence.get('candidates')
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not row.get('canonical_smiles') for row in rows):
        return []
    return rows


def _prediction(row):
    if any(isinstance(source, dict) and source.get('tool_name') == 'admet_predictor'
           and source.get('evidence_id') for source in row.get('sources', [])):
        return row.get('admet') or {}
    return {}


def _risk_names(prediction):
    """Old reports can have a complete flag list without any stored scores."""
    names, count = prediction.get('risk_names'), prediction.get('risk_count')
    if (isinstance(names, list) and type(count) in (int, float) and count == len(names)
            and all(isinstance(name, str) and name.strip() and len(name) <= 160 for name in names)):
        return names
    return None


def admet_read_catalog(evidence, session_id):
    rows = _rows(evidence, session_id)
    endpoints, risk_positions = set(), []
    for i, row in enumerate(rows, 1):
        prediction = _prediction(row)
        if _risk_names(prediction) is not None:
            risk_positions.append(i)
        endpoints.update(prediction.get('endpoints', {}))
        endpoints.update(prediction.get('invalid_endpoints', []))
        if isinstance(prediction.get('dili_risk'), dict):
            endpoints.add('DILI')
    if not endpoints and not risk_positions:
        return None
    saved = evidence.get('read_focus', {})
    version = _prediction(rows[0]).get('model_version')
    if (not saved and len(rows) > 1 and len(endpoints) > 1 and isinstance(evidence.get('query'), str)
            and version and all(_prediction(row).get('model_version') == version for row in rows)):
        # Older batch receipts predate read_focus. Recover only the columns
        # named on that receipt when every candidate shares a verified model version.
        from src.agent.planning.request_parsing import positive_intent_text
        query = evidence['query']
        requested, _, _ = bind_admet_endpoints(endpoints, [], query, positive_intent_text(query), {}, None, None)
        if len(requested) > 1 and set(requested) <= endpoints:
            saved = {'positions': list(range(1, len(rows) + 1)), 'endpoints': requested}
    previous = {k: saved[k] for k in ('field', 'minuend', 'subtrahend', 'directions') if k in saved}
    view = evidence.get('source_view')
    if (isinstance(view, dict) and view.get('show') in ('name', 'version', 'both')
            and isinstance(view.get('positions'), list) and view['positions']
            and all(type(p) is int and 1 <= p <= len(rows) for p in view['positions'])):
        previous['source_view'] = {'show': view['show'], 'positions': view['positions']}
    return {'rows': [{'position': i, 'smiles': row['canonical_smiles']} for i, row in enumerate(rows, 1)],
            **({'risk_positions': risk_positions} if risk_positions else {}),
            'endpoints': sorted(endpoints), 'focus': {k: saved[k] for k in ('positions', 'endpoints', 'leading_positions') if k in saved},
            'previous_operation': previous}


def _column_pattern(names):
    pattern = '|'.join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    return re.compile(r'(?<![A-Za-z0-9_])(?:' + pattern + r')(?![A-Za-z0-9_])', re.I)


ENDPOINT_REFERENCE = _column_pattern(set(ENDPOINT_ALIASES).union(ENDPOINT_ALIASES.values()))
_QUOTED_NUMBER = re.compile(
    r'\s*(?:[=:：]|为|是)?\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?)(?![A-Za-z0-9_]|\.\d|\s*[%％])')


def endpoint_quotes(question, endpoints):
    """Bind adjacent numeric literals to column IDs, independently of Pi's column order."""
    names = {**ENDPOINT_ALIASES, **{key.casefold(): key for key in endpoints}}
    quotes = {}
    for column in _column_pattern(names).finditer(question):
        key = names[column[0].casefold()]
        match = _QUOTED_NUMBER.match(question, column.end())
        if key in endpoints and match:
            value = float(match[1])
            if key in quotes and quotes[key] != value:
                raise ValueError(f'请核对同一端点 {key} 引用的多个数值。')
            quotes[key] = value
    return quotes


def bind_admet_endpoints(catalog, proposed, query, positive, refs, judgment, directions):
    """Bind criteria to the requested evidence, separately from the outcome it might support."""
    names = {**ENDPOINT_ALIASES, **{key.casefold(): key for key in catalog}}
    # A requested ID may be missing from the record. Bind its literal mention
    # just like a published column, without adding any value to the evidence.
    for key in proposed:
        names.setdefault(key.casefold(), key)
    proposed = [names.get(key.casefold(), key) for key in proposed]
    refs = {names.get(key.casefold(), key): term for key, term in refs.items()}
    matcher = _column_pattern(names)
    basis = positive.replace(judgment, '') if judgment else positive
    explicit = [names[m[0].casefold()] for m in matcher.finditer(basis)]
    excluded = {names[m[0].casefold()] for m in matcher.finditer(query)} - set(explicit)
    overlap = set(explicit).intersection(proposed)
    bound, unresolved = [], []
    for key in proposed:
        if key in excluded:
            continue
        term = refs.get(key)
        if term and term not in basis:
            if not (term in query and (term not in positive or judgment and term in judgment)):
                unresolved.append(key)
        elif term and matcher.fullmatch(term) and names[term.casefold()] != key:
            unresolved.append(key)
        elif not term and explicit and key not in explicit:
            if overlap:
                unresolved.append(key)
        else:
            bound.append(key)
    # Explicit column order belongs to the user. Preserve Pi's ordering
    # when a preference vector or indirect criteria carry extra meaning.
    if directions is None and set(bound).issubset(explicit):
        selected = list(dict.fromkeys(explicit))
    else:
        selected = list(dict.fromkeys([*bound, *explicit]))
    return selected, unresolved, directions if selected == proposed else None


def endpoint_explanation(key, kind):
    name = _KNOWN.get(key, (None, key, None))[1]
    if kind == 'classification':
        return f'{name}的分类分数是模型输出。' + _CLASSIFICATION_LIMITS.get(key, '')
    return f'{name}的回归值是模型对该端点的数值估计，实验测量需要单独核实。'


def endpoint_value(name, detail):
    """Read a finite endpoint value only on the declared scale and task type."""
    if not isinstance(detail, dict):
        return None
    value, unit, kind = detail.get('value'), detail.get('unit'), detail.get('task_type')
    if type(value) not in (int, float) or not math.isfinite(value) or not isinstance(unit, str):
        return None
    if kind not in ('regression', 'classification') or (kind == 'classification' and not 0 <= value <= 1):
        return None
    known = _KNOWN.get(name)
    if known and (kind != known[0] or not (
            unit == known[2] or kind == 'classification' and unit == 'probability')):
        return None
    if name == 'Half_Life_Obach' and value < 0:
        return None
    return value


def solubility_prediction_comparison(evidence, session_id, requested):
    """Rank only a complete, ordered set of accepted ADMET-AI observations."""
    rows = _rows(evidence, session_id)
    if len(rows) < 2 or [row['canonical_smiles'] for row in rows] != requested:
        return None
    key = 'Solubility_AqSolDB'
    values = [endpoint_value(key, _prediction(row).get('endpoints', {}).get(key)) for row in rows]
    if None in values:
        return None
    readings = '、'.join(f"`{s}`（{v:.6g}）" for s, v in zip(requested, values)) + ' log(mol/L)。'
    highest = max(values)
    leaders = [i for i, v in enumerate(values, 1) if v == highest]
    if len(leaders) != 1:
        return dict(status='partial', leading_positions=[],
                    content=readings + '最高预测值相同，无法确认唯一领先者。这些是模型预测值。')
    winner = requested[leaders[0] - 1]
    rank = '更高' if len(rows) == 2 else '最高'
    return dict(status='completed', leading_positions=leaders, content=readings +
                f'按模型预测，`{winner}` 的水溶解度{rank}。这些数值未经实测验证，'
                '本次未评估模型适用域，也未指定 pH 等测量条件。')


def _screening_result(detail, value):
    threshold, hit = detail.get('threshold'), detail.get('hit')
    if (detail['task_type'] != 'classification' or detail['unit'] not in ('-', 'probability')
            or type(threshold) not in (int, float) or not 0 <= threshold <= 1
            or hit is not (value >= threshold)):
        return None
    distance = abs(Decimal(str(value)) - Decimal(str(threshold)))
    relation = ('高于' if hit else '低于') if distance else '等于'
    margin = f'，相差 {distance:f}' if distance else ''
    return f"{relation}筛查阈值 {threshold}{margin}，{'命中' if hit else '未命中'}。"


def default_pair_order(operation, row_count, minuend, subtrahend, referenced_rows=()):
    """With no requested display order, show a uniquely bound pair in original table order."""
    if operation == 'subtract' and type(minuend) is int and type(subtrahend) is int:
        return sorted((minuend, subtrahend))
    if operation == 'absolute_difference':
        selected = sorted(set(referenced_rows))
        if len(selected) == 2:
            return selected
        if row_count == 2:
            return [1, 2]
    return []


def _frontier(keys):
    """Indices for which no other row is at least as good everywhere and better somewhere."""
    return [i for i, row in enumerate(keys)
            if not any(other != row and all(a <= b for a, b in zip(other, row)) for other in keys)]


def _joint_selection(keys, positions, rows, directions):
    indices = _frontier(keys)
    selected = [positions[i] for i in indices]
    names = '、'.join(rows[pos - 1]['canonical_smiles'] for pos in selected)
    if len(indices) == 1:
        if directions == ['lower', 'lower']:
            reason = '在两项预测值上均不高于其他候选'
        else:
            reason = '在所选各项上均不劣于其他候选'
        note = f'{names} {reason}，可按所给规则优先复核。'
    elif len({keys[i] for i in indices}) == 1:
        note = f'{names} 的各项预测值相同，按所给规则并列。'
    else:
        note = f'{names} 的预测值存在权衡。没有一个候选在所有指标上同时占优，无法确定唯一优先项。'
    return selected, note


def _interpret_panel(operation, scores, missing):
    notes = []
    if not missing and 'DILI' in scores and 'hERG' in scores:
        risks = list(zip(scores['DILI'], scores['hERG']))
        keys = [(dili[0], herg[0]) for dili, herg in risks]
        if len({keys[i] for i in _frontier(keys)}) > 1:
            notes.append('较低的 DILI 和较低的 hERG 分数落在不同候选上，两项之间存在权衡。')
    if operation == 'assess_safety':
        notes.append('这些模型预测不能确定哪个候选在人体中更安全，也不能作为临床用药依据。'
                     '还需核对模型适用域、暴露、药代和毒理实验数据。')
    else:
        notes.append('仅凭这些模型预测不能确定实验先后，还需明确验证目标、取舍标准和已有实验数据。')
        if 'hERG' in scores:
            notes.append('hERG 分数需结合通道抑制实验与暴露水平核对。')
        if 'DILI' in scores:
            notes.append('肝损伤预测需结合肝毒性和代谢相关证据验证。')
    return notes


def _producer(prediction, display):
    """Only accepted ADMET-AI records can supply the producer, never a chat proposal."""
    if not prediction:
        return '缺少可核对的预测模型记录。', False
    if display == 'name':
        return '预测模型为 ADMET-AI。', True
    version = prediction.get('model_version')
    label = 'ADMET-AI ' if display == 'both' else ''
    if not version:
        return f'{label}记录中缺少模型版本。', False
    return f'预测模型版本为 {label}{version}。', True


def read_admet_evidence(evidence, session_id, *, operation, endpoints, positions, minuend=None, subtrahend=None,
                        include_explanation=False, quoted_values=None, full_precision=False, values_only=False,
                        judgment=None, directions=None, source_display=None, inference=None, screening_refs=None,
                        prior_content=None):
    """Render trusted endpoint values. Arguments describe what to read; they carry no measurements."""
    rows = _rows(evidence, session_id)
    if not rows:
        return {'content': '无法核对本轮候选的 ADMET 预测记录。', 'status': 'not_calculated'}
    if (operation not in READ_FIELDS or not isinstance(endpoints, list)
            or (endpoints if operation in SUMMARY_FIELDS else not endpoints and operation != 'model_source')
            or any(not isinstance(key, str) or not _ENDPOINT.fullmatch(key) for key in endpoints)):
        return {'content': '请指定要查看的 ADMET 端点。', 'status': 'needs_clarification'}
    if operation == 'model_source' and not source_display:
        return {'content': '请确认要查看预测模型名称还是版本。', 'status': 'needs_clarification'}
    if positions == []:
        positions = default_pair_order(operation, len(rows), minuend, subtrahend)
    if not isinstance(positions, list) or any(type(i) is not int or not 1 <= i <= len(rows) for i in positions):
        return {'content': f'本批有 {len(rows)} 个候选，请核对编号。', 'status': 'needs_clarification'}
    if operation in PAIR_DIFFERENCES and (len(positions) != 2 or positions[0] == positions[1]):
        return {'content': '请指定求差的两个不同候选及其顺序。', 'status': 'needs_clarification'}
    if operation == 'subtract' and (type(minuend) is not int or type(subtrahend) is not int
                                    or {minuend, subtrahend} != set(positions)):
        return {'content': '请说明从哪个候选的值中减去哪一个。', 'status': 'needs_clarification'}
    if operation in EXTREMA and len(endpoints) != 1:
        return {'content': '请指定用于比较高低的一个端点。', 'status': 'needs_clarification'}
    if not positions and len(rows) > 1 and operation not in ('compare', *EXTREMA, *ASSESSMENTS):
        return {'content': '想查看本批的哪个候选？请提供编号或结构。', 'status': 'needs_clarification'}
    positions = list(dict.fromkeys(positions or range(1, len(rows) + 1)))
    if not any(_prediction(rows[i - 1]) for i in positions):
        return {'content': '无法核对所选候选的 ADMET 预测记录。', 'status': 'not_calculated'}
    if operation in ('compare', *EXTREMA, *PRIORITY_READS) and len(positions) < 2:
        return {'content': '比较需要至少两个候选。', 'status': 'needs_clarification'}

    lines, missing, disputed = [], False, False
    scores = {key: [] for key in endpoints}
    explanations = {}
    explain = operation == 'explain' or include_explanation
    row_blocks = {}
    selected = []
    for i in positions:
        row = rows[i - 1]
        subject = row['canonical_smiles']
        prediction = _prediction(row)
        score, cutoff = (screening_refs or {}).get(i, (None, None))
        version = prediction.get('model_version')
        start = len(lines)
        lines.append(f'候选 {i} `{subject}`')
        if source_display:
            if any(key not in prediction.get('endpoints', {}) for key in endpoints):
                lines.append('缺少对应端点的模型来源记录。')
                missing = True
            else:
                producer, complete = _producer(prediction, source_display)
                lines.append(producer)
                missing |= not complete
            if operation == 'model_source':
                continue
        if operation == 'invalid_endpoints':
            invalid = prediction.get('invalid_endpoints')
            if not isinstance(invalid, list) or not all(isinstance(k, str) and _ENDPOINT.fullmatch(k) for k in invalid):
                lines.append('缺少可核对的端点有效性记录。')
                missing = True
            elif invalid:
                lines.append('模型输出超出物理范围，预测不可用：' + '、'.join(invalid) + '。')
            else:
                lines.append('未记录超出物理范围的端点。')
        elif operation == 'risk_flags':
            names = _risk_names(prediction)
            if names is None:
                lines.append('无法核对该候选的完整风险提示。')
                missing = True
            else:
                lines.append('ADMET 风险筛查分类端点的阈值命中：' + ('、'.join(names) or '无') + '。')
                if not prediction.get('endpoints') and not prediction.get('dili_risk'):
                    lines.append('这份摘要未保存可核对的分数和阈值。')
        for key, values in scores.items():
            records = prediction.get('endpoints', {})
            detail = records.get(key)
            # Old summaries support this check only. Never substitute them in a comparison.
            if operation == 'screening' and key == 'DILI' and key not in records:
                legacy = prediction.get('dili_risk')
                if isinstance(legacy, dict):
                    detail = dict(legacy, task_type='classification', unit='-')
            value = endpoint_value(key, detail)
            if key in prediction.get('invalid_endpoints', []):
                lines.append(f'{key} 的模型输出超出物理范围，预测不可用。')
                missing = True
            elif value is None:
                if not records and not prediction.get('dili_risk') and _risk_names(prediction) is not None:
                    lines.append(f'{key} 未返回可核对的预测值。这份摘要未保存分数和阈值。')
                else:
                    lines.append(f'{key} 未返回可核对的预测值。')
                missing = True
            else:
                kind, unit = detail['task_type'], detail['unit']
                quote = score if score is not None else (quoted_values or {}).get(key)
                raw = full_precision or (operation == 'screening' and quote is None)
                display = str(value) if raw else format(value, '.8g')
                # First-turn summaries and detailed reads have different precision.
                if not full_precision and quote is not None and quote == float(format(value, '.4g')):
                    display = format(value, '.4g')
                if cutoff is not None and detail.get('threshold') != cutoff:
                    lines.append(f'{key} 的引用数值与筛查记录不一致或记录缺失，请核对分数和阈值。')
                    missing = disputed = True
                elif quote is not None and quote not in (value, float(display)):
                    lines.append(f'{key} 的引用数值与上一轮显示值 {display} 不一致，请核对原记录。')
                    missing = disputed = True
                else:
                    values.append((value, subject, (kind, unit, version)))
                    label = '分类预测' if kind == 'classification' else '回归预测'
                    suffix = f' {unit}' if unit != '-' else ''
                    lines.append(f'{key}（{label}）为 {display}{suffix}。')
                    if operation == 'screening':
                        check = _screening_result(detail, value)
                        lines.append(check or '当前记录缺少可核对的筛查阈值或命中状态，无法判断。')
                        missing |= check is None
                if explain:
                    explanations[key] = endpoint_explanation(key, kind)
                    if kind == 'classification':
                        explanations['calibration'] = '该端点记录未提供概率校准证据，不能由此推断人体事件发生概率。'
        if operation == 'compare' and directions and len(endpoints) == 1:
            row_blocks[i] = lines[start:]
    if operation == 'model_source' and not missing and source_display != 'name' and len(positions) > 1:
        versions = {_prediction(rows[pos - 1])['model_version'] for pos in positions}
        lines.append('所选候选的模型版本相同。' if len(versions) == 1 else '所选候选使用了不同的模型版本。')
    if operation not in ('value', 'model_source', 'explain', 'assess_outcome', 'screening') and len(positions) > 1:
        for index, (key, values) in enumerate(scores.items()):
            sort_direction = directions[index] if operation == 'compare' and directions else None
            if values_only and operation not in (*EXTREMA, *PAIR_DIFFERENCES, *PRIORITY_READS) and sort_direction not in ('lower', 'higher'):
                continue
            if len(values) != len(positions):
                continue
            if len({item[2] for item in values}) > 1 or any(not item[2][2] for item in values):
                lines.append(f'{key} 的任务、单位或模型版本不同，无法直接比较。')
                missing = True
                continue
            if sort_direction in ('lower', 'higher'):
                descending = sort_direction == 'higher'
                ranked = sorted(zip(positions, values), key=lambda entry: (
                    -entry[1][0] if descending else entry[1][0], entry[0]))
                heading = f'{key} 按数值{"降序" if descending else "升序"}排序'
                if row_blocks:
                    selected = [p for p, item in ranked if item[0] == ranked[0][1][0]]
                    lines = [heading, *(line for position, _ in ranked for line in row_blocks[position])]
                else:
                    labels = '、'.join(f'候选 {position} `{subject}`' for position, (_, subject, _) in ranked)
                    lines.append(f'{heading}：{labels}。')
                continue
            if operation in PAIR_DIFFERENCES:
                numbers = {position: Decimal(str(item[0])) for position, item in zip(positions, values)}
                if operation == 'subtract':
                    label = f'记录值差（第 {minuend} 项 − 第 {subtrahend} 项）'
                    delta = numbers[minuend] - numbers[subtrahend]
                else:
                    label = '记录值的绝对差'
                    delta = abs(numbers[positions[0]] - numbers[positions[1]])
                unit = values[0][2][1]
                suffix = f' {unit}' if unit not in ('-', 'probability') else ''
                displayed = format(delta, 'g' if full_precision else '.8g') if delta else '0'
                lines.append(f'{key} {label} = {displayed}{suffix}。')
                if values_only:
                    continue
            low = min(value for value, _, _ in values)
            high = max(value for value, _, _ in values)
            if operation in EXTREMA:
                target, label = (high, '最高') if operation == 'highest' else (low, '最低')
                selected = [p for p, item in zip(positions, values) if item[0] == target]
                names = '、'.join(rows[p - 1]['canonical_smiles'] for p in selected)
                tie = '并列' if len(selected) > 1 else ''
                lines.append(f'{key} {tie}{label}为 {names}。')
            elif low == high:
                lines.append(f'{key} 的记录值相同。')
            else:
                minima = '、'.join(s for value, s, _ in values if value == low)
                maxima = '、'.join(s for value, s, _ in values if value == high)
                lines.append(f'{key} 最高为 {maxima}，最低为 {minima}。')
    if operation == 'value' and len(scores) > 1 and not missing:
        lines.append('所请求的端点均已返回。')
    if operation == 'risk_flags':
        lines.append('这是模型预测的筛查提示，不能证明该分子在人体中有或没有毒性。')
    lines.extend(explanations.values())
    if inference and operation == 'screening' and any(scores.values()):
        lines.append('筛查结果是模型预测，不能证明所问事件一定会发生或不会发生。')
        if scores.get('hERG'):
            lines.append('不能据此排除心脏毒性，还需结合暴露水平和相关实验。')
        if inference == 'probability':
            lines.append('记录中没有概率校准证据，不能将分类分数直接当作人体事件发生概率或模型置信度。')
        if inference == 'validation':
            lines.append('验证时要核对模型适用范围、剂量和暴露，并结合端点对应的实验与临床证据。')
            if 'DILI' in scores:
                lines.append('肝损伤风险可结合肝细胞毒性、代谢稳定性与相关机制实验评估。')
    if include_explanation and explanations and len(positions) > 1:
        lines.append('单凭这些预测值无法确定候选差异的成因或分子机制。')
    if judgment or operation == 'assess_outcome':
        # If Pi separated the interpretation from the comparison, render
        # the same evidence block just once within this reply.
        if (prior_content and operation == 'assess_outcome' and not missing
                and prior_content.splitlines()[:len(lines)] == lines):
            lines.clear()
        comparison = '和候选间的直接比较' if len(positions) > 1 else ''
        lines.append(f'关于“{judgment}”，不能仅凭这些 ADMET 预测得出结论。'
                     f'当前表缺少针对所问结局的实测数据{comparison}。')
    elif operation in CONTEXT_READS:
        lines.extend(_interpret_panel(operation, scores, missing))
        missing = True
    elif operation in PRIORITY_READS:
        if missing:
            lines.append('当前证据不足以排定验证先后，需补齐各候选可直接比较的优先指标。')
        elif (not directions or len(directions) != len(endpoints)
              or any(d not in ('higher', 'lower') for d in directions)):
            missing = operation != 'assess_priority_basis'
            lines.append('这些预测可以支持初筛比较。要定出唯一顺序，还需明确各指标希望更高还是更低的方向；'
                         '要确认实际优劣，则缺少同条件下的实测数据。')
        else:
            keys = [tuple(-scores[key][i][0] if direction == 'higher' else scores[key][i][0]
                          for key, direction in zip(endpoints, directions)) for i in range(len(positions))]
            if operation == 'assess_joint':
                selected, note = _joint_selection(keys, positions, rows, directions)
                lines.append(note)
            else:
                criteria = '，再按'.join(f'{key} ' + ('从高到低' if direction == 'higher' else '从低到高')
                                        for key, direction in zip(endpoints, directions))
                best = min(keys)
                selected = [position for position, key in zip(positions, keys) if key == best]
                grouped = groupby(sorted(range(len(positions)), key=keys.__getitem__), key=keys.__getitem__)
                order = [' 并列 '.join(f'候选 {positions[i]} {rows[positions[i] - 1]["canonical_smiles"]}'
                                     for i in tied) for _, tied in grouped]
                lines.append(f'若按{criteria}，模型指标支持的初筛顺序为 ' + ' → '.join(order)
                             + '。实际表现还需实测验证。')
        if operation == 'assess_joint':
            lines.append('初筛依据为模型预测，不能证明人体安全性，还需结合实验验证。未重新预测。')
    answer = {'content': '\n'.join(lines), 'status': 'partial' if missing else 'completed', 'reused_evidence': evidence}
    # Preserve the legacy status for a missing half-life. An explicitly
    # out-of-range prediction is a recorded result and stays partial.
    if (operation == 'value' and endpoints == ['Half_Life_Obach'] and len(positions) == 1
            and not scores['Half_Life_Obach'] and not disputed
            and 'Half_Life_Obach' not in _prediction(rows[positions[0] - 1]).get('invalid_endpoints', [])):
        answer['status'] = 'not_calculated'
    if selected and not missing:
        answer['leading_positions'] = selected
    if disputed and inference:
        answer['disputed_score'] = True
    return answer
