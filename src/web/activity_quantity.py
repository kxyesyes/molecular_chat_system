"""Interpret the requested endpoint operation before authorizing an activity tool."""
from dataclasses import dataclass
import re

from src.agent.contracts.decision import ClarifyDecision, FinishDecision, ToolDecision
from src.agent.planning.request_parsing import positive_intent_text
from src.agent.tools.activity_input import activity_target, parse_activity_input
from src.agent.tools.base_tool import BaseMolecularTool
from src.system.scientific_public_data import public_scientific_data


QUANTITY_INSTRUCTION = """Determine what the latest user asks to deliver. An endpoint term (IC50, pIC50)
does not request a new prediction. No domain tool is offered in this decision. Return one version "1" MedChat
decision. Use the language of the user. Use every independent request, including separate measurements and
predictions. Never invent a reading, unit, inequality, SMILES, target or model result.
For a conceptual question use action "finish", response_kind "chat", evidence_ids [], and answer the
question directly in text. A prohibition on prediction is binding. Explain the negative logarithm of
the molar IC50 when relevant. Use a qualitative explanation without numerical examples. Never give
a guessed numerical answer for a conversion or prediction.
For conversion or an explicitly requested NEW prediction, use one decision envelope. For both operations
the complete JSON shape is:
{"decision":{"version":"1","action":"tool","tool_name":"interpret_activity","purpose":"identify requested operations","arguments":{"measurement":{"quantity":"IC50","reading":"<original reading>","output":"pIC50"},"prediction":"<original prediction clause>"}}}
Omit the measurement or prediction field when that operation was not requested. For measurement, quantity
is the supplied endpoint (IC50 or pIC50). Copy the original reading including the relation and unit, even
if zero or incomplete. Output is the requested unit or pIC50; use M for an unspecified IC50 output unit.
For prediction, copy the entire original prediction clause including all qualifiers and subjects.
When the molecule is supplied but the target is missing, still quote that prediction in interpret_activity.
Keep separate instructions about presenting results outside the quoted operation.
The server checks the original measurement and does the arithmetic. For predictions the server asks only for
missing inputs or run the supported predictor. Never infer a prediction from a measured value, a mention of
activity, prior model output, or a question about a definition. No history establishes new execution authority.
For other tasks or additional operations beyond these, use tool_name "existing_workflow" with empty arguments
to preserve every requirement. If the intended measurement or request is genuinely ambiguous, action "clarify"
with missing_fields and a specific question is available."""


_ENDPOINT = re.compile(r'(?<![a-zA-Z0-9_])p?IC(?:50|₅₀)(?![a-zA-Z0-9_])|半数抑制浓度', re.I)
_INVERSE_LOG = ('pIC50 是以 mol/L 表示的 IC50 的负常用对数。'
                '达到半数抑制所需的浓度越低，pIC50 越大。')
TARGET_QUESTION = '请补充活性预测靶点（PDE 或 BuChE），以继续本次任务。'


def quantity_scope(query):
    """Identify the scientific topic; the proposal determines the operation."""
    return bool(_ENDPOINT.search(query) or '活性' in query or re.search(r'\b(?:activity|potency)\b', query, re.I))


def review_activity_request(query):
    from src.agent.contracts.activity_training_request import requests_activity_training
    from src.agent.scientific_session.web_requirements import external_operation_requested, named_analysis_tools
    if (not _ENDPOINT.search(query) or requests_activity_training(query) or external_operation_requested(query)
            or set(named_analysis_tools(query)) - {'activity_predictor'}):
        return False
    # Multi-assay interpretation and model applicability have their own readback
    # and clarification contracts. Keep their additional scientific obligations.
    return not re.search(r'\b(?:Vina|Kd|Ki)\b|kcal\s*/\s*mol|适用范围|适用域|applicability\s+domain', query, re.I)


