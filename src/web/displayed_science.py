"""Operations on published science records. Pi chooses a view, the server resolves every cell."""
import re
from decimal import Decimal

from src.agent.contracts.displayed_row import descriptor_positions, displayed_row_position
from src.agent.property_constraints import LIPINSKI_LIMITS, finite_number
from src.agent.contracts.outcome_evidence import CHECK_INSTRUCTION, suggested_checks, valid_checks
from .property_comparison import descriptor_context, raw_descriptor_values, signed_descriptor_difference, subtraction_rows

FIELDS = {'molecular_weight': ('分子量', ' Da'), 'logp': ('logP', ''), 'tpsa': ('TPSA', ' Å²'),
          'hba': ('氢键受体数', ''), 'hbd': ('氢键供体数', ''), 'qed': ('QED', ''),
          'rotatable_bonds': ('可旋转键数', '')}
SOURCES = {'descriptors', 'generated_candidate', 'activity', 'target', 'target_batch'}
FRESH = re.compile(r'重算|重新(?:计算|预测|评估|检查|检索)|再算一次|\b(?:recalculate|recompute|rerun|re-run)\b', re.I)


def read_prompt(catalog, *, repair=False):
    """Show a concrete schema only for sources actually offered by the server."""
    import json
    examples = []
    def shape(source, operation, positions=(), **keys):
        examples.append(dict(source=source, operation=operation, positions=list(positions), **keys, remaining=''))
    if 'descriptors' in catalog:
        field = next(iter(catalog['descriptors']['fields']), 'molecular_weight')
        shape('descriptors', 'values', [1], field=field)
        shape('descriptors', 'identity', [1])
        if catalog['descriptors'].get('origin'):
            shape('descriptors', 'origin')
            shape('descriptors', 'input_structure')
        if catalog['descriptors'].get('lipinski_thresholds'):
            shape('descriptors', 'lipinski_thresholds', subject='<verbatim row or group reference>')
        if 'related_quantity' in catalog['descriptors']:
            shape('descriptors', 'inspect_quantity', quantity=catalog['descriptors']['related_quantity'], view='inference')
        shape('descriptors', 'assess_outcome', judgment='<verbatim outcome>', basis=[], checks=[])
        shape('descriptors', 'assess_outcome', judgment='<verbatim outcome>',
              basis=[{'field': field, 'quote': '<verbatim criterion>'}], checks=[])
        if catalog['descriptors'].get('screen_criteria'):
            shape('descriptors', 'screen', criteria=catalog['descriptors']['screen_criteria'][0])
        if 'filter' in catalog['descriptors']:
            shape('descriptors', 'selection_basis', [2])
        for operation in ('lowest', 'highest'):
            shape('descriptors', operation, field=field)
        shape('descriptors', 'range', field=field)
        shape('descriptors', 'difference', [1, 2], field=field)
        shape('descriptors', 'subtract', [1, 2], field=field, minuend=2, subtrahend=1)
        if catalog['descriptors'].get('last_comparison'):
            shape('descriptors', 'comparison_scope')
    conversion = catalog.get('activity', {}).get('previous_conversion')
    ongoing_unit = conversion.get('unit') if isinstance(conversion, dict) and conversion.get('unit') in ('nM', 'μM') else None
    if 'activity' in catalog:
        shape('activity', 'conversion', [1], unit=ongoing_unit or 'μM')
        shape('activity', 'inspect', [1])
        shape('activity', 'rank_consistent')
        shape('activity', 'evidence_scope', [1], target_ref='', detail='species')
    for source in ('generated_candidate', 'activity'):
        if source in catalog:
            shape(source, 'evidence_scope', [1], target_ref='')
    if 'target' in catalog:
        shape('target', 'lookup', fields=['function', 'resolution'])
    if 'target_batch' in catalog:
        shape('target_batch', 'lookup', [1], fields=['function', 'experimental'])
    return ('Resolve a reference to a previously displayed result. First choose between reading the table and '
            'asking the planner for new work. A row can be the INPUT '
            'to a new computation. For a requested fresh run, including independent verification using the same '
            'inputs, propose action "tool", tool_name "request_new_work", with arguments {"request_ref":'
            '"<exact words requesting execution>"}. For an existing result propose action "tool", tool_name '
            '"read_displayed_result", arguments containing the selected local view, and a short purpose. '
            'Choose using the current request as a whole, including qualifications about earlier work. '
            'This is a read proposal only. The server computes all values. Do not invent a value or write an answer. '
            + ('The preceding proposal did not bind a view. Choose the table, the FIRST operation and its field/position, '
               'then copy any other requested operation into remaining. ' if repair else '')
            + (f'The active activity-table operation is conversion to {ongoing_unit}. When only the row changes, '
               f'return operation "conversion" with unit "{ongoing_unit}", including after restoring a batch. '
               'Change operation only when the user asks for a different kind of result. ' if ongoing_unit else '')
            + 'Use one of these argument shapes, replacing example values with the ones requested: '
            + json.dumps(examples, ensure_ascii=False, separators=(',', ':'))
            + (' Row positions select subjects. Choose the operation by what the user wants returned: '
               'a number uses values plus its field; the molecule or structure itself uses identity; '
               'a judgment about an outcome uses assess_outcome; an extremum uses highest or lowest. '
               'Choose the field by meaning from catalog.fields. molecular_weight is molecular mass; '
               'tpsa is topological polar surface area; hbd counts hydrogen-bond donors, hba counts acceptors; '
               'logp measures lipophilicity, qed is a drug-likeness descriptor, rotatable_bonds counts rotors. '
               'For a question about what the recorded descriptors establish about a different outcome, '
               'use assess_outcome and quote that outcome from this question in judgment. Use [] for the batch. '
               'basis describes what the CURRENT judgment should use. Use [] to keep the original display '
               'for an unrestricted assessment. For a restricted assessment put each requested column '
               'and the exact words naming it in basis, in the requested order. Interpret paraphrases by '
               'meaning. Select one column for each distinct criterion. Hydrogen-bond donation (供体, HBD) '
               'and acceptance (受体, HBA) are independent criteria: choose both only if the user asks for both. '
               'Do not reuse one phrase for extra related columns. Background observations, a previous task, '
               'and excluded columns are not criteria. '
               'All fields in the available catalog are eligible even when the first display omitted them. '
               'For a directly comparable descriptor use highest/lowest instead. When the requested prediction '
               'is in the ADMET table, read its recorded endpoints. Do not substitute descriptors for that evidence. '
               + CHECK_INSTRUCTION
               if 'descriptors' in catalog else '')
            + ('. More lipophilic means higher logP. On highest/lowest add detail:"values" for the supporting '
              'numbers. For both an extremum and the distance between the ends of the comparison, use '
              'detail:"range". This reports the maximum minus the minimum across the selected rows. '
              'Use operation range with no positions to compare the spread across the whole batch when no '
              'particular winner or direction was requested. '
              'For the gap between two named rows alone use difference. Use detail:"limits" when asked whether '
              'the ranking proves another outcome. For that '
              'question about a previous ranking, choose comparison_scope when offered. On either read, '
              'choose detail:"oral_absorption" specifically for interpreting oral absorption. A request to '
              'retrieve or calculate another endpoint is a different operation.' if 'descriptors' in catalog else '')
            + (' For the related quantity named in this question, inspect_quantity checks the recorded logP '
               'against logD at the requested pH. Use view "inference" for whether the recorded value establishes '
               'logD or can stand in for it; use "value" when asked for the logD reading itself. Verify existing '
               'records only. Use [] for the batch and clarify an unbound singular subject. A request for a new '
               'computation goes to the planner.' if 'related_quantity' in catalog.get('descriptors', {}) else '')
            + (' For the origin of recorded molecular weight and logP, including how both were obtained '
               'or whether they are experimental, use operation origin. For the actual components of '
               'the input structure, including salts and counterions, use input_structure. Both operations '
               'also explain whether the recorded logP is '
               'experimental. Treat both parts as one read, with remaining empty. Use positions [] for '
               'the current molecule or [n] for an explicitly requested row.'
               if catalog.get('descriptors', {}).get('origin') else '')
            + (' Use lipinski_thresholds to apply the four Lipinski limits to existing measurements. '
               'Quote the requested '
               'group in subject. Use empty positions for an implicit pair, even in a longer table: the '
               'server then asks for the missing selection. Never choose two arbitrary rows. A general '
               'rule explanation, another named compound, a new calculation or a different outcome is a '
               'different intent.' if catalog.get('descriptors', {}).get('lipinski_thresholds') else '')
            + (' For filtering the generated candidates by recorded mass and logP, use screen with '
               'empty positions. Choose criteria from screen_criteria: current when the user gives both '
               'bounds now, original for the design requirements, last to recall the most recent screening. '
               'Do not supply numbers. For a change without clear bounds or a different test, do not reuse a screen.'
               if catalog.get('descriptors', {}).get('screen_criteria') else '')
            + ('. selection_basis explains why rows qualified or failed the displayed filter, including why '
               'selection changed. Use this when asked for a reason with supporting measurements. Those measurements '
               'are part of the same explanation; use an empty remaining. Use [] to explain the whole batch.'
               if 'filter' in catalog.get('descriptors', {}) else '')
            + '. Set remaining to the full verbatim suffix for ANY second instruction, including a second table read, '
            'after the first clause. Otherwise use an empty string. For two requests separated by a dash read only '
            'the first and copy everything after the dash into remaining. A row identity (e.g., requested SMILES) '
            'uses operation identity; it needs no descriptor field. Use [] for a whole-table ranking. '
            'For activity, inspect reads both recorded model values and their agreement for ONE candidate. '
            'Use it to restate the current row, explain a discrepancy, or check whether there really is one. '
            'When no row is named, use positions [] to keep the current selection or ask for it. '
            'Ignore the premise of agreement or disagreement when choosing a row. Choose inspect to explain '
            'a missing result, the classification, regression, or their consistency; a question about a failure '
            'does not request another run. '
            'Choose evidence_scope when asked what a recorded generation or prediction establishes about '
            'experimental activity, even if the user mentions the class label. Select the producing source. '
            'Copy the target identifier from this question into target_ref, or use an empty string if implicit. '
            'For activity scope, include detail "species" when the user asks about a particular organism, '
            'or "applicability" when asking about model coverage of this structure. Omit detail otherwise. '
            'Use the named row, selected row or only row. Request new work only for an actual new computation. '
            'Use rank_consistent only to rank candidates, never to answer whether one prediction is consistent. '
            'For descriptors, difference is an absolute gap; for a signed change use subtract with '
            'minuend (final value) and subtrahend (initial value), independent of display order. '
            'A superlative asks for the lowest/highest value, never a difference. If an earlier/replaced table '
            'is requested, always include batch:"previous" and batch_ref with its exact reference, even if the '
            'catalog has no previous table. Otherwise omit batch. Positions use original one-based numbering. '
            'For an implicit ordinal quote row_ref. Activity conversion reads the original predicted pIC50 '
            'in the requested concentration unit (μM or nM). A change of units keeps the selected row. '
            'Use the destination, including when the source unit is also named. A row-only continuation of '
            'a conversion keeps previous_conversion.unit. Ask which unit if the destination is unresolved. '
            'For conversion with a classification/regression explanation include explain:true. '
            'Leave remaining empty when this completes the question. '
            'rank_consistent uses the entire activity batch, ranks accepted predictions and explains excluded rows. '
            'For other new tasks, changed entities or general explanations return {"route":"new_work"}. '
            'For an ambiguous reference return {"route":"clarify"}.')


