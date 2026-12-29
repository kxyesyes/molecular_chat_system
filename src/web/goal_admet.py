"""The ADMET-AI observations that a read-only homepage goal can use."""

from src.agent.evidence import EvidenceLedger


ADMET_REPORT_INSTRUCTION = """
Only for a NEW admet_predictor result, if interpretation is requested
add admet_report to the arguments. Map each endpoint ID whose meaning the user wants to the COMPLETE
original clause asking about it. Resolve references by requested column order. Use "limitations" for
general prediction limits, "screening" for interpreting risk across the panel. Multiple keys may cite
one clause. Omit declined topics and omit this field for values alone. Do not provide numbers or
conclusions. This field cannot select endpoints or authorize a tool. Supply endpoint_refs as usual."""


def bind_admet_report(query, report, focus=None):
    from src.agent.planning.request_parsing import bind_report_fields
    from .decision_chat import _requested_admet_endpoints

    columns = _requested_admet_endpoints(query) if focus is None else focus
    return bind_report_fields(query, report, {'limitations', 'screening', *columns})


def report_notes(fields, columns, rows):
    """Only interpret matched observations on one consistent scale across the rows."""
    from src.agent.admet_readback import endpoint_explanation, endpoint_value

    def task_type(key):
        details = [row.get('admet', {}).get('endpoints', {}).get(key) for row in rows]
        if not details or any(endpoint_value(key, d) is None or d.get('source') != 'admet_ai_model'
                              or d.get('validity') == 'out_of_range' for d in details):
            return None
        if len({(d['task_type'], d['unit']) for d in details}) != 1:
            return None
        return details[0]['task_type']

    notes, warnings = [], []
    if 'limitations' in fields:
        warnings.append('ADMET 预测已产生，但模型预测局限的说明尚未生成。')
    if 'screening' in fields:
        panel = columns or (rows[0].get('admet', {}).get('endpoints', {}) if rows else ())
        if any(task_type(key) == 'classification' for key in panel):
            notes.append('表中分类预测分数用于模型筛查，不能直接作为人体发生风险的概率。')
        else:
            warnings.append('缺少可核对的分类预测，无法说明筛查风险。')
    limits = {
        'hERG': '它不是实测 IC50，也不能直接当作人体心脏毒性的概率。'
                '应结合模型适用域、hERG 实验、暴露水平及其他安全性证据判断。',
        'DILI': '不能直接当作人体发生肝损伤的概率，也不能证明会或不会发生肝损伤。'
                '应结合模型适用域、剂量、暴露及相关实验和临床证据判断。',
        'CYP3A4_Veith': '不能将 CYP3A4 抑制模型的分类分数直接当作人体不良反应概率。'
                        '还需结合抑制实验、暴露水平及潜在药物相互作用等证据判断。',
    }
    for key in fields:
        if key in ('limitations', 'screening'):
            continue
        kind = task_type(key) if key in columns else None
        if not kind or key in limits and kind != 'classification':
            if '请求的端点数值解释未完成。' not in warnings:
                warnings.append('请求的端点数值解释未完成。')
            continue
        note = endpoint_explanation(key, kind)
        if kind == 'classification':
            note += limits.get(key, '不能由此推断人体事件发生概率。')
        notes.append(note)
    return notes, warnings


class EndpointProjectionError(ValueError):
    """The requested ADMET display fields could not be bound to the user's request."""


def plan_endpoints(query, proposed, refs, schema):
    """Bind a display projection. No endpoint selection changes the scientific tool input."""
    from src.agent.admet_readback import ENDPOINT_ALIASES, _ENDPOINT, bind_admet_endpoints
    from src.agent.planning.request_parsing import positive_intent_text

    if (not isinstance(proposed, list) or not isinstance(refs, dict) or
            any(not isinstance(key, str) or not 0 < len(key) <= 100 for key in proposed) or
            any(not isinstance(key, str) or not isinstance(term, str) or not 0 < len(term.strip()) <= 180
                for key, term in refs.items())):
        raise EndpointProjectionError('请核对要读出的 ADMET 端点及其在当前问题中的依据。')
    canonical = {key.casefold(): key for key in (*ENDPOINT_ALIASES.values(), *schema)}
    canonical.update(ENDPOINT_ALIASES)
    names = [canonical.get(key.strip().casefold(), key.strip()) for key in proposed]
    refs = {canonical.get(key.strip().casefold(), key.strip()): term for key, term in refs.items()}
    if not all(_ENDPOINT.fullmatch(key) for key in names) or not refs.keys() <= set(names):
        raise EndpointProjectionError('请从 ADMET 目录选择端点 ID，按同一端点提供本轮提问的原文。')
    catalog = tuple(dict.fromkeys((*canonical.values(), *names)))
    positive = positive_intent_text(query)
    explicit, _, _ = bind_admet_endpoints(catalog, [], query, positive, {}, '', None)
    # Unknown literal endpoint IDs can be reported as unavailable. For a paraphrase
    # require both an actual catalog entry and a source span from this request.
    if any(key not in explicit and (key not in schema or key not in refs) for key in names):
        correction = ('本轮明确点名的端点为 ' + '、'.join(explicit) + '。' if explicit
                      else '若请求完整 ADMET 预测，省略 endpoints 和 endpoint_refs，只提交 smiles。')
        raise EndpointProjectionError('请按当前问题及可用端点目录选择 ADMET 指标。' + correction)
    selected, unresolved, _ = bind_admet_endpoints(catalog, names, query, positive, refs, '', None)
    if unresolved or not set(names) <= set(selected):
        raise EndpointProjectionError('ADMET 端点与本轮问题不一致，请核对指标、排除项和原文依据。')
    return tuple(selected), tuple((key, refs[key]) for key in selected if key in refs)


