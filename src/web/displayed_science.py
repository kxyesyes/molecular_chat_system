"""Operations on published science records. Pi chooses a view, the server resolves every cell."""
import re
from decimal import Decimal

from src.agent.target_structure_followup import structure_ids_in, target_facts
from src.agent.contracts.displayed_row import descriptor_positions, displayed_row_position
from src.agent.property_constraints import finite_number
from .property_comparison import (
    descriptor_context, descriptor_matches, raw_descriptor_values, signed_descriptor_difference, subtraction_rows,
)

FIELDS = {'molecular_weight': ('分子量', ' Da'), 'logp': ('logP', ''), 'tpsa': ('TPSA', ' Å²'),
          'hba': ('氢键受体数', ''), 'hbd': ('氢键供体数', ''), 'qed': ('QED', ''),
          'rotatable_bonds': ('可旋转键数', '')}
SOURCES = {'candidate_review', 'candidate_ranking', 'descriptors', 'activity', 'target', 'target_batch'}
FRESH = re.compile(r'重算|重新(?:计算|预测|评估|检查|检索)|再算一次|\b(?:recalculate|recompute|rerun|re-run)\b', re.I)


def read_prompt(catalog, *, repair=False):
    """Show a concrete schema only for sources actually offered by the server."""
    import json
    from src.agent.contracts.comparison_presentation import ACTIVITY_FILTER_GUIDE, ACTIVITY_ORDER_GUIDE
    examples = []
    def shape(source, operation, positions=(), **keys):
        examples.append(dict(source=source, operation=operation, positions=list(positions), **keys, remaining=''))
    if 'candidate_review' in catalog:
        for operation in catalog['candidate_review']['operations']:
            if operation == 'screen':
                shape('candidate_review', operation, criteria='current')
            else:
                shape('candidate_review', operation)
    if 'candidate_ranking' in catalog:
        shape('candidate_ranking', 'explain', [2, 1])
        shape('candidate_ranking', 'admet_score', [1])
    if 'descriptors' in catalog:
        scope = {'row_scope': 'all'} if len(catalog['descriptors']['rows']) > 2 else {}
        if scope:
            shape('descriptors', 'lipinski', row_scope='pair')
        shape('descriptors', 'identity', [1])
        shape('descriptors', 'origin', [1])
        shape('descriptors', 'structure_scope', [1])
        shape('descriptors', 'oral_evidence')
        if len(catalog['descriptors']['rows']) == 1:
            shape('descriptors', 'optimization_evidence', [1])
        else:
            shape('descriptors', 'optimization_evidence', row_scope='all')
        shape('descriptors', 'solubility_evidence')
        shape('descriptors', 'logd_evidence', [1])
        shape('descriptors', 'logd_value', row_scope='all')
        shape('descriptors', 'lipinski', [1])
        if 'filter' in catalog['descriptors']:
            shape('descriptors', 'selection_basis', [2])
        field = next(iter(catalog['descriptors']['fields']), 'molecular_weight')
        shape('descriptors', 'values', [1], fields=catalog['descriptors']['fields'][:2] or [field])
        if len(catalog['descriptors']['rows']) >= 2:
            shape('descriptors', 'oral_lead')
            for operation in ('compare', 'range', 'lowest', 'highest'):
                shape('descriptors', operation, field=field, **scope)
            shape('descriptors', 'difference', [1, 2], field=field)
            shape('descriptors', 'subtract', [1, 2], field=field, minuend=2, subtrahend=1)
    if 'activity' in catalog:
        shape('activity', 'conversion', [2], unit='μM', explain=False)
        shape('activity', 'limits', [1], fields=['experimental'])
        shape('activity', 'inspect', [1], brief=False, raw_values=True)
        shape('activity', 'inspect', group='all', brief=False, raw_values=False)
        shape('activity', 'inspect', group='excluded')
        shape('activity', 'rank_consistent', order='pic50_desc')
    if 'target' in catalog:
        shape('target', 'lookup', fields=['function'])
        shape('target', 'lookup', fields=['function', 'resolution'])
        if catalog['target'].get('structure_ids'):
            for operation in ('values', 'highest', 'readiness'):
                shape('target', operation, fields=['resolution'])
            shape('target', 'readiness', fields=['ligand_ids'])
            shape('target', 'readiness', fields=['inhibitor'], row_scope='selected')
            shape('target', 'highest', fields=['resolution', 'inhibitor'])
            shape('target', 'values', fields=['site_positions'], row_scope='selected')
            shape('target', 'values', [1], fields=['ligand_ids'])
            shape('target', 'values', fields=['resolution', 'ligand_ids'], row_scope='selected')
            shape('target', 'values', fields=['ligand_ids'], row_scope='with_ligands')
    if 'target_batch' in catalog:
        shape('target_batch', 'lookup', [1], fields=['function', 'experimental'])
        shape('target_batch', 'lookup', [2])
        shape('target_batch', 'lookup', row_order='reverse', fields=['function'])
    return ('Resolve a reference to a previously displayed result. Propose one local view with action "tool", '
            'tool_name "read_displayed_result", arguments containing the chosen object below, and a short purpose. '
            'This is a read proposal only. The server computes all values. Do not invent a value or write an answer. '
            + ('The preceding proposal did not bind a view. Choose the table, the FIRST operation and its field/position, '
               'then copy any other requested operation into remaining. ' if repair else '')
            + 'Use one of these argument shapes, replacing example values with the ones requested: '
            + json.dumps(examples, ensure_ascii=False, separators=(',', ':'))
            + ('. For choosing or justifying an oral lead from a batch, including evidence gaps, '
               'choose oral_lead. This is one interpretation, not a new prediction or a numeric comparison. '
               'Prefer candidate_review for solubility predictions, descriptors for calculated properties. '
               'Use positions [] for the whole batch or the positions explicitly mentioned.'
               if 'oral_lead' in catalog.get('candidate_review', {}).get('operations', [])
               or len(catalog.get('descriptors', {}).get('rows', [])) > 1 else '')
            + ('. Choose candidate_review screen to filter an entire generated batch on molecular weight '
               'or logP constraints. Use criteria "current" for thresholds in this request, "design" for '
               'the original generation constraints or "last" to read the most recently applied filter '
               'on this batch. If has_last_screen is false, never substitute design constraints for a prior screen. '
               'Never supply numbers or positions. Only conjunctions of explicit limits are supported. '
               'A new rule check or calculation is separate work.'
               if 'screen' in catalog.get('candidate_review', {}).get('operations', []) else '')
            + ('. Choose candidate_review experiment_priority for judging whether the current generated '
               'batch supports prioritising candidates for experimental testing against a named target. '
               'Use positions [] for the whole set. The server verifies the target directly from the question. '
               'Never supply a target, data or a recommendation. A request to run a prediction is new work.'
               if 'experiment_priority' in catalog.get('candidate_review', {}).get('operations', []) else '')
            + ('. Use candidate_review evidence_gaps for reviewing whether existing properties and ADMET '
               'support reprioritizing the whole candidate batch, including requests to rerank without '
               'new weights. Keep positions empty. Never use for new calculations, activity or target ranking.'
               if 'evidence_gaps' in catalog.get('candidate_review', {}).get('operations', []) else '')
            + ('. For the recorded candidate ranking choose explain for two candidates in first mention order, '
               'including reasons, component scores and weights. Use admet_score for the meaning or '
               'safety implications of one ADMET ranking component, not an endpoint prediction. '
               'Positions are the original card numbers, never rank numbers. Do not supply scores. '
               'A new ranking, prediction or calculation is separate work.'
               if 'candidate_ranking' in catalog else '')
            + ('. For descriptor values about a named compound add subject_ref, the exact compound '
               'name copied from the question. Leave it empty for a pronoun, SMILES, or ordinal. '
               'A single row does not establish that another compound name refers to it. '
               if 'descriptors' in catalog else '')
            + ('. selection_basis explains why rows qualified or failed the displayed filter, including why '
               'selection changed. Use this when asked for a reason with supporting measurements. Those measurements '
               'are part of the same explanation; use an empty remaining. Use [] to explain the whole batch.'
               if 'filter' in catalog.get('descriptors', {}) else '')
            + ('. For a target_batch continuation with the same questions about another row, omit fields '
               'to repeat all previous_fields. For a changed question specify the new fields. '
               'Resolve a relative reference from selected_position in the original list; clarify if '
               'its position is ambiguous. For the entire target_batch use positions [] and row_order '
               '"display" or "reverse".'
               if 'target_batch' in catalog else '')
            + '. Set remaining to the full verbatim suffix for ANY second instruction, including a second table read, '
            'after the first clause. Otherwise use an empty string. For two requests separated by a dash read only '
            'the first and copy everything after the dash into remaining. A row identity (e.g., requested SMILES) '
            'uses operation identity; it needs no descriptor field. Use [] for a whole-table ranking. '
            + ('For activity distinguish the requested conclusion from the evidence being discussed. '
            'Use inspect to report model outputs, explain a disagreement or check consistency. '
            'Use inspect with brief:true to repeat a selected row or report both scores to four significant digits. '
            'Also use brief:true for a concise or single-sentence answer; '
            'otherwise use brief:false to show the evidence and agreement in detail. If the user '
            'has not identified a row leave positions empty to ask which one. '
            'For original, unrounded, full precision or raw scores use raw_values:true and brief:false. '
            'For a batch explanation or the original scores of the entire table use inspect group all, positions []. '
            'A named structure plus an explicit request for all candidates still uses group all. '
            'Scores, provenance, exclusion reasons and disagreement from one activity table form ONE inspection, '
            'even across sentences or different subsets. When the full table is also requested, set '
            'group all, positions [] and remaining empty. Never specify both a group and a position. '
            'For one named molecule give its position alone, even when discussing exclusion. '
            'Never invent an absent column. If a requested '
            'metric is not in the table and no new calculation is authorized, abstain with {}. '
            'For the excluded or qualifying candidates use inspect with group excluded or eligible and '
            'empty positions. Do not guess members. Use group all to inspect the complete original table. '
            'A request for a row by its original number uses inspect with positions and no group. '
            'Agreement of two predictions is different from agreement with real measurements. '
            'Any interpretation of a prediction or class as measured evidence needs limits, even when '
            'switching rows. This operation includes the recorded predictions and their disagreement. '
            'Select all relevant '
            'fields: species for transfer to humans or species scope, applicability for coverage of a structure '
            'by the model, experimental for whether the prediction proves an observed effect or its absence. '
            'Select only the fields actually in question. A question about proof alone only needs experimental. '
            'When the question states a predicted class, include class_ref with the exact class label from '
            'the user, without surrounding words. No predicted values '
            'or conclusions in arguments. Use one original position. Quote an indirect ordinal in row_ref. '
            'For the same row use positions [] without row_ref. Use conversion ONLY for a unit change or continuing a prior conversion, never just for disagreement. Use unit μM or nM. '
            'Use unit previous to carry the last conversion to a different row. When switching units, keep '
            'the selected row. When no row is selected and the question names none, leave positions empty. '
            'A conversion plus explanation of classification/regression agreement or disagreement is ONE '
            'conversion with explain:true and empty remaining. The server computes from the original score. '
            'For whole-batch ranking use rank_consistent with empty positions. ' + ACTIVITY_ORDER_GUIDE +
            'For a cutoff on the existing batch use operation filter with positions:[], remaining:"", '
            'order:"input" for original batch order or a supported ranking, plus the filter object. ' + ACTIVITY_FILTER_GUIDE +
            'When asked to reverse the order, invert the direction of previous_order for that metric. '
            'If the prior criterion is unavailable, clarify. Explaining '
            'exclusions and preserving raw values are part of this one operation with empty remaining. ' if 'activity' in catalog else '')
            + ('For descriptors, resolve original rows independently of the operation. Use requested positions in '
               'mention order or [] for all. card_position overrides previous choices. If null, never substitute another '
               'row. For that card use new_work for a calculation or clarify a read. Otherwise use selected_position and '
               'previous_field when implied. A ranking does not select a row. For values or oral_evidence about '
               'previous_extreme use positions:[]. Use ONE values read with fields in requested order, including implied '
               'and missing columns. Choose molecular_weight, logp, tpsa, qed, hba, hbd, rotatable_bonds or (values '
               'only) formula. Include layout:"row" for a caption, handoff or line per molecule, decimal_places (0-15) '
               'only for explicit precision. Formatting, column order and units stay in this read. '
               'For values with known row IDs use nonempty positions and OMIT row_scope, even for one ID. '
               'row_scope:"one" asks the user to choose an unknown row. It requires positions:[], fields, '
               'multiple available rows and no focus. For a row reply to pending_values '
               'give position and exact row_ref and omit fields and formatting. For a full column use compare with [] '
               'for all rows, extremes and gap, even with a selection. Use range for endpoints or span alone. Use '
               'highest or lowest for a winner, with include_margin:true only if also asked for the gap to the opposite '
               'extreme now. Never supply winners or numbers. If the winner is only input to a new check, return '
               '{"route":"new_work"} even if reusing the table. Use difference for an absolute gap and subtract only for '
               'directed changes with minuend (final) and subtrahend (initial), independent of mention order. Include '
               'both positions. For a molecular_weight difference or subtraction include unit "g/mol" for '
               'molar mass or "Da" for molecular mass if requested. Otherwise omit unit. '
               'For an absolute gap from selected_position to the table maximum or minimum use difference '
               'with positions:[] and relative_to:"highest" or "lowest". Never guess a winning row. '
               'For a selection or previous_extreme plus an explicit row, quote the implicit reference '
               'in row_ref. Clarify conflicting references. Only for previous_pair reuse previous_difference field and '
               'roles or reverse a directed subtraction. Absolute gaps have no direction. Use origin for provenance, '
               'including implicit continuations about a different field. For fragments, chemical form or transfer to '
               'another form use structure_scope which also covers origin. Omit fields for all displayed columns. Use '
               'selected position for a pronoun. Never copy a catalog structure into subject_ref. Use logd_evidence for '
               'inference from logP or comparison of concepts, logd_value for actual pH-dependent logD. Neither computes '
               'it. Use solubility_evidence for water solubility or comparing dissolution from descriptors. Never rank a '
               'proxy. Use optimization_evidence for improvements, prioritization or evidence gaps without assuming '
               'administration route. For this and logD use row_scope all or pair, omit it for one row with position or '
               '[] for a pronoun. Use oral_evidence for absorption or bioavailability evidence and gaps. A winner plus '
               'that question is ONE highest/lowest with interpretation:"oral_evidence". For greater/lower '
               'lipophilicity, hydrophobicity or oil preference use highest/lowest on logp with '
               'interpretation:"lipophilicity" and [] for the batch. Add include_values:true to also justify or list '
               'readings. Keep remaining empty for each combined view. Use lipinski only to check the rule of five '
               'locally from recorded data. Omit fields, verdict and thresholds. Missing data will be reported. For '
               'fresh assessment or missing measurements follow complete_descriptor if offered, otherwise use new_work. '
               'Never invent results. '
            if 'descriptors' in catalog else '')
            + 'Do not route to new work for a previous table, an existing-only read, or an unclear reference. '
            'If an earlier/replaced table '
            'is requested, always include batch:"previous" and batch_ref with its exact reference, even if the '
            'catalog has no previous table. Omit batch only when no table qualifier is supplied. '
            'Positions use original one-based numbering. '
            'For an implicit ordinal quote row_ref. '
            + ('For what the current target does, read its recorded annotation with target lookup and '
               'fields ["function"]. Include resolution in that lookup only when also requested. '
               'Do not answer a request for recorded function from general knowledge or structure metadata. '
               'For target structure resolutions use values to list them, or highest to compare. '
               'highest includes each requested value and their comparison in the same read. '
               'For advice on choosing a receptor from these records use readiness. It includes the '
               'resolution comparison and the limits of docking suitability as one view, remaining empty. '
               'For advice based on known inhibition by the selected component use readiness with '
               'fields ["inhibitor"]. For highest resolution conditioned on confirmed inhibition, use '
               'highest with fields ["resolution","inhibitor"]. Never assume a mechanism is verified. '
               'Choose fields ["ligand_ids"] for advice based on listed components or their possible roles. '
               'For one explicitly named ligand, also copy its exact code from the question as ligand_ref. '
               'Use empty positions for the whole list, or row_scope selected for a single current record. '
               'Optionally quote a short alphanumeric binding site name verbatim as site_ref. '
               'Never use readiness to prepare a receptor, run docking or authorize any work. '
               'Use positions from structure_ids in the requested order, or [] for the entire list. '
               'For mapping the selected structure’s existing contact positions to reference sequence '
               'numbering use values, fields ["site_positions"], row_scope selected. Do not supply numbers. '
               'For structure metadata, request resolution and/or ligand_ids in the desired field order. '
               'With readiness or values, bind explicit PDB IDs and ordinals using positions. '
               'For a reference to the selected structure use [] with row_scope selected. '
               'With values, otherwise use [] with row_scope all for every record, '
               'or with_ligands for records listing ligand IDs. Never infer ligand roles or suitability. '
               if 'target' in catalog else '')
            + 'For a new task, changed entity, or general explanation return {"route":"new_work"}. '
            'For an ambiguous reference return {"route":"clarify"}.')