def descriptor_rows(projection):
    context = descriptor_context(projection.history, projection.session_id)
    batch, single = context.get('batch_property_evidence'), context.get('property_evidence')
    if batch:
        return context, batch['rows']
    if single and single.get('canonical_smiles'):
        row = single.get('descriptor_row') or single
        return context, [{**row, 'smiles': single['canonical_smiles']}]
    # A mixed scientific workflow can publish descriptor cells inside its candidate table.
    # The view may read them, but only physical property_rows can authorize a future execution.
    entry = projection.history[-1] if projection.history else {}
    evidence = entry.get('descriptor_candidates', entry.get('candidate_evidence'))
    return context, candidate_descriptor_rows(evidence, projection.session_id)


def candidate_descriptor_rows(evidence, owner):
    """Read a candidate table only when each displayed row cites its property's producer."""
    if not owner or not isinstance(evidence, dict) or evidence.get('session_id') != owner or not evidence.get('trace_id'):
        return []
    candidates = evidence.get('candidates')
    if not isinstance(candidates, list) or not candidates or not all(isinstance(row, dict)
            and isinstance(row.get('canonical_smiles'), str) and isinstance(row.get('properties'), dict)
            and row['properties'] and isinstance(row.get('sources'), list)
            and any(isinstance(source, dict) and source.get('tool_name') == 'property_calculator'
                    and isinstance(source.get('evidence_id'), str) and source['evidence_id']
                    for source in row['sources']) for row in candidates):
        return []
    by_smiles = {row['canonical_smiles']: row for row in candidates}
    order = evidence.get('generated_order') or list(by_smiles)
    if (not isinstance(order, list) or len(order) != len(candidates)
            or not all(isinstance(s, str) for s in order) or set(order) != set(by_smiles) or len(by_smiles) != len(order)):
        return []
    return [{'smiles': s, **by_smiles[s]['properties'],
             'raw_properties': by_smiles[s].get('raw_properties', {})} for s in order]


