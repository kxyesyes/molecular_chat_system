"""Bounded, socket-local descriptor context; never infer numbers from prose.

Single-molecule and batch follow-ups use verified records from the prior turn.
"""
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .scientific_obligations import ScientificPlan

from src.agent.planning.request_parsing import positive_intent_text, restricted_properties
from src.agent.property_constraints import LIPINSKI_LIMITS, finite_number, lipinski_checks
from src.agent.contracts.displayed_row import descriptor_positions


def _adjacent_molecule_label(query, smiles):
    """Bind a single name directly preceding the structure in a positive clause."""
    return _preceding_molecule_label(query.split(smiles, 1)[0])


def _preceding_molecule_label(prefix):
    prefix = re.sub(r'\s*[（(]\s*SMILES\s*[:：=]\s*$', '', prefix, flags=re.I)
    clause = re.split(r"[,，;；。.!！?？\n]", prefix)[-1].strip()
    if positive_intent_text(clause) != clause:
        return None
    match = re.fullmatch(
        r"(?:(?:请|现在|本次|只|仅)\s*)*"
        r"(?:计算|分析|评估|预测|使用|用|比较|对比|(?:把|将)(?:分析)?对象改为|改为)\s*"
        r"(?P<label>[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff _-]{0,79})"
        r"\s*", clause, re.I,
    )
    if match is None:
        return None
    label = match["label"].strip()
    if re.search(r"和|与|及|或|并|不是|而非|排除|\b(?:and|or|not)\b", label, re.I):
        return None
    return label


_NAMED_COMPARISON_MEMBER = re.compile(
    r'(?:^\s*(?:请)?(?:比较|对比)|(?<=）)\s*(?:和|与|、))\s*'
    r'(?P<label>[\w-]{1,80})\s*（\s*(?:SMILES\s*[:：=]\s*)?(?P<smiles>[!-~]+?)\s*）', re.I)


def descriptor_context(history, session_id):
    """Return the current molecule and its ordered batch from the last turn."""
    from .property_rows import table_identity
    previous = history[-1] if history else {}
    context = previous.get('descriptor_carry', previous)
    records = {}
    for field in ('property_evidence', 'batch_property_evidence'):
        record = context.get(field)
        if (session_id and isinstance(record, dict) and record.get('session_id') == session_id
                and record.get('trace_id') and table_identity(record)):
            records[field] = record
    if records:
        records['descriptor_metric'] = context.get('descriptor_metric')
    return records


def comparison_columns(text):
    from src.agent.contracts.descriptor_request import explicit_descriptor_metrics

    fields = {'molecular_weight' if key == 'mw' else key for key in explicit_descriptor_metrics(text)}
    if re.search(r'摩尔质量|\b(?:mass|weight|Da)\b|g\s*/\s*mol', text, re.I):
        fields.add('molecular_weight')
    return fields


def comparison_field_supported(query, field):
    """Guard against unsupported quantities. A named column may be background."""
    from src.agent.contracts.descriptor_request import UNREVIEWED_METRICS

    text = positive_intent_text(query)
    return field in comparison_columns(text) or not any(
        pattern.search(text) for _, pattern in UNREVIEWED_METRICS)


def valid_recorded_pair(query, args, size):
    if set(args) != {'field', 'rows', 'unit'}:
        return False
    field, rows = args['field'], args['rows']
    return (field in ('logp', 'molecular_weight')
            and args['unit'] in (('logP',) if field == 'logp' else ('Da', 'g/mol'))
            and type(rows) is list and len(rows) == 2 and rows[0] != rows[1]
            and all(type(i) is int and 1 <= i <= size for i in rows)
            and comparison_field_supported(query, field))


def literal_subtraction(text, count, verified_operands=()):
    """Resolve a written subtraction operator only when both operands are grounded."""
    from src.agent.contracts.displayed_row import separate_row_subtraction
    _, literal = separate_row_subtraction(text, count)
    operator = re.search(r'减去?|−|(?<=\s)-(?=\s)|\b(?:minus|subtract)\b', text, re.I)
    if operator and literal is None:
        left, right = text[:operator.start()], text[operator.end():]
        if operator[0].lower() == 'subtract':
            parts = re.split(r'\bfrom\b', right, maxsplit=1, flags=re.I)
            if len(parts) == 2:
                right, left = parts
        def operands(part):
            found = descriptor_positions(part, count)
            for quote, position in verified_operands:
                if quote in part and position not in found:
                    found.append(position)
            return found
        a, b = operands(left), operands(right)
        if len(a) == len(b) == 1:
            literal = (a[0], b[0])
    return literal, operator