def descriptor_rows(projection):
    context = descriptor_context(projection.history, projection.session_id)
    batch, single = context.get('batch_property_evidence'), context.get('property_evidence')
    if batch:
        return context, batch['rows']
    if single:
        row = single.get('descriptor_row') or single
        return context, [{**row, 'smiles': single.get('canonical_smiles', ''), 'molecule_label': single.get('molecule_label')}]
    # A mixed scientific workflow can publish descriptor cells inside its candidate table.
    # The view may read them, but only physical property_rows can authorize a future execution.
    entry = projection.history[-1] if projection.history else {}
    evidence = entry.get('descriptor_candidates', entry.get('candidate_evidence'))
    return context, candidate_descriptor_rows(evidence, projection.session_id)


def candidate_descriptor_rows(evidence, owner):
    from src.agent.candidate_evidence_followup import candidate_property_rows
    return [{'smiles': row['canonical_smiles'], **row['properties'],
             'raw_properties': row.get('raw_properties', {})} for row in candidate_property_rows(evidence, owner)]


def _screen_binding(evidence, rows):
    return evidence['session_id'], evidence['trace_id'], tuple(row['canonical_smiles'] for row in rows)


def _screen_candidates(projection, evidence, query, criteria):
    from src.agent.candidate_evidence_followup import candidate_property_rows, screen_bounds, screen_generated_candidates
    from .goal_condition import possible_table_cutoff
    rows = candidate_property_rows(evidence, projection.session_id)
    binding = _screen_binding(evidence, rows)
    bounds = screen_bounds(query)
    if criteria != 'current':
        # A reference cannot override a new or unsupported numeric restriction.
        if bounds is None or bounds or possible_table_cutoff(query):
            return {'status': 'not_calculated', 'content': '请确认本次的筛选条件。未沿用旧阈值。'}
        if criteria == 'design':
            bounds = screen_bounds(evidence.get('query'))
        else:
            saved = projection.history[-1].get('candidate_screen', {})
            if saved.get('binding') == binding:
                bounds = saved['bounds']
    if not rows or not bounds:
        return {'status': 'not_calculated', 'content': '请确认本批已计算的性质和筛选条件。未重新计算。'}
    projection.entry['candidate_screen'] = {'binding': binding, 'bounds': bounds}
    return screen_generated_candidates(rows, bounds)


def overlaps_property_rows(projection, molecules):
    """Only a submitted list with physical row sources can gain row-reuse authority."""
    if len(molecules) < 2:
        return False
    context, rows = descriptor_rows(projection)
    record = context.get('batch_property_evidence') or context.get('property_evidence', {})
    return bool(not record.get('superseded_by_single') and record.get('row_sources')
                and set(molecules).intersection(row['smiles'] for row in rows))


def selected_descriptor_position(context, order):
    """Resolve an implicit operand only against the physical record behind this table."""
    selected = context.get('property_evidence')
    batch = context.get('batch_property_evidence')
    if not selected or not batch:
        return None
    matches = descriptor_matches(selected.get('canonical_smiles'), order)
    if len(matches) != 1:
        return None
    position, = matches
    # A successful single-row check has its own receipt. The server explicitly
    # retains the original table for numbering, never for another dispatch.
    if batch.get('superseded_by_single') and selected.get('session_id') == batch.get('session_id'):
        return position
    sources = batch.get('row_sources')
    if sources:
        if len(sources) != len(order):
            return None
        source = sources[position - 1]
    else:
        source = batch
    if all(selected.get(key) == source.get(key) for key in ('session_id', 'trace_id', 'evidence_id')):
        return position
    return None


def _descriptor_binding(projection, context):
    from .property_rows import table_identity
    batch = context.get('batch_property_evidence') or {}
    record = batch or projection.history[-1].get('candidate_evidence', {})
    return (projection.session_id, record.get('trace_id'), table_identity(batch))