def reviewed_endpoints(query, refs, checked, schema):
    """Two independent reads must agree on the columns of one prediction."""
    if (not isinstance(refs, dict) or not refs.keys() <= set(schema)
            or checked != list(refs) or any(not isinstance(term, str) or not term.strip()
                                           or term not in query for term in refs.values())):
        raise EndpointProjectionError('请核对需要的 ADMET 指标。')
    selected, _ = plan_endpoints(query, list(refs), refs, schema)
    if selected != tuple(checked):
        raise EndpointProjectionError('请核对 ADMET 指标和原问题中的顺序。')
    return selected


def current_source(rows, backend):
    """An old prediction still belongs to this loaded model and endpoint schema."""
    if backend is None or not rows:
        return False
    expected = {'model_version': getattr(backend, 'version', None), 'weights_id': getattr(backend, 'weights_id', None),
                'data_version': getattr(backend, 'data_version', None)}
    return all(expected.values()) and all(
        all(row['admet'].get(key) == value for key, value in expected.items()) for row in rows)


def checked_prediction(result, smiles, backend):
    """The typed adapter has validated each endpoint. Bind these rows to this call."""
    from src.admet.predictor import ADMETPredictor

    provenance = result.provenance
    if (not provenance or provenance.model_name != 'ADMET-AI'
            or provenance.input_digest != EvidenceLedger.output_digest(smiles)
            or provenance.output_digest != EvidenceLedger.output_digest(result.data)
            or not all(row.get('status') == 'succeeded' for row in result.data)):
        return []
    try:
        ADMETPredictor._validate_batch_rows(result.data, smiles, [
            f'molecule-{i:03d}' for i in range(1, len(smiles) + 1)], backend=backend)
    except ValueError:
        return []
    if not current_source(result.data, backend) or provenance.model_version != backend.version:
        return []
    lineage = ADMETPredictor._lineage_metadata(result.data, result.data, backend=backend)
    if result.evidence != lineage['evidence'] or any(result.quality.get(key) != value
            for key, value in lineage['quality'].items()):
        return []
    facts = []
    for row in result.data:
        admet = row['admet']
        public = {key: admet[key] for key in (
            'prediction_method', 'model_name', 'model_version', 'weights_id', 'data_version',
            'risk_count', 'total_endpoints', 'risk_threshold', 'risk_endpoint_ids')}
        public['endpoints'] = {
            name: {key: entry[key] for key in ('unit', 'value', 'source', 'task_type', 'category', 'validity') if key in entry}
            for name, entry in admet['endpoints'].items()}
        facts.append({'smiles': row['smiles'], 'admet': public})
    return facts


def delivered_candidate_evidence(observations, query, session_id, *, order_by=None):
    """Bind ordinal reads to the one delivered ADMET table and its original receipt."""
    from rdkit import Chem
    from src.agent.candidate_evidence_followup import admet_readback_fields, checked_candidate_snapshot

    tables = [r for r in observations.values() if r['tool_name'] == 'admet_predictor']
    if len(tables) != 1:
        return None
    table, = tables
    if not (table.get('source_trace_id') and table.get('source_evidence_id')):
        return None
    facts = table['facts']
    if order_by:
        # Follow-up numbers refer to the original property rows. The ADMET
        # receipt itself must remain in the exact order the backend processed.
        batches = [r['facts'] for r in observations.values() if r['tool_name'] == 'property_calculator']
        if len(batches) != 1 or len(batches[0]) != len(facts):
            return None
        inputs = batches[0]
        positions = order_by.positions(inputs)
        if not positions or any(inputs[i]['smiles'] != fact['smiles'] for i, fact in zip(positions, facts)):
            return None
        facts = [fact for _, fact in sorted(zip(positions, facts))]
    candidates = [
        dict(canonical_smiles=Chem.CanonSmiles(row['smiles']), admet=admet_readback_fields(row['admet']),
             sources=[dict(tool_name='admet_predictor', evidence_id=table['source_evidence_id'])])
        for row in facts]
    return checked_candidate_snapshot(dict(session_id=session_id, trace_id=table['source_trace_id'],
                                           query=query, candidates=candidates))