def descriptor_matches(smiles, rows):
    """Resolve a structure against original row numbers without collapsing duplicate rows."""
    from src.agent.candidate_evidence_followup import _canonical
    identity = _canonical(smiles)
    return [i for i, row in enumerate(rows, 1) if identity and _canonical(row) == identity]


def read_card_fields(projection, smiles, fields):
    projection._retain_acknowledged_results()
    context, rows = descriptor_rows(projection)
    single = context.get('property_evidence', {})
    if single.get('canonical_smiles') == smiles:
        row = single.get('descriptor_row') or single
    else:
        positions = descriptor_matches(smiles, [row['smiles'] for row in rows])
        if len(positions) != 1:
            return {'status': 'not_calculated', 'content': '当前选中的候选没有可核对的唯一性质记录。'}
        row = rows[positions[0] - 1]
    values = []
    for field in fields:
        label, unit = FIELDS[field]
        raw = raw_descriptor_values([row], field)
        value = raw[0] if raw else row.get(field)
        if not finite_number(value):
            return {'status': 'partial', 'content': f'当前选中的候选缺少可核对的{label}。'}
        values.append(f'{label} {value:.6g}{unit}')
    return {'status': 'completed', 'content': f'{smiles}：' + '、'.join(values) + '。'}


def overlaps_property_rows(projection, molecules):
    """Only a submitted list with physical row sources can gain row-reuse authority."""
    if len(molecules) < 2:
        return False
    context, rows = descriptor_rows(projection)
    record = context.get('batch_property_evidence') or context.get('property_evidence', {})
    return bool(not record.get('superseded_by_single') and record.get('row_sources')
                and set(molecules).intersection(row['smiles'] for row in rows))


def descriptor_record(projection, context):
    entry = projection.history[-1]
    return (context.get('batch_property_evidence') or context.get('property_evidence')
            or entry.get('descriptor_candidates') or entry['candidate_evidence'])


def comparison_table_ref(projection, context, order):
    from .property_rows import table_identity
    record = descriptor_record(projection, context)
    return [projection.session_id, record['trace_id'], table_identity(record), order]


def focused_property_fields(context):
    focused = context.get('property_evidence')
    if not focused:
        return []
    metric = context.get('descriptor_metric')
    if metric:
        return [metric] if metric in FIELDS else []
    fields = ['molecular_weight' if key == 'mw' else key for key in focused.get('requested_metrics', ())]
    return fields if all(field in FIELDS for field in fields) else []