def remember_extreme(projection, context, field, operation, position, smiles):
    """Resolve a later read without selecting a candidate for execution."""
    projection.entry['descriptor_extreme'] = dict(
        binding=_descriptor_binding(projection, context), field=field, operation=operation,
        position=position, smiles=smiles)


def catalog(projection):
    previous = projection.history[-1]
    context, rows = descriptor_rows(projection)
    result = {}
    from src.agent.candidate_evidence_followup import candidate_property_rows, ranked_candidates, review_batch
    from src.agent.admet_readback import _rows, _prediction
    evidence = previous.get('candidate_evidence')
    ranked = ranked_candidates(evidence, projection.session_id)
    batch = review_batch(evidence, projection.session_id)
    candidates = _rows(evidence, projection.session_id)
    operations = ['evidence_gaps'] if batch else []
    generated = (candidate_property_rows(evidence, projection.session_id)
                 if candidates and evidence.get('generation_scope_verified') is True else [])
    if generated:
        operations.extend(('experiment_priority', 'screen'))
    if len(candidates) >= 2 and all('Solubility_AqSolDB' in _prediction(row).get('endpoints', {})
                                    for row in candidates):
        operations.append('oral_lead')
    if operations:
        result['candidate_review'] = {'operations': operations,
                                      'rows': [r['canonical_smiles'] for r in (generated or batch or candidates)]}
        if generated:
            binding = _screen_binding(evidence, generated)
            result['candidate_review']['has_last_screen'] = previous.get('candidate_screen', {}).get('binding') == binding
    if ranked:
        result['candidate_ranking'] = {'positions': len(ranked)}
    if rows:
        record = context.get('batch_property_evidence') or context.get('property_evidence', {})
        published = record.get('displayed_fields', FIELDS)
        result['descriptors'] = {
            'rows': [row['smiles'] for row in rows], 'fields': [k for k in FIELDS if k in published and any(k in row for row in rows)],
            'selected': None,
            'previous_field': context.get('descriptor_metric')}
        position = selected_descriptor_position(context, result['descriptors']['rows'])
        if position:
            result['descriptors']['selected_position'] = position
            result['descriptors']['selected'] = rows[position - 1]['smiles']
        elif context.get('property_evidence'):
            if context.get('batch_property_evidence'):
                # A stale selection must not seed a field or position on a different table.
                result['descriptors']['previous_field'] = None
            else:
                result['descriptors']['selected'] = rows[0]['smiles']
        if context and previous.get('descriptor_view') in ('origin', 'structure_scope'):
            result['descriptors']['previous_operation'] = previous['descriptor_view']
        pending = _pending_read(projection, context, rows)
        if pending and pending['operation'] == 'values':
            result['descriptors']['pending_values'] = pending
        pair = previous.get('descriptor_pair')
        if (pair and pair['binding'] == _descriptor_binding(projection, context)
                and pair.get('order') == tuple(result['descriptors']['rows'])):
            result['descriptors']['previous_pair'] = pair['positions']
            if pair.get('difference'):
                result['descriptors']['previous_difference'] = pair['difference']
        extreme = previous.get('descriptor_extreme')
        if (extreme and extreme['binding'] == _descriptor_binding(projection, context)
                and 1 <= extreme['position'] <= len(rows)
                and rows[extreme['position'] - 1]['smiles'] == extreme['smiles']):
            result['descriptors']['previous_extreme'] = {
                key: extreme[key] for key in ('field', 'operation', 'position')}
        if any(row.get('molecule_label') for row in rows):
            result['descriptors']['has_labels'] = True
        saved = previous.get('conditional_goal', {})
        batch = context.get('batch_property_evidence')
        condition = saved.get('condition')
        from .property_rows import table_identity
        from .goal_condition import GoalCondition
        if (isinstance(condition, GoalCondition) and batch and saved.get('session_id') == projection.session_id
                and saved.get('table') == (batch['trace_id'], table_identity(batch))
                and list(condition.smiles) == result['descriptors']['rows']):
            result['descriptors']['filter'] = dict(metric=condition.metric, operator=condition.operator,
                                                   threshold=condition.threshold, unit=condition.unit)
    if previous.get('activity_evidence') and projection.activity_table:
        result['activity'] = dict(projection.activity_table)
    target = target_facts(previous, projection.session_id)
    batch = target.get('target_batch_evidence')
    if batch and batch.get('evidence_id') and batch.get('rows'):
        from src.agent.target_structure_followup import target_batch_fields
        result['target_batch'] = {'rows': [row['uniprot_id'] for row in batch['rows']],
                                  'fields': ['function', 'experimental'], 'previous_fields': target_batch_fields(batch),
                                  'selected_position': batch.get('selected_position')}
    if 'target_structure_evidence' in target or 'target_function_evidence' in target:
        function = target.get('target_function_evidence', {})
        structures = target.get('target_structure_evidence', {}).get('structures', [])
        result['target'] = {'fields': ['function', 'resolution'],
                            'structure_ids': [r['structure_id'] for r in structures],
                            'target_ids': list(dict.fromkeys(filter(None, [function.get('uniprot_id'),
                                function.get('gene_symbol'), *(r.get('uniprot_id') for r in structures),
                                *(r.get('target') for r in structures)])))}
    return result


def receipt_backed(projection, offered):
    """Legacy records without a producing version still support their original readbacks."""
    if (offered.keys() & {'target_batch', 'candidate_ranking'}
            or {'evidence_gaps', 'experiment_priority'}.intersection(offered.get('candidate_review', {}).get('operations', []))):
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
        records = target_facts(previous, projection.session_id)
        return bool(records.get('target_function_evidence', {}).get('source_url') or any(
            row.get('record_status') == 'retrieved' for row in records.get('target_structure_evidence', {}).get('structures', [])))
    return False


LOGD_READS = {'logd_evidence', 'logd_value'}
SCOPED_EVIDENCE = LOGD_READS | {'optimization_evidence'}
GROUP_READS = {'lipinski', 'highest', 'lowest', 'range', 'compare', 'solubility_evidence'}
PAIR_READS = SCOPED_EVIDENCE | GROUP_READS


def _whole_batch_positions(row_order, size):
    return range(size, 0, -1) if row_order == 'reverse' else range(1, size + 1)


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
    if source == 'candidate_review':
        if op == 'screen':
            return (op in offered['operations'] and not positions and 'row_ref' not in read
                    and set(read) == keys | {'criteria'} and read['criteria'] in ('current', 'design', 'last'))
        return (set(read) == keys and op in offered['operations']
                and (op == 'oral_lead' or not positions and 'row_ref' not in read))
    if source == 'candidate_ranking':
        return (set(read) == keys and 'row_ref' not in read
                and (op == 'explain' and len(positions) == 2 or op == 'admet_score' and len(positions) == 1))
    if source == 'descriptors':
        if op == 'values' and read.get('row_scope') == 'one':
            if (positions or read['remaining'] or 'subject_ref' in read or 'row_ref' in read
                    or offered.get('selected') or len(offered['rows']) < 2):
                return False
            keys.add('row_scope')
        elif 'row_scope' in read:
            scope = read['row_scope']
            if op not in PAIR_READS or 'row_ref' in read or scope not in ('pair', 'all'):
                return False
            if scope == 'pair' and len(offered['rows']) < 2:
                return False
            # A singleton has only one interpretation of both "all" and position 1.
            if positions and not (scope == 'all' and len(offered['rows']) == 1 and positions == [1]):
                return False
            keys.add('row_scope')
        if op == 'oral_lead':
            return len(offered['rows']) > 1 and set(read) == keys
        if op in SCOPED_EVIDENCE or op == 'solubility_evidence':
            return set(read) == keys
        if op == 'selection_basis':
            return 'filter' in offered and set(read) == keys
        if op in ('values', 'origin', 'structure_scope'):
            if 'subject_ref' in read:
                ref = read['subject_ref']
                if not isinstance(ref, str) or len(ref) > 80 or ref != ref.strip():
                    return False
                keys.add('subject_ref')
            if op == 'values':
                if 'layout' in read:
                    if read['layout'] not in ('row', 'column'):
                        return False
                    keys.add('layout')
                if 'decimal_places' in read:
                    places = read['decimal_places']
                    if type(places) is not int or not 0 <= places <= 15:
                        return False
                    keys.add('decimal_places')
            if op != 'values' and set(read) == keys:
                return True
            if op == 'values' and set(read) == keys | {'field'}:
                return read['field'] in offered['fields']
            fields = read.get('fields')
            return (set(read) == keys | {'fields'} and isinstance(fields, list) and 0 < len(fields) <= len(FIELDS) + 1
                    and all(isinstance(key, str) and (key in FIELDS or op == 'values' and key == 'formula') for key in fields)
                    and len(set(fields)) == len(fields))
        if op == 'oral_evidence':
            if read.get('subject_ref') == '':
                keys.add('subject_ref')
            return set(read) == keys and len(positions) <= 1
        if op in ('highest', 'lowest'):
            for flag in ('include_values', 'include_margin'):
                if flag in read:
                    if type(read[flag]) is not bool:
                        return False
                    keys.add(flag)
            if 'interpretation' in read:
                if (read['interpretation'] not in ('lipophilicity', 'oral_evidence')
                        or read['interpretation'] == 'lipophilicity' and read.get('field') != 'logp'):
                    return False
                keys.add('interpretation')
        if op == 'lipinski':
            return set(read) == keys and (bool(positions) or 'row_ref' not in read)
        if op == 'identity':
            return bool(positions) and set(read) == keys
        if op in ('range', 'compare'):
            return (not positions and 'row_ref' not in read and len(offered['rows']) >= 2
                    and set(read) == keys | {'field'} and read['field'] in offered['fields'])
        if op in ('difference', 'subtract') and 'unit' in read:
            if read.get('field') != 'molecular_weight' or read['unit'] not in ('Da', 'g/mol'):
                return False
            keys.add('unit')
        if op == 'difference' and 'relative_to' in read:
            return (set(read) == keys | {'field', 'relative_to'} and not positions and 'row_ref' not in read
                    and read['relative_to'] in ('highest', 'lowest') and read['field'] in offered['fields']
                    and bool(offered.get('selected_position')) and len(offered['rows']) > 1)
        if op == 'subtract':
            return (set(read) == keys | {'field', 'minuend', 'subtrahend'} and read['field'] in offered['fields']
                    and len(positions) == 2 and all(type(read[k]) is int for k in ('minuend', 'subtrahend'))
                    and {read['minuend'], read['subtrahend']} == set(positions))
        return (set(read) == keys | {'field'} and op in ('lowest', 'highest', 'difference')
                and read['field'] in offered['fields'] and (op != 'difference' or len(positions) == 2))
    if source == 'activity':
        if op == 'limits':
            fields = read.get('fields')
            if 'class_ref' in read:
                if not isinstance(read['class_ref'], str) or not 0 < len(read['class_ref'].strip()) <= 40:
                    return False
                keys.add('class_ref')
            return (len(positions) <= 1 and set(read) == keys | {'fields'} and isinstance(fields, list)
                    and 1 <= len(fields) <= 3 and all(f in ('applicability', 'species', 'experimental') for f in fields)
                    and len(fields) == len(set(fields)))
        if op == 'inspect':
            if (any(type(read.get(k, False)) is not bool for k in ('brief', 'raw_values'))
                    or read.get('brief') and read.get('raw_values')):
                return False
            fields = set(read) - {'brief', 'raw_values'}
            if 'group' in read:
                return (not positions and 'row_ref' not in read and fields == keys | {'group'}
                        and read['group'] in ('eligible', 'excluded', 'all'))
            return len(positions) <= 1 and fields == keys
        if op in ('rank_consistent', 'filter'):
            from src.agent.contracts.comparison_presentation import ACTIVITY_RANKINGS
            if op == 'filter':
                return (not positions and not read['remaining'] and 'row_ref' not in read
                        and set(read) == keys | {'filter', 'order'}
                        and read['order'] in ('input', *ACTIVITY_RANKINGS))
            # Older read decisions always meant decreasing pIC50.
            return (not positions and 'row_ref' not in read and set(read) - {'order'} == keys
                    and read.get('order', 'pic50_desc') in tuple(ACTIVITY_RANKINGS))
        return (len(positions) <= 1 and op == 'conversion' and set(read) - {'explain'} == keys | {'unit'}
                and type(read.get('explain', False)) is bool and read['unit'] in ('nM', 'μM', 'previous'))
    if source == 'target_batch':
        if not positions:
            if 'row_ref' in read or read.get('row_order') not in ('display', 'reverse'):
                return False
            keys.add('row_order')
            positions = _whole_batch_positions(read['row_order'], len(offered['rows']))
        if 'fields' not in read:
            return op == 'lookup' and bool(positions) and set(read) == keys
    fields = read.get('fields')
    if source == 'target' and op == 'readiness':
        if 'row_scope' in read:
            if read['row_scope'] != 'selected' or positions or 'row_ref' in read:
                return False
            keys.add('row_scope')
        if fields == ['inhibitor']:
            return (bool(offered.get('structure_ids')) and read.get('remaining') == ''
                    and set(read) == keys | {'fields'})
        if 'site_ref' in read:
            site = read['site_ref']
            if not isinstance(site, str) or not site.isalnum() or len(site) > 32:
                return False
            keys.add('site_ref')
        if 'ligand_ref' in read:
            ref = read['ligand_ref']
            if fields != ['ligand_ids'] or not isinstance(ref, str) or not re.fullmatch(r'[A-Za-z0-9]{1,12}', ref):
                return False
            keys.add('ligand_ref')
        return (bool(offered.get('structure_ids')) and read.get('remaining') == ''
                and fields in (['resolution'], ['ligand_ids']) and set(read) == keys | {'fields'})
    if source == 'target' and op in ('values', 'highest'):
        if op == 'highest' and fields == ['resolution', 'inhibitor']:
            return (bool(offered.get('structure_ids')) and read.get('remaining') == ''
                    and set(read) == keys | {'fields'})
        if op == 'values' and offered.get('structure_ids'):
            if 'row_scope' in read:
                scope = read['row_scope']
                if positions or 'row_ref' in read or scope not in ('selected', 'all', 'with_ligands'):
                    return False
                if scope == 'with_ligands' and fields != ['ligand_ids']:
                    return False
                keys.add('row_scope')
            if fields == ['site_positions']:
                return (read.get('row_scope') == 'selected' and read.get('remaining') == ''
                        and set(read) == keys | {'fields'})
            if (isinstance(fields, list) and 'ligand_ids' in fields and 1 <= len(fields) <= 2
                    and all(field in ('ligand_ids', 'resolution') for field in fields) and len(set(fields)) == len(fields)):
                return bool(positions or 'row_scope' in read) and set(read) == keys | {'fields'}
        return set(read) == keys | {'fields'} and fields == ['resolution']
    return (source in ('target', 'target_batch') and op == 'lookup' and (bool(positions) == (source == 'target_batch'))
            and set(read) == keys | {'fields'}
            and isinstance(fields, list) and 0 < len(fields) <= 2 and all(k in offered['fields'] for k in fields)
            and len(set(fields)) == len(fields))