def subtraction_rows(query, count, positions, roles=None, *, verified_operands=(), reviewed=False):
    """Bind a signed change independently of table order. None denotes an absolute gap."""
    if verified_operands and roles is None:
        return None
    text = positive_intent_text(query)
    if not verified_operands and re.search(r'绝对(?:值|差)|\babsolute\b', text, re.I):
        return None
    literal, operator = literal_subtraction(text, count, verified_operands)
    if literal and roles and literal != roles:
        raise ValueError('conflicting_subtraction_roles')
    pair = literal or roles
    # The two Pi interpretations already agreed on the operation and both roles.
    # Keep literal arithmetic as a consistency check, even on a reviewed request.
    if not (operator or verified_operands or reviewed or re.search(r'有符号|\bsigned\b', text, re.I)):
        return None
    if not pair or len(set(pair)) != 2 or set(pair) != set(positions):
        raise ValueError('unbound_subtraction_roles')
    return pair


def descriptor_difference(batch, choice, query):
    """Render only the two bound rows and the requested unit from verified measurements."""
    from decimal import Decimal

    field = choice['field']
    try:
        signed = subtraction_rows(query, len(batch['rows']), choice['rows'])
    except ValueError:
        return '请确认要从哪一项的数值中减去哪一项。', False
    first, second = (batch['rows'][index - 1] for index in signed or choice['rows'])
    if field == 'logp':
        raw = raw_descriptor_values([first, second], field)
        pair = f"{first['smiles']} 与 {second['smiles']}"
        if not raw:
            return f'{pair} 的记录只有显示值，缺少计算差值所需的原始 logP。', False
        if signed:
            return signed_descriptor_difference(signed, raw, 'logP', ''), True
        return f'{pair} 的 logP 差值为 {abs(raw[0] - raw[1]):.6g}（按原始值）。', True
    left, right = (Decimal(str(row[field])) for row in (first, second))
    molar = choice['unit'] == 'g/mol' or re.search(r'g\s*/\s*mol|每摩尔|摩尔质量', query, re.I)
    unit = ' g/mol' if molar else ' Da'
    label = '摩尔质量' if molar else '分子量'
    if signed:
        values = raw_descriptor_values([first, second], field) or (left, right)
        return signed_descriptor_difference(signed, values, label, unit), True
    gap = mass_gap((left, right), raw_descriptor_values([first, second], field), unit)
    return (f"{first['smiles']}（{left}{unit}）与 {second['smiles']}（{right}{unit}）"
            f"的计算{label}{gap}。"), True


def mass_gap(shown, raw, unit):
    """Keep the table subtraction reproducible without hiding rounding effects."""
    from decimal import Decimal
    rounded = abs(Decimal(str(shown[0])) - Decimal(str(shown[1])))
    text = f'按显示值相差 {rounded}{unit}'
    if raw:
        delta = abs(Decimal(str(raw[0])) - Decimal(str(raw[1])))
        precise = format(float(delta), '.6g')
        if Decimal(precise) != rounded:
            text += f'，按原始值相差 {precise}{unit}'
    return text


def signed_descriptor_difference(positions, values, label, unit):
    from decimal import Decimal
    delta = Decimal(str(values[0])) - Decimal(str(values[1]))
    return f'{label}（第 {positions[0]} 项 − 第 {positions[1]} 项） = {delta:.6g}{unit}。'


@dataclass(frozen=True)
class PropertyCorrection:
    original: str
    plan: 'ScientificPlan'
    position: int
    count: int
    replacement: str
    speaker: str = ''
    fragment: str = ''
    clauses: tuple[str, ...] = ()


