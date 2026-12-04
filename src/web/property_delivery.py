"""Bind descriptor calculations, missing measurements and result provenance to the user's request."""
import re
from dataclasses import dataclass

from src.agent.contracts.comparison_presentation import without_comparison_presentation
from src.agent.contracts.generation_request import has_generation_intent, requests_structural_modification
from src.agent.property_constraints import requested_property_bounds
from src.agent.planning.request_parsing import positive_intent_text, request_clauses
from src.agent.scientific_session.web_requirements import external_operation_requested, named_analysis_tools
from src.system.redaction import contains_secret_material
from .decision_request import DecisionAdmissionError
from .default_tool_selection import selection_subjects
from .displayed_science import FRESH
from .result_readback import _read_decision
from .scientific_obligations import (ScientificObligationCompiler, ScientificPlan, explicit_descriptor_metrics,
                                     is_descriptor_label, requested_descriptor_metrics)


DESIGN_QUESTIONS = ('design_evidence_scope', 'specific_design_advice')
_INTERPRETATIONS = ('descriptor_significance', 'efficacy_limit', 'oral_significance', 'oral_comparison',
                    'oral_screening_choice', *DESIGN_QUESTIONS)
_PROPERTIES_AND_RULES = {'property_calculator', 'drug_likeness_assessment'}
_DESCRIPTOR_TOPICS = {'property_calculator', 'drug_likeness_assessment', 'candidate_ranker', 'admet_predictor'}


@dataclass(frozen=True)
class ReviewedDelivery:
    plan: ScientificPlan
    missing: tuple[str, ...] = ()
    origin: bool = False
    interpretation: str | None = None
    question: str | None = None
    bound: bool = False
    focus_metric: str | None = None

    @property
    def design_question(self):
        return self.interpretation if self.interpretation in DESIGN_QUESTIONS else None


# Vocabulary identifies quantities to offer for review, not whether they were requested.
_QUANTITIES = {
    'pka': (re.compile(r'(?<![a-z])pKa(?![a-z])', re.I), 'pKa'),
    'ionization_fraction': (re.compile(r'电离|离子化|ioniz|ionis|(?<![a-z])pH(?![a-z])', re.I), '电离比例'),
}


def _independent_scientific_request(clause):
    compiler = ScientificObligationCompiler()
    if not compiler.is_profile_candidate(clause):
        return False
    plan = compiler.compile(clause)
    return plan.status == 'ready' or plan.missing_fields == ('smiles',)


def delivery_candidates(query, plan):
    """Return available missing fields, or None when the compiled request needs no review."""
    if plan.status == 'ready':
        if ('property_calculator' not in plan.required_tools or set(plan.required_tools) - _DESCRIPTOR_TOPICS):
            return None
    elif (not plan.missing_capabilities or
          set(plan.missing_capabilities) - {'metric:ionization_fraction', 'metric:unreviewed', 'ranking', 'generation'}):
        return None
    mentioned = {key: value for key, value in _QUANTITIES.items() if value[0].search(query)}
    topics = set(named_analysis_tools(query))
    if (not requested_descriptor_metrics(query) or contains_secret_material(query) or has_generation_intent(query)
            or requests_structural_modification(query)
            or external_operation_requested(query) or 'property_calculator' not in topics or topics - _DESCRIPTOR_TOPICS):
        return None
    if topics - {'property_calculator'} and any(
            set(named_analysis_tools(clause)) not in (set(), {'property_calculator'}, _PROPERTIES_AND_RULES)
            and _independent_scientific_request(clause)
            for clause in request_clauses(query)):
        # The goal planner owns the other tool and any candidate choice it depends on.
        return None
    if not mentioned:
        clauses = [clause.strip(' ，,；;。.!！?？\n') for clause in request_clauses(without_comparison_presentation(query))]
        clauses = [clause for clause in clauses if clause and not is_descriptor_label(clause)]
        # An input correction and its operation can span clauses but still specify
        # a single calculation. Offer review only alongside an independently bound calculation.
        if len(clauses) < 2:
            return None
        if not any(requested_descriptor_metrics(clause) and selection_subjects(clause) for clause in clauses):
            prefix = '，'.join(clauses[:-1])
            if not (requested_descriptor_metrics(prefix) and ScientificObligationCompiler().compile(prefix).canonical_smiles):
                return None
    positive = positive_intent_text(query)
    return {field: label for field, (pattern, label) in mentioned.items() if pattern.search(positive)}