def pair_reference(query, count):
    """A stated limit of two blocks a larger ADMET job. Read scope is decided separately by Pi."""
    if count <= 2:
        return False
    return bool(re.search(
        r'[这那]\s*[两2]\s*(?:项|行|个|种)(?!\s*(?:数字|数值|列|字段|指标|性质|参数))'
        r'|[两2](?:个|种)(?:分子|候选|结构)|两者|\b(?:these two|those two|both)\s+(?:rows|molecules|candidates)\b',
        query, re.I))


def _pending_read(projection, context, rows):
    pending = projection.history[-1].get('pending_descriptor_read')
    if (pending and pending['binding'] == _descriptor_binding(projection, context)
            and pending['order'] == tuple(row['smiles'] for row in rows)):
        return pending['operation']


def _ask_rows(projection, context, rows, read, *, invalid_key=False):
    values = read['operation'] == 'values'
    if not read['remaining'] and (context.get('batch_property_evidence') or values):
        # Only the local view survives. No free text, guessed positions or execution rights.
        operation = {key: read[key] for key in ('operation', 'field', 'fields', 'layout', 'decimal_places',
                                                'include_values', 'include_margin', 'interpretation') if key in read}
        projection.entry['pending_descriptor_read'] = dict(binding=_descriptor_binding(projection, context),
            order=tuple(row['smiles'] for row in rows), operation=operation)
    if values:
        fields = read.get('fields') or [read['field']]
        labels = '、'.join('分子式' if key == 'formula' else FIELDS[key][0] for key in fields)
        choices = []
        for i, row in enumerate(rows, 1):
            name = row.get('molecule_label')
            structure = f"{name}（{row['smiles']}）" if name else row['smiles']
            choices.append(f'{i}. {structure}')
        keys = '序号、名称或 SMILES' if any(row.get('molecule_label') for row in rows) else '序号或 SMILES'
        prefix = '本批有多个分子，' if len(rows) > 1 else ''
        question = f'{prefix}请指定要查看{labels}的{keys}。' + '；'.join(choices)
    else:
        question = f'请从本批 {len(rows)} 个分子中指定两个不同的序号或 SMILES。'
    # A comparison without a unique winner remains partial. A request for
    # one specific row has no calculated answer until the user selects it.
    missing_row = values and (invalid_key or read.get('row_scope') == 'one')
    return {'status': 'not_calculated' if missing_row else 'partial',
            'awaiting_read_clarification': True, 'content': question}


def resume_descriptor_read(projection, *, allow_previous_field=False):
    """A key can fill a pending view, or repeat a verified column only after Pi abstains."""
    from .property_comparison import literal_descriptor_positions
    context, rows = descriptor_rows(projection)
    if not rows:
        return None
    pending = _pending_read(projection, context, rows)
    if not pending and not (allow_previous_field and context.get('batch_property_evidence')):
        return None
    offered = catalog(projection)['descriptors']
    if not pending:
        field = offered.get('previous_field')
        if not field:
            return None
        pending = dict(operation='values', fields=[field])
    read = dict(source='descriptors', scope='existing', positions=[], remaining='', **pending)
    values = read['operation'] == 'values'
    if not (values or read['operation'] in PAIR_READS) or not valid(read, offered):
        return None
    key = projection.query.strip().rstrip('。！？!?').strip()
    positions = literal_descriptor_positions(key, rows, 1 if values else 2)
    if values:
        if positions is None and allow_previous_field:
            position = displayed_row_position(key, offered.get('selected_position'), count=len(rows))
            if position is not None:
                positions = [position] if 1 <= position <= len(rows) else []
        if key and offered.get('has_labels'):
            named = [i for i, row in enumerate(rows, 1) if key == row.get('molecule_label')]
            if named:
                positions = named if len(named) == 1 and positions in (None, named) else []
    if positions is None:
        return None
    projection._retain_acknowledged_results()
    if not positions:
        return _ask_rows(projection, context, rows, read, invalid_key=True)
    if values:
        return _read_values(projection, projection.query, context, rows, positions, read, offered)
    return _descriptor_comparison(projection, context, rows, positions, read, offered, confirmed_pair=True)


def _remember_row(projection, context, positions, metrics, *, current=None):
    if len(positions) != 1:
        return
    if context.get('batch_property_evidence'):
        from .property_rows import selected_property_evidence
        current = current or selected_property_evidence(context['batch_property_evidence'], positions[0])
    elif projection.reviewed_card:
        current = context.get('property_evidence')
    if current:
        projection.entry.update(context, property_evidence=current,
                                descriptor_metric=metrics[0] if len(metrics) == 1 else None)
        projection.entry.pop('descriptor_carry', None)