def property_correction(query, previous, *, for_review=False):
    """Offer a repair only when one new structure completes the original descriptor request."""
    from src.agent.scientific_session.web_requirements import named_analysis_tools, readonly_operation_text
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.system.molecular_input_parser import _MARKER, parse_molecular_inputs, replace_invalid_input
    from .scientific_obligations import ScientificObligationCompiler
    original = previous.get('rejected_property', {}).get('operation')
    if (previous.get('agent_used') is not False or not original
            or positive_intent_text(original) != original or positive_intent_text(query) != query
            or named_analysis_tools(original) != ('property_calculator',) or named_analysis_tools(query)
            or not readonly_operation_text(original) or not readonly_operation_text(query)):
        return None
    from src.agent.planning.request_parsing import request_clauses
    clauses = tuple(request_clauses(original))
    # A single compiled profile cannot establish coverage of independent clauses.
    # Only offer those to a caller that will verify Pi's complete assignment.
    if len(clauses) > 1 and not for_review:
        return None
    parser = BaseMolecularTool('property-correction', '')
    try:
        replacement, = parse_molecular_inputs(query, parser)
        # A leading I can be the speaker or iodine. Only offer the alternative
        # parse for an unlabelled, isolated token. Pi must resolve it before use.
        prefix = re.match(r'^\s*I\s+(?=[A-Za-z]{2,}\b)', original)
        if prefix and (_MARKER.search(original) or len(re.findall(r'\bI\b', original)) != 1):
            return None
        source = original[prefix.end():] if prefix else original
        corrected = replace_invalid_input(source, parser, replacement.smiles)
        if not corrected:
            return None
        revised, position, rows = corrected
        positions = descriptor_positions(query, len(rows))
    except ValueError:
        return None
    if positions and positions != [position]:
        return None
    compiler = ScientificObligationCompiler()
    plan = compiler.compile_profile_offer(revised)
    fragment = ''
    if plan.status == 'rejected':
        candidate = compiler.profile_fragment_offer(plan, rows)
        if not candidate:
            return None
        plan, fragment = candidate
    if (plan.status != 'ready' or plan.required_tools != ('property_calculator',)
            or plan.smiles.splitlines() != rows):
        return None
    if prefix:
        plan = plan.model_copy(update={'original_query': prefix[0] + revised})
    return PropertyCorrection(original, plan, position, len(rows), replacement.smiles,
                              speaker='I' if prefix else '', fragment=fragment,
                              clauses=clauses if len(clauses) > 1 else ())


async def review_property_correction(model, mode, query, correction, **limits):
    from .result_readback import _read_decision
    prompt = (
        'Return one version 1 MedChat tool decision named correct_structure. The last descriptor request '
        'failed before any calculation because one SMILES was invalid. Interpret the entire new question. '
        'Verify that the original question actually requested computing precisely the supplied descriptors. '
        'A mere mention, explanation, example or extra task is not eligible for resume. '
        'Only if it replaces that one failed row and resumes exactly the same calculations, return arguments '
        '{"intent":"resume","position":1,"request_ref":"entire new question verbatim"}. '
        'Use the actual one-based position in the original list. Resolve relative references against count. '
        'When a correction refers only to the failed entry, use invalid_position. Do not supply a structure '
        'or change metrics. If the user cancels or wants no calculation now, respond with '
        '{"intent":"stop","request_ref":"entire new question verbatim"}. For a different task, a hypothetical, '
        'or any additional work, use {"intent":"other","request_ref":"entire new question verbatim"}. '
        'For uncertain or conflicting instructions use intent clarify.')
    request = dict(question=query, original=correction.original, count=correction.count, invalid_position=correction.position,
                   metrics=correction.plan.metrics, replacement=correction.replacement)
    expected = dict(intent='resume', position=correction.position, request_ref=query)
    if correction.clauses:
        request['clauses'] = dict(enumerate(correction.clauses, 1))
        prompt += (' For resume also include "calculation": an array of integer IDs of the original clauses '
                   'that belong to this same descriptor calculation, including inputs and constraints in order. '
                   'If any clause requests other work, use other. Never resume a subset.')
        expected['calculation'] = list(request['clauses'])
    decision = await _read_decision(model, mode, prompt, request, review_tool='correct_structure', **limits)
    if decision == dict(intent='stop', request_ref=query):
        return 'stop'
    if (decision == expected and type(decision['position']) is int
            and all(type(i) is int for i in decision.get('calculation', ()))):
        return 'resume'
    return None


def _property_inputs(query):
    """Match receipts with the same sentence punctuation rules as the property compiler."""
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.system.molecular_input_parser import parse_molecular_inputs
    from .scientific_obligations import measurement_input_text, table_input_text

    parser = BaseMolecularTool('property_evidence', '')
    return parse_molecular_inputs(measurement_input_text(table_input_text(query), parser), parser, question=True)


