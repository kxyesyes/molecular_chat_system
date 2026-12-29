"""Interpret the requested endpoint operation before authorizing an activity tool."""
from dataclasses import dataclass, replace
import json
import re

from src.agent.contracts.concept_request import ki_assay_topic
from src.agent.contracts.decision import ClarifyDecision, FinishDecision, ToolDecision
from src.agent.planning.request_parsing import positive_intent_text, request_clauses
from src.agent.tools.activity_input import activity_target, activity_target_families, parse_activity_input
from src.agent.tools.base_tool import BaseMolecularTool
from src.system.molecular_input_parser import ASSAY_ENDPOINT as _ENDPOINT
from src.system.scientific_public_data import public_scientific_data


ACTIVITY_REPORT_INSTRUCTION = """
Only for a NEW activity prediction, if the user also requests interpretation, add activity_report
to the prediction arguments. It maps each requested topic to the COMPLETE original clause requesting it.
Use "limitations" for the general limits of a prediction or what it proves experimentally. Use
"applicability" for whether the model covers these specific structures or has seen similar examples.
A request for both may quote the same full clause. Omit excluded topics. Never give assessments,
values or explanations in this field. It cannot authorize a tool. Omit it when not requested."""


def bind_activity_report(query, report):
    from src.agent.planning.request_parsing import bind_report_fields
    return bind_report_fields(query, report, {'limitations', 'applicability'})


def activity_report_note(fields):
    """The prediction contract contains no per-structure applicability assessment."""
    notes = []
    if 'applicability' in fields:
        notes.append('本次未提供该结构的模型适用范围评估，无法判断其是否处于适用域内。')
    if 'limitations' in fields:
        notes.append('预测局限取决于模型误差和训练数据覆盖。模型按阈值给出活性分类，'
                     '无法仅凭预测证明实验中有或没有活性。请结合模型适用域和实验结果核实。')
    return '\n\n'.join(notes)


QUANTITY_INSTRUCTION = """Determine what the latest user asks to deliver. An endpoint term (IC50, pIC50)
does not request a new prediction. No domain tool is offered in this decision. Return one version "1" MedChat
decision. Use the language of the user. Use every independent request, including separate measurements and
predictions. Never invent a reading, unit, inequality, SMILES, target or model result.
If the user prohibits, cancels or defers all work and asks for nothing independent, including a request
withdrawn later in the same message, do not answer in prose or quote the cancelled request. Return exactly
{"decision":{"version":"1","action":"tool","tool_name":"interpret_activity","purpose":"pause","arguments":{"pause":true}}}.
Never combine pause with another field.
A request to omit part of the report does not withhold permission for a separately requested computation.
For a conceptual question use action "finish", response_kind "chat", evidence_ids [], and answer the
question directly in text. A prohibition on prediction is binding. Explain the negative logarithm of
the molar IC50 when relevant. Use a qualitative explanation without numerical examples. Never give
a guessed numerical answer for a conversion or prediction.
For a request only to read, rank, filter or convert previous predictions without a supplied reading,
including sorting by consistency and explaining exclusions, use
tool_name "interpret_activity" with arguments {"source":"previous"}. Do not guess a missing value.
If the user requests BOTH an independent explanation of a concept and their old results, include
"concept_clause":"<the complete verbatim educational question>" in those same arguments. The educational
question may come before OR after the historical request. Never copy the request for the user's results
into concept_clause. Do not answer either part here. No additional tasks may be omitted.
For conversion of a supplied reading or an explicitly requested NEW prediction, use one decision envelope. For both operations
the complete JSON shape is:
{"decision":{"version":"1","action":"tool","tool_name":"interpret_activity","purpose":"identify requested operations","arguments":{"measurement":{"quantity":"IC50","reading":"<original reading>","output":"pIC50"},"prediction":"<original prediction clause>"}}}
Omit the measurement or prediction field when that operation was not requested. For measurement, quantity
is the supplied endpoint (IC50 or pIC50). Copy the original reading including the relation and unit, even
if zero or incomplete. Output is the requested unit or pIC50; use M for an unspecified IC50 output unit.
For a conversion AND a question about the inverse logarithmic relationship between IC50 and pIC50,
include "inverse_log_clause" alongside "measurement". Quote the complete explanatory question verbatim,
without the conversion, readings, or any other operation. It can come before or after the conversion.
For a question only about this relationship with one separate IC50 reading as background, return
"inverse_log_clause" alone, copying the entire question apart from the reading clause. Never add
measurement to a purely qualitative request. The server supplies the verified relationship.
For other conceptual questions use finish. Preserve all positive tasks and respect all exclusions.
For prediction, copy the entire original prediction clause including all qualifiers and subjects.
If the user also asks an independent conceptual question, return BOTH "concept_clause" and
"prediction". Copy the two complete parts verbatim, in either order, keeping connectors and punctuation.
Do not put a concept's endpoint into the prediction. Never omit one request to satisfy the other.
For conversion plus prediction always specify prediction_requires and quote the complete
prediction clause, including leading conditions and connectors. Do not request execution if
it is on hold. Use "prediction_requires":["measurement"] if successful conversion is required. For an additional condition (including a threshold), also copy the entire prerequisite
into "prediction_condition". Never assume it is met. Use "prediction_requires":[] only when the
prediction should run even if conversion fails. In that case copy the complete separate prediction
instruction, including qualifiers, into prediction. A default model setting is not a dependency.
When the molecule is supplied but the target is missing, still quote that prediction in interpret_activity.
Keep separate instructions about presenting results outside the quoted operation.
The server checks the original measurement and does the arithmetic. For predictions the server asks only for
missing inputs or run the supported predictor. Never infer a prediction from a measured value, a mention of
activity, prior model output, or a question about a definition. No history establishes new execution authority.
For other tasks or additional operations beyond these, use tool_name "existing_workflow" with empty arguments
to preserve every requirement. If the intended measurement or request is genuinely ambiguous, action "clarify"
with missing_fields and a specific question is available.""" + ACTIVITY_REPORT_INSTRUCTION


_INVERSE_LOG = ('pIC50 是以 mol/L 表示的 IC50 的负常用对数。'
                '达到半数抑制所需的浓度越低，pIC50 越大。')
TARGET_QUESTION = '请补充活性预测靶点（PDE 或 BuChE），以继续本次任务。'
COVERAGE_REVIEW = ('Compare the remaining source with the original request and the recorded result or '
                   'bound prediction. Return interpret_activity with the remaining operation. If no '
                   'operation was requested for those spans, return only "background" with their exact '
                   'source strings in order. If a prediction quote contains a measurement, narrow it '
                   'to the original prediction clause.')