def _read_values(projection, query, context, rows, positions, read, offered, *, reviewed_column=None):
    from src.agent.planning.request_parsing import positive_intent_text
    from .scientific_obligations import explicit_descriptor_metrics
    explicit = ['molecular_weight' if m == 'mw' else m
                for m in explicit_descriptor_metrics(positive_intent_text(query))]
    metrics = read.get('fields')
    if metrics is None:
        # Legacy proposals named only the first column. Never omit other explicit columns.
        metrics = explicit or [read['field']]
        if read['field'] not in metrics:
            return {'status': 'partial', 'content': '请核对要读取的性质字段。'}
    elif not set(explicit).issubset(metrics) and reviewed_column != ('values', tuple(metrics)):
        return {'status': 'partial', 'content': '请核对要读取的性质字段。'}
    if not positions:
        # Validate all explicit columns before asking which molecule to read.
        request = dict(read, fields=metrics)
        request.pop('field', None)
        return _ask_rows(projection, context, rows, request)
    selected = [rows[i - 1] for i in positions]
    record = context.get('batch_property_evidence') or context.get('property_evidence', {})
    from .property_rows import completed_property_evidence
    current = completed_property_evidence(context, positions[0]) if len(positions) == 1 else None
    if current:
        record = current
        selected = [dict(current.get('descriptor_row') or current, smiles=selected[0]['smiles'])]
    # A read of the summary is restricted to published columns. A bound request
    # to fill gaps first checks the complete receipt for that same molecule.
    published = record.get('displayed_fields')
    if positions == [projection.descriptor_completion_position]:
        published = None
    columns, missing = [], []
    for metric in metrics:
        if published is not None and metric not in published:
            missing.append('分子式' if metric == 'formula' else FIELDS[metric][0])
            continue
        if metric == 'formula':
            formulas = [row.get('molecular_formula') for row in selected]
            if all(isinstance(value, str) and value for value in formulas):
                columns.append(('分子式', formulas))
            else:
                missing.append('分子式')
            continue
        label, unit = FIELDS.get(metric, (metric, ''))
        values = raw_descriptor_values(selected, metric) or [row.get(metric) for row in selected]
        if not all(finite_number(v) for v in values):
            missing.append(label)
            continue
        precision = '.2f' if metric in ('molecular_weight', 'tpsa') else '.6g'
        if 'decimal_places' in read:
            precision = f".{read['decimal_places']}f"
        columns.append((label, [f"{value:{precision}}{unit}" for value in values]))
    subjects = [f"第 {i} 项 {row['smiles']}" for i, row in zip(positions, selected)]
    lines = []
    if read.get('layout') == 'row' and columns:
        for index, subject in enumerate(subjects):
            cells = '、'.join(f'{label} {values[index]}' for label, values in columns)
            lines.append(f'{subject} 的计算结果为{cells}。')
    else:
        for label, values in columns:
            cells = '、'.join(f'{subject}（{value}）' for subject, value in zip(subjects, values))
            lines.append(f'{label}：{cells}。')
    if missing:
        lines.append('无法确认这些记录的' + '、'.join(missing) + '，本次未重新计算。')
    else:
        _remember_row(projection, context, positions, metrics, current=current)
    return {'status': 'partial' if missing else 'completed', 'content': '\n'.join(lines),
            'missing_descriptors': bool(missing)}


def _oral_lead(facts):
    return {'status': 'partial', 'content': facts +
            '\n\n这些结果可用于初筛，但证据不足，不能据此确定哪个更适合作为口服先导物。'
            '还需结合目标活性、选择性、相关 pH 下的实测溶解度与溶出、渗透性、代谢稳定性、'
            '体内暴露和安全性数据综合判断。本次未重新计算或预测。'}


def oral_evidence(smiles, props):
    reported = []
    if finite_number(props.get('logp')):
        reported.append(f"logP {props['logp']:.3f}")
    if finite_number(props.get('tpsa')):
        reported.append(f"TPSA {props['tpsa']:.2f} Å²")
    values = '（' + '，'.join(reported) + '）' if reported else ''
    return {'content': (f"不能仅凭上一轮 `{smiles}` 的计算描述符{values}断定口服吸收良好或生物利用度高。"
            '可先测定相关 pH 下的溶解度和溶出，再结合 PAMPA 或 Caco-2 渗透性及必要的转运体实验；'
            '进一步可通过口服与静脉药代研究评估生物利用度；区分吸收与首过损失可能需要额外研究。'
            '具体实验应结合化合物稳定性、制剂和研究目标设计；这些实验本轮均未执行。'),
            'status': 'completed'}


def inspect_activity_group(projection, record, order, read):
    """Resolve a semantic group against the same rows as the ranking, in original display order."""
    from src.agent.activity_evidence_inspection import inspection_answer
    from src.agent.evidence_followup import _aligned_rows, activity_groups
    group = read['group']
    rows = _aligned_rows(record['observations'][0], order)
    _, excluded = activity_groups(order, rows)
    reasons = dict(excluded)
    selected = [(i, smi) for i, smi in enumerate(order, 1)
                if group == 'all' or (smi in reasons) == (group == 'excluded')]
    if not selected:
        return {'status': 'completed', 'content': '没有被排除的候选。' if group == 'excluded' else '没有通过检查的候选。'}
    if projection.entry.pop('activity_filter', None) is not None:
        projection.entry.pop('activity_ranking', None)
    projection.entry['activity_display_order'] = list(order)
    projection.entry.pop('activity_conversion', None)
    if len(selected) == 1:
        projection.entry['activity_position'] = selected[0][0]
    else:
        projection.entry.pop('activity_position', None)
    if not read.get('brief', group != 'all') or read.get('raw_values'):
        result = inspection_answer(record, {'selectors': [smi for _, smi in selected], 'all': False,
                                            'raw_values': read.get('raw_values', False)},
                                   order=order, reasons=reasons)
        return {'status': result['status'], 'content': result['final_answer'],
                'summary_content': result.get('summary_answer', result['final_answer'])}
    lines = []
    partial = False
    for index, smi in selected:
        view = inspection_answer(record, {'selectors': [smi], 'all': False, 'brief': True})
        line = f"原表第 {index} 项 · {view['final_answer']}"
        if smi in reasons and view['status'] == 'completed':
            line += reasons[smi] + '。'
        lines.append(line)
        partial |= view['status'] != 'completed' or smi in reasons
    return {'status': 'partial' if partial else 'completed', 'content': '\n\n'.join(lines)}


def concentration_units(query):
    from .activity_measurement import _OUTPUT_UNIT, _UNITS
    units = {_UNITS[m[0]] for m in _OUTPUT_UNIT.finditer(query)}
    units.update(unit for name, unit in (('微摩尔', 'μM'), ('纳摩尔', 'nM')) if name in query)
    return units


def conversion_options(read, query, previous):
    """Bind explicit concentration units and a continuation to the displayed batch."""
    units = concentration_units(query)
    if units - {'μM', 'nM'}:
        return None
    prior = previous if isinstance(previous, dict) else {}
    unit = read['unit']
    if len(units) == 1:
        unit, = units
    elif unit == 'previous':
        unit = prior.get('unit')
        unit = {'微摩尔': 'μM', 'µM': 'μM', 'uM': 'μM'}.get(unit, unit) if isinstance(unit, str) else None
    if unit not in ('nM', 'μM'):
        return None
    return {'unit': unit, 'explain': read.get('explain', prior.get('explain') is True)}


def _read_ranking(projection, query, read, subjects):
    from copy import deepcopy
    from src.agent.contracts.displayed_row import ORDINAL, bind_descriptor_ordinals
    from src.agent.candidate_evidence_followup import ranked_candidates, ranking_explanation
    evidence = projection.history[-1]['candidate_evidence']
    rows = ranked_candidates(evidence, projection.session_id)
    # Normalize card labels only. Pi supplies the operation, never the order or scores.
    text = re.sub(rf'(?:候选(?:分子)?|\bcandidate)\s*#?\s*({ORDINAL})(?!\d|\.\d)', r'第\1项', query, flags=re.I)
    positions = read['positions']
    try:
        bound = list(dict.fromkeys(descriptor_positions(text, len(rows))))
    except ValueError:
        bound = []
    if subjects or bound != positions:
        return {'status': 'partial', 'content': '请按原展示编号指定要核对的候选。'}
    projection.entry['candidate_evidence'] = deepcopy(evidence)
    claimed = None
    if read['operation'] == 'admet_score':
        remainder = bind_descriptor_ordinals(text, {str(n): '' for n in positions}, len(rows))
        numbers = re.findall(r'(?<![\w.])[-+]?(?:\d+(?:\.\d+)?|\.\d+)(?![\d.])', remainder, re.ASCII)
        if len(numbers) == 1:
            claimed = float(numbers[0])
    return ranking_explanation(rows, positions, read['operation'], claimed)


def _descriptor_origin(rows, positions, fields, *, structure):
    """Explain only the published cells, using the original graph without changing its form."""
    from rdkit import Chem
    lines = []
    for position in positions:
        row = rows[position - 1]
        smiles = row['smiles']
        if not fields or any(not finite_number(row.get(key)) for key in fields):
            return {'status': 'partial', 'content': '缺少对应的性质记录，无法核对来源。'}
        parts = []
        if structure:
            mol = Chem.MolFromSmiles(smiles) if smiles else None
            fragments = Chem.GetMolFrags(mol, asMols=True) if mol is not None else ()
            if len(fragments) < 2:
                return {'status': 'partial', 'content': '记录中无法核对独立的盐或其他片段。'}
            for fragment in fragments:
                part = Chem.MolToSmiles(fragment)
                parts.append('氯离子 [Cl-]' if part == '[Cl-]' else part)
        values = []
        for key in fields:
            label, unit = FIELDS[key]
            precision = '.2f' if key == 'molecular_weight' else '.3f' if key == 'logp' else '.6g'
            values.append(f'{label} {row[key]:{precision}}{unit}')
        subject = f"第 {position} 项 {smiles}" if smiles else "上一轮"
        detail = '完整输入结构包含 ' + '、'.join(parts) + '。' if parts else ''
        lines.append(subject + '，' + '、'.join(values) + '。' + detail)
    lines.append('以上为 RDKit 根据输入结构计算的结果，非实验测量值。本轮未重新计算。')
    if 'logp' in fields:
        lines.append('这个 logP 对应完整输入结构，不能直接作为去盐后另一种形式的实验分配系数。' if structure
                     else 'logP 是结构估算值，不是实验测得的分配系数。')
    return {'status': 'completed', 'content': '\n'.join(lines)}