def accepted_property_evidence(result, query, session_id):
    """Project detached, accepted runtime observations, not assistant text."""
    if not isinstance(result, Mapping):
        return None
    sequence = result.get("tool_result_sequence", [])
    if not isinstance(sequence, list):
        return None
    observations = [item for item in sequence if type(item) is dict
                    and item.get("tool_name") == "property_calculator"]
    if not observations:
        observations = [item for item in sequence if type(item) is dict
                        and item.get("tool_name") == "drug_likeness_assessment"]
    if len(observations) != 1:
        return None
    item = observations[0]
    provenance, quality = item.get("provenance"), item.get("quality")
    if (item.get("status") != "succeeded" or item.get("success") is not True
            or item.get("error") is not None
            or type(provenance) is not dict or type(quality) is not dict
            or quality.get("validated") is not True
            or not quality.get("evidence_id")
            or provenance.get("tool_name") != item["tool_name"]
            or provenance.get("demo_mode") is not False
            or provenance.get("fallback_used") is not False
            or quality.get("demo_mode") or quality.get("fallback_used")
            or not provenance.get("input_digest") or not result.get("trace_id")):
        return None
    data = item.get("data")
    if not isinstance(data, list) or len(data) != 1 or type(data[0]) is not dict:
        return None
    row = data[0]
    properties = (row.get("properties") if item["tool_name"] == "property_calculator"
                  else row.get("assessment", {}).get("molecular_properties"))
    if type(properties) is not dict:
        return None
    values = {key: properties.get(key) for key in ("molecular_weight", "logp")}
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in values.values()):
        return None
    try:
        identity = _property_inputs(query)
    except ValueError:
        return None
    if len(identity) != 1:
        return None
    from rdkit import Chem
    molecule = Chem.MolFromSmiles(row.get("smiles", ""))
    if molecule is None or Chem.MolToSmiles(molecule) != identity[0].canonical_smiles:
        return None
    saved = {
        **values, "smiles": row["smiles"], "canonical_smiles": Chem.MolToSmiles(molecule),
        "molecule_label": _adjacent_molecule_label(query, identity[0].smiles),
        "session_id": session_id, "trace_id": result["trace_id"],
        "evidence_id": quality["evidence_id"], "tool_version": provenance.get("tool_version"),
    }
    if item['tool_name'] == 'drug_likeness_assessment':
        # Keep the checked inputs, including unrounded boundary values. Do not
        # represent a rules observation as a property-calculator receipt.
        saved.update({key: properties[key] for key in ('hba', 'hbd') if finite_number(properties.get(key))})
        details = row['assessment'].get('lipinski_rule_of_five', {}).get('details', {})
        raw = {key: details[key]['value'] for key in ('molecular_weight', 'logp')
               if isinstance(details.get(key), dict) and finite_number(details[key].get('value'))}
        if raw:
            saved['raw_properties'] = raw
    if item['tool_name'] == 'property_calculator' and saved['tool_version']:
        from src.agent.evidence import EvidenceLedger
        from .goal_tools import molecular_facts
        from .property_rows import row_sources
        digest = EvidenceLedger.output_digest(data)
        if (provenance.get('output_digest') in (None, digest) and all(finite_number(properties.get(k))
                for k in ('tpsa', 'qed', 'hba', 'hbd', 'rotatable_bonds'))):
            facts, _ = molecular_facts('property_calculator', data)
            saved.update(descriptor_row=facts[0], row_sources=row_sources(facts, owner=session_id,
                trace=result['trace_id'], evidence_id=quality['evidence_id'],
                provenance=dict(provenance, output_digest=digest)))
    return saved