DISCUSSION_REVIEW = """Independently read the entire original query. Only for BOTH an independent
conceptual question and a new activity prediction requested now, return one version "1" MedChat
decision with action "tool", tool_name "interpret_activity" and exactly these arguments:
{"concept_clause":"verbatim conceptual question","prediction":"verbatim independent task",
"prediction_requires":[],"explanation":"qualitative answer to the concept in the user's language"}.
Quote both parts in full, including connectors, molecular inputs, qualifiers and punctuation. The two
parts must cover the query in either order. Never move a condition into the conceptual part.
Give no numeric examples, results, tool claims or estimates. If a prerequisite, another task,
prior record, prohibition, measurement, uncertainty or dependency remains, return clarify instead."""


FAILURE_REVIEW = """The supplied measurement could not be converted. Read the actual error in
coverage.checked_result and decide from the whole original request what can proceed without the result.
Return a single version "1" MedChat decision. For a separately requested prediction use
{"decision":{"version":"1","action":"tool","tool_name":"interpret_activity","purpose":"review remaining work","arguments":{"after_failure":["measurement","prediction"],"prerequisites":[]}}}.
Give exactly one role for each element of coverage.sources in order. Use measurement for the input
and conversion request, prediction
for all consecutive parts of the separate prediction including its subjects, settings and qualifiers,
and reporting only for instructions about presenting results or errors. A reporting condition need not
prevent prediction. In prerequisites list the one-based positions of ALL requirements on doing the
prediction, wherever they appear. Use [] only if the user wants it to run even after this failure.
A hypothetical, a missing prerequisite, uncertainty, an example or additional work cannot authorize
a prediction. Clarify instead. Do not supply structures, target names, results or replacement inputs."""


def prior_assay(history, owner):
    if not owner or not history:
        return None
    for field, keys in (
            ('assay_pair', ('first', 'second', 'rows', 'endpoint', 'affinity_question')),
            ('ic50_ki_consultation', ('ic50', 'unit', 'substrate', 'substrate_unit',
                                      'km', 'km_unit', 'competitive'))):
        record = history[-1].get(field)
        if isinstance(record, dict) and record.get('session_id') == owner:
            return {k: record[k] for k in keys if k in record}
    return None


def retain_assay(entry, assay, owner):
    if assay and owner:
        field = 'assay_pair' if 'rows' in assay else 'ic50_ki_consultation'
        entry[field] = dict(assay, session_id=owner)


def quantity_scope(query):
    """Identify the scientific topic; the proposal determines the operation."""
    return bool(_ENDPOINT.search(query) or '活性' in query or re.search(r'\b(?:activity|potency)\b', query, re.I))


def review_measurement_before_report(query):
    """Let Pi separate readings and repeated endpoint mentions before choosing a single report."""
    from .activity_measurement import has_concentration_reading, measurement_options
    # An unrelated number or a filter on the requested predictions is not a supplied reading.
    return bool((has_concentration_reading(query) or measurement_options(query, allow_scalar=True)
                 or len(_ENDPOINT.findall(query)) > 1) and review_activity_request(query))


def review_activity_request(query):
    from src.agent.contracts.activity_training_request import requests_activity_training
    from src.agent.scientific_session.web_requirements import external_operation_requested, named_analysis_tools
    if not quantity_scope(query):
        return False
    tools = set(named_analysis_tools(query))
    # A ranking discussion and an unrelated prediction do not identify one activity table.
    if 'candidate_ranker' in tools:
        if not any(quantity_scope(part) and 'candidate_ranker' in named_analysis_tools(part)
                   for part in request_clauses(query)):
            return False
    elif not _ENDPOINT.search(query):
        return False
    if (requests_activity_training(query) or external_operation_requested(query)
            or tools - {'activity_predictor', 'candidate_ranker'}):
        return False
    # Distinct physical quantities need their separate assay contracts.
    return not re.search(r'\b(?:Vina|Kd|Ki)\b|kcal\s*/\s*mol', query, re.I)


async def request_activity_intent(model, mode, query, max_requests=2, review=None, *, timeout_seconds, max_tokens, input_budget):
    from src.agent.pi_runtime.provider import ModelProviderAdapter
    from src.agent.scientific_session.decision_policy import schema_correction
    from src.agent.decision_transport import model_failure_reason
    from .decision_request import DecisionAdmissionError
    from .result_readback import can_route_chat, CHAT_INSTRUCTION, CHAT_ROUTES

    provider = ModelProviderAdapter(model, mode)
    review = review or ActivityRequestReview.for_query(query)
    correction = chat_instructions = ''
    allow_chat = (review.has_prior_assay and not _has_assay_operand(query)
                  and not quantity_scope(query) and can_route_chat(query))
    if allow_chat:
        chat_instructions = CHAT_INSTRUCTION + (
            ' For either chat route use interpret_activity with exactly {"route":"acknowledge"} '
            'or {"route":"independent_chat"}. A correction, question about the assay or '
            'additional measurement must use the normal assay decision.')
    attempts = min(2, max_requests)
    for attempt in range(1, attempts + 1):
        context = review.revision_context()
        content = json.dumps({'query': query, **context}, ensure_ascii=False) if context else query
        response = await provider.request(
            [{'role': 'user', 'content': content}], timeout_seconds,
            system_message={'role': 'system', 'content': review.prompt(correction) + chat_instructions},
            temperature=0, max_tokens=max_tokens, input_budget=input_budget)
        if response.success:
            decision = response.decision
            if (allow_chat and isinstance(decision, ToolDecision) and decision.tool_name == 'interpret_activity'
                    and set(decision.arguments) == {'route'} and decision.arguments['route'] in CHAT_ROUTES):
                return ActivityIntent(chat_route=decision.arguments['route'], model_requests=attempt)
            reviewed = review.accept(decision, query, can_revise=attempt < attempts)
            if isinstance(reviewed, ActivityIntent):
                return replace(reviewed, model_requests=attempt)
            correction = reviewed
        else:
            if review.outstanding is not None:
                return replace(review.outstanding.incomplete(), model_requests=attempt)
            correction = schema_correction(response)
            if attempt == attempts or not correction:
                raise DecisionAdmissionError(model_failure_reason(response.error))


@dataclass(frozen=True)
class ActivityIntent:
    text: str = ''
    status: str = 'completed'
    prediction: str | None = None
    other: bool = False
    prediction_smiles: tuple[str, ...] = ()
    activity_report: tuple[str, ...] = ()
    pending_prediction: str | None = None
    model_requests: int = 0
    history_question: str | None = None
    concept: str | None = None
    assay: dict | None = None
    unbound_measurement: bool = False
    chat_route: str | None = None
    pending_request: str | None = None
    review_prediction: bool = False
    speaker_candidate: str | None = None
    # A proposal across several clauses is evidence to review, never a
    # prediction or a missing-target continuation in its own right.
    review_quote: str | None = None
    completed_conversion: dict | None = None
    converted_report: tuple[str, ...] = ()