async def review_property_delivery(model, mode, query, offered, original_plan, **limits):
    clauses = request_clauses(query)
    payload = {'clauses': dict(enumerate(clauses, 1)), 'rdkit_metrics': requested_descriptor_metrics(query),
               'quantities_outside_calculator': offered, 'available_record_fields': ['origin'],
               'interpretation_purposes': _INTERPRETATIONS}
    instruction = (
        'Review the complete descriptor request, including restrictions and questions in separate sentences. '
        'Return tool property_delivery, or a finish/chat decision with empty evidence_ids and JSON text, '
        'with {work:[original clause numbers], fields:{every offered field: '
        '"requested" or "context"}}. For a separate question about where the reported values came from '
        'or whether they were measured, add origin:the original number of that question clause. '
        'Omit origin otherwise. If the user also asks to interpret calculated results, return interpret (one '
        'listed purpose) and question (all original clause numbers for the interpretation and its qualifications). '
        'Use descriptor_significance for general use in screening, efficacy_limit for evidentiary limits on efficacy, '
        'oral_significance for general oral drug research, oral_comparison for interpreting absorption differences, '
        'oral_screening_choice for selecting an oral lead. Use design_evidence_scope when the user asks '
        'what these whole-molecule measurements can establish about future changes. Use specific_design_advice '
        'when they actually request a particular change or site. These explain existing evidence; generating '
        'or editing a structure is separate executable work. For these two design questions, optionally provide '
        'focus_metric (one calculated descriptor ID) only if the user singled it out as a comparison basis. '
        'Preserve any joint descriptor and drug-likeness calculation. '
        'Keep every condition and every numeric bound in work. '
        'An interpretation is not a calculation, an additional tool action, or an experimental prediction. An experimental reference, '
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
        return ReviewedDelivery(original_plan)
    if (not isinstance(proposal, dict) or not {'work', 'fields'} <= proposal.keys()
            or proposal.keys() - {'work', 'fields', 'origin', 'interpret', 'question', 'focus_metric'}):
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
    interpretation = proposal.get('interpret')
    focus = proposal.get('focus_metric')
    if 'focus_metric' in proposal and (interpretation not in DESIGN_QUESTIONS or type(focus) is not str):
        raise DecisionAdmissionError(error)
    questions = proposal.get('question', [])
    if 'interpret' in proposal or 'question' in proposal:
        if (interpretation not in _INTERPRETATIONS or not isinstance(questions, list) or not questions
                or any(type(i) is not int or not 1 <= i <= len(clauses) or i in positions or i == origin for i in questions)
                or questions != sorted(set(questions))):
            raise DecisionAdmissionError(error)
    question = ''.join(clauses[i - 1] for i in questions)
    missing = tuple(label for field, label in offered.items() if fields[field] == 'requested')
    if original_plan.status == 'ready' and len(positions) == len(clauses):
        return ReviewedDelivery(original_plan, missing)

    # A proposed subset must keep the original molecules and every executable step.
    work = ''.join(clauses[positions[0] - 1:positions[-1]])
    rest = ''.join(clause for i, clause in enumerate(clauses, 1) if i not in positions and i != origin and i not in questions)
    compiler = ScientificObligationCompiler()
    subjects = selection_subjects(query)
    if ((not subjects and not interpretation) or (subjects and subjects != selection_subjects(work))
            or (interpretation and rest.strip() and not offered)
            or not compiler.is_profile_candidate(work) or named_analysis_tools(rest)
            or external_operation_requested(rest) or requested_descriptor_metrics(rest)):
        raise DecisionAdmissionError(error)
    from .web_business import bound_property_calculation
    bound = bound_property_calculation(work.rstrip('，,；; ')) if interpretation else None
    plan = compiler.compile(bound or work)
    if plan.status != 'ready' or not (plan.required_tools == ('property_calculator',)
            or interpretation in DESIGN_QUESTIONS and set(plan.required_tools) == _PROPERTIES_AND_RULES):
        raise DecisionAdmissionError(error)
    if focus is not None:
        explicit = explicit_descriptor_metrics(question)
        positive = explicit_descriptor_metrics(positive_intent_text(question))
        if focus not in plan.metrics or (positive and focus not in positive) or (focus in explicit and focus not in positive):
            raise DecisionAdmissionError(error)
    if interpretation:
        for position in questions:
            clause = clauses[position - 1]
            positive = positive_intent_text(clause)
            if (set(named_analysis_tools(positive)) - _DESCRIPTOR_TOPICS
                    or _independent_scientific_request(clause) or external_operation_requested(clause)
                    or FRESH.search(positive) or any(requested_property_bounds(clause))
                    or set(explicit_descriptor_metrics(clause)) - set(plan.metrics)
                    or (not subjects and selection_subjects(clause))):
                raise DecisionAdmissionError(error)
    if origin:
        source_question = clauses[origin - 1]
        if (external_operation_requested(source_question) or FRESH.search(positive_intent_text(source_question))
                or set(named_analysis_tools(source_question)) - {'property_calculator'}
                or set(requested_descriptor_metrics(source_question)) - set(plan.metrics)):
            raise DecisionAdmissionError(error)
    if original_plan.status == 'ready':
        if (original_plan.canonical_smiles != plan.canonical_smiles or original_plan.metrics != plan.metrics):
            raise DecisionAdmissionError(error)
        if not interpretation:
            plan = original_plan
    elif not (missing or origin or interpretation):
        raise DecisionAdmissionError(error)
    return ReviewedDelivery(plan, missing, bool(origin), interpretation, question or None, bool(bound), focus)


def finish_property_delivery(result, view, delivery):
    """Append requested facts only after the tool has returned retainable results."""
    from src.agent.contracts.result import RunOutcome
    from src.agent.evidence import EvidenceLedger
    from .decision_chat import PROPERTY_COLUMNS, scientific_display_answer, web_scientific_display
    if (result.outcome not in (RunOutcome.COMPLETED, RunOutcome.PARTIAL)
            or not (delivery.origin or delivery.missing or delivery.design_question)):
        return view
    answer = (web_scientific_display(result, concise=True)
              or scientific_display_answer(result.tool_results, concise=True, metrics=delivery.plan.metrics) or '')
    if view is None:
        view = {'final_answer': answer, 'summary_answer': answer, 'warnings': [], 'status': result.outcome.value}
    notes = []
    incomplete = bool(delivery.missing)
    if delivery.origin or delivery.design_question:
        observations = [item for item in result.tool_results if item.tool_name == 'property_calculator' and item.data]
        verified = bool(observations) and all(
            item.error is None and item.quality.get('validated') is True and item.quality.get('evidence_id')
            and not item.quality.get('demo_mode') and not item.quality.get('fallback_used')
            and item.provenance and item.provenance.tool_name == item.tool_name and item.provenance.input_digest
            and not item.provenance.demo_mode and not item.provenance.fallback_used
            and item.provenance.output_digest in (None, EvidenceLedger.output_digest(item.data))
            for item in observations
        )
        if delivery.origin:
            notes.append('表中已返回的性质均由分子结构计算，非实测值。' if verified else '本次未能核实性质值的来源。')
        if delivery.design_question:
            values = [row['properties'] for item in observations for row in item.data
                      if isinstance(row, dict) and isinstance(row.get('properties'), dict) and row['properties']]
            if verified and values:
                if delivery.focus_metric:
                    label, key = next((label, key) for metric, label, key in PROPERTY_COLUMNS if metric == delivery.focus_metric)
                    if all(props.get(key) is not None for props in values):
                        notes.append(f'针对你关心的指标，可以表中的 {label} 为比较基准。')
                    else:
                        notes.append(f'部分结果缺少 {label}，无法完整比较。')
                        incomplete = True
                notes.append('这些数值描述整分子的性质，可用来按优化目标比较候选。它们没有测量各个位点对目标的贡献，'
                             '单凭这张表无法确定先改哪里。要选择位点，需要比较结构改动前后在相同条件下的测量结果。')
            else:
                notes.append('本次没有可核实的性质数据来回答这个设计问题。')
                incomplete = True
            if delivery.design_question == 'specific_design_advice':
                notes.append('针对该分子的具体优化建议尚未生成。')
                incomplete = True
        incomplete = incomplete or not verified
    if delivery.missing:
        notes.append('本次未计算 ' + '、'.join(delivery.missing) + '。')
    if '电离比例' in delivery.missing:
        notes.append('评估电离比例需要可靠的 pKa、相关电离状态和适用条件。')
    for field in ('final_answer', 'summary_answer', 'summary_answer_without_details'):
        if field in view or field != 'summary_answer_without_details':
            view[field] = (view.get(field) or answer).rstrip() + '\n\n' + ''.join(notes)
    if incomplete:
        view.update(status='partial', partial=True, success=False)
        result.outcome, result.success, result.partial = RunOutcome.PARTIAL, False, True
    result.final_answer = view['final_answer']
    return view