def accepted_batch_property_evidence(result, query, session_id):
    """Keep a complete, identity-matched batch of validated descriptors."""
    from src.agent.candidate_evidence_followup import _accepted
    from src.system.molecular_input_parser import expand_labeled_comparison
    from rdkit import Chem

    if not session_id or not isinstance(result, Mapping) or not result.get('trace_id'):
        return None
    sequence = result.get('tool_result_sequence')
    if not isinstance(sequence, list) or len(sequence) != 1 or not _accepted(sequence[0], 'property_calculator'):
        return None
    try:
        identities = _property_inputs(expand_labeled_comparison(query))
    except ValueError:
        return None
    data = sequence[0].get('data')
    expected = [item.canonical_smiles for item in identities]
    if len(expected) < 2 or len(set(expected)) != len(expected) or not isinstance(data, list) or len(data) != len(expected):
        return None
    rows = {}
    for row in data:
        if not isinstance(row, dict) or not isinstance(row.get('smiles'), str):
            return None
        molecule = Chem.MolFromSmiles(row['smiles'])
        canonical = Chem.MolToSmiles(molecule) if molecule is not None else None
        properties = row.get('properties')
        if canonical not in expected or canonical in rows or not isinstance(properties, dict):
            return None
        values = {key: properties.get(key) for key in ('molecular_weight', 'logp', 'hba', 'hbd')}
        raw = row.get('raw_properties')
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in values.values()):
            return None
        rows[canonical] = values
        if isinstance(raw, dict):
            rows[canonical]['raw_properties'] = {key: raw[key] for key in ('molecular_weight', 'logp')
                                                if finite_number(raw.get(key))}
    labels = {m['smiles']: m['label'] for m in _NAMED_COMPARISON_MEMBER.finditer(query)}
    for identity in identities:
        if identity.smiles in labels:
            rows[identity.canonical_smiles]['molecule_label'] = labels[identity.smiles]
    batch = {'session_id': session_id, 'trace_id': result['trace_id'],
             'evidence_id': sequence[0]['quality']['evidence_id'],
             'rows': [{'smiles': smiles, **values} for smiles, values in rows.items()]}
    provenance = sequence[0]['provenance']
    version = provenance.get('tool_version')
    from src.agent.evidence import EvidenceLedger
    if (isinstance(version, str) and version and provenance.get('demo_mode') is False
            and provenance.get('fallback_used') is False
            and provenance.get('output_digest') in (None, EvidenceLedger.output_digest(data))
            and all(all(finite_number(row['properties'].get(key)) for key in ('qed', 'tpsa', 'rotatable_bonds'))
                    for row in data)):
        from .goal_tools import molecular_facts
        facts, _ = molecular_facts('property_calculator', data)
        batch['tool_version'] = version
        for fact, saved in zip(facts, batch['rows']):
            saved.update(fact, smiles=saved['smiles'])
        from .property_rows import row_sources
        if provenance.get('input_digest'):
            batch['row_sources'] = row_sources(batch['rows'], owner=session_id, trace=result['trace_id'],
                evidence_id=batch['evidence_id'], provenance=dict(provenance, output_digest=EvidenceLedger.output_digest(data)))
    return batch


def descriptor_matches(smiles, rows):
    """Resolve a structure against original row numbers without collapsing duplicate rows."""
    from src.agent.candidate_evidence_followup import _canonical
    identity = _canonical(smiles)
    return [i for i, row in enumerate(rows, 1) if identity and _canonical(row) == identity]


def literal_descriptor_positions(query, rows, count):
    """Return unique original positions, [] for an invalid selection, None for a new request."""
    from src.agent.contracts.displayed_row import literal_row_list, literal_row_position
    value = query.strip().rstrip('。.!！?？').strip().removeprefix('请').strip()
    try:
        indices = literal_row_list(value, len(rows))
    except ValueError:
        return []
    if indices is None:
        parts = re.split(r'\s*[和与、,，]\s*', value.removeprefix('选择').strip())
        if len(parts) != count:
            return None
        indices = [literal_row_position(part, len(rows)) for part in parts]
        if None in indices:
            parts = [re.sub(r'^SMILES\s*[:：=]\s*', '', p, flags=re.I) for p in parts]
            if not all(re.fullmatch(r'[A-Za-z0-9@+\-\[\]()\\/=#$%.*:]+', p) for p in parts):
                return None
            order = [row['smiles'] for row in rows]
            matches = [descriptor_matches(part, order) for part in parts]
            if count == 1 and not matches[0]:
                return None  # A different molecule or a new topic is not a selection.
            indices = [match[0] if len(match) == 1 else 0 for match in matches]
    if len(indices) != count or len(set(indices)) != count or not all(i and 1 <= i <= len(rows) for i in indices):
        return []
    return indices