async def _review_prediction_delivery(model, mode, query, **limits):
    """The reader sees the user turn, never the proposed roles or operands."""
    from .result_readback import _read_decision

    prompt = (
        'Task: review_prediction_delivery. Read original_message independently. Is a new '
        'molecular activity prediction authorized NOW? Do not infer permission from a '
        'reference, request to display something, example or earlier instruction. '
        'If execution is excluded, conditional, on hold, unclear or not the only task, '
        'return {}. Otherwise identify the parts authorizing work (including inputs), '
        'and the separate parts ONLY about what to show or omit from this result. '
        'Use a finish/chat reply, empty evidence_ids and JSON text '
        '{"execute":"activity_predictor","work":[<part numbers>],'
        '"display":{"<part number>":"<verbatim subject of the reporting request>"}}. '
        'The work array contains JSON integers, for example [1], never quoted strings. '
        'Use part order. The keys of the display object are strings. Copy only the field '
        'name or question about the result as its value. Never classify an instruction '
        'to wait or refrain from computing as display.')
    payload = dict(original_message=query, parts=dict(enumerate(request_clauses(query), 1)))
    return await _read_decision(model, mode, prompt, payload, **limits)


def _checked_delivery(query, roles, confirmation):
    parts = request_clauses(query)
    work = [n for n, role in enumerate(roles, 1) if role in ('task', 'input')]
    display = [n for n, role in enumerate(roles, 1) if role == 'presentation']
    if (not isinstance(confirmation, dict) or set(confirmation) != {'execute', 'work', 'display'}
            or confirmation['execute'] != 'activity_predictor' or confirmation['work'] != work
            or any(type(n) is not int for n in confirmation['work'])
            or type(confirmation['display']) is not dict
            or set(confirmation['display']) != {str(n) for n in display}):
        raise ValueError('request_clarification_required')
    for n in display:
        quote = confirmation['display'][str(n)]
        if (not isinstance(quote, str) or not quote.strip() or quote not in parts[n - 1]
                or query.count(quote) != 1 or not any(c.isalpha() for c in quote)):
            raise ValueError('request_clarification_required')
    return display


async def _review_after_conversion(model, mode, clauses, conversion, **limits):
    """A completed scalar conversion is separate from permission to run a predictor."""
    from .result_readback import _read_decision

    prompt = (
        'Task: review_single_operation. Read all clauses as one original request. '
        'Only the supplied completed_conversion has already been verified. Is there exactly '
        'one other operation expressly authorized NOW, independent of any further condition? '
        'Use finish/chat with empty evidence_ids and JSON text. If authorized, return an object '
        'with exactly two keys. Set "operation" to "activity_predictor". For "roles" return '
        f'an array of exactly {len(clauses)} strings, one for EACH entry of clauses in order, '
        'including connectors. Never merge entries. Assign "task" once to the complete '
        'prediction instruction. Use "converted" for EACH part of the verified conversion, its '
        'connective or the requirement that this conversion succeeded. Only use "presentation" '
        'for a separate request to explain applicability or limitations of the predicted result. '
        'Verification cannot satisfy a request to '
        'wait for user confirmation. For a hold, another condition, extra work, uncertain scope '
        'or unclear inputs return {}. No tool runs here.')
    return await _read_decision(model, mode, prompt,
                                dict(clauses=clauses, completed_conversion=conversion), **limits)


def _check_after_conversion(intent, query, proposal):
    from src.agent.scientific_session.web_requirements import check_prediction_limits, validate_prediction_controls
    from src.agent.tools.activity_input import requested_activity_endpoint, requested_activity_species
    from .activity_measurement import _BEFORE_NUMBER, _READING, review_measurement

    parts = request_clauses(query)
    if (type(proposal) is not dict or set(proposal) != {'operation', 'roles'}
            or proposal['operation'] != 'activity_predictor'):
        raise ValueError
    roles = proposal['roles']
    if (not isinstance(roles, list) or len(roles) != len(parts) or roles.count('task') != 1
            or 'converted' not in roles or any(r not in ('task', 'converted', 'presentation') for r in roles)):
        raise ValueError
    reports = [part for part, role in zip(parts, roles) if role == 'presentation']
    if sorted(reports) != sorted(intent.converted_report):
        raise ValueError
    work = parts[roles.index('task')]
    converted = ''.join(part for part, role in zip(parts, roles) if role == 'converted')
    quote = intent.prediction or intent.pending_prediction
    if (not quote or quote not in work or query.count(quote) != 1
            or review_measurement(converted, **intent.completed_conversion) != (intent.text, 'completed')):
        raise ValueError
    # The other endpoint belongs to the verified reading. It cannot supply a
    # molecule, target, species or execution authority for the prediction.
    check_prediction_limits(query, 'activity_predictor')
    # An inequality on the bound experimental reading is not a prediction
    # threshold. Exclude only its exact source span from the settings scan.
    controls = query
    readings = list(_READING.finditer(converted))
    if len(readings) == 1:
        reading, = readings
        relation = _BEFORE_NUMBER.search(converted[:reading.start()])
        span = converted[relation.start() if relation else reading.start():reading.end()]
        if query.count(span) == 1 and any(span in p and r == 'converted' for p, r in zip(parts, roles)):
            controls = query.replace(span, ' ', 1)
    validate_prediction_controls(controls, 'activity_prediction')
    parser = BaseMolecularTool('activity_inputs', '')
    _, rows, target = parse_activity_input(query, parser)
    _, active_rows, active_target = parse_activity_input(work, parser)
    if (rows != active_rows or tuple(rows) != intent.prediction_smiles
            or target != active_target or target != activity_target(quote, parser.validate_smiles)
            or requested_activity_endpoint(work) != requested_activity_endpoint(quote)
            or requested_activity_species(query) != requested_activity_species(quote)):
        raise ValueError
    return quote if _same_span(quote, work) else work


