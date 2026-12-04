"""Bind descriptor calculations, missing measurements and result provenance to the user's request."""
import re

from src.agent.contracts.comparison_presentation import without_comparison_presentation
from src.agent.planning.request_parsing import positive_intent_text, request_clauses
from src.agent.scientific_session.web_requirements import external_operation_requested, named_analysis_tools
from src.system.redaction import contains_secret_material
from .decision_request import DecisionAdmissionError
from .default_tool_selection import selection_subjects
from .result_readback import _read_decision
from .scientific_obligations import ScientificObligationCompiler, is_descriptor_label, requested_descriptor_metrics


# Vocabulary identifies quantities to offer for review, not whether they were requested.
_QUANTITIES = {
    'pka': (re.compile(r'(?<![a-z])pKa(?![a-z])', re.I), 'pKa'),
    'ionization_fraction': (re.compile(r'电离|离子化|ioniz|ionis|(?<![a-z])pH(?![a-z])', re.I), '电离比例'),
}


def delivery_candidates(query, plan):
    """Return available missing fields, or None when the compiled request needs no review."""
    if plan.status == 'ready':
        if plan.required_tools != ('property_calculator',):
            return None
    elif (not plan.missing_capabilities or
          set(plan.missing_capabilities) - {'metric:ionization_fraction', 'metric:unreviewed'}):
        return None
    mentioned = {key: value for key, value in _QUANTITIES.items() if value[0].search(query)}
    if (not requested_descriptor_metrics(query) or contains_secret_material(query)
            or external_operation_requested(query) or named_analysis_tools(query) != ('property_calculator',)):
        return None
    if not mentioned:
        clauses = [clause.strip(' ，,；;。.!！?？\n') for clause in request_clauses(without_comparison_presentation(query))]
        clauses = [clause for clause in clauses if clause and not is_descriptor_label(clause)]
        # An input correction and its operation can span clauses but still specify
        # a single calculation. Offer review only alongside an independently bound calculation.
        if len(clauses) < 2 or not any(requested_descriptor_metrics(clause) and selection_subjects(clause)
                                       for clause in clauses):
            return None
    positive = positive_intent_text(query)
    return {field: label for field, (pattern, label) in mentioned.items() if pattern.search(positive)}