def lipinski_report(rows, positions=(), *, current=None):
    """Evaluate only recorded descriptors. Retain printed row numbers and precision."""
    labels = {'molecular_weight': 'MW', 'logp': 'logP', 'hba': 'HBA', 'hbd': 'HBD'}
    lines = ['| 序号 | SMILES | MW (Da) | logP | HBA | HBD | 阈值检查 |',
             '|---:|---|---:|---:|---:|---:|---|']
    uncertain = False
    missing_inputs = False
    # Only overlay a verified single result at a unique original position.
    # The published table and its physical receipts remain immutable.
    selected = descriptor_matches(current['canonical_smiles'], [r['smiles'] for r in rows]) if current else []
    for i in positions or range(1, len(rows) + 1):
        row = rows[i - 1]
        if selected == [i]:
            verified = current.get('descriptor_row') or current
            if all(finite_number(verified.get(key)) for key in LIPINSKI_LIMITS):
                row = dict(verified, smiles=row['smiles'])
        checks = lipinski_checks(row, rounded=True, raw_properties=row.get('raw_properties'))
        missing = [labels[c['metric']] for c in checks if c['value'] is None]
        violations = sum(c['satisfied'] is False for c in checks)
        if missing:
            missing_inputs = True
            verdict = '缺少 ' + '、'.join(missing)
            uncertain = True
        elif any(c['satisfied'] is None for c in checks):
            verdict = '舍入导致边界未确定'
            uncertain = True
        else:
            verdict = f'超过 {violations} 项阈值' if violations else '四项均未超过阈值'
        values = ' | '.join(f"{c['value']:.12g}" if c['value'] is not None else '—' for c in checks)
        lines.append(f"| 第 {i} 项 | `{row['smiles']}` | {values} | {verdict} |")
    limits = '、'.join(f'{labels[key]} ≤ {value}' for key, value in LIPINSKI_LIMITS.items())
    lines.append(f'Lipinski 阈值为 {limits}。规则筛选不能证明口服生物利用度或疗效。')
    return {'content': '\n'.join(lines), 'status': 'partial' if uncertain else 'completed',
            'missing_descriptors': missing_inputs}


def raw_descriptor_values(rows, key):
    values = [(row.get('raw_properties') or {}).get(key) for row in rows]
    if all(type(value) in (int, float) and math.isfinite(value) for value in values):
        return values
    return None


@dataclass(frozen=True)
class DescriptorOrder:
    """Only verified values can determine the input permutation of a later check."""
    metric: str
    direction: str

    @classmethod
    def bind(cls, proposal, metrics):
        if (type(proposal) is not dict or set(proposal) != {'metric', 'direction'}
                or proposal['metric'] not in ('mw', 'logp', 'tpsa', 'qed')
                or proposal['metric'] not in metrics
                or proposal['direction'] not in ('ascending', 'descending')):
            raise ValueError
        return cls(**proposal)

    def positions(self, facts):
        values = raw_descriptor_values(facts, 'molecular_weight' if self.metric == 'mw' else self.metric)
        if values is None:
            return None
        return sorted(range(len(facts)), key=values.__getitem__, reverse=self.direction == 'descending')


def bind_display_extrema(requests, query):
    from src.agent.contracts.comparison_presentation import without_comparison_presentation
    from src.agent.planning.request_parsing import request_clauses
    if type(requests) is not list or len(requests) > 4:
        raise ValueError
    punctuation = ' \t\n\r，,。.!！?？；;'
    clauses = {c.strip(punctuation) for c in request_clauses(positive_intent_text(query))}
    seen = set()
    bound = []
    for request in requests:
        if type(request) is not dict or set(request) != {'field', 'order', 'request_ref'}:
            raise ValueError
        field, order, ref = request['field'], request['order'], request['request_ref']
        # The calculator catalog uses mw; evidence and display use molecular_weight.
        field = 'molecular_weight' if field == 'mw' else field
        if (field not in ('molecular_weight', 'logp') or order not in ('min', 'max') or (field, order) in seen
                or type(ref) is not str or ref.strip(punctuation) not in clauses
                or not without_comparison_presentation(ref.strip(punctuation)).strip()):
            raise ValueError
        seen.add((field, order))
        bound.append(dict(request, field=field))
    return bound


_ROUNDED_DESCRIPTORS = {'molecular_weight', 'logp', 'tpsa', 'qed'}