async def authorize_activity_proposal(intent, query, review):
    """Verify the whole turn before either creating a pending action or dispatching it."""
    from src.agent.scientific_session.web_requirements import (
        check_operation_scope, prediction_speaker_inputs, unresolved_limits, validate_operation_roles,
        validate_prediction_controls,
    )
    from .default_tool_selection import review_single_operation
    from .result_readback import review_subject_role

    if not (intent.speaker_candidate or intent.review_prediction):
        return intent, None
    operand = query
    if intent.speaker_candidate:
        role = await review(review_subject_role, query, 'I', max_tokens=160)
        if role != {'role': 'speaker'}:
            raise ValueError('request_clarification_required')
        rows, operand = prediction_speaker_inputs(query, 'activity_predictor', allow_missing_target=True)
        if operand != intent.speaker_candidate:
            raise ValueError('request_clarification_required')
        intent = replace(intent, text='', status='completed', prediction_smiles=tuple(rows))
    # The second reader sees neither the proposed operation nor its selected text.
    if intent.completed_conversion:
        from .decision_request import DecisionAdmissionError
        try:
            proposal = await review(_review_after_conversion, request_clauses(query),
                                    intent.completed_conversion, max_tokens=384)
        except DecisionAdmissionError as error:
            if error.code != 'model_budget_exhausted':
                raise
            return ActivityIntent(intent.text + '\n\n已达到规划次数上限，未执行活性预测。', 'partial'), None
    else:
        proposal = await review(review_single_operation, request_clauses(query), max_tokens=384)
    try:
        if intent.completed_conversion:
            work = _check_after_conversion(intent, query, proposal)
            return replace(intent, review_prediction=False, completed_conversion=None, converted_report=(),
                           prediction=work if intent.prediction else None,
                           pending_prediction=work if intent.pending_prediction else None), None
        if type(proposal) is not dict or set(proposal) != {'operation', 'roles'}:
            raise ValueError('request_clarification_required')
        validate_operation_roles(request_clauses(query), 'activity_predictor', proposal)
        scope = dict(proposal)
        if intent.speaker_candidate:
            scope['speaker'] = True
        if 'presentation' in scope['roles']:
            # A role label is not permission to reinterpret every unresolved
            # restriction as formatting. Require an independent grant and
            # an exact field in each display clause before binding any limit.
            confirmation = await review(_review_prediction_delivery, query, max_tokens=320)
            confirmed = _checked_delivery(query, scope['roles'], confirmation)
            restrictions = unresolved_limits(query)
            if not set(restrictions) <= set(confirmed):
                raise ValueError('request_clarification_required')
            if restrictions:
                scope['reporting_only'] = restrictions
        check_operation_scope(query, 'activity_predictor', scope)
        validate_prediction_controls(query, 'activity_prediction', operation_scope=scope)
        parser = BaseMolecularTool('activity_inputs', '')
        _, rows, target = parse_activity_input(operand, parser)
        if intent.review_quote is not None:
            from src.agent.tools.activity_input import requested_activity_endpoint
            requested_activity_endpoint(operand)
            active = ''.join(part for part, role in zip(request_clauses(operand), scope['roles'])
                             if role in ('task', 'input'))
            _, active_rows, active_target = parse_activity_input(active, parser)
            _, quoted_rows, quoted_target = parse_activity_input(intent.review_quote, parser)
            if (not rows or rows != active_rows or rows != quoted_rows
                    or target != active_target or target != quoted_target):
                raise ValueError('request_clarification_required')
            intent = replace(intent, prediction_smiles=tuple(rows), review_quote=None, status='completed')
        source = intent.prediction or intent.pending_prediction or operand
        requested = activity_target(source, parser.validate_smiles)
        if tuple(rows) != intent.prediction_smiles or target != requested:
            raise ValueError('request_clarification_required')
    except ValueError:
        if intent.text:
            # Publish the already verified conversion, without creating a continuation.
            return ActivityIntent(intent.text + '\n\n尚未确认本轮预测的执行范围，未执行预测。', 'partial'), None
        raise
    return replace(intent, review_prediction=False, speaker_candidate=None,
                   prediction=operand if target else None, pending_prediction=None if target else operand), scope


@dataclass(frozen=True)
class UncoveredActivityRequest:
    """One original obligation remains unaccounted for before prediction dispatch."""
    missing: str
    sources: tuple[str, ...]
    accepted: ToolDecision
    view: ActivityIntent
    report_fields: tuple[str, ...] = ()

    def observation(self):
        if self.missing == 'discussion':
            return {'missing': self.missing}  # Independent review must not receive the proposed split.
        return dict(missing=self.missing, sources=self.sources, checked_result=self.view.text,
                    bound_prediction=self.view.prediction or self.view.pending_prediction)

    def incomplete(self):
        if self.missing == 'discussion':
            return ActivityIntent('未能确认概念解释和活性预测各自的范围，请分开说明。未执行预测。', 'partial')
        if self.missing == 'independent_prediction':
            return _unmet_measurement(self.view.text)
        notice = ('尚未确认是否需要对其余分子或靶点执行预测。' if self.missing == 'prediction'
                  else '原问题中的实验读数尚未完成换算。')
        return ActivityIntent('\n\n'.join(filter(None, (self.view.text, notice))), 'partial')

    def _prediction_after_failure(self, args, query):
        """The second reading labels the original clauses. It cannot change the operands."""
        from src.agent.planning.request_parsing import partition_clauses

        roles = args.get('after_failure')
        if (self.view.unbound_measurement or ''.join(self.sources) != query
                or set(args) != {'after_failure', 'prerequisites'} or args['prerequisites'] != []
                or not isinstance(roles, list) or len(roles) != len(self.sources)
                or any(role not in ('measurement', 'prediction', 'reporting') for role in roles)):
            return None
        if not any(role == 'measurement' and _has_assay_operand(part)
                   for part, role in zip(self.sources, roles)):
            return None
        ids = [i for i, role in enumerate(roles, 1) if role == 'prediction']
        try:
            work, _, _ = partition_clauses(self.sources, ids)
        except ValueError:
            return None
        return work

    def _with_discussion(self, args, query):
        """Bind two independent readings to the same unedited spans before preparing any work."""
        from src.agent.scientific_session.decision_inputs import has_explicit_molecule
        from src.agent.scientific_session.web_requirements import (
            readonly_operation_text, validate_prediction_controls,
        )
        from src.agent.tools.activity_input import requested_activity_species, requested_activity_targets

        if (self.sources != (query,) or set(args) != {
                'concept_clause', 'prediction', 'prediction_requires', 'explanation'}
                or args['prediction_requires'] != [] or not isinstance(args['explanation'], str)
                or not args['explanation'].strip()):
            return self.incomplete()
        first = self.accepted.arguments
        work = first['prediction']
        topic = _other_request(query, work)
        if (not topic or not _same_span(args['prediction'], work)
                or not _same_span(args['concept_clause'], topic)
                or 'concept_clause' in first and not _same_span(first['concept_clause'], topic)
                or readonly_operation_text(query) != query.strip() or _has_assay_operand(query)
                or has_explicit_molecule(topic) or requested_activity_targets(topic)):
            return self.incomplete()
        try:
            if requested_activity_species(query) != requested_activity_species(work):
                return self.incomplete()
            validate_prediction_controls(query, 'activity_prediction')
            answer = FinishDecision(version='1', action='finish', response_kind='chat',
                                    text=args['explanation'], evidence_ids=[])
        except ValueError:
            return self.incomplete()
        # Apply the same publication checks as a standalone qualitative answer.
        explanation = interpret_quantity(answer, topic)
        if explanation.status != 'completed':
            return self.incomplete()
        task = self.accepted.model_copy(update={'arguments': {'prediction': work}})
        result = interpret_quantity(task, query)
        # The independent reader already reconstructed both original parts
        # and confirmed that the prediction has no unmet prerequisite.
        return replace(result, review_prediction=False, text='\n\n'.join(filter(None, (explanation.text, result.text))),
                       activity_report=self.report_fields)

    def resolve(self, decision, query):
        if not isinstance(decision, ToolDecision) or decision.tool_name != 'interpret_activity':
            return self.incomplete()
        args = decision.arguments
        if self.missing == 'discussion':
            return self._with_discussion(args, query)
        if self.missing == 'independent_prediction':
            source = self._prediction_after_failure(args, query)
            if not source:
                return self.incomplete()
            result = interpret_quantity(self.accepted, query, verified_measurement=self.view, independent_source=source)
            if self.report_fields and (result.prediction or result.pending_prediction):
                return replace(result, activity_report=self.report_fields)
            return result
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