async def review_property_delivery(model, mode, query, offered, original_plan, **limits):
    clauses = request_clauses(query)
    payload = {'clauses': dict(enumerate(clauses, 1)), 'rdkit_metrics': requested_descriptor_metrics(query),
               'quantities_outside_calculator': offered, 'available_record_fields': ['origin']}
    instruction = (
        'Review the complete descriptor request, including restrictions and questions in separate sentences. '
        'Return tool property_delivery, or a finish/chat decision with empty evidence_ids and JSON text, '
        'with {work:[original clause numbers], fields:{every offered field: '
        '"requested" or "context"}}. For a separate question about where the reported values came from '
        'or whether they were measured, add origin:the original number of that question clause. '
        'Omit origin otherwise. An experimental reference, '
        'an exclusion or a request only for values does not request origin. Work is the contiguous independent RDKit calculation including its '
        'constraints. Requested means the user wants a value that the calculator does not provide. '
        'Context includes exclusions, supplied values and background information. If no quantities were '
        'offered and the original calculator already covers the entire request, including any formatting '
        'instructions, return {"route":"compiled"}. Keep the entire meaning. '
        'If the calculation depends on a missing measurement, or any other task, input, condition, or '
        'instruction would be lost, return {}. Do not propose numbers, edited text, or a tool execution.')
    proposal = await _read_decision(model, mode, instruction, payload, review_tool='property_delivery', **limits)
    error = 'request_clarification_required'
    if proposal == {'route': 'compiled'} and not offered:
        return original_plan, (), False
    if not isinstance(proposal, dict) or proposal.keys() not in ({'work', 'fields'}, {'work', 'fields', 'origin'}):
        raise DecisionAdmissionError(error)
    origin = proposal.get('origin')
    positions, fields = proposal['work'], proposal['fields']
    if (not isinstance(fields, dict) or fields.keys() != offered.keys()
            or any(value not in ('requested', 'context') for value in fields.values())
            or not isinstance(positions, list) or not positions
            or any(type(i) is not int or not 1 <= i <= len(clauses) for i in positions)
            or positions != list(range(positions[0], positions[-1] + 1))):
        raise DecisionAdmissionError(error)
    if 'origin' in proposal and (type(origin) is not int or not 1 <= origin <= len(clauses) or origin in positions):
        raise DecisionAdmissionError(error)
    missing = tuple(label for field, label in offered.items() if fields[field] == 'requested')
    if original_plan.status == 'ready' and len(positions) == len(clauses):
        return original_plan, missing, False

    # A proposed subset must keep the original molecules and every executable step.
    work = ''.join(clauses[positions[0] - 1:positions[-1]])
    rest = ''.join(clause for i, clause in enumerate(clauses, 1) if i not in positions and i != origin)
    compiler = ScientificObligationCompiler()
    subjects = selection_subjects(query)
    if (not subjects or subjects != selection_subjects(work)
            or not compiler.is_profile_candidate(work) or named_analysis_tools(rest)
            or external_operation_requested(rest) or requested_descriptor_metrics(rest)):
        raise DecisionAdmissionError(error)
    plan = compiler.compile(work)
    if plan.status != 'ready' or plan.required_tools != ('property_calculator',):
        raise DecisionAdmissionError(error)
    if origin:
        from .displayed_science import FRESH
        source_question = clauses[origin - 1]
        if (external_operation_requested(source_question) or FRESH.search(positive_intent_text(source_question))
                or set(named_analysis_tools(source_question)) - {'property_calculator'}
                or set(requested_descriptor_metrics(source_question)) - set(plan.metrics)):
            raise DecisionAdmissionError(error)
    if original_plan.status == 'ready':
        if (original_plan.canonical_smiles != plan.canonical_smiles or original_plan.metrics != plan.metrics):
            raise DecisionAdmissionError(error)
        return original_plan, missing, bool(origin)
    if not (missing or origin):
        raise DecisionAdmissionError(error)
    return plan, missing, bool(origin)


def finish_property_delivery(result, view, metrics, *, origin, missing):
    """Append requested facts only after the tool has returned retainable results."""
    from src.agent.contracts.result import RunOutcome
    from src.agent.evidence import EvidenceLedger
    from .decision_chat import scientific_display_answer, web_scientific_display
    if result.outcome not in (RunOutcome.COMPLETED, RunOutcome.PARTIAL):
        return view
    answer = (web_scientific_display(result, concise=True)
              or scientific_display_answer(result.tool_results, concise=True, metrics=metrics) or '')
    if view is None:
        view = {'final_answer': answer, 'summary_answer': answer, 'warnings': [], 'status': result.outcome.value}
    notes = []
    incomplete = bool(missing)
    if origin:
        observations = [item for item in result.tool_results if item.tool_name == 'property_calculator' and item.data]
        verified = bool(observations) and all(
            item.error is None and item.quality.get('validated') is True and item.quality.get('evidence_id')
            and not item.quality.get('demo_mode') and not item.quality.get('fallback_used')
            and item.provenance and item.provenance.tool_name == item.tool_name and item.provenance.input_digest
            and not item.provenance.demo_mode and not item.provenance.fallback_used
            and item.provenance.output_digest in (None, EvidenceLedger.output_digest(item.data))
            for item in observations
        )
        notes.append('表中已返回的性质均由分子结构计算，非实测值。' if verified else '本次未能核实性质值的来源。')
        incomplete = incomplete or not verified
    if missing:
        notes.append('本次未计算 ' + '、'.join(missing) + '。')
    if '电离比例' in missing:
        notes.append('评估电离比例需要可靠的 pKa、相关电离状态和适用条件。')
    for field in ('final_answer', 'summary_answer', 'summary_answer_without_details'):
        if field in view or field != 'summary_answer_without_details':
            view[field] = (view.get(field) or answer).rstrip() + '\n\n' + ''.join(notes)
    if incomplete:
        view.update(status='partial', partial=True, success=False)
        result.outcome, result.success, result.partial = RunOutcome.PARTIAL, False, True
    result.final_answer = view['final_answer']
    return view