def descriptor_extrema(rows, requests, *, molar=False):
    """Compare at verified precision; a shared rounded display alone cannot establish a tie."""
    from .displayed_science import FIELDS
    labels = {key: (f' {label} ', '低', '高') for key, (label, _) in FIELDS.items()}
    labels['molecular_weight'] = ('分子量', '小', '大')
    lines = []
    complete = True
    position = None
    for request in requests:
        field, order = request['field'], request['order']
        label, low, high = labels[field]
        raw = raw_descriptor_values(rows, field)
        shown = [r['properties'].get(field) for r in rows]
        if not all(finite_number(value) for value in shown):
            lines.append(f'{label.strip()} 的记录不全，无法确定极值。')
            complete = False
            continue
        values = raw or shown
        indices = extreme_indices(values, order)
        extreme = values[indices[0]]
        winners = [rows[i]['smiles'] for i in indices]
        if len(requests) == len(indices) == 1:
            position = indices[0] + 1
        if len(winners) > 1 and raw is None and field in _ROUNDED_DESCRIPTORS:
            lines.append('、'.join(winners) + f' 的{label.strip()}显示值相同，现有精度无法确认高低。')
            complete = False
            continue
        conclusion = '、'.join(winners) + ('并列' if len(winners) > 1 else '') + '计算' + label
        conclusion += '最' + (high if order == 'max' else low)
        if raw and len(set(shown)) < len(set(raw)):
            conclusion += f'（按原始值 {extreme:.12g}）'
        lines.append(conclusion + '。')
    if complete and len(rows) == 2 and len(requests) == 1:
        field = requests[0]['field']
        metric = 'mw' if field == 'molecular_weight' else field
        comparison, complete = compare_descriptor_rows(rows, (metric,), molar=molar, explain_logp=metric == 'logp')
        lines.append(comparison)
    return lines, complete, position


# The row count belongs to the table reference, independent of the requested operation.
def extreme_indices(values, order, *, rounded_logp=False):
    extreme = (min if order == 'min' else max)(values)
    return [i for i, value in enumerate(values)
            if value == extreme or (rounded_logp and abs(value - extreme) < 0.001)]


def descriptor_answer(query, current, history, session_id):
    """Render only the explicitly limited MW/logP request, with source IDs."""
    result = descriptor_result(query, current, history, session_id)
    return result["final_answer"] if result is not None else None


def batch_descriptor_comparison(rows, metrics):
    return compare_descriptor_rows(rows, metrics)[0]


def compare_descriptor_rows(rows, metrics, *, explain_logp=False, molar=False, subtract=None, order=None):
    """Compare verified descriptor rows and retain ties at the available precision."""
    from decimal import Decimal
    if len(rows) < 2 or order not in (None, 'asc', 'desc') or subtract and order:
        return '', False
    from .displayed_science import FIELDS
    if subtract:
        if not all(1 <= index <= len(rows) for index in subtract):
            return '', False
        rows = [rows[index - 1] for index in subtract]
    comparisons = []
    complete = True
    conclusion = ''
    for metric in metrics:
        key = 'molecular_weight' if metric == 'mw' else metric
        if key not in FIELDS:
            continue
        label, unit = FIELDS[key]
        if key in ('hba', 'hbd'):
            label = key.upper()  # Match the labels in the property table.
        shown = [(row.get('properties') or {}).get(key) for row in rows]
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in shown):
            continue
        raw = raw_descriptor_values(rows, key)
        values = raw or shown
        rounded = raw is None and key in _ROUNDED_DESCRIPTORS
        if subtract:
            if rounded:
                complete = False
                comparisons.append(f'缺少计算差值所需的原始{label}数值。')
            else:
                comparisons.append(signed_descriptor_difference(subtract, values, label, unit))
            continue
        if rounded and len(set(values)) < len(rows):
            complete = False
        names = [row.get('smiles') or f'第{i}项' for i, row in enumerate(rows, 1)]
        if order or len(rows) > 2:
            if order:
                names = [f'第{i}项 {name}' for i, name in enumerate(names, 1)]
            ascending = order == 'asc'
            groups = ['、'.join(names[i] for i, v in enumerate(values) if v == value)
                      for value in sorted(set(values), reverse=not ascending)]
            relation = ('从低到高为 ' + ' < '.join(groups) if ascending else '从高到低为 ' + ' > '.join(groups))
            if len(groups) < len(rows):
                relation += '（同组显示值相同，舍入精度不足以判断差异）' if rounded else '（同组并列）'
        elif values[0] == values[1]:
            relation = '显示值相同，舍入精度不足以判断差异' if rounded else '两者相同'
        else:
            high = 0 if values[0] > values[1] else 1
            higher = '第一个' if high == 0 else '第二个'
            relation = higher + '结构较高'
            if metric == 'logp' and explain_logp:
                conclusion = f'根据计算 logP，{higher}结构更亲脂。'
            if all(row.get('smiles') for row in rows):
                direction = '重' if metric == 'mw' else '高'
                relation += f'，{names[high]} 比 {names[1-high]} {direction}'
                diff = abs(Decimal(str(shown[0])) - Decimal(str(shown[1])))
                if metric == 'mw':
                    relation += '，' + mass_gap(shown, raw, ' g/mol' if molar else ' Da')
                elif metric == 'logp' and raw is not None:
                    if not diff:
                        relation += '（显示值相同，按原始数值比较）'
                    relation += f'，按原始值相差 {abs(raw[0]-raw[1]):.6g}'
                else:
                    relation += f'，按显示值相差 {diff}{unit}' if diff else '（显示值相同，按原始数值比较）'
        comparisons.append(f'{label}：{relation}')
    if subtract:
        return '\n'.join(comparisons), complete and len(comparisons) == len(metrics)
    text = '；'.join(comparisons) + '。' if comparisons else ''
    if conclusion:
        text += '\n\n' + conclusion + '计算 logP 反映分配行为，水溶解度还受电离状态和溶液条件影响。'
    return text, bool(text) and complete and len(comparisons) == len(metrics)