def catalog(projection):
    previous = projection.history[-1]
    context, rows = descriptor_rows(projection)
    result = {}
    if rows:
        result['descriptors'] = {
            'rows': [row['smiles'] for row in rows], 'fields': [k for k in FIELDS if any(k in row for row in rows)],
            'selected': context.get('property_evidence', {}).get('canonical_smiles'),
            'previous_field': context.get('descriptor_metric')}
        record = descriptor_record(projection, context)
        if record is previous.get('candidate_evidence') and record.get('generation_scope_verified') is True:
            from .property_constraints import candidate_screen_options
            options = candidate_screen_options(record, projection.query)
            if options:
                result['descriptors']['screen_criteria'] = list(options)
        from .scientific_obligations import LOGD_METRIC
        quantity = LOGD_METRIC.search(projection.query)
        if quantity and 'logp' in result['descriptors']['fields']:
            result['descriptors']['related_quantity'] = quantity.group()
        repeat_fields = focused_property_fields(context)
        if repeat_fields:
            result['descriptors']['repeat_fields'] = repeat_fields
        displayed = record.get('displayed_descriptor_fields')
        if isinstance(displayed, list):
            result['descriptors']['displayed_fields'] = [field for field in displayed if field in result['descriptors']['fields']]
        comparison = previous.get('descriptor_comparison')
        if comparison and comparison['table'] == comparison_table_ref(projection, context, result['descriptors']['rows']):
            result['descriptors']['last_comparison'] = comparison['read']
        saved = previous.get('conditional_goal', {})
        batch = context.get('batch_property_evidence')
        if (batch and context.get('batch_property_evidence_reused') and
                all(all(finite_number(row.get(k)) for k in LIPINSKI_LIMITS) for row in rows)):
            result['descriptors']['lipinski_thresholds'] = True
        if ((batch or context.get('property_evidence')) and
                any(all(finite_number(row.get(key)) for key in ('molecular_weight', 'logp')) for row in rows)):
            result['descriptors']['origin'] = True
        condition = saved.get('condition')
        from .property_rows import table_identity
        if (condition and batch and saved.get('session_id') == projection.session_id
                and saved.get('table') == (batch['trace_id'], table_identity(batch))
                and list(condition.smiles) == result['descriptors']['rows']):
            result['descriptors']['filter'] = dict(metric=condition.metric, operator=condition.operator,
                                                   threshold=condition.threshold, unit=condition.unit)
    generated = previous.get('generated_candidate_evidence')
    if (isinstance(generated, dict) and projection.session_id and generated.get('session_id') == projection.session_id
            and all(isinstance(generated.get(k), str) and generated[k] for k in ('trace_id', 'smiles', 'target'))):
        result['generated_candidate'] = {'rows': [generated['smiles']], 'targets': [generated['target']]}
    record = previous.get('activity_evidence')
    if record and record.get('session_id') == projection.session_id and record.get('trace_id'):
        from src.agent.activity_evidence_inspection import valid_inspection_evidence
        from src.agent.evidence_followup import _accepted, _aligned_rows
        displayed_order = previous.get('activity_display_order')
        order = displayed_order or record['smiles']
        observations = record.get('observations', [])
        if (len(observations) == 1 and observations[0].get('tool_name') == 'activity_predictor'
                and _accepted(observations[0]) and valid_inspection_evidence(record)
                and _aligned_rows(observations[0], order) and set(order) == set(record['smiles'])):
            selected = previous.get('activity_position')
            if not displayed_order or type(selected) is not int or not 1 <= selected <= len(order):
                selected = None
            result['activity'] = {'rows': list(order), 'selected_position': selected,
                                  'previous_conversion': previous.get('activity_conversion'),
                                  'targets': list(dict.fromkeys(row['requested_target'] for row in record['observations'][0]['data']))}
    target = projection._target_facts(previous, projection.session_id)
    batch = target.get('target_batch_evidence')
    if batch and batch.get('evidence_id') and batch.get('rows'):
        result['target_batch'] = {'rows': [row['uniprot_id'] for row in batch['rows']],
                                  'fields': ['function', 'experimental'], 'previous_field': batch['topic']}
    if 'target_structure_evidence' in target or 'target_function_evidence' in target:
        function = target.get('target_function_evidence', {})
        structures = target.get('target_structure_evidence', {}).get('structures', [])
        result['target'] = {'fields': ['function', 'resolution'],
                            'target_ids': list(dict.fromkeys(filter(None, [function.get('uniprot_id'),
                                function.get('gene_symbol'), *(r.get('uniprot_id') for r in structures),
                                *(r.get('target') for r in structures)])))}
    return result


def receipt_backed(projection, offered):
    """Legacy records without a producing version still support their original readbacks."""
    if 'target_batch' in offered or 'generated_candidate' in offered:
        return True
    previous = projection.history[-1]
    if 'descriptors' in offered:
        context, rows = descriptor_rows(projection)
        record = context.get('batch_property_evidence') or context.get('property_evidence', {})
        if record.get('tool_version') or record.get('row_sources') or (not record and rows):
            return True
    if 'activity' in offered:
        record = previous['activity_evidence']['observations'][0]
        if record['provenance'].get('tool_version') and record['provenance'].get('output_digest'):
            return True
    if 'target' in offered:
        records = projection._target_facts(previous, projection.session_id)
        return bool(records.get('target_function_evidence', {}).get('source_url') or any(
            row.get('record_status') == 'retrieved' for row in records.get('target_structure_evidence', {}).get('structures', [])))
    return False