async def request_activity_intent(model, mode, query, *, timeout_seconds, max_tokens, input_budget):
    from src.agent.pi_runtime.provider import ModelProviderAdapter
    from src.agent.scientific_session.decision_policy import schema_correction
    from src.agent.decision_transport import model_failure_reason
    from .decision_request import DecisionAdmissionError

    provider = ModelProviderAdapter(model, mode)
    instruction = QUANTITY_INSTRUCTION
    for attempt in range(2):
        response = await provider.request(
            [{'role': 'user', 'content': query}], timeout_seconds,
            system_message={'role': 'system', 'content': instruction},
            temperature=0, max_tokens=max_tokens, input_budget=input_budget)
        if response.success:
            correction = quantity_decision_correction(response.decision, query)
            if attempt or not correction:
                return interpret_quantity(response.decision, query)
        else:
            correction = schema_correction(response)
            if attempt or not correction:
                raise DecisionAdmissionError(model_failure_reason(response.error))
        instruction += '\n' + correction


@dataclass(frozen=True)
class ActivityIntent:
    text: str = ''
    status: str = 'completed'
    prediction: str | None = None
    other: bool = False
    prediction_smiles: tuple[str, ...] = ()
    pending_prediction: str | None = None


def quantity_decision_correction(decision, query):
    from src.agent.scientific_session.ordinary_chat_policy import scan_claim_risks
    from .activity_measurement import has_concentration_reading
    if not isinstance(decision, FinishDecision) or not has_concentration_reading(query):
        return None
    # A finish can explain a concept. Its numbers cannot stand in for a bound
    # measurement or an independently requested prediction.
    if (decision.response_kind == 'scientific' or _contains_unbound_number(decision.text)
            or scan_claim_risks(decision.text)):
        return ('The previous finish cannot verify a quantitative answer. Re-read the original request. '
                'If a result or a bound on the negative-log scale is requested, return interpret_activity '
                'and copy the user\'s source reading. Include every separate prediction clause in the same '
                'arguments. If the number is only context for a conceptual question, finish with a qualitative '
                'explanation. For additional operations use existing_workflow. Do not repeat a calculated value.')
    return None


def _contains_unbound_number(text):
    return re.search(r'(?<![A-Za-z0-9_])\d', _ENDPOINT.sub('', text)) is not None


def _omitted_prediction_inputs(positive_query, clause, smiles, *, measured):
    from src.agent.contracts.target_request import _identifier_like, _ROLE_TAIL_CONNECTOR
    from src.agent.planning.request_parsing import _CLAUSE_END
    from src.agent.tools.activity_input import _TARGET_LABEL, _TARGET_VALUE, requested_activity_targets
    from src.agent.utils.validators import InputValidator
    from src.target_identifiers import canonical_target_identifier
    from .activity_measurement import has_concentration_reading

    before, _, after = positive_query.partition(clause)
    covered = {*smiles, *requested_activity_targets(clause)}
    boundary = f'{_CLAUSE_END}|{_ROLE_TAIL_CONNECTOR.pattern}'
    validator = InputValidator()
    omitted = []
    for outside in (before, after):
        for part in re.split(boundary, outside, flags=re.I):
            if not part.strip() or measured and has_concentration_reading(part):
                continue
            omitted.extend(requested_activity_targets(part))
            # A labelled identifier remains a requested target even when it has
            # no entry in the shared target catalog.
            for match in re.finditer(_TARGET_LABEL + _TARGET_VALUE, part, re.I):
                target = match[2]
                if (_identifier_like(target) and not canonical_target_identifier(target)
                        and not _ENDPOINT.fullmatch(target)):
                    omitted.append(target)
            omitted.extend(validator.analyze_molecular_input(part).valid_smiles)
    return [value for value in dict.fromkeys(omitted) if value not in covered]