def descriptor_result(query, current, history, session_id):
    """Project answer coverage separately from successful tool execution."""
    positive = positive_intent_text(query)
    prior_comparison = re.search(
        r'[，,]\s*(?:并|以及)?\s*与(?:刚才|之前|上一轮)(?:的)?(?:分子|结果)(?:比较|对比)\s*[。.!！?？]?\s*$',
        positive,
    )
    if (not (restricted_properties(query) or prior_comparison)
            or not re.search(r"分子量|molecular\s+weight|\bmw\b", positive, re.I)
            or not re.search(r"logp", positive, re.I)):
        return None
    compare = bool(re.search(r"比较|对比|\bcompare\b", positive, re.I))
    previous = history[-1].get("property_evidence") if history else None
    issues = []
    if compare:
        reference = re.search(r"刚才|之前|上一个|上一轮|previous|earlier", positive, re.I)
        named = re.search(r"(?:刚才|之前|上一轮)(?:的)?([^，,。\s]+?)的(?:分子量|性质)", positive)
        if (not reference or not isinstance(previous, dict)
                or previous.get("session_id") != session_id
                or (named and named[1].casefold() != (previous.get("molecule_label") or "").casefold())):
            issues.append("无法完成比较：缺少当前聊天上一轮可唯一对应的已验证性质证据。请提供两个分子的明确 SMILES 后重试；未猜测历史数值。")
            # Keep the accepted current descriptors, without inventing a
            # historical row or presenting this as a completed comparison.
            compare = False
    if current is None:
        issues.append("无法完成比较或性质展示：当前分子的已验证分子量/logP 证据不可用。")
        return {"final_answer": "\n".join(issues), "success": False,
                "status": "partial", "partial": True, "warnings": issues}
    rows = [("上轮（复用）", previous), ("本轮", current)] if compare else [("本轮", current)]
    lines = ["分子性质比较" if compare else "分子性质", "",
             "| 对象（SMILES） | 分子量 (Da) | logP（无量纲） |",
             "|---|---:|---:|"]
    for label, evidence in rows:
        lines.append(f"| {label} `{evidence['smiles']}` | {evidence['molecular_weight']:.2f} | {evidence['logp']:.3f} |")
    # Summary presentation renders structured warnings separately above the
    # table; retain the issue in the full answer without repeating it there.
    summary_answer = '\n'.join(lines)
    lines.extend(["", "来源：RDKit 计算描述符，非实测值；logP 为结构估算，不是 ADMET 模型预测。"])
    for label, evidence in rows:
        lines.append(f"- {label}：property_calculator v{evidence['tool_version']}；"
                     f"trace `{evidence['trace_id']}`；证据 `{evidence['evidence_id']}`。")
    if compare:
        lines.append("上轮数值仅复用上述成功且通过验证的工具结果，未重新计算或继承上轮工具请求。")
    return {"final_answer": "\n".join(issues + ([""] if issues else []) + lines),
            "summary_answer": summary_answer,
            "success": not issues, "status": "partial" if issues else "completed",
            "partial": bool(issues), "warnings": issues}