def valid(read, offered):
    keys = {'source', 'scope', 'remaining', 'operation', 'positions'}
    if 'row_ref' in read:
        if not isinstance(read['row_ref'], str) or not 0 < len(read['row_ref'].strip()) <= 60:
            return False
        keys.add('row_ref')
    positions = read.get('positions')
    if (read.get('scope') != 'existing' or not isinstance(positions, list) or len(positions) > 32
            or any(type(n) is not int or not 1 <= n <= 99 for n in positions) or len(set(positions)) != len(positions)):
        return False
    source, op = read['source'], read.get('operation')
    if op == 'evidence_scope':
        if 'detail' in read:
            if source != 'activity' or read['detail'] not in ('species', 'applicability'):
                return False
            keys.add('detail')
        return (source in ('activity', 'generated_candidate') and len(positions) <= 1
                and set(read) == keys | {'target_ref'} and isinstance(read['target_ref'], str)
                and len(read['target_ref']) <= 64)
    if source == 'descriptors':
        if op == 'screen':
            return (not positions and set(read) == keys | {'criteria'}
                    and read['criteria'] in offered.get('screen_criteria', ()))
        if op in ('origin', 'input_structure'):
            return bool(offered.get('origin')) and len(positions) <= 1 and set(read) == keys
        if op == 'lipinski_thresholds':
            return (offered.get('lipinski_thresholds') and set(read) == keys | {'subject'}
                    and isinstance(read['subject'], str) and 0 < len(read['subject'].strip()) <= 100
                    and len(positions) in (0, 2))
        if op == 'inspect_quantity':
            return (set(read) == keys | {'quantity', 'view'} and isinstance(read['quantity'], str)
                    and read['quantity'] == offered.get('related_quantity') and read['view'] in ('inference', 'value'))
        if op == 'assess_outcome':
            basis = read.get('basis')
            if (not isinstance(basis, list) or len(basis) > len(offered['fields'])
                    or not all(isinstance(item, dict) and set(item) == {'field', 'quote'}
                               and item['field'] in offered['fields'] and isinstance(item['quote'], str)
                               and 0 < len(item['quote'].strip()) <= 180 for item in basis)):
                return False
            return (set(read) - {'checks'} == keys | {'judgment', 'basis'}
                    and len({item['field'] for item in basis}) == len(basis) and isinstance(read['judgment'], str)
                    and 0 < len(read['judgment'].strip()) <= 180 and valid_checks(read.get('checks', [])))
        if op == 'comparison_scope':
            if 'detail' in read:
                if read['detail'] not in ('limits', 'oral_absorption'):
                    return False
                keys.add('detail')
            return bool(offered.get('last_comparison')) and not positions and set(read) == keys
        if op in ('highest', 'lowest') and 'detail' in read:
            if read['detail'] not in ('values', 'limits', 'oral_absorption', 'range'):
                return False
            keys.add('detail')
        if op == 'selection_basis':
            return 'filter' in offered and set(read) == keys
        if op == 'identity':
            return bool(positions) and set(read) == keys
        if op == 'subtract':
            return (set(read) == keys | {'field', 'minuend', 'subtrahend'} and read['field'] in offered['fields']
                    and len(positions) == 2 and all(type(read[k]) is int for k in ('minuend', 'subtrahend'))
                    and {read['minuend'], read['subtrahend']} == set(positions))
        return (set(read) == keys | {'field'} and op in ('values', 'lowest', 'highest', 'difference', 'range')
                and read['field'] in offered['fields'] and (op != 'difference' or len(positions) == 2))
    if source == 'activity':
        if op == 'conversion' and 'explain' in read:
            if type(read['explain']) is not bool:
                return False
            keys.add('explain')
        return (len(positions) <= 1 and (op == 'inspect' and set(read) == keys
                or op == 'rank_consistent' and not positions and set(read) == keys
                or op == 'conversion' and set(read) == keys | {'unit'} and read['unit'] in ('nM', 'μM')))
    fields = read.get('fields')
    return (source in ('target', 'target_batch') and op == 'lookup' and (bool(positions) == (source == 'target_batch'))
            and set(read) == keys | {'fields'}
            and isinstance(fields, list) and 0 < len(fields) <= 2 and all(k in offered['fields'] for k in fields)
            and len(set(fields)) == len(fields))


def assessment_matches_question(read, question):
    """Verify the quoted outcome and each proposed criterion against this part of the turn."""
    from src.agent.planning.request_parsing import positive_intent_text
    from .scientific_obligations import explicit_descriptor_metrics

    positive = positive_intent_text(question)
    if read['judgment'] not in question or read['judgment'] not in positive:
        return False
    fields_by_quote = {}
    for item in read['basis']:
        quote = item['quote']
        if quote not in question or quote not in positive:
            return False
        fields_by_quote.setdefault(quote, set()).add(item['field'])
    for quote, fields in fields_by_quote.items():
        named = {'molecular_weight' if key == 'mw' else key for key in explicit_descriptor_metrics(quote)}
        if (named and named != fields) or (not named and len(fields) != 1):
            return False
    return True