def _multiple_targets(query):
    from src.agent.scientific_session.decision_inputs import has_explicit_molecule
    from src.agent.scientific_session.web_requirements import named_analysis_tools, readonly_operation_text
    from src.target_identifiers import TARGET_PATTERN
    from .activity_measurement import has_concentration_reading

    if not TARGET_PATTERN.search(query) or has_concentration_reading(query):
        return None
    positive = readonly_operation_text(query)
    if not positive or set(named_analysis_tools(positive)) - {'activity_predictor'}:
        return None
    families = activity_target_families(positive, BaseMolecularTool('activity_inputs', '').validate_smiles)
    if len(families) > 1 and has_explicit_molecule(positive):
        return families


def _single_target_request(decision, query, candidates, can_revise):
    """Separate a confirmed presentation clause from a list without dropping its contents."""
    from src.agent.contracts.target_request import _FOLLOWING, _identifier_like
    from src.target_identifiers import TARGET_PATTERN

    unclear = ActivityIntent('请确认要预测的靶点和完整分子结构，未执行活性预测。', 'partial')
    args = decision.arguments
    if 'prediction_requires' in args and args['prediction_requires'] != []:
        return unclear
    if args.get('prediction') != query or 'prediction_requires' not in args:
        return ('For a single prediction requested now, copy the entire query into prediction alongside '
                'targets and include prediction_requires: [] only if no prerequisite is outstanding. '
                'Clarify unmet prerequisites. Use existing_workflow for other operations.') if can_revise else unclear
    if positive_intent_text(query) != query:
        return unclear
    if len(candidates) == 1:
        return interpret_quantity(decision.model_copy(update={'arguments': {'prediction': query}}), query)
    for token in TARGET_PATTERN.finditer(query):
        following = _FOLLOWING.match(query, token.end())
        if not following or candidates.keys() != {token[1], following[1]}:
            continue
        # Pi identified prose, but a second identifier or isolated list
        # member cannot be discarded, including a lower-case unknown target.
        word = following[1]
        tail = query[following.end():]
        if (_identifier_like(word) or not word.isalpha() or not (word.islower() or word.istitle())
                or not tail.startswith((' ', '\t')) or not tail.strip().strip('.,;!?')):
            continue
        # Disambiguate only the join. The molecular parser owns terminal punctuation.
        text = query[:token.end()] + ' ' + query[following.start(1):]
        proposal = decision.model_copy(update={'arguments': {'prediction': text}})
        view = interpret_quantity(proposal, text)
        if view.prediction and view.prediction_smiles:
            return view
    return unclear


