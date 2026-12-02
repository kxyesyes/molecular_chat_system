"""Interpret the requested endpoint operation before authorizing an activity tool."""
from dataclasses import dataclass, replace
import json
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
If a prediction depends on the measurement outcome, also quote its full prerequisite as
"prediction_condition". A condition needs verification before a dependent tool can run.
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
COVERAGE_REVIEW = ('Compare the remaining source with the original request and the recorded result or '
                   'bound prediction. Return interpret_activity with the remaining operation. If no '
                   'operation was requested for those spans, return only "background" with their exact '
                   'source strings in order. If a prediction quote contains a measurement, narrow it '
                   'to the original prediction clause. If the measurement failed, consider its actual '
                   'failure: only an expressly separate prediction may proceed. For that case return '
                   'independent_prediction with a verbatim citation from that separate instruction. '
                   'Include the words showing why it is independent. Otherwise clarify or quote the unmet condition.')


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


async def request_activity_intent(model, mode, query, max_requests=2, *, timeout_seconds, max_tokens, input_budget):
    from src.agent.pi_runtime.provider import ModelProviderAdapter
    from src.agent.scientific_session.decision_policy import schema_correction
    from src.agent.decision_transport import model_failure_reason
    from .decision_request import DecisionAdmissionError

    provider = ModelProviderAdapter(model, mode)
    instruction = QUANTITY_INSTRUCTION
    review = ActivityRequestReview()
    attempts = min(2, max_requests)
    for attempt in range(1, attempts + 1):
        context = review.revision_context()
        content = json.dumps({'query': query, **context}, ensure_ascii=False) if context else query
        response = await provider.request(
            [{'role': 'user', 'content': content}], timeout_seconds,
            system_message={'role': 'system', 'content': instruction},
            temperature=0, max_tokens=max_tokens, input_budget=input_budget)
        if response.success:
            reviewed = review.accept(response.decision, query, can_revise=attempt < attempts)
            if isinstance(reviewed, ActivityIntent):
                return replace(reviewed, model_requests=attempt)
            correction = reviewed
        else:
            if review.outstanding is not None:
                return replace(review.outstanding.incomplete(), model_requests=attempt)
            correction = schema_correction(response)
            if attempt == attempts or not correction:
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
    model_requests: int = 0


@dataclass(frozen=True)
class UncoveredActivityRequest:
    """One original obligation remains unaccounted for before prediction dispatch."""
    missing: str
    sources: tuple[str, ...]
    accepted: ToolDecision
    view: ActivityIntent

    def observation(self):
        return dict(missing=self.missing, sources=self.sources, checked_result=self.view.text,
                    bound_prediction=self.view.prediction or self.view.pending_prediction)

    def incomplete(self):
        if self.missing == 'independent_prediction':
            return _unmet_measurement(self.view.text)
        notice = ('尚未确认是否需要对其余分子或靶点执行预测。' if self.missing == 'prediction'
                  else '原问题中的实验读数尚未完成换算。')
        return ActivityIntent('\n\n'.join(filter(None, (self.view.text, notice))), 'partial')

    def resolve(self, decision, query):
        if not isinstance(decision, ToolDecision) or decision.tool_name != 'interpret_activity':
            return self.incomplete()
        args = decision.arguments
        if self.missing == 'independent_prediction':
            if set(args) == {'independent_prediction'}:
                source = args['independent_prediction']
            elif set(args) in ({'prediction'}, {'prediction', 'measurement'}):
                # A provider may repeat the full original envelope after review.
                # Its citation must itself establish independence in that case.
                accepted = self.accepted.arguments
                source, clause = args['prediction'], accepted['prediction']
                if (args.get('measurement', accepted['measurement']) != accepted['measurement']
                        or not isinstance(source, str) or not isinstance(clause, str)):
                    return self.incomplete()
                trim = ' \t\r\n,.!?;，。！？；'
                source, clause = source.strip(trim), clause.strip(trim)
                if not clause or clause not in source:
                    return self.incomplete()
                if clause == source and not _INDEPENDENT_RELATION.search(source):
                    return self.incomplete()
            else:
                return self.incomplete()
            return interpret_quantity(self.accepted, query, verified_measurement=self.view, independent_source=source)
        if args == {'background': list(self.sources)}:
            from .decision_request import _RISK_SCAN
            from .activity_measurement import _PIC50_SCALE, has_concentration_reading
            if all(s in query and not _unbound_comparison(s, '')
                   and not (has_concentration_reading(s) and _PIC50_SCALE.search(s))
                   and not any(t.lastgroup == 'action' for t in _RISK_SCAN.finditer(s.casefold()))
                   for s in self.sources):
                return self.view
            return self.incomplete()
        if self.missing not in args or set(args) - {'prediction', 'measurement', 'prediction_condition'}:
            return self.incomplete()
        combined = {**self.accepted.arguments, self.missing: args[self.missing]}
        if 'prediction_condition' in args:
            combined['prediction_condition'] = args['prediction_condition']
        if (self.missing == 'measurement' and not (self.view.prediction or self.view.pending_prediction)
                and 'prediction_condition' not in combined):
            combined['prediction'] = args.get('prediction')
        return interpret_quantity(self.accepted.model_copy(update={'arguments': combined}), query,
                                verified_measurement=self.view if self.missing == 'prediction' else None)


