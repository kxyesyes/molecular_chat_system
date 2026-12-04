"""Bind a partial descriptor calculation to the user's original request and tool capabilities."""
import re

from src.agent.planning.request_parsing import positive_intent_text, request_clauses
from src.agent.scientific_session.web_requirements import external_operation_requested, named_analysis_tools
from src.system.redaction import contains_secret_material
from .decision_request import DecisionAdmissionError
from .default_tool_selection import selection_subjects
from .result_readback import _read_decision
from .scientific_obligations import ScientificObligationCompiler, requested_descriptor_metrics


# Vocabulary identifies quantities to offer for review, not whether they were requested.
_QUANTITIES = {
    'pka': (re.compile(r'(?<![a-z])pKa(?![a-z])', re.I), 'pKa'),
    'ionization_fraction': (re.compile(r'电离|离子化|ioniz|ionis|(?<![a-z])pH(?![a-z])', re.I), '电离比例'),
}


def delivery_candidates(query, plan):
    if not any(pattern.search(query) for pattern, _ in _QUANTITIES.values()):
        return {}
    if plan.status == 'ready':
        if plan.required_tools != ('property_calculator',):
            return {}
    elif (not plan.missing_capabilities or
          set(plan.missing_capabilities) - {'metric:ionization_fraction', 'metric:unreviewed'}):
        return {}
    if (not requested_descriptor_metrics(query) or contains_secret_material(query)
            or external_operation_requested(query) or named_analysis_tools(query) != ('property_calculator',)):
        return {}
    positive = positive_intent_text(query)
    return {field: label for field, (pattern, label) in _QUANTITIES.items() if pattern.search(positive)}


async def review_property_delivery(model, mode, query, offered, original_plan, **limits):
    clauses = request_clauses(query)
    payload = {'clauses': dict(enumerate(clauses, 1)), 'rdkit_metrics': requested_descriptor_metrics(query),
               'quantities_outside_calculator': offered}
    instruction = (
        'Review the complete descriptor request, including restrictions and questions in separate sentences. '
        'Return tool property_delivery, or a finish/chat decision with empty evidence_ids and JSON text, '
        'with {work:[original clause numbers], fields:{every offered field: '
        '"requested" or "context"}}. Work is the contiguous independent RDKit calculation including its '
        'constraints. Requested means the user wants a value that the calculator does not provide. '
        'Context includes exclusions, supplied values and background information. Keep the entire meaning. '
        'If the calculation depends on a missing measurement, or any other task, input, condition, or '
        'instruction would be lost, return {}. Do not propose numbers, edited text, or a tool execution.')
    proposal = await _read_decision(model, mode, instruction, payload, review_tool='property_delivery', **limits)
    error = 'request_clarification_required'
    if not isinstance(proposal, dict) or proposal.keys() != {'work', 'fields'}:
        raise DecisionAdmissionError(error)
    positions, fields = proposal['work'], proposal['fields']
    if (not isinstance(fields, dict) or fields.keys() != offered.keys()
            or any(value not in ('requested', 'context') for value in fields.values())
            or not isinstance(positions, list) or not positions
            or any(type(i) is not int or not 1 <= i <= len(clauses) for i in positions)
            or positions != list(range(positions[0], positions[-1] + 1))):
        raise DecisionAdmissionError(error)
    missing = tuple(label for field, label in offered.items() if fields[field] == 'requested')
    if original_plan.status == 'ready' and len(positions) == len(clauses):
        return original_plan, missing

    # A proposed subset must keep the original molecules and every executable step.
    work = ''.join(clauses[positions[0] - 1:positions[-1]])
    rest = ''.join(clauses[:positions[0] - 1] + clauses[positions[-1]:])
    compiler = ScientificObligationCompiler()
    subjects = selection_subjects(query)
    if (not subjects or subjects != selection_subjects(work)
            or not compiler.is_profile_candidate(work) or named_analysis_tools(rest)
            or external_operation_requested(rest) or requested_descriptor_metrics(rest)):
        raise DecisionAdmissionError(error)
    plan = compiler.compile(work)
    if plan.status != 'ready' or plan.required_tools != ('property_calculator',):
        raise DecisionAdmissionError(error)
    if original_plan.status == 'ready':
        if (original_plan.canonical_smiles != plan.canonical_smiles or original_plan.metrics != plan.metrics):
            raise DecisionAdmissionError(error)
        return original_plan, missing
    if not missing:
        raise DecisionAdmissionError(error)
    return plan, missing