@dataclass
class ActivityRequestReview:
    outstanding: UncoveredActivityRequest | None = None
    measurement_options: dict | list | None = None
    clauses: list[str] | None = None
    assay: dict | None = None
    target_families: dict[str, str | None] | None = None
    prediction_available: bool = False
    ambiguous_input: tuple[str, tuple[str, ...]] | None = None

    @classmethod
    def for_ambiguous_input(cls, query, issue):
        """Offer conflicting structure and identifier roles only for a fresh full-query review."""
        from src.system.molecular_input_parser import identifier_alternative
        from src.target_identifiers import canonical_target_identifier

        families = activity_target_families(query, BaseMolecularTool('activity_inputs', '').validate_smiles)
        alternative = identifier_alternative(query, issue, {key for key in families if canonical_target_identifier(key)})
        if alternative:
            return cls(target_families=families, ambiguous_input=alternative)

    @property
    def has_prior_assay(self):
        return bool(self.assay and (self.assay.get('rows') or self.assay.keys() - {'rows'}))

    @property
    def needs_review(self):
        return self.assay is not None or bool(self.target_families)

    @classmethod
    def for_query(cls, query, prior=None):
        from .activity_measurement import _PIC50_SCALE, has_concentration_reading
        from .assay_comparison import pair_scope
        topic = ki_assay_topic(query)
        if not topic and (families := _multiple_targets(query)):
            return cls(target_families=families)
        paired = bool(prior and 'rows' in prior)
        if prior and not topic:
            from src.agent.scientific_session.web_requirements import external_operation_requested, named_analysis_tools
            if (_PIC50_SCALE.search(query) or external_operation_requested(query)
                    or set(named_analysis_tools(query)) - {'activity_predictor'}):
                return cls()
        if not topic and (paired or not _PIC50_SCALE.search(query) and pair_scope(query)):
            return cls(assay=prior if paired else {'rows': {}})
        if paired:
            prior = None
        if prior or (topic and has_concentration_reading(query)):
            from .ki_estimation import measurement_links
            options = [{'id': i, 'field': label.lastgroup, 'source': query[label.start():value.end()]}
                       for i, (label, value) in enumerate(measurement_links(query), 1)]
            return cls(assay=prior or {}, measurement_options=options or None)
        return cls()

    @property
    def independent_prompt(self):
        if self.outstanding:
            return {'discussion': DISCUSSION_REVIEW, 'independent_prediction': FAILURE_REVIEW}.get(
                self.outstanding.missing)

    def prompt(self, feedback=''):
        """Both entry points use a single response schema for the current decision."""
        return self.independent_prompt or '\n'.join(filter(None, (self.instruction, feedback)))

    @property
    def instruction(self):
        if self.target_families:
            return """Identify the user's goal in one version "1" MedChat decision. No tools execute here.
target_families contains candidate words from the input. Null means unrecognized by the predictor.
For a request to predict activity or compare a molecule's target preferences, select ALL intended targets
from the keys of target_families, in order. Include unsupported ones, even if prediction_available is
false. Exclude ordinary prose. A shared family does not make different subtypes interchangeable.
{"decision":{"version":"1","action":"tool","tool_name":"interpret_activity","purpose":"identify target scope","arguments":{"targets":["<verbatim key>"]}}}
If only ONE target is intended and the user requests a prediction NOW, also set arguments.prediction
to the ENTIRE query verbatim including punctuation and presentation instructions, and include
"prediction_requires":[] to confirm that it can run now. Distinguish a condition on doing the work
from a model setting or a question about what the result would mean. If the user is waiting on a
prerequisite or the scope is uncertain, use clarify instead. Do not supply any results.
For a conceptual question use finish, response_kind chat, evidence_ids [],
with a qualitative explanation in the user's language. For other tasks or additional operations use tool
existing_workflow with empty arguments. Respect prohibitions and never propose a prediction for a definition.""" + ACTIVITY_REPORT_INSTRUCTION
        if self.assay is not None:
            if 'rows' in self.assay:
                from .assay_comparison import PAIR_INSTRUCTION
                return PAIR_INSTRUCTION
            from .ki_estimation import KI_INSTRUCTION
            return KI_INSTRUCTION
        return QUANTITY_INSTRUCTION

    def revision_context(self):
        if self.target_families:
            return dict(target_families=self.target_families, prediction_available=self.prediction_available)
        if self.clauses:
            return {'clauses': self.clauses}
        if self.outstanding:
            return {'coverage': self.outstanding.observation()}
        # Pi needs the identities and available inputs. Arithmetic uses only the local record.
        context = {}
        if self.assay is not None:
            if 'rows' in self.assay:
                rows = {name: list(targets) for name, targets in self.assay['rows'].items()}
                context['prior_assay'] = dict(self.assay, rows=rows)
            else:
                context['prior_assay'] = {key: True for key in ('ic50', 'km', 'substrate', 'competitive')
                                          if key in self.assay}
        if self.measurement_options:
            context['measurement_options'] = self.measurement_options
        return context

    def accept(self, decision, query, *, can_revise) -> ActivityIntent | str:
        if self.independent_prompt:
            return self.outstanding.resolve(decision, query)
        if (isinstance(decision, ToolDecision) and decision.tool_name == 'interpret_activity'
                and 'activity_report' in decision.arguments):
            args = dict(decision.arguments)
            report = args.pop('activity_report')
            fields = bind_activity_report(query, report)
            if not fields or 'prediction' not in args or self.assay is not None:
                return ActivityIntent('请确认本次要预测的分子和要说明的内容。', 'partial')
            result = self._accept(decision.model_copy(update={'arguments': args}), query, can_revise=can_revise)
            if self.independent_prompt:
                self.outstanding = replace(self.outstanding, report_fields=fields)
            if isinstance(result, ActivityIntent) and (result.prediction or result.pending_prediction or result.review_quote):
                if result.completed_conversion:
                    from src.agent.planning.request_parsing import bound_source_clauses
                    result = replace(result, converted_report=bound_source_clauses(query, report.values()))
                return replace(result, activity_report=fields)
            return result
        return self._accept(decision, query, can_revise=can_revise)

    def _accept(self, decision, query, *, can_revise):
        if self.target_families:
            if not isinstance(decision, ToolDecision) or decision.tool_name == 'existing_workflow':
                if self.ambiguous_input:
                    if isinstance(decision, ClarifyDecision):
                        return interpret_quantity(decision, query)
                    return ActivityIntent('请确认分子结构和靶点分别是哪一项。本轮没有执行计算。', 'partial')
                return interpret_quantity(decision, query)
            from src.target_identifiers import canonical_target_identifier
            targets = decision.arguments.get('targets')
            if (decision.tool_name != 'interpret_activity'
                    or set(decision.arguments) - {'targets', 'prediction', 'prediction_requires'}
                    or not isinstance(targets, list) or not targets
                    or not all(isinstance(t, str) and t in self.target_families for t in targets)
                    or len(set(targets)) != len(targets)):
                if can_revise:
                    return 'Return interpret_activity with targets copied from target_families or use existing_workflow.'
                return ActivityIntent('请确认本轮要预测的分子和靶点，未执行活性预测。', 'partial')
            # The model can discard prose, never a recognized identifier. A single
            # remaining target still needs normal admission on the original request.
            confirmed = [key for key in self.target_families if canonical_target_identifier(key) or key in targets]
            if len(confirmed) < 2:
                result = _single_target_request(decision, query, self.target_families, can_revise)
                if self.ambiguous_input and isinstance(result, ActivityIntent):
                    target, structures = self.ambiguous_input
                    if (result.pending_prediction or result.other or result.prediction and (
                            targets != [target] or result.prediction_smiles != structures)):
                        return ActivityIntent('请核对每个分子和靶点的对应关系。本次未预测。', 'partial')
                return result
            names = '、'.join(confirmed)
            missing = '、'.join(k for k in confirmed if self.target_families[k] is None)
            reason = f'当前活性预测未接入 {missing}。' if missing else '一次只能指定一个靶点。'
            if not self.prediction_available:
                reason += '活性预测工具当前不可用。'
            elif not missing:
                reason += '请先选择一个靶点。'
            return ActivityIntent(f'{reason}本次未执行活性预测，无法据此判断 {names} 之间的选择性。'
                                  '比较选择性需要相同实验条件下的可比活性数据。',
                                  'rejected' if missing else 'partial')
        if self.assay is not None:
            tool = decision if isinstance(decision, ToolDecision) else None
            if tool and tool.tool_name == 'existing_workflow' and not tool.arguments:
                return ActivityIntent(other=True)
            args = tool.arguments if tool and tool.tool_name == 'interpret_activity' else {}
            if 'rows' in self.assay:
                from .assay_comparison import interpret_comparison
                if isinstance(decision, ClarifyDecision) or set(args) == {'comparison'}:
                    return interpret_comparison(query, args.get('comparison', decision), self.assay,
                                                can_revise=can_revise)
                if can_revise:
                    return 'Use interpret_activity with comparison or existing_workflow. Never reply with prose.'
            elif set(args) == {'ki'}:
                from .ki_estimation import interpret_ki
                return interpret_ki(query, args['ki'], self.assay, can_revise=can_revise)
            elif can_revise:
                return ('Use a tool decision, never answer in prose. For interpret_activity, ki has only '
                        'operation, reuse, mechanism and optional readings. Other tasks use existing_workflow.')
            return ActivityIntent('请确认要核对的测定条件或需要换算的读数。', 'partial')
        if self.outstanding:
            return self.outstanding.resolve(decision, query)
        if (isinstance(decision, ToolDecision) and decision.tool_name == 'interpret_activity'
                and decision.arguments.get('source') == 'previous' and 'concept_clause' in decision.arguments):
            view = interpret_quantity(decision, query)
            if not view.concept and can_revise:
                self.clauses = [part.strip() for part in request_clauses(query) if part.strip()]
                if len(self.clauses) == 2:
                    return ('The quoted concept was not a complete clause. Copy the ENTIRE educational '
                            'clause from clauses, including its opening words, into concept_clause. '
                            'Keep source previous. No other operation is authorized.')
            return view
        if (isinstance(decision, ToolDecision) and decision.tool_name == 'interpret_activity'
                and set(decision.arguments) == {'inverse_log_clause'}):
            from .activity_measurement import inverse_log_background
            quote = decision.arguments['inverse_log_clause']
            if (isinstance(quote, str) and inverse_log_background(query, quote=quote)
                    and not any(_unbound_prediction_inputs(query, '', (), measured=True))):
                return ActivityIntent(_INVERSE_LOG)
            if can_revise:
                self.clauses = request_clauses(query)
                return ('Quote the full inverse_log_clause apart from the single background reading. '
                        'Do not omit a conversion or other work. For other tasks use existing_workflow.')
            return ActivityIntent('请确认要解释的关系和原始读数。未进行换算。', 'partial')
        if (isinstance(decision, ToolDecision) and decision.tool_name == 'interpret_activity'
                and set(decision.arguments) == {'measurement', 'inverse_log_clause'}):
            work = _conversion_scope(query, decision.arguments['inverse_log_clause'])
            if work:
                conversion = decision.model_copy(update={'arguments': {'measurement': decision.arguments['measurement']}})
                result = interpret_quantity(conversion, work)
                if result.status == 'completed':
                    return replace(result, text=_INVERSE_LOG + '\n\n' + result.text)
                if not result.unbound_measurement:
                    return result
            if can_revise:
                self.clauses = request_clauses(query)
                return ('Copy only the complete question about the relationship into inverse_log_clause. '
                        'Keep the original reading, relation and output in measurement. Do not omit other tasks.')
            return ActivityIntent('请分别说明要解释的概念和要换算的原始读数。', 'partial')
        if self.clauses:
            return ActivityIntent('请分别说明要解释的概念和要核对的记录。未重新计算。', 'partial')
        measurement = None
        if (isinstance(decision, ToolDecision) and decision.tool_name == 'interpret_activity'
                and set(decision.arguments) - {'prediction_requires'} == {'measurement', 'prediction'}
                and decision.arguments.get('prediction_requires', []) == []):
            measurement = interpret_quantity(decision.model_copy(update={
                'arguments': {'measurement': decision.arguments['measurement']}}), query)
            if measurement.unbound_measurement:
                # A wrong quote is a proposal error, not a failed scientific operation.
                return self._repair_measurement(query, measurement) if can_revise else measurement
            if measurement.status != 'completed':
                self.outstanding = UncoveredActivityRequest(
                    'independent_prediction', tuple(request_clauses(query)), decision, measurement)
        else:
            self.outstanding = uncovered_activity_request(decision, query)
        if self.outstanding:
            return (self.independent_prompt or COVERAGE_REVIEW) if can_revise else self.outstanding.incomplete()
        # Ask Pi to repair an unsupported numeric finish before considering
        # compatibility recovery for providers that cannot return a typed decision.
        correction = quantity_decision_correction(decision, query) if can_revise else None
        view = None if correction else interpret_quantity(decision, query, verified_measurement=measurement)
        if view and not (can_revise and view.unbound_measurement):
            return view
        return self._repair_measurement(query, view, correction)

    def _repair_measurement(self, query, view, correction=None):
        from .activity_measurement import measurement_options
        self.measurement_options = measurement_options(query)
        if not self.measurement_options:
            return correction or view
        correction = correction or 'The proposed operand did not match the supplied relation.'
        return (correction + ' measurement_options identifies the bound source operand and possible outputs. '
                'Choose whether the user actually asks to convert it. If so use action "tool", '
                'tool_name "interpret_activity" with measurement.quantity and measurement.reading copied '
                'from measurement_options and measurement.output set to the requested output. A numeric '
                'limit or interval on that scale also requires this operation. Preserve separate requests. '
                'Use finish only for a qualitative explanation, or existing_workflow for additional tasks.')