@dataclass
class ActivityRequestReview:
    outstanding: UncoveredActivityRequest | None = None
    measurement_options: dict | None = None

    def revision_context(self):
        if self.outstanding:
            return {'coverage': self.outstanding.observation()}
        return {'measurement_options': self.measurement_options} if self.measurement_options else {}

    def accept(self, decision, query, *, can_revise) -> ActivityIntent | str:
        if self.outstanding:
            return self.outstanding.resolve(decision, query)
        measurement = None
        if (isinstance(decision, ToolDecision) and decision.tool_name == 'interpret_activity'
                and set(decision.arguments) == {'measurement', 'prediction'}):
            measurement = interpret_quantity(decision.model_copy(update={
                'arguments': {'measurement': decision.arguments['measurement']}}), query)
            if measurement.status != 'completed':
                self.outstanding = UncoveredActivityRequest('independent_prediction', (query,), decision, measurement)
        else:
            self.outstanding = uncovered_activity_request(decision, query)
        if self.outstanding:
            return COVERAGE_REVIEW if can_revise else self.outstanding.incomplete()
        view = interpret_quantity(decision, query, verified_measurement=measurement)
        correction = quantity_decision_correction(decision, query) if can_revise else None
        unbound_operand = (can_revise and view.status == 'partial' and isinstance(decision, ToolDecision)
                           and decision.tool_name == 'interpret_activity'
                           and set(decision.arguments) == {'measurement'})
        if correction or unbound_operand:
            from .activity_measurement import measurement_options
            self.measurement_options = measurement_options(query)
            if self.measurement_options:
                correction = correction or 'The proposed operand did not match the supplied relation.'
                return (correction + ' measurement_options identifies the bound source operand and possible outputs. '
                        'Choose whether the user actually asks to convert it. If so use action "tool", '
                        'tool_name "interpret_activity" with measurement.quantity and measurement.reading copied '
                        'from measurement_options and measurement.output set to the requested output. A numeric '
                        'limit or interval on that scale also requires this operation. Preserve separate requests. '
                        'Use finish only for a qualitative explanation, or existing_workflow for additional tasks.')
        return correction or view


def uncovered_activity_request(decision, query):
    """Concrete source operands can require a review; they never authorize a tool."""
    if not isinstance(decision, ToolDecision) or decision.tool_name != 'interpret_activity':
        return None
    args = decision.arguments
    positive = positive_intent_text(query)
    if set(args) == {'measurement'}:
        inputs = list(_unbound_prediction_inputs(positive, '', (), measured=True))
        if not inputs:
            return None
        missing, sources = 'prediction', tuple(dict.fromkeys(part for part, _ in inputs))
    elif set(args) - {'prediction_condition'} == {'prediction'}:
        clause = args['prediction']
        if not isinstance(clause, str) or not clause or clause not in positive:
            return None
        if _has_assay_operand(clause):
            # The proposal assigned even the supplied reading to the prediction. No
            # isolated prediction has been bound yet.
            return UncoveredActivityRequest('measurement', (clause,), decision, ActivityIntent())
        sources = tuple(part.strip(' ,，;；。.!！?？') for part in positive.partition(clause)[::2]
                        if _has_assay_operand(part))
        if not sources:
            return None
        missing = 'measurement'
    else:
        return None
    view = interpret_quantity(decision, query)
    if not (view.text or view.prediction or view.pending_prediction):
        return None
    return UncoveredActivityRequest(missing, sources, decision, view)


def _has_assay_operand(text):
    from .activity_measurement import _READING, _PIC50_SCALE, has_concentration_reading
    return has_concentration_reading(text) or (_PIC50_SCALE.search(text) and _READING.search(text))