def interpret_quantity(decision, query):
    unclear = ActivityIntent('请明确要解释的概念、要换算的实验读数，或要预测的分子和靶点。', 'partial')
    if isinstance(decision, (FinishDecision, ClarifyDecision)):
        from src.agent.scientific_session.ordinary_chat_policy import scan_claim_risks
        from .activity_measurement import (
            asks_measured_pic50_explanation, has_concentration_reading, recover_single_conversion)
        if quantity_decision_correction(decision, query):
            if asks_measured_pic50_explanation(query):
                return ActivityIntent(_INVERSE_LOG)
            recovered = recover_single_conversion(query, decision.text)
            if recovered:
                return ActivityIntent(*recovered)
        if isinstance(decision, FinishDecision) and decision.response_kind != 'chat':
            return unclear
        clarifying = isinstance(decision, ClarifyDecision)
        text, changed = public_scientific_data(decision.question if clarifying else decision.text)
        has_unbound_value = not clarifying and _contains_unbound_number(text)
        if changed or has_unbound_value or scan_claim_risks(text):
            if not clarifying and _ENDPOINT.search(query) and not has_concentration_reading(query):
                return ActivityIntent(_INVERSE_LOG)
            return unclear
        return ActivityIntent(text, 'partial' if clarifying else 'completed')
    if not isinstance(decision, ToolDecision):
        return unclear
    args = decision.arguments
    if decision.tool_name == 'existing_workflow' and not args:
        return ActivityIntent(other=True)
    if decision.tool_name != 'interpret_activity' or not args or set(args) - {'measurement', 'prediction'}:
        return unclear
    text, status = '', 'completed'
    if 'measurement' in args:
        from .activity_measurement import convert_measurement
        measurement = args['measurement']
        if (not isinstance(measurement, dict) or set(measurement) != {'quantity', 'reading', 'output'}
                or any(not isinstance(value, str) for value in measurement.values())):
            return unclear
        text, status = convert_measurement(query, **measurement)
    if 'prediction' not in args:
        return ActivityIntent(text, status)
    clause = args['prediction']
    positive_query = positive_intent_text(query)
    if isinstance(clause, str) and clause in query and clause not in positive_query:
        # A quoted operation can end with a prohibition on invented values.
        # Keep the exact positive source span only when the discarded tail
        # concerns reporting evidence, never an action, endpoint, or subject.
        from src.agent.tools.activity_input import requested_activity_targets
        from src.agent.utils.validators import InputValidator
        from .decision_request import _RISK_SCAN
        positive = positive_intent_text(clause).rstrip(' ，,。.!！?？；;')
        if positive and clause.startswith(positive):
            tail = clause[len(positive):]
            roles = {token.lastgroup for token in _RISK_SCAN.finditer(tail.casefold())} - {'boundary'}
            if (roles == {'evidence'} and not requested_activity_targets(tail)
                    and not InputValidator().analyze_molecular_input(tail).valid_smiles):
                clause = positive
    if (not isinstance(clause, str) or not clause.strip() or clause not in query
            or clause not in positive_query or positive_intent_text(clause) != clause):
        message = '无法从原问题确认要执行的预测，请明确所需的分子和靶点。'
    else:
        parser = BaseMolecularTool('activity_inputs', '')
        try:
            target = activity_target(clause, parser.validate_smiles)
        except ValueError:
            message = '当前支持 PDE 或 BuChE，请核对所需的预测靶点。'
        else:
            try:
                _, smiles, _ = parse_activity_input(clause, parser)
            except ValueError:
                smiles = []
            missing = (['完整的分子 SMILES'] if not smiles else []) + (['预测靶点（PDE 或 BuChE）'] if not target else [])
            omitted = _omitted_prediction_inputs(positive_query, clause, smiles,
                                                 measured='measurement' in args and status == 'completed')
            if omitted:
                message = '请确认其余分子或靶点（' + '、'.join(omitted) + '）与本次预测的对应关系。'
            elif smiles and not target:
                return ActivityIntent(text, status, pending_prediction=clause, prediction_smiles=tuple(smiles))
            elif not missing:
                return ActivityIntent(text, status, prediction=clause, prediction_smiles=tuple(smiles))
            else:
                message = '请补充' + '和'.join(missing) + '。'
    return ActivityIntent('\n\n'.join(filter(None, (text, message))), 'partial')