def _read_target(projection, query, read, offered, subjects):
    from src.agent.target_structure_followup import structure_values, target_function_summary
    from src.target_identifiers import canonical_target_identifier, target_mentions
    names = {canonical_target_identifier(name) or name.upper() for name in offered['target_ids']}
    requested_targets = set(target_mentions(query)) | {subject.upper() for subject in subjects.values()}
    if requested_targets - names:
        return {'status': 'partial', 'content': '指定对象与本次靶点检索记录不一致。', 'awaiting_read_clarification': True}
    target = target_facts(projection.history[-1], projection.session_id)
    structures = target.get('target_structure_evidence', {})
    ids = offered['structure_ids']
    named = structure_ids_in(query)
    fields = {}
    structure_fields = [field for field in read['fields'] if field != 'function']
    if structure_fields:
        try:
            ordinals = descriptor_positions(query, len(ids))
        except ValueError:
            return {'status': 'partial', 'content': '请核对所选结构的原编号。'}
        selected = ordinals or ([] if named else read['positions'])
        if any(not 1 <= n <= len(ids) for n in selected):
            return {'status': 'partial', 'content': '所选编号超出本次结构列表。'}
        from_positions = [ids[n - 1] for n in selected]
        if named and ordinals and named != from_positions:
            return {'status': 'partial', 'content': '给出的结构编号与 PDB ID 不一致，请核对。'}
        scope = read.get('row_scope')
        selected_ids = named or from_positions
        if not named and not ordinals:
            if scope == 'selected':
                current = structures.get('selected_structure_id')
                if not current and len(ids) == 1:
                    current = ids[0]
                if current not in ids:
                    return {'status': 'partial', 'content': '无法唯一确定该结构，请指定原编号或 PDB ID。',
                            'awaiting_read_clarification': True}
                selected_ids = [current]
            elif 'ligand_ids' in structure_fields and not scope and read['operation'] == 'values':
                return {'status': 'partial', 'content': '请指定要核对的结构编号或 PDB ID。',
                        'awaiting_read_clarification': True}
        rows = structures.get('structures', [])
        needs_selection = bool({'inhibitor', 'site_positions'}.intersection(structure_fields))
        if read['operation'] == 'readiness' or needs_selection:
            if (read.get('site_ref', '') not in query or any(pdb not in ids for pdb in named)
                    or read['positions'] and (not (named or ordinals)
                        or [ids.index(pdb) + 1 for pdb in selected_ids] != read['positions'])):
                return {'status': 'partial', 'content': '请核对本次结构编号和目标位点。'}
            if needs_selection:
                from src.agent.target_structure_followup import selected_structure_view
                return selected_structure_view(structures, selected_ids or ids, requested_targets, structure_fields)
            if 'ligand_ref' in read:
                ref = read['ligand_ref'].upper()
                matched = [row for row in rows if row['structure_id'] in (selected_ids or ids)]
                if (len(matched) != 1 or ref not in (matched[0].get('ligand_ids') or [])
                        or ref not in re.findall(r'[A-Z0-9_]+', query.upper())):
                    return {'status': 'partial', 'content': '无法唯一核对结构和配体编号，请确认对应记录。'}
        structure_view = structure_values(
            rows, list(dict.fromkeys(selected_ids or ids)),
            compare=read['operation'] != 'values', fields=structure_fields, with_ligands=scope == 'with_ligands',
        )
        if read['operation'] == 'readiness':
            site = read.get('site_ref', '')
            targets = {row.get('target') for row in rows
                       if row['structure_id'] in (selected_ids or ids)}
            symbol = next(iter(targets)) if len(targets) == 1 else None
            label = f' {symbol} ' if symbol else ''
            pocket = f'所问的 {site} 口袋' if site else '对接口袋'
            basis = '配体编号' if 'ligand_ids' in structure_fields else '分辨率'
            note = (f'仅凭{basis}不能确认{label}受体适合直接对接。本次检索未必覆盖全部结构。'
                    f'还需核对构象、链和突变、{pocket}的完整性、共晶配体的身份和位置，'
                    '检查质子化、关键水和辅因子，并考虑重对接验证。本次未执行对接。')
            return {'status': 'partial', 'content': structure_view['content'] + '\n' + note}
        if 'function' not in read['fields']:
            return structure_view
        fields['resolution'] = structure_view
    if 'function' in read['fields']:
        if any(pdb not in ids for pdb in named):
            fields['function'] = {'status': 'partial', 'content': '指定结构未全部出现在本会话的靶点检索中。'}
        else:
            fields['function'] = target_function_summary(target.get('target_function_evidence'))
    views = [fields[field] for field in read['fields']]
    return {'status': 'completed' if all(view['status'] == 'completed' for view in views) else 'partial',
            'content': '\n\n'.join(view['content'] for view in views)}