def _unbound_comparison(query, reading):
    """A second numeric constraint cannot be dropped by quoting only the prediction."""
    from decimal import Decimal, InvalidOperation
    from .activity_measurement import _BEFORE_NUMBER, _QUOTED_READING, _READING, _RELATIONS, _UNITS
    text = query.replace('−', '-')
    operands = list(_READING.finditer(text))
    if len(operands) < 2:
        return False
    quoted = _QUOTED_READING.fullmatch(reading.strip().replace('−', '-'))
    for item in operands:
        before = _BEFORE_NUMBER.search(text[:item.start()])
        after = re.match(r'\s*(?:[<>]=?|[≤≥])\s*p?IC(?:50|₅₀)', text[item.end():], re.I)
        if not after and not (before and _RELATIONS[before[1].lower()] in {'>', '<', '≥', '≤'}):
            continue
        if not quoted or _UNITS.get(item['unit']) != _UNITS.get(quoted['unit']):
            return True
        try:
            if Decimal(item['number']) != Decimal(quoted['number']):
                return True
        except InvalidOperation:
            return True
        quoted = None
    return False


def quantity_decision_correction(decision, query):
    from src.agent.scientific_session.ordinary_chat_policy import scan_claim_risks
    if not isinstance(decision, FinishDecision) or not _has_assay_operand(query):
        return None
    # A finish can explain a concept. Its numbers cannot stand in for a bound
    # measurement or an independently requested prediction.
    if (decision.response_kind == 'scientific' or _contains_unbound_number(decision.text)
            or scan_claim_risks(decision.text)
            or any(_unbound_prediction_inputs(positive_intent_text(query), '', (), measured=True))):
        return ('The previous finish cannot verify a quantitative answer. Re-read the original request. '
                'If a result or a bound on the negative-log scale is requested, return interpret_activity '
                'and copy the user\'s source reading. Include every separate prediction clause in the same '
                'arguments. If the number is only context for a conceptual question, finish with a qualitative '
                'explanation. For additional operations use existing_workflow. Do not repeat a calculated value.')
    return None


def _contains_unbound_number(text):
    return re.search(r'(?<![A-Za-z0-9_])\d', _ENDPOINT.sub('', text)) is not None


def _unbound_prediction_inputs(positive_query, clause, smiles, *, measured):
    from src.agent.contracts.target_request import _identifier_like, _ROLE_TAIL_CONNECTOR
    from src.agent.planning.request_parsing import _CLAUSE_END
    from src.agent.tools.activity_input import _TARGET_LABEL, _TARGET_VALUE, requested_activity_targets
    from src.agent.utils.validators import InputValidator
    from src.target_identifiers import canonical_target_identifier
    from .activity_measurement import has_concentration_reading

    before, _, after = positive_query.partition(clause) if clause else ('', '', positive_query)
    covered = {*smiles, *requested_activity_targets(clause)}
    boundary = f'{_CLAUSE_END}|{_ROLE_TAIL_CONNECTOR.pattern}'
    validator = InputValidator()
    for outside in (before, after):
        for part in re.split(boundary, outside, flags=re.I):
            if not part.strip() or measured and has_concentration_reading(part):
                continue
            names = list(requested_activity_targets(part))
            # A labelled identifier remains a requested target even when it has
            # no entry in the shared target catalog.
            for match in re.finditer(_TARGET_LABEL + _TARGET_VALUE, part, re.I):
                target = match[2]
                if (_identifier_like(target) and not canonical_target_identifier(target)
                        and not _ENDPOINT.fullmatch(target)):
                    names.append(target)
            names.extend(validator.analyze_molecular_input(part).valid_smiles)
            for name in names:
                if name not in covered:
                    yield part.strip(), name


def _unmet_measurement(text):
    return ActivityIntent('\n\n'.join(filter(None, (text, '换算未完成，尚未确认可独立执行预测。'))), 'partial')


_NEGATED_DEPENDENCE = re.compile(r"(?:互不|不)(?:依赖|取决于)|\b(?:does not|doesn't) depend on\b", re.I)
_INDEPENDENT_RELATION = re.compile(
    _NEGATED_DEPENDENCE.pattern + r'|独立|单独|各自|各算各的|无关|'
    r'\b(?:independent(?:ly)?|separately|unrelated|regardless of|irrespective of)\b', re.I)
_DEPENDENT_RELATION = re.compile(
    r'依赖|取决于|以[^，。；,;]+为(?:准|依据|前提)|(?:无法|不能|并非|不是)独立|'
    r'\b(?:depend(?:s|ent)? on|subject to|contingent on|based on)\b', re.I)
_PREREQUISITE = re.compile(
    r'前提|仅(?:当|在)|(?<!刚)才(?:能|可|请|预测)|(?:后|时)\s*(?=[,，:：]|请|再|才)|'
    r'\b(?:when|after|once|provided that)\b', re.I)