_SPAN_END = ' \t\r\n，,;；。.!！?？'


def _same_span(quote, original):
    return isinstance(quote, str) and quote.strip().rstrip(_SPAN_END) == original.strip().rstrip(_SPAN_END)


def _other_request(query, work):
    """Keep a single contiguous complement without clipping an input token."""
    from .result_readback import intact_split
    if not isinstance(work, str) or not work.strip() or query.count(work) != 1:
        return None
    before, _, after = query.partition(work)
    if before.strip():
        if not after.strip(_SPAN_END) and intact_split(query, work + after):
            return before.strip()
    else:
        # A model may leave the sentence separator outside both quotes.
        # A dot can also be part of a SMILES or decimal, so require a sentence boundary.
        after = re.sub(r'^\s*(?:[，,;；。!！?？]|\.(?=\s))', '', after)
        if after.strip(_SPAN_END) and intact_split(query, after):
            return after.strip()
    return None


def uncovered_activity_request(decision, query):
    """Concrete source operands can require a review; they never authorize a tool."""
    if not isinstance(decision, ToolDecision) or decision.tool_name != 'interpret_activity':
        return None
    args = decision.arguments
    positive = positive_intent_text(query)
    if set(args) in ({'prediction', 'concept_clause'}, {'prediction'}) and not _has_assay_operand(query):
        omitted = _other_request(query, args['prediction'])
        if 'concept_clause' in args or omitted and _ENDPOINT.search(omitted):
            return UncoveredActivityRequest('discussion', (query,), decision, ActivityIntent())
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


def _has_independent_scope(query, source, prediction, parser, smiles, target, *, reviewed_plan):
    """Check the reviewed span against the first prediction and the local tool contract."""
    from src.agent.scientific_session.web_requirements import readonly_operation_text
    from src.agent.tools.activity_input import requested_activity_endpoint, requested_activity_species

    if not isinstance(source, str) or not smiles or readonly_operation_text(query) != query.strip():
        return False
    trim = ' \t\r\n。.!！?？；;，,'
    source, prediction = source.strip(trim), prediction.strip(trim)
    if (not prediction or query.count(prediction) != 1 or prediction not in source
            or reviewed_plan and source != prediction):
        return False
    try:
        species = requested_activity_species(prediction)
        endpoint = requested_activity_endpoint(prediction)
        if source == prediction:
            return True
        # An older proposal may quote a shorter instruction. The whole span
        # still has to parse to exactly the same molecules, target and settings.
        _, scoped_smiles, scoped_target = parse_activity_input(source, parser)
        return ((scoped_smiles, scoped_target) == (smiles, target)
                and requested_activity_species(source) == species
                and requested_activity_endpoint(source) == endpoint)
    except ValueError:
        return False


def _conversion_scope(query, quote):
    """Remove only the complete qualitative span Pi cited, preserving the original measurement."""
    from src.agent.scientific_session.web_requirements import external_operation_requested, named_analysis_tools
    from .activity_measurement import _READING, _requested_outputs
    if not isinstance(quote, str):
        return None
    clause = quote.strip().rstrip('，,;；。.!！?？').strip()
    if not clause or query.count(clause) != 1 or _READING.search(clause):
        return None
    before, _, after = query.partition(clause)
    # The quote may span multiple clauses. Neither edge may truncate a clause.
    start = end = False
    offset = 0
    for part in request_clauses(query):
        start |= offset + len(part) - len(part.lstrip()) == len(before)
        end |= offset + len(part.rstrip().rstrip('，,;；。.!！?？').rstrip()) == len(before) + len(clause)
        offset += len(part)
    if not start or not end:
        return None
    work = before + after
    if (clause not in positive_intent_text(query) or external_operation_requested(query)
            or set(named_analysis_tools(query)) - {'activity_predictor'}
            or any(_unbound_prediction_inputs(query, '', (), measured=True))):
        return None
    # Neither a unit in the conceptual question nor the source unit authorizes
    # an output. Bind the single operand and an output in the remaining request.
    readings = list(_READING.finditer(work.replace('−', '-')))
    if len(readings) != 1:
        return None
    reading, = readings
    rest = work[:reading.start()] + ' ' + work[reading.end():]
    if reading[0] not in positive_intent_text(work).replace('−', '-') or not _requested_outputs(rest, reading['unit']):
        return None
    return work