async def review_batch_prediction(model, mode, question, schema, **limits):
    """Interpret the complete request without the first proposal or any row contents."""
    from .result_readback import _read_decision
    from src.agent.planning.evaluation_request import report_clauses
    prompt = (
        'Task: review_batch_prediction. Decide whether the user explicitly requests a NEW prediction '
        'of named ADMET endpoints for ALL entries in the current table. Reject an inference from '
        'descriptors, readback, negation, hypothetical, special conditions, subset, additional input '
        'or other task. Distinguish default settings from a condition on execution, and the use of '
        'existing inputs from reading existing outputs. A comparison of the requested predictions is part of the same task. '
        'Use version 1, action finish, response_kind chat and empty evidence_ids. In text return only '
        'JSON {"intent":"clarify"} or {"intent":"predict","group_ref":"exact group phrase",'
        '"count":0,"endpoint_refs":{"endpoint ID":"exact words naming endpoint"}}. '
        'The table has just been discussed. A plural pronoun referring to its entries can name the '
        'whole group. A direct instruction to estimate an endpoint with a model is a prediction, '
        'even if the user describes the endpoint informally rather than naming it. '
        'When contrasting groups, quote the full noun phrase for the current group including any count. '
        'Copy both group_ref and each endpoint phrase verbatim. Use the number of molecules '
        'specified by the user, including dual pronouns, or 0 if no number was stated. '
        'Use only the listed IDs. Solubility_AqSolDB estimates how much compound dissolves in water. '
        'Do not choose molecules, supply values or call a scientific tool.')
    payload = dict(question=question, endpoint_ids=schema)
    clauses = report_clauses(question)
    if clauses:
        payload['clauses'] = clauses
        prompt += (' If a separate prefix or suffix of complete clauses ONLY identifies the current table or describes '
                   'past work, include background_clauses with those integer clause IDs in order. '
                   'Never exclude a requested task, restriction, condition or endpoint. Reject any older table.')
    return await _read_decision(model, mode, prompt, payload, **limits)


async def bind_batch_prediction(projection, tools, review, *, current_group=None):
    """Resolve a whole-table request from the current socket, never from a model-supplied structure."""
    from functools import partial
    from src.agent.contracts.displayed_row import descriptor_positions
    from src.agent.planning.evaluation_request import report_clauses
    from src.agent.planning.request_parsing import partition_clauses
    from src.agent.scientific_session.web_requirements import readonly_operation_text
    from .default_tool_selection import check_report_scope, selection_subjects
    from .displayed_science import descriptor_rows, pair_reference
    from .scientific_obligations import ScientificObligationCompiler

    query = projection.query
    context, rows = descriptor_rows(projection)
    if (not 2 <= len(rows) <= 16 or context.get('batch_property_evidence', {}).get('superseded_by_single')
            or readonly_operation_text(query) != query or selection_subjects(query)
            or len(rows) != 2 and pair_reference(query, len(rows))):
        return None
    try:
        if descriptor_positions(query, len(rows)):
            return None
    except ValueError:
        return None
    available = tools.catalog.get('admet_predictor')
    if not available or not available['endpoint_ids']:
        return None
    schema = available['endpoint_ids']
    proposal = await review(review_batch_prediction, query, schema)
    fields = {'intent', 'group_ref', 'count', 'endpoint_refs'}
    if (not isinstance(proposal, dict) or set(proposal) not in (fields, fields | {'background_clauses'})
            or proposal['intent'] != 'predict' or type(proposal['count']) is not int
            or proposal['count'] not in (0, len(rows)) or not isinstance(proposal['group_ref'], str)
            or not proposal['group_ref'].strip() or proposal['group_ref'] not in query):
        return None
    work = query
    expected = dict(measurements=['admet'], count=proposal['count'])
    if 'background_clauses' in proposal:
        clauses = report_clauses(query)
        ids = proposal['background_clauses']
        try:
            _, work, _ = partition_clauses(list(clauses.values()), ids)
        except ValueError:
            return None
        if ids[0] != 1 and ids[-1] != len(clauses):
            return None
        expected['calculation'] = [i for i in clauses if i not in ids]
    if current_group is not None and (proposal['group_ref'] != current_group or current_group not in work):
        return None
    refs = proposal['endpoint_refs']
    if (not isinstance(refs, dict) or not refs or not refs.keys() <= set(schema)
            or any(not isinstance(ref, str) or not ref.strip() or ref not in work for ref in refs.values())):
        return None

    # Verify all requested work without sharing the proposal, values or even the table size.
    scope = await review(partial(check_report_scope, displayed_batch=True), query, schema)
    if not isinstance(scope, dict):
        return None
    checked = scope.pop('endpoints', None)
    if (scope != expected or type(scope['count']) is not int
            or any(type(i) is not int for i in scope.get('calculation', ()))):
        return None
    try:
        endpoints = reviewed_endpoints(query, refs, checked, schema)
        plan = ScientificObligationCompiler().compile_batch_prediction(
            query, [row['smiles'] for row in rows], endpoints)
    except ValueError:
        return None
    projection.batch_admet_endpoints = endpoints
    return plan