def read_displayed(projection, read, *, verified_positions=None, resolve_selection=None):
    verified_position = verified_positions[0] if verified_positions and len(verified_positions) == 1 else None
    source = read['source']
    pronoun = reviewed_column = None
    if source == 'descriptors':
        read = dict(read)
        pronoun = read.pop('pronoun_ref', None)
        reviewed_column = read.pop('reviewed_column', None)
    offered = catalog(projection).get(source) if projection.history else None
    query = projection.query.removesuffix(read['remaining']) if read['remaining'] else projection.query
    limits = source == 'activity' and read.get('operation') == 'limits'
    converting = source == 'activity' and read.get('operation') == 'conversion'
    inspection = source == 'activity' and read.get('operation') == 'inspect'
    inspecting = inspection and 'group' not in read
    if source in ('candidate_ranking', 'candidate_review') and offered is None:
        return {'status': 'not_calculated', 'content': '无法确认本会话的候选及排序证据。'}
    if (limits or converting or inspection) and offered is None:
        return {'status': 'not_calculated', 'content': '无法确认本会话的活性预测记录，未重新计算。'}
    if source == 'descriptors' and offered is None and read.get('operation') in (
            SCOPED_EVIDENCE | {'oral_evidence', 'solubility_evidence', 'highest', 'lowest'}):
        return {'status': 'not_calculated', 'content': '无法核对本会话的性质记录。'}
    if offered is None or not valid(read, offered):
        return {'content': '请核对要读取的本批记录、序号和字段。', 'status': 'partial'}
    previous = projection.history[-1]
    if not inspection:
        projection._retain_acknowledged_results()
    positions = read['positions']
    from .default_tool_selection import selection_subjects
    subjects = selection_subjects(query, for_read=source in ('descriptors', 'activity', 'target_batch'), pronoun_ref=pronoun)
    if source == 'candidate_ranking':
        return _read_ranking(projection, query, read, subjects)
    if inspection and not subjects:
        from .default_tool_selection import activity_clause_subjects
        subjects = activity_clause_subjects(query)
    if source in ('descriptors', 'activity') and not subjects:
        from src.system.molecular_input_parser import _MARKER
        if any(re.match(r'[`\'"A-Za-z0-9\[]', query[m.end():]) for m in _MARKER.finditer(query)):
            return {'status': 'partial', 'content': '请核对指定的 SMILES 或提供原表编号。'}
    if source == 'target':
        return _read_target(projection, query, read, offered, subjects)
    order = offered['rows']
    if source == 'target_batch' and subjects:
        # Resolve literal accessions at their place in the row expression so a
        # mixed list of accessions and ordinals preserves its written order.
        if any(not key.startswith('uniprot:') or value not in order for key, value in subjects.items()):
            return {'status': 'partial', 'content': '指定对象与这批结果不一致，请核对原清单。'}
        from .default_tool_selection import bind_accession_rows
        query = bind_accession_rows(query, {value: order.index(value) + 1 for value in subjects.values()})
        subjects = {}
    try:
        if source == 'descriptors' and verified_positions and len(verified_positions) == 2:
            from src.agent.contracts.displayed_row import arithmetic_positions
            named = list(arithmetic_positions(query, len(order)))
        else:
            named = descriptor_positions(query, len(order))
    except ValueError:
        named = [0]
    operands = []
    for key, value in subjects.items():
        if source in ('descriptors', 'activity') and key.startswith('smiles:'):
            matches = descriptor_matches(value, order)
            if len(matches) > 1:
                matches = [i for i in matches if i in named]
            if len(matches) != 1:
                if inspection:
                    from src.agent.evidence_followup import _cell
                    return {'status': 'not_calculated', 'content': f'缺少所选分子 {_cell(value)} 在本表的记录。未重新计算。'}
                return {'status': 'not_calculated' if limits or converting and not positions else 'partial',
                        'content': '请核对该结构在本批表格中的原始序号。'}
            operands.append((value, matches[0]))
            if matches[0] not in named:
                named.append(matches[0])
            continue
        if value not in order:
            return {'status': 'partial', 'content': '指定对象与这批结果不一致，请核对原清单。'}
        pos = order.index(value) + 1
        if pos not in named:
            named.append(pos)
    if read['operation'] == 'oral_lead' and not positions and named:
        positions = list(dict.fromkeys(named))
    if source == 'descriptors':
        prior = offered.get('previous_extreme')
        if read['operation'] in ('difference', 'subtract') and len(named) == 1:
            position = verified_position
            if position is None and prior and (ref := read.get('row_ref')) and ref in query:
                # Direct, non-planner reads accept only a standalone reference to the last winner.
                if displayed_row_position(ref, prior['position'], count=len(order)) == prior['position']:
                    position = prior['position']
            if position and position in (offered.get('selected_position'), prior and prior['position']):
                named.append(position)
                if verified_position and read.get('row_ref'):
                    operands.append((read['row_ref'], verified_position))
        # A unique result can resolve a pronoun for a local read only. An
        # explicit name, structure or ordinal still needs its own binding.
        if (prior and not read.get('row_scope') and not named and verified_position is None
                and read['operation'] in SCOPED_EVIDENCE | {'values', 'oral_evidence', 'origin', 'structure_scope'}
                and not read.get('row_ref') and not read.get('subject_ref')):
            named = [prior['position']]
            positions = positions or named
        else:
            projection.entry.pop('descriptor_extreme', None)
    if source == 'descriptors' and read['operation'] in ('values', 'origin', 'structure_scope'):
        ref = read.get('subject_ref')
        if ref in subjects.values():
            ref = None  # Already verified as a structure.
        if (read['operation'] == 'values' and offered.get('has_labels') and not (named or ref)
                and verified_position is None and not resolve_selection and read.get('row_scope') != 'one'):
            return {'status': 'not_calculated', 'content': '请核对要读取的分子名称、序号或 SMILES。'}
        if ref:
            from src.agent.planning.request_parsing import positive_intent_text
            _, rows = descriptor_rows(projection)
            matches = [i for i, row in enumerate(rows, 1) if ref == row.get('molecule_label')]
            if ref not in positive_intent_text(query) or len(matches) != 1 or named and matches != named:
                return {'status': 'not_calculated', 'content': '无法确认该名称对应的性质记录，请核对分子名称或 SMILES。'}
            named = matches
            positions = positions or named
    if source == 'descriptors' and read['operation'] == 'values' and resolve_selection:
        # A descriptor table and a generated card use independent numbering.
        # Only a unique match on the confirmed structure can connect them.
        reference_query = re.sub(r'\b' + re.escape(pronoun) + r'\b', ' ', query) if pronoun else query
        card = resolve_selection(reference_query, conditional_goal=True)
        matched = descriptor_matches(card.canonical_smiles, order) if card else []
        if len(matched) != 1 or positions and matched != positions or named and matched != named:
            return {'status': 'not_calculated', 'content': '当前卡片与所查性质记录不一致，本次未计算。'}
        projection.reviewed_card = card
        positions = named = matched
    if source == 'descriptors' and read['operation'] in ('origin', 'structure_scope'):
        if not positions:
            selected = offered.get('selected')
            positions = named or ([order.index(selected) + 1] if selected in order else list(range(1, len(order) + 1)))
        if resolve_selection:
            selected = resolve_selection(query, conditional_goal=True)
            if not selected or descriptor_matches(selected.canonical_smiles, order) != positions:
                return {'status': 'partial', 'content': '所选结构与已记录的性质不一致，无法核对来源。'}
    # The user's unambiguous structure takes priority over a stale selected row.
    # A contradictory ordinal and structure must still be rejected together.
    if (limits or converting or inspecting) and len(named) == 1 and (not positions or any(k.startswith('smiles:') for k in subjects)):
        positions = named
    if (source == 'descriptors' and read['operation'] in GROUP_READS and len(order) > 2
            and not named and not positions and not read.get('row_scope')):
        return {'status': 'partial', 'content': '请确认要查看整表，还是指定两个分子的原始序号。'}
    pair = source == 'descriptors' and read.get('row_scope') == 'pair' and len(order) > 2 and not named
    if verified_positions and len(verified_positions) == 2:
        bound = named or offered.get('previous_pair') or ([1, 2] if len(order) == 2 else [])
        if (tuple(bound) != verified_positions or positions != bound
                or source != 'descriptors' or read['operation'] not in ('difference', 'subtract')):
            return {'status': 'partial', 'content': '请核对要比较的两行。'}
        pair = True
    elif pair:
        # A proposal alone cannot choose rows, even if the model guessed two numbers.
        positions = offered.get('previous_pair', [])
    elif not named and source == 'target_batch' and 'row_order' in read:
        if displayed_row_position(query, offered.get('selected_position') or 0, count=len(order)) is not None:
            return {'status': 'partial', 'content': '请核对要读的本批序号。'}
    elif not named and positions:
        active = offered.get('selected_position')
        if offered.get('selected') in order:
            active = order.index(offered['selected']) + 1
        resolved = displayed_row_position(query, active, count=len(order))
        if resolved is not None:
            named = [resolved]
        elif verified_position is not None:
            named = [verified_position]
        elif read.get('row_ref'):
            return {'status': 'partial', 'content': '请核对本批记录的原始序号。'}
        elif (source == 'descriptors' and read['operation'] in ('origin', 'structure_scope')
              and positions == list(range(1, len(order) + 1))):
            named = positions
        elif positions != [active] and len(order) > 1:
            return {'status': 'partial', 'content': '请指定要查看的本批序号或结构。'}
    if inspection and read.get('group') == 'all' and all(1 <= n <= len(order) for n in named):
        named = []
    if (named and set(named) != set(positions)) or any(pos > len(order) for pos in positions):
        return {'status': 'not_calculated' if inspecting else 'partial', 'content': f'请核对本批 {len(order)} 项中的原始序号。'}
    op = read['operation']
    if source == 'candidate_review':
        if op in ('experiment_priority', 'evidence_gaps', 'screen'):
            from src.agent.candidate_evidence_followup import (
                review_batch, review_experiment_priority, review_ranking_evidence)
            from copy import deepcopy
            evidence = previous['candidate_evidence']
            projection.entry['candidate_evidence'] = deepcopy(evidence)
            if op == 'screen':
                return _screen_candidates(projection, evidence, query, read['criteria'])
            if op == 'experiment_priority':
                return review_experiment_priority(evidence, projection.session_id, query)
            return review_ranking_evidence(review_batch(evidence, projection.session_id))
        from src.agent.admet_readback import solubility_prediction_comparison
        comparison = solubility_prediction_comparison(previous['candidate_evidence'], projection.session_id, order)
        if comparison:
            projection.entry['candidate_evidence']['read_focus'] = dict(
                positions=positions or list(range(1, len(order) + 1)), endpoints=['Solubility_AqSolDB'],
                leading_positions=comparison['leading_positions'])
            return _oral_lead(comparison['content'])
        return {'status': 'partial', 'content': '本批缺少可核对的水溶解度预测。'}
    if source == 'target_batch':
        from src.agent.target_structure_followup import read_target_batch
        if 'row_order' in read:
            positions = _whole_batch_positions(read['row_order'], len(order))
        else:
            positions = list(dict.fromkeys(named or positions))
        view = read_target_batch(previous['target_batch_evidence'], positions, read.get('fields'))
        projection.entry['target_batch_evidence'] = view.pop('batch')
        return view
    if source == 'activity':
        from src.agent.activity_evidence_inspection import inspection_answer, requires_activity_evidence
        from src.agent.evidence_followup import _canonical, _converted_activity
        from src.target_identifiers import canonical_target_identifier, target_mentions
        record = previous['activity_evidence']
        mismatch = set(target_mentions(query)) - {canonical_target_identifier(name) for name in offered['targets']}
        if mismatch and not (limits or converting or inspection and requires_activity_evidence(query)):
            return {'status': 'partial', 'content': '指定靶点与本批活性预测记录不一致。', 'awaiting_read_clarification': True}
        if limits or converting or inspection:
            from src.agent.evidence_followup import rechecked_activity_evidence
            verified = rechecked_activity_evidence(record, projection.session_id)
            if not verified or mismatch or read.get('class_ref', '') not in query or len(positions) > 1:
                return {'status': 'not_calculated', 'content': '无法核对候选、靶点或分类，未重新计算。'}
            if inspection:
                projection._retain_acknowledged_results()
        if op in ('rank_consistent', 'filter') or op == 'inspect' and 'group' in read:
            if 'previous_filter' in offered or op == 'filter':
                # A fresh whole-batch view always starts from the verified source.
                order = list(record['smiles'])
        if op in ('rank_consistent', 'filter'):
            from src.agent.evidence_followup import rank_recorded_activity
            from src.agent.contracts.comparison_presentation import ActivityFilter, activity_literals
            condition = None
            if op == 'filter':
                condition = ActivityFilter.bind(read['filter'], activity_literals(query))
                if not condition:
                    return {'status': 'not_calculated', 'content': '请核对本批结果的筛选字段和数值。'}
            ranking = read.get('order', 'pic50_desc')
            view = rank_recorded_activity(record, order, projection.session_id, ranking=ranking, condition=condition)
            if not view:
                return {'status': 'not_calculated', 'content': '无法核对本批预测的候选或靶点，未重新计算。'}
            if 'activity_evidence' in view:
                projection.entry.update(activity_evidence=view['activity_evidence'],
                                        activity_display_order=view['activity_display_order'])
                projection.entry.pop('activity_filter', None)
                projection.entry.pop('activity_ranking', None)
                if ranking != 'input':
                    projection.entry['activity_ranking'] = ranking
                if condition:
                    projection.entry['activity_filter'] = dict(read['filter'])
                projection.entry.pop('activity_position', None)
                projection.entry.pop('activity_conversion', None)
            return {'status': view['status'], 'content': view['final_answer'], 'summary_content': view['summary_answer']}
        if op == 'inspect' and 'group' in read:
            return inspect_activity_group(projection, record, order, read)
        position = next(iter(positions), offered.get('selected_position') or (1 if len(order) == 1 else 0))
        if converting:
            options = conversion_options(read, query, offered['previous_conversion'])
            if not options:
                return {'status': 'not_calculated', 'content': '请指定换算的目标单位 μM 或 nM。'}
            projection.entry['activity_conversion'] = options
            projection.entry['activity_display_order'] = list(order)
        if inspecting:
            brief = read.get('brief', not read.get('raw_values'))
            if brief and not previous.get('activity_conversion'):
                projection.entry['activity_brief'] = True
            elif not brief:
                projection.entry.pop('activity_brief', None)
                projection.entry.pop('activity_conversion', None)
        if not 1 <= position <= len(order):
            return {'status': 'not_calculated',
                    'content': '请先指定本批活性预测的分子序号或 SMILES。未重新计算。'}
        selected = order[position - 1]
        if inspecting:
            result = inspection_answer(record, {'selectors': [selected], 'all': False, 'brief': brief,
                                                'raw_values': read.get('raw_values', False)})
        else:
            row = next(row for row in record['observations'][0]['data'] if _canonical(row['smiles']) == selected)
            if limits:
                from src.agent.evidence_followup import activity_limits
                result = activity_limits(row, read['fields'], read.get('class_ref'))
                if result['status'] == 'not_calculated':
                    return result
            else:
                result = _converted_activity(row, **options)
        projection.entry.update(activity_position=position, activity_display_order=order)
        if limits:
            projection.entry.pop('activity_conversion', None)
            return result
        return {'status': result['status'], 'content': result['final_answer'],
                'summary_content': result.get('summary_answer', result['final_answer'])}
    context, rows = descriptor_rows(projection)
    if op in ('origin', 'structure_scope'):
        fields = read.get('fields', offered['fields'])
        if not context or not set(fields) <= set(offered['fields']):
            return {'status': 'partial', 'content': '缺少已展示的性质记录，无法核对来源。'}
        answer = _descriptor_origin(rows, positions, fields, structure=op == 'structure_scope')
        if answer['status'] == 'completed':
            projection.entry.update(context, descriptor_view=op)
            _remember_row(projection, context, positions, fields)
        return answer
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
    if op == 'oral_evidence':
        if not positions:
            if len(rows) != 1:
                return {'status': 'partial', 'content': '有多个分子，请指定要解释的序号或结构。'}
            positions = [1]
        row = rows[positions[0] - 1]
        answer = oral_evidence(row['smiles'], {k: row.get(k) for k in offered['fields']})
        prior = offered.get('previous_extreme')
        if prior and prior['position'] == positions[0]:
            field = prior['field']
            direction = '最高' if prior['operation'] == 'highest' else '最低'
            metric = 'LogP' if field == 'logp' else FIELDS[field][0]
            answer['content'] = f"上一轮 `{row['smiles']}` 的计算{metric}{direction}。\n" + answer['content']
        return answer
    if op in ('identity', 'range', 'compare', 'difference', 'subtract'):
        from src.agent.planning.request_parsing import positive_intent_text
        from .scientific_obligations import DESCRIPTOR_COMPARATIVE, requested_descriptor_metrics
        from .property_comparison import comparison_columns, comparison_field_supported
        if op in ('difference', 'subtract'):
            columns = comparison_columns(positive_intent_text(query))
            valid_column = (comparison_field_supported(query, read['field'])
                            and (not columns or read['field'] in columns
                                 or reviewed_column == (op, read['field'])))
        else:
            metrics = ['molecular_weight' if m == 'mw' else m
                       for m in requested_descriptor_metrics(positive_intent_text(query))]
            valid_column = (op == 'identity' or not metrics or metrics == [read['field']]
                            or reviewed_column == (op, read['field']))
        query = positive_intent_text(query)
        if not valid_column:
            return {'status': 'partial', 'content': '请确认要比较哪一列的数值。'}
    if op == 'identity':
        if not metrics:
            return {'status': 'completed', 'content': '；'.join(
                f"性质表第 {i} 项的 SMILES：{order[i - 1]}" for i in positions) + '。'}
        if (len(positions) != 1 or (len(order) > 1 and not subjects)
                or len(metrics) != 1 or metrics[0] not in offered['fields']
                or DESCRIPTOR_COMPARATIVE.search(query)):
            return {'status': 'partial', 'content': '请核对要读取的性质字段和原表编号。'}
        op, read = 'values', dict(fields=metrics)
    if op == 'values':
        if not positions:
            current = offered.get('selected')
            positions = ([order.index(current) + 1] if current in order else [1] if len(order) == 1 else [])
        return _read_values(projection, query, context, rows, positions, read, offered,
                            reviewed_column=reviewed_column)
    if op in ('lowest', 'highest'):
        field = read['field']
        if reviewed_column != (op, field):
            return {'status':'partial','content':'请确认要比较的性质，以及需要最大值还是最小值。',
                    'awaiting_read_clarification':True}
    if 'relative_to' in read:
        from .property_comparison import extreme_indices
        direction, field = read['relative_to'], read['field']
        raw = raw_descriptor_values(rows, field)
        if (not raw or read['remaining'] or reviewed_column != ('difference', field, direction)):
            return {'status': 'partial', 'content': '无法核对当前所选分子和整表原始值，未计算差值。'}
        winners = extreme_indices(raw, 'max' if direction == 'highest' else 'min')
        if len(winners) != 1:
            return {'status': 'partial', 'content': '极值有并列，请指定要比较的原始序号。'}
        positions = [offered['selected_position'], winners[0] + 1]
        if positions[0] == positions[1]:
            return {'status': 'partial', 'content': '所选行本身就是该极值，请指定另一行。'}
        pair = True
    if pair and not positions:
        return _ask_rows(projection, context, rows, read)
    if op == 'lipinski' and named:
        positions = named
    return _descriptor_comparison(projection, context, rows, positions, read, offered, query, confirmed_pair=pair,
                                  verified_operands=operands if verified_position else ())