def read_displayed(projection, read, *, subjects=None, pair_rows=None, rule_count=None):
    source = read['source']
    offered = catalog(projection).get(source) if projection.history else None
    query = projection.query.removesuffix(read['remaining']) if read['remaining'] else projection.query
    if offered is None:
        return {'content': '无法确认本会话中对应的结果记录。', 'status': 'partial'}
    if not valid(read, offered):
        return {'content': '请核对要读取的本批记录、序号和字段。', 'status': 'partial'}
    previous = projection.history[-1]
    projection._retain_acknowledged_results()
    positions = read['positions']
    from .default_tool_selection import selection_subjects
    if subjects is None:
        subjects = selection_subjects(query, for_read=source in ('descriptors', 'activity', 'generated_candidate'))
    if source in ('descriptors', 'activity', 'generated_candidate') and not subjects:
        from src.system.molecular_input_parser import _MARKER
        if any(re.match(r'[`\'"A-Za-z0-9\[]', query[m.end():]) for m in _MARKER.finditer(query)):
            return {'status': 'partial', 'content': '请核对指定的 SMILES 或提供原表编号。'}
    if source == 'target':
        from src.agent.target_structure_followup import _target_summary
        from src.target_identifiers import canonical_target_identifier, target_mentions
        names = {canonical_target_identifier(name) or name.upper() for name in offered['target_ids']}
        if (any(subject.upper() not in names for subject in subjects.values())
                or set(target_mentions(query)) - names):
            return {'status': 'partial', 'content': '指定对象与本次靶点检索记录不一致。', 'awaiting_read_clarification': True}
        target = projection._target_facts(previous, projection.session_id)
        structures = target.get('target_structure_evidence')
        pdb_ids = {s.upper() for s in re.findall(r'(?<![a-zA-Z0-9])[0-9][a-zA-Z0-9]{3}(?![a-zA-Z0-9])', query)}
        if pdb_ids:
            rows = [r for r in (structures or {}).get('structures', []) if r['structure_id'] in pdb_ids]
            if {row['structure_id'] for row in rows} != pdb_ids:
                return {'status': 'partial', 'content': '指定结构未全部出现在本会话的靶点检索中。'}
            structures = {**structures, 'structures': rows}
        views = [_target_summary('', structures, target.get('target_function_evidence'),
                                 function_question=field == 'function', docking_choice=False) for field in read['fields']]
        return {'status': 'completed' if all(view['status'] == 'completed' for view in views) else 'partial',
                'content': '\n\n'.join(view['content'] for view in views)}
    order = offered['rows']
    try:
        named = descriptor_positions(query, len(order))
    except ValueError:
        named = [0]
    for key, value in subjects.items():
        if source in ('descriptors', 'activity', 'generated_candidate') and key.startswith('smiles:'):
            matches = descriptor_matches(value, order)
            if len(matches) > 1:
                matches = [i for i in matches if i in named]
            if len(matches) != 1:
                return {'status': 'partial', 'content': '请核对该结构在本批表格中的原始序号。'}
            if matches[0] not in named:
                named.append(matches[0])
            continue
        if value not in order:
            return {'status': 'partial', 'content': '指定对象与这批结果不一致，请核对原清单。'}
        pos = order.index(value) + 1
        if pos not in named:
            named.append(pos)
    if not named and positions:
        active = offered.get('selected_position')
        if offered.get('selected') in order:
            active = order.index(offered['selected']) + 1
        resolved = displayed_row_position(query, active, count=len(order))
        if resolved is not None:
            named = [resolved]
        elif (source == 'descriptors' and read['operation'] == 'difference'
              and pair_rows == tuple(order) and len(order) == 2 and set(positions) == {1, 2}):
            named = [1, 2]
        elif read.get('row_ref') and read['row_ref'] in query:
            ref = read['row_ref'].strip().casefold()
            reference_position = {'榜首': 1, '首位': 1, '首项': 1, 'first': 1, '末位': len(order),
                                  '末项': len(order), 'last': len(order)}.get(ref)
            if reference_position is None:
                reference_position = displayed_row_position(ref, active, count=len(order))
            named = [reference_position]
        elif positions != [active] and len(order) > 1:
            return {'status': 'partial', 'content': '请指定要查看的本批序号或结构。'}
    if (named and set(named) != set(positions)) or any(pos > len(order) for pos in positions):
        return {'status': 'partial', 'content': f'请核对本批 {len(order)} 项中的原始序号。'}
    op = read['operation']
    if source == 'target_batch':
        from src.agent.target_structure_followup import target_batch_row
        batch = previous['target_batch_evidence']
        views = [target_batch_row(batch, pos, 'structure' if field == 'experimental' else field)
                 for pos in positions for field in read['fields']]
        projection.entry['target_batch_evidence'] = views[-1]['batch']
        return {'status': 'completed' if all(view['status'] == 'completed' for view in views) else 'partial',
                'content': '\n\n'.join(view['content'] for view in views)}
    if source in ('generated_candidate', 'activity'):
        from src.target_identifiers import canonical_target_identifier, target_mentions
        named_targets = set(target_mentions(query))
        ref = read.get('target_ref')
        if ref:
            target = canonical_target_identifier(ref)
            if target is None or target not in named_targets:
                return {'status': 'partial', 'content': '无法核对问题中指定的靶点。'}
        if named_targets - {canonical_target_identifier(name) for name in offered['targets']}:
            return {'status': 'partial', 'content': '指定靶点与本次记录不一致，请核对靶点。', 'awaiting_read_clarification': True}
    if source == 'generated_candidate':
        evidence = previous['generated_candidate_evidence']
        return {'status': 'partial', 'content': (
            f"`{evidence['smiles']}` 是针对 {evidence['target']} 生成的候选结构。"
            '本次生成没有测定或预测活性，不能据此确认或排除抑制作用，需要相应的实验验证。')}
    if source == 'activity':
        from src.agent.activity_evidence_inspection import inspection_answer, model_species_summary
        from src.agent.evidence_followup import _canonical, _converted_activity
        record = previous['activity_evidence']
        if op == 'rank_consistent':
            from src.agent.evidence_followup import _render
            view = _render(order, record['observations'], record['trace_id'], ('activity_predictor',), reused=True)
            projection.read_activity_trace = record['trace_id']
            return {'status': view['status'], 'content': view['final_answer'], 'summary_content': view['summary_answer']}
        position = next(iter(positions), offered.get('selected_position') or (1 if len(order) == 1 else 0))
        if op == 'conversion':
            from .activity_measurement import prediction_unit_matches
            prior = offered.get('previous_conversion')
            prior = prior if isinstance(prior, dict) else {}
            if not prediction_unit_matches(query, read['unit'], prior.get('unit')):
                return {'status': 'partial', 'content': '请确认目标浓度单位（μM 或 nM）。'}
            conversion = {'unit': read['unit'], 'explain': read.get('explain', prior.get('explain') is True)}
        if not 1 <= position <= len(order):
            if op == 'conversion':
                projection.entry.update(activity_display_order=order, activity_conversion=conversion)
                projection.entry.pop('activity_position', None)
            if op == 'inspect':
                projection.entry.update(activity_display_order=order, activity_brief=True)
                projection.entry.pop('activity_position', None)
                projection.entry.pop('activity_conversion', None)
            return {'status': 'partial', 'content': '请指定本批活性预测的分子序号或 SMILES。'}
        selected = order[position - 1]
        row = next(row for row in record['observations'][0]['data'] if _canonical(row['smiles']) == selected)
        if named_targets - {canonical_target_identifier(row['requested_target'])}:
            return {'status': 'partial', 'content': '指定靶点与所选行的预测靶点不一致。'}
        projection.read_activity_trace = record['trace_id']
        projection.entry.update(activity_position=position, activity_display_order=order)
        if op in ('inspect', 'evidence_scope'):
            if op == 'evidence_scope' or position != offered['selected_position']:
                projection.entry.pop('activity_conversion', None)
            if op == 'inspect' and not projection.entry.get('activity_conversion'):
                projection.entry['activity_brief'] = True
            result = inspection_answer(record, {'selectors': [selected], 'all': False, 'brief': True})
            if op == 'evidence_scope':
                if read.get('detail') == 'applicability':
                    return {'status': 'partial', 'content': (
                        f"`{selected}` 对 {row['requested_target']} 的预测记录未提供针对该结构的适用域评估，"
                        '无法判断它是否处于模型适用域内。需要模型定义的适用域方法、训练数据和阈值。')}
                if read.get('detail') == 'species':
                    result['final_answer'] += model_species_summary(row)
                    result['status'] = 'partial'
                result['final_answer'] += '这条模型记录不能证明或排除实验活性，仍需相应靶点的实验验证。'
        else:
            projection.entry['activity_conversion'] = conversion
            result = _converted_activity(row, **conversion)
        return {'status': result['status'], 'content': result['final_answer']}
    context, rows = descriptor_rows(projection)
    if op in ('origin', 'input_structure'):
        from .property_comparison import descriptor_origin
        projection.entry.update(context)
        if not positions and len(rows) > 1:
            focus = offered.get('selected')
            if order.count(focus) != 1:
                return {'status': 'partial', 'content': '请指定要核对来源的分子或原表编号。'}
            positions = [order.index(focus) + 1]
        return descriptor_origin(rows[positions[0] - 1] if positions else rows[0], input_structure=op == 'input_structure')
    if op == 'inspect_quantity':
        from src.agent.planning.request_parsing import positive_intent_text
        if read['quantity'] not in positive_intent_text(query):
            return {'status': 'partial', 'content': '请确认要核对的性质。'}
        selected = [rows[i - 1] for i in positions] if positions else rows
        if not all(finite_number(row.get('logp')) for row in selected):
            return {'status': 'not_calculated', 'content': '所选分子的 logP 记录不完整，无法核对。'}
        source_values = '、'.join(f"`{row['smiles']}` 的 logP 为 {row['logp']:.12g}" for row in selected)
        return {'status': 'completed' if read['view'] == 'inference' else 'not_calculated',
                'content': f'已有计算记录：{source_values}。本次未计算指定 pH 下的 logD。'
                           'logP 描述中性形式的分配，不能直接给出 logD，后者还取决于该 pH 下的离子化状态及各形式的分配。'}
    if op == 'lipinski_thresholds':
        from src.agent.planning.request_parsing import positive_intent_text
        from .property_comparison import recorded_lipinski_check, record_property_reply
        if rule_count not in (2, 'all') or read['subject'] not in positive_intent_text(query):
            return {'status': 'partial', 'content': '请核对本次规则检查所指的候选。'}
        reply = recorded_lipinski_check(context['batch_property_evidence'], positions, pair=rule_count == 2)
        answer, update = record_property_reply(reply, {})
        projection.entry.update(update)
        return answer
    if op == 'assess_outcome':
        if not assessment_matches_question(read, query):
            return {'status': 'partial', 'content': '请核对希望判断的结局及其描述符依据。'}
        fields = [item['field'] for item in read['basis']] or offered.get('displayed_fields', offered['fields'])
        lines = []
        for i in positions or range(1, len(rows) + 1):
            row = rows[i - 1]
            values = []
            for key in fields:
                label, unit = FIELDS[key]
                if finite_number(row.get(key)):
                    values.append(f'{label} {row[key]:.12g}{unit}')
                elif read['basis']:
                    values.append(f'{label} 缺少记录')
            lines.append(f"第 {i} 项 `{row['smiles']}`：" + ('；'.join(values) or '缺少可核对的描述符') + '。')
        checks = read.get('checks', [])
        limit = '。' if 'objective' in checks else '，需要与该结局对应的实测证据。'
        lines.append(f'这些计算性质不足以确定“{read["judgment"]}”' + limit + suggested_checks(checks))
        return {'status': 'partial', 'content': '\n'.join(lines)}
    interpreting = op == 'comparison_scope'
    if interpreting:
        prior = offered['last_comparison']
        op, positions = prior['operation'], prior['positions']
        read = {**read, 'field': prior['field'], 'detail': read.get('detail', 'limits')}
    if op == 'screen':
        from .property_constraints import candidate_screen_options, candidate_screen_report
        candidates = previous['candidate_evidence']
        bounds = candidate_screen_options(candidates, query).get(read['criteria'])
        if not bounds:
            return {'status': 'partial', 'content': '请确认本次筛选的分子量和 logP 条件。'}
        by_smiles = {row['canonical_smiles']: row for row in candidates['candidates']}
        projection.entry['candidate_evidence']['screen_bounds'] = bounds
        return candidate_screen_report(bounds, [by_smiles[smiles] for smiles in order])
    if op == 'selection_basis':
        saved = previous['conditional_goal']
        condition = saved['condition']
        selected = condition.selected(rows)
        if selected is None:
            return {'status': 'partial', 'content': '现有记录的精度不足以核对这次筛选。'}
        label, unit = FIELDS[condition.metric]
        lines = [f'本轮条件为{label} {condition.operator} {condition.threshold:g}{unit}。']
        for i in positions or range(1, len(rows) + 1):
            row = rows[i - 1]
            value = (row.get('raw_properties') or {}).get(condition.metric, row[condition.metric])
            outcome = '符合' if row['smiles'] in selected else '不符合'
            lines.append(f"第 {i} 项 {row['smiles']} 的{label}为 {value:.12g}{unit}，{outcome}条件。")
        projection.entry.update(context, conditional_goal=saved)
        return {'status': 'completed', 'content': '\n'.join(lines)}
    if op == 'identity':
        from .scientific_obligations import DESCRIPTOR_COMPARATIVE, requested_descriptor_metrics
        metrics = ['molecular_weight' if m == 'mw' else m for m in requested_descriptor_metrics(query)]
        if not metrics:
            return {'status': 'completed', 'content': '；'.join(
                f"性质表第 {i} 项的 SMILES：{order[i - 1]}" for i in positions) + '。'}
        if (len(order) != 1 or len(metrics) != 1 or metrics[0] not in offered['fields']
                or DESCRIPTOR_COMPARATIVE.search(query)):
            return {'status': 'partial', 'content': '请核对要读取的性质字段和原表编号。'}
        op, field = 'values', metrics[0]
    else:
        field = read['field']
    if op in ('lowest', 'highest') and not interpreting:
        from .descriptor_display_intent import extremum_basis
        if extremum_basis(query, field, 'min' if op == 'lowest' else 'max') is False:
            return {'status':'partial','content':'请确认要比较的性质，以及需要最大值还是最小值。',
                    'awaiting_read_clarification':True}
    if not positions and op == 'values':
        current = offered.get('selected')
        positions = ([order.index(current) + 1] if current in order else [1] if len(order) == 1 else [])
        if not positions:
            return {'status': 'partial', 'content': '请指定要查看的分子序号或 SMILES。'}
    row_numbers = positions or range(1, len(rows) + 1)
    selected = [rows[i - 1] for i in row_numbers]
    raw = raw_descriptor_values(selected, field)
    numeric = raw
    wants_range = op == 'range' or read.get('detail') == 'range'
    if wants_range and len(selected) < 2:
        return {'status': 'partial', 'content': '需要至少两行数据才能计算跨度。'}
    if numeric is None:
        numeric = [row.get(field) for row in selected]
        if any(not finite_number(value) for value in numeric):
            return {'status': 'partial', 'content': '这批记录缺少该比较所需的原始数值。'}
        if not wants_range and op in ('highest', 'lowest') and read.get('detail'):
            extreme = (max if op == 'highest' else min)(numeric)
            if numeric.count(extreme) > 1 and field not in ('hba', 'hbd', 'rotatable_bonds'):
                return {'status': 'partial', 'content': f'极值候选显示的计算{FIELDS[field][0]}相同，舍入精度不足以判断差异。'}
        elif op != 'values' and not wants_range and field == 'logp':
            return {'status': 'partial', 'content': '这批记录缺少该比较所需的原始数值。'}
    label, unit = FIELDS[field]
    if wants_range or (op in ('highest', 'lowest') and read.get('detail')):
        entries = []
        for i, row, value in zip(row_numbers, selected, numeric):
            shown = row.get(field)
            number = f'{value:.12g}{unit}'
            if raw is not None and finite_number(shown) and field in ('logp', 'molecular_weight'):
                precision = 3 if field == 'logp' else 2
                number = f'{shown:.{precision}f}{unit}，原始值 {number}'
            entries.append(f"第 {i} 项 `{row['smiles']}`（{number}）")
        values = '、'.join(entries)
    if wants_range:
        if raw is None:
            return {'status': 'partial', 'content': f'{label}：{values}。缺少原始数值，无法核对准确跨度。'}
        span = Decimal(str(max(raw))) - Decimal(str(min(raw)))
        extent = f'最高与最低相差 {span:.6g}{unit}。'
        if op == 'range':
            return {'status': 'completed', 'content': f'{label}：{values}。{extent}'}
    if op in ('difference', 'subtract'):
        roles = (read['minuend'], read['subtrahend']) if op == 'subtract' else None
        try:
            pair = subtraction_rows(query, len(rows), positions, roles)
        except ValueError:
            return {'status': 'partial', 'content': '请确认要从哪一项的数值中减去哪一项。'}
        if pair:
            ordered = [numeric[positions.index(i)] for i in pair]
            return {'status': 'completed', 'content': signed_descriptor_difference(pair, ordered, label, unit)}
        difference = abs(Decimal(str(numeric[0])) - Decimal(str(numeric[1])))
        return {'status': 'completed', 'content': f"{selected[0]['smiles']} 和 {selected[1]['smiles']} 的{label}相差 {difference:.6g}{unit}。"}
    if op in ('lowest', 'highest'):
        extremum = (min if op == 'lowest' else max)(numeric)
        cells = [(i, value) for i, value in zip(row_numbers, numeric) if value == extremum]
        title = '最低' if op == 'lowest' else '最高'
        projection.entry['descriptor_comparison'] = {
            'table': comparison_table_ref(projection, context, order),
            'read': dict(operation=op, field=field, positions=positions)}
        if read.get('detail'):
            basis = '按原始值比较，' if raw is not None else '按显示值比较，'
            winners = '、'.join(f"`{order[i - 1]}`" for i, _ in cells)
            tie = '并列' if len(cells) > 1 else ''
            content = f'{label}：{values}。{basis}{winners} 的计算{label}{tie}{title}。'
            if read['detail'] == 'range':
                content += extent
            elif read['detail'] == 'oral_absorption':
                content += '仅凭该描述符不能确定哪个分子的口服吸收更好，还需溶解度、渗透性等证据。'
            elif read['detail'] == 'limits':
                if field == 'logp':
                    content += '计算 logP 越高表示越亲脂。单凭它不能推断水溶解度或实验表现。'
                else:
                    content += f'这份记录只比较计算得到的{label}，不能单凭这项排序推断其他性质或实验表现。'
            return {'status': 'completed', 'content': content}
    else:
        cells = list(zip(row_numbers, numeric))
        title = ''
    display = '、'.join(f"第 {i} 项 {order[i - 1]}（{value:.6g}{unit}）" for i, value in cells)
    if op == 'values' and len(cells) == 1:
        batch = context.get('batch_property_evidence')
        if batch:
            from .property_rows import selected_property_evidence
            projection.entry.update(context, property_evidence=selected_property_evidence(batch, positions[0]),
                                    descriptor_metric=field)
            projection.entry.pop('descriptor_carry', None)
    return {'status': 'completed', 'content': f'{label}{title}：{display}。'}