def _has_independent_scope(query, source, prediction, parser, smiles, target):
    """Check the reviewed citation in its original enclosing instruction."""
    from src.agent.tools.activity_input import requested_activity_endpoint, requested_activity_species
    from .decision_request import _RISK_SCAN
    from .result_readback import _CONDITION
    if not isinstance(source, str) or not smiles:
        return False
    source = source.strip(' \t\r\n。.!！?？；;')
    prediction = prediction.strip(' \t\r\n。.!！?？；;')
    sentences = re.split(r'[。!?！？;；\n]|\.(?=\s|$)', query)
    sections = [part for part in sentences if source and source in part and prediction in part]
    if len(sections) != 1:
        return False
    section, = sections
    actions = {token.group() for token in _RISK_SCAN.finditer(prediction.casefold()) if token.lastgroup == 'action'}
    if positive_intent_text(section) != section or not actions:
        return False
    # A separate sentence can qualify or prohibit precisely the action the
    # review quoted. Its affirmative-looking substring cannot override that.
    for index, part in enumerate(sentences):
        positive = positive_intent_text(part).casefold()
        if any(action in part.casefold() and action not in positive for action in actions):
            return False
        # The user can qualify the prediction in its own clause or the next
        # sentence. A positive review cannot override that dependency.
        names_prediction = any(action in part.casefold() for action in actions)
        if (part == section or names_prediction) and (_CONDITION.search(part) or _PREREQUISITE.search(part)):
            return False
        if part == section or names_prediction or index > 0 and sentences[index - 1] == section:
            # Remove only negated dependencies. Negated independence is still
            # a dependency and must survive the check.
            if _DEPENDENT_RELATION.search(_NEGATED_DEPENDENCE.sub('', part)):
                return False
    try:
        for span in dict.fromkeys((source, section)):
            _, scoped_smiles, scoped_target = parse_activity_input(span, parser)
            if ((scoped_smiles, scoped_target) != (smiles, target)
                    or requested_activity_species(span) != requested_activity_species(prediction)
                    or requested_activity_endpoint(span) != requested_activity_endpoint(prediction)):
                return False
    except ValueError:
        return False
    return True


def interpret_quantity(decision, query, *, verified_measurement=None, independent_source=None):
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
            if any(_unbound_prediction_inputs(positive_intent_text(query), '', (), measured=True)):
                return unclear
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
    if (decision.tool_name != 'interpret_activity' or not args
            or set(args) - {'measurement', 'prediction', 'prediction_condition'}
            or 'prediction_condition' in args and 'prediction' not in args):
        return unclear
    text, status = '', 'completed'
    if 'measurement' in args:
        from .activity_measurement import convert_measurement
        measurement = args['measurement']
        if (not isinstance(measurement, dict) or set(measurement) != {'quantity', 'reading', 'output'}
                or any(not isinstance(value, str) for value in measurement.values())):
            return unclear
        if verified_measurement is None:
            text, status = convert_measurement(query, **measurement)
        else:
            text, status = verified_measurement.text, verified_measurement.status
    if 'prediction' not in args:
        return ActivityIntent(text, status)
    if 'prediction_condition' in args or 'measurement' in args and _unbound_comparison(query, measurement['reading']):
        notice = '预测的前置条件尚未核验，未执行预测。'
        return ActivityIntent('\n\n'.join(filter(None, (text, notice))), 'partial')
    clause = args['prediction']
    failed_measurement = 'measurement' in args and status != 'completed'
    if failed_measurement and not independent_source:
        return _unmet_measurement(text)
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
            if failed_measurement:
                if not _has_independent_scope(query, independent_source, clause, parser, smiles, target):
                    return _unmet_measurement(text)
                status = 'partial'
            missing = (['完整的分子 SMILES'] if not smiles else []) + (['预测靶点（PDE 或 BuChE）'] if not target else [])
            omitted = list(dict.fromkeys(name for _, name in _unbound_prediction_inputs(
                positive_query, clause, smiles, measured='measurement' in args)))
            if omitted:
                message = '请确认其余分子或靶点（' + '、'.join(omitted) + '）与本次预测的对应关系。'
            elif smiles and not target:
                return ActivityIntent(text, status, pending_prediction=clause, prediction_smiles=tuple(smiles))
            elif not missing:
                return ActivityIntent(text, status, prediction=clause, prediction_smiles=tuple(smiles))
            else:
                message = '请补充' + '和'.join(missing) + '。'
    return ActivityIntent('\n\n'.join(filter(None, (text, message))), 'partial')