def _remember_pair(projection, context, order, positions, difference=None):
    projection.entry['descriptor_pair'] = dict(binding=_descriptor_binding(projection, context),
        order=tuple(order), positions=list(positions), difference=difference)


def _descriptor_comparison(projection, context, rows, positions, read, offered, query='', *,
                           confirmed_pair=False, verified_operands=()):
    op, order = read['operation'], offered['rows']
    if confirmed_pair and op not in ('difference', 'subtract'):
        _remember_pair(projection, context, order, positions)
    if op in SCOPED_EVIDENCE and not positions and not read.get('row_scope') and len(rows) > 1:
        current = offered.get('selected')
        if order.count(current) != 1:
            return {'status': 'partial', 'content': '请指定要讨论的分子序号或 SMILES。'}
        positions = [order.index(current) + 1]
    row_numbers = positions or range(1, len(rows) + 1)
    if op in ('oral_lead', 'optimization_evidence'):
        lines = []
        for i in row_numbers:
            row = rows[i - 1]
            values = []
            for key in ('molecular_weight', 'logp', 'tpsa', 'hbd', 'hba', 'qed', 'rotatable_bonds'):
                if key in offered['fields'] and finite_number(row.get(key)):
                    name, unit = FIELDS[key]
                    if key in ('hbd', 'hba'):
                        name = key.upper()
                    values.append(f'{name} {row[key]:.6g}{unit}')
            if values:
                lines.append(f"第 {i} 项 `{row['smiles']}`：" + '；'.join(values))
        if op == 'oral_lead':
            return _oral_lead('\n'.join(lines))
        lines.append('仅凭这些计算性质不能确定优化优先级。需要先明确靶点和项目目标，'
                     '再结合相同条件下的活性与选择性实验、溶解度、渗透性、代谢稳定性、安全性和合成可行性来判断。')
        return {'status': 'partial', 'content': '\n'.join(lines)}
    if op == 'lipinski':
        from .property_comparison import lipinski_report
        from .property_rows import completed_property_evidence
        position = positions[0] if len(positions) == 1 else offered.get('selected_position')
        current = completed_property_evidence(context, position) if position else None
        return lipinski_report(rows, positions, current=current)
    if op in LOGD_READS or op == 'solubility_evidence':
        facts = []
        for i in row_numbers:
            row = rows[i - 1]
            label = f"第 {i} 项 {row['smiles']}"
            if 'logp' in offered['fields'] and finite_number(row.get('logp')):
                facts.append(f"{label} 的计算 logP 为 {row['logp']:.6g}")
        if op in LOGD_READS:
            if len(facts) != len(row_numbers):
                return {'status': 'not_calculated', 'content': '所选行没有完整的已展示 logP 记录，未计算 logD。'}
            explanation = ('不能把计算 logP 直接当作指定 pH 下的 logD。还需知道分子的离子化状态和各形式在两相间的分配。'
                           '本次未计算 logD。')
            if op == 'logd_value':
                names = '、'.join(f"第 {i} 项 {order[i - 1]}" for i in row_numbers)
                return {'status': 'not_calculated', 'content': f'{names} 缺少 logD 数值。{explanation}'}
            return {'status': 'completed', 'content': '、'.join(facts) + '。' + explanation}
        evidence = '、'.join(facts) + '。' if facts else ''
        return {'status': 'partial', 'content': evidence +
                '仅凭这些描述符不能确定水溶解度或其排序。电离状态和固态形式也会影响溶解度，'
                '需要相同 pH 和温度下的实测数据或可核验的溶解度预测。本次未运行新预测。'}
    field = read['field']
    selected = [rows[i - 1] for i in row_numbers]
    numeric = raw_descriptor_values(selected, field)
    only_display = numeric is None and field == 'logp'
    if numeric is None:
        numeric = [row.get(field) for row in selected]
        if any(not finite_number(value) for value in numeric):
            return {'status': 'partial', 'content': '这批记录缺少该比较所需的原始数值。'}
    label, unit = FIELDS[field]
    if read.get('unit') == 'g/mol':
        label, unit = '摩尔质量', ' g/mol'

    def display(extreme=None, values=numeric):
        return '、'.join(f"第 {i} 项 {order[i - 1]}（{value:.6g}{unit}）"
                       for i, value in zip(row_numbers, values) if extreme is None or value == extreme)

    def span():
        low, high = min(numeric), max(numeric)
        gap = Decimal(str(high)) - Decimal(str(low))
        return f'{label}最低为{display(low)}，最高为{display(high)}，相差 {gap:.6g}{unit}。'

    listing = f'{label}：{display()}。\n' if op == 'compare' else ''
    if op in ('lowest', 'highest'):
        from .property_comparison import extreme_indices
        winners = extreme_indices(numeric, 'min' if op == 'lowest' else 'max', rounded_logp=only_display)
        interpretation = read.get('interpretation')
        lines = []
        if read.get('include_values') or interpretation:
            # Preserve the published values. Use unrounded observations to
            # order rows even when their displayed cells are identical.
            shown = [row.get(field) for row in selected]
            cells = display(values=shown) if all(map(finite_number, shown)) else display()
            lines.append(f'{label}：{cells}。')
        margin = read.get('include_margin')
        if margin and len(selected) < 2:
            return {'status': 'partial', 'content': '请指定至少两个分子以比较差距。'}
        if margin and only_display:
            return {'status': 'partial', 'content': '这批记录缺少该比较所需的原始数值。'}
        if only_display and len(winners) > 1:
            lines.append('显示的计算LogP相同或相近，舍入精度不足以确认高低。')
            return {'status': 'partial', 'content': '\n'.join(lines)}
        direction = '低' if op == 'lowest' else '高'
        basis = '（按显示值）' if only_display else ''
        lines.append(span() if margin else f'{label}最{direction}{basis}：{display(numeric[winners[0]])}。')
        if len(winners) == 1:
            position = row_numbers[winners[0]]
            smiles = order[position - 1]
            if not positions or len(positions) == len(rows) or confirmed_pair:
                remember_extreme(projection, context, field, op, position, smiles)
            if not margin and (read.get('include_values') or interpretation) and len(selected) == 2:
                metric = 'LogP' if field == 'logp' else label
                prefix = ''
                if field == 'logp' and not only_display and finite_number(selected[0].get(field)) and selected[0][field] == selected[1].get(field):
                    gap = abs(Decimal(str(numeric[0])) - Decimal(str(numeric[1])))
                    prefix = f"两项显示值均为 {selected[0][field]:.3f}，原始值相差 {float(gap):.6g}，"
                lines[-1] = f"{prefix}`{smiles}` 的计算{metric}更{direction}。"
        if interpretation == 'lipophilicity':
            lines.append('计算 logP 越高，表示越亲脂。实际水溶解度还受到电离状态和溶液条件的影响。')
        elif interpretation == 'oral_evidence':
            lines.append('仅凭这些计算性质不能断定哪个分子口服吸收更好，还需要溶解度、溶出、离子化和渗透性等证据。')
        return {'status': 'completed', 'content': '\n'.join(lines)}
    if only_display:
        return {'status': 'partial', 'content': listing + '这批记录缺少该比较所需的原始数值。'}
    if op in ('difference', 'subtract'):
        roles = (read['minuend'], read['subtrahend']) if op == 'subtract' else None
        try:
            # For two implicit rows both readings independently verified the operation and roles.
            pair = roles if confirmed_pair else subtraction_rows(
                query, len(rows), positions, roles, verified_operands=verified_operands)
        except ValueError:
            return {'status': 'partial', 'content': '请确认要从哪一项的数值中减去哪一项。'}
        # Record the operation actually displayed, including literal subtraction
        # recovered from an older absolute-gap proposal. This never selects a tool input.
        difference_view = dict(operation='difference', field=field)
        if pair:
            difference_view.update(operation='subtract', minuend=pair[0], subtrahend=pair[1])
        _remember_pair(projection, context, order, positions, difference_view)
        if pair:
            ordered = [numeric[positions.index(i)] for i in pair]
            return {'status': 'completed', 'content': signed_descriptor_difference(pair, ordered, label, unit)}
        if field == 'molecular_weight' and all(finite_number(row.get(field)) for row in selected):
            from .property_comparison import mass_gap
            gap = mass_gap([row[field] for row in selected], raw_descriptor_values(selected, field), unit)
            return {'status': 'completed', 'content': f"{selected[0]['smiles']} 和 {selected[1]['smiles']} 的{label}{gap}。"}
        difference = abs(Decimal(str(numeric[0])) - Decimal(str(numeric[1])))
        return {'status': 'completed', 'content': f"{selected[0]['smiles']} 和 {selected[1]['smiles']} 的{label}相差 {difference:.6g}{unit}。"}
    if op in ('range', 'compare'):
        return {'status': 'completed', 'content': listing + span()}
    raise ValueError('unknown_descriptor_operation')