def activity_explanation_pair(query, quote):
    """Bind the two requests to original clauses. No generated prose becomes an instruction."""
    from .displayed_science import FRESH
    from .result_readback import table_subjects
    from src.agent.scientific_session.web_requirements import external_operation_requested
    punctuation = '，,;；。.!！?？'
    parts = [part.strip().rstrip(punctuation).strip() for part in request_clauses(query) if part.strip()]
    if (not isinstance(quote, str) or len(parts) != 2 or not all(parts)
            or external_operation_requested(query) or FRESH.search(positive_intent_text(query))):
        return None
    concept = quote.strip().rstrip(punctuation).strip()
    if parts.count(concept) != 1:
        return None
    history = parts[1 - parts.index(concept)]
    if (not quantity_scope(query) or table_subjects(concept) or _has_assay_operand(concept)
            or _has_assay_operand(history)):
        return None
    return concept, history


def interpret_quantity(decision, query, *, verified_measurement=None, independent_source=None):
    unclear = ActivityIntent('请明确要解释的概念、要换算的实验读数，或要预测的分子和靶点。', 'partial')
    if isinstance(decision, (FinishDecision, ClarifyDecision)):
        from src.agent.scientific_session.ordinary_chat_policy import scan_claim_risks
        from .activity_measurement import inverse_log_background, recover_single_conversion
        if quantity_decision_correction(decision, query):
            if inverse_log_background(query):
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
            if clarifying:
                return unclear
            return ActivityIntent('未能核对回答中的活性结论。请重试，或提供需要核对的原始读数。', 'partial')
        return ActivityIntent(text, 'partial' if clarifying else 'completed')
    if not isinstance(decision, ToolDecision):
        return unclear
    args = decision.arguments
    if decision.tool_name == 'interpret_activity' and set(args) == {'pause'} and args['pause'] is True:
        return ActivityIntent('本轮已暂停，没有启动新的计算。', 'not_calculated')
    if (decision.tool_name == 'interpret_activity' and args.get('source') == 'previous'
            and set(args) <= {'source', 'concept_clause'}):
        concept, question = None, query
        if 'concept_clause' in args:
            pair = activity_explanation_pair(query, args['concept_clause'])
            if not pair:
                return unclear
            concept, question = pair
        # Only the caller knows whether this session has an eligible table.
        return ActivityIntent('本会话缺少可核对的活性预测证据。请提供原始读数或指定已有批次。',
                              'not_calculated', history_question=question, concept=concept)
    if decision.tool_name == 'existing_workflow' and not args:
        return ActivityIntent(other=True)
    reviewed_plan = 'prediction_requires' in args
    if reviewed_plan:
        if (not {'prediction', 'measurement'} <= args.keys()
                or args['prediction_requires'] not in ([], ['measurement'])):
            return unclear
    if (decision.tool_name != 'interpret_activity' or not args
            or set(args) - {'measurement', 'prediction', 'prediction_condition', 'prediction_requires'}
            or 'prediction_condition' in args and 'prediction' not in args):
        return unclear
    text, status = '', 'completed'
    if 'measurement' in args:
        from .activity_measurement import review_measurement
        measurement = args['measurement']
        if (not isinstance(measurement, dict) or set(measurement) != {'quantity', 'reading', 'output'}
                or any(not isinstance(value, str) for value in measurement.values())):
            return unclear
        if verified_measurement is None:
            text, status = review_measurement(query, **measurement)
            if status == 'unbound':
                if set(args) == {'measurement'}:
                    return ActivityIntent(text, 'partial', unbound_measurement=True)
                status = 'partial'
        else:
            text, status = verified_measurement.text, verified_measurement.status
    if 'prediction' not in args:
        return ActivityIntent(text, status)
    if ('prediction_condition' in args or args.get('prediction_requires') and status != 'completed'
            or 'measurement' in args and _unbound_comparison(query, measurement['reading'])):
        notice = '预测的前置条件尚未核验，未执行预测。'
        return ActivityIntent('\n\n'.join(filter(None, (text, notice))), 'partial')
    clause = args['prediction']
    failed_measurement = 'measurement' in args and status != 'completed'
    if failed_measurement and not independent_source:
        return _unmet_measurement(text)
    # Never trim a model quotation at a negation. If it spans more than
    # one clause, require an independent reading of all roles before even
    # interpreting a target or creating a pending question. A legacy limit
    # signal may request the same review but never grant or refuse permission.
    if (isinstance(clause, str) and clause.strip() and clause in query
            and set(args) == {'prediction'} and not independent_source
            and (len(request_clauses(clause)) > 1 or positive_intent_text(clause) != clause)):
        return ActivityIntent(status='partial', review_prediction=True, review_quote=clause)
    if not isinstance(clause, str) or not clause.strip() or clause not in query:
        message = '无法从原问题确认要执行的预测，请明确所需的分子和靶点。'
    else:
        from src.agent.tools.activity_input import requested_activity_endpoint
        try:
            requested_activity_endpoint(clause)
        except ValueError as exc:
            return ActivityIntent('\n\n'.join(filter(None, (text, str(exc)))), 'partial')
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
                if set(args) == {'prediction'} and _same_span(clause, query):
                    from src.agent.scientific_session.web_requirements import speaker_input_candidate, speaker_input_rows
                    if speaker_input_rows(query):
                        # Not an executable proposal. Only a separate role review
                        # may remove the first-person token for operand parsing.
                        return ActivityIntent('请确认分子结构和靶点。', 'partial',
                                              speaker_candidate=speaker_input_candidate(query))
            if failed_measurement:
                if not _has_independent_scope(query, independent_source, clause, parser, smiles, target,
                                              reviewed_plan=reviewed_plan):
                    return _unmet_measurement(text)
                status = 'partial'
            missing = (['完整的分子 SMILES'] if not smiles else []) + (['预测靶点（PDE 或 BuChE）'] if not target else [])
            omitted = list(dict.fromkeys(name for _, name in _unbound_prediction_inputs(
                query, clause, smiles, measured='measurement' in args)))
            if omitted:
                message = '请确认其余分子或靶点（' + '、'.join(omitted) + '）与本次预测的对应关系。'
            elif smiles:
                # A quotation identifies an operand. It cannot grant permission
                # for a prediction if the surrounding request remains unbound.
                # Independence and execution authority are distinct. Even a complete quote
                # and prediction_requires=[] cannot approve a prediction after conversion.
                review = not independent_source and (
                    'measurement' in args or len(request_clauses(query)) != 1
                    or not _same_span(clause, query) or positive_intent_text(clause) != clause)
                return ActivityIntent(text, status, prediction=clause if target else None,
                                      pending_prediction=None if target else clause,
                                      prediction_smiles=tuple(smiles), review_prediction=review,
                                      completed_conversion=args.get('measurement') if status == 'completed' else None)
            else:
                message = '请补充' + '和'.join(missing) + '。'
    return ActivityIntent('\n\n'.join(filter(None, (text, message))), 'partial')
