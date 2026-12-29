"""Homepage transport for a revision-bound goal and its verified result."""
import asyncio
from contextlib import nullcontext
import json
import time

from src.agent.persistence.redaction import contains_secret_material
from src.system.model_lifecycle import finish_on_cancel
from .prompt_budget import InputBudgetExceeded, validate_question


def goal_available(registered):
    from .goal_tools import GOAL_TOOL_NAMES
    return bool(registered & (GOAL_TOOL_NAMES | {'activity_predictor'}))


def valid_goal_text(value, limit):
    if type(value) is not str or not value.strip() or len(value) > 16384 or contains_secret_material(value):
        return False
    try:
        validate_question(value, limit)
    except InputBudgetExceeded:
        return False
    return True


def inherit_property_batch(state, history, owner, tools, *, check_catalog=None):
    """Hand the last delivered descriptor table to Pi under its producing version."""
    from src.agent.contracts.displayed_row import has_prediction_row
    from .default_tool_selection import selection_subjects
    from .decision_chat import property_table
    from .property_comparison import descriptor_context
    if state.revision != 1 or state.previous or state.pending_candidate:
        return
    context = descriptor_context(history, owner)
    batch = context.get('batch_property_evidence')
    if not batch:
        single = context.get('property_evidence')
        if single and single.get('descriptor_row') and single.get('row_sources'):
            batch = dict(single, rows=[single['descriptor_row']])
    if not batch or not batch.get('tool_version'):
        return
    facts = batch['rows']
    values = [row['smiles'] for row in facts]
    from .default_tool_selection import literal_goal_subjects
    explicit = list((literal_goal_subjects(state.goal) if state.prior_read or state.filter_review or state.operations
                     else selection_subjects(state.goal)).values())
    arguments = {'smiles': values}
    try:
        step = tools.bind('property_calculator', arguments, user_texts=values)
    except ValueError:
        return
    if step.version != batch['tool_version']:
        return
    record = dict(tool_name=step.tool_name, arguments=arguments, ok=True,
        facts=facts, message=property_table([(row['smiles'], row) for row in facts], ()),
        tool_version=step.version, source_trace_id=batch['trace_id'])
    if batch.get('view_id'):
        record['view_id'] = batch['view_id']
    else:
        record['source_evidence_id'] = batch['evidence_id']
    if batch.get('row_sources'):
        record['row_sources'] = batch['row_sources']
        state.prior_property_rows = record
    if state.referenced_smiles or explicit and explicit != values:
        return
    state.previous = {step.key: record}
    state.property_views[step.key] = {k: batch[k] for k in ('displayed_fields', 'printed_order') if k in batch}
    if check_catalog and not (explicit or state.previous_condition or state.filter_review or state.prior_read):
        from .default_tool_selection import table_check_options
        state.available_checks = table_check_options(state.goal, batch, check_catalog, owner)
    if state.filter_reply in ('preview', 'defer', 'apply') and not explicit:
        state.referenced_smiles = tuple(values)
    # Original positions are context, independent of how a future check is phrased.
    if len(values) > 1 and not state.rule_dependency and not has_prediction_row(state.goal):
        state.rank_subjects = {f'smiles:{i}': value for i, value in enumerate(values, 1)}
        current = context.get('property_evidence')
        if current and not explicit and values.count(current.get('canonical_smiles')) == 1:
            i = values.index(current['canonical_smiles'])
            source = batch['row_sources'][i] if batch.get('row_sources') else batch
            if all(source.get(k) == current.get(k) for k in ('session_id', 'trace_id', 'evidence_id')):
                state.current_rule_subject = f'smiles:{i + 1}'


def table_followup(projection, registry, *, filter_history=None):
    """Expose the same read-only choices to the initial and independent interpretations."""
    from .goal_planning import GoalState
    from .goal_tools import GoalTools

    state = GoalState(projection.query)
    tools = GoalTools(registry)
    catalog = tools.catalog
    inherit_property_batch(state, projection.history, projection.session_id, tools, check_catalog=catalog)
    if filter_history is not None:
        # A single clause cannot both describe a past cutoff and supply a
        # separate instruction. Predictions have their own endpoint reviewer.
        from src.agent.planning.request_parsing import request_clauses
        from .result_readback import available_reads, prior_catalog_projection
        if (not state.available_checks or len(request_clauses(projection.query)) < 2
                or 'descriptors' not in available_reads(projection)):
            return None
        prior = prior_catalog_projection(projection, filter_history)
        state.competing_descriptors = 'descriptors' in available_reads(prior)
        return state
    # An ADMET endpoint request also works with the published candidate view.
    # Its own binder verifies the table, complete group and model-specific inputs.
    prediction = catalog.get('admet_predictor')
    if prediction and prediction['endpoint_ids']:
        state.available_checks['admet_predictor'] = dict(description=prediction['description'], scopes=['all'])
    return state


async def execute_chat_goal(runtime, handler, sender, turn, destination, *, referenced_smiles=(), dependency=None,
                            reviewed_scope=None):
    """Continue a normal chat under the model lease that selected the planner."""
    from .goal_planning import GoalState
    turn.goal = GoalState(turn.payload['message'], referenced_smiles=referenced_smiles)
    turn.goal.reviewed_scope = reviewed_scope
    turn.goal.rule_dependency = reviewed_scope.rule_dependency if reviewed_scope else dependency
    if reviewed_scope:
        # execute_goal already reserves one request for the held model lease.
        turn.goal.model_requests = max(0, turn.selection_model_requests - 1)
    await execute_goal(runtime, handler, sender, turn, destination, model_held=True)


def is_pending_chat_choice(sender, payload):
    return bool(sender.pending_goal_candidate is not None and sender.scientific_memory
            and sender.scientific_memory[-1].get('chat_goal_waiting')
            and isinstance(payload.get('message'), str) and payload.get('enable_tools', True) is True)


async def interpret_waiting_choice(runtime, handler, turn):
    from .activity_quantity import ActivityIntent
    from .pending_candidate import CandidateReply, propose_reply, propose_target
    state = turn.goal
    if not (state and state.revision == 1 and state.pending_candidate):
        return
    if isinstance(state.pending_candidate, ActivityIntent):
        reader, inputs = propose_target, (state.pending_candidate,)
    else:
        key, pending = state.pending_candidate
        record = state.previous.get(key)
        if not record:
            return
        reader, inputs = propose_reply, (record['arguments']['smiles'], pending)

    # The browser retains card hints across unrelated turns. Describe the
    # competing source, without treating a pointer or click as authorization.
    from functools import partial
    if turn.payload.get('unselected_candidate_collections'):
        reader = partial(reader, card_context='multiple')
    elif turn.payload.get('selection') is not None:
        reader = partial(reader, card_context='selected')
    elif turn.payload.get('reference') is not None:
        reader = partial(reader, card_context='present')

    async def interpret(verify):
        if state.model_requests >= runtime.max_model_requests:
            return CandidateReply('clarify', notice='本轮模型请求额度不足，未执行待办。')
        state.model_requests += 1
        reply = await runtime._literature_model_request(
            handler, turn, reader, state.goal, *inputs, verify, timeout_seconds=25, max_tokens=500)
        if reply is None:
            return CandidateReply('clarify', notice='核对本轮授权超时，尚未执行待办。')
        return reply

    await runtime.application._refresh_llm_config_from_env()
    interpretation = await interpret(False)
    if state.revision != 1:
        return
    if interpretation.action in ('select', 'target'):
        # Never share the proposal with the independent reader. A disagreement
        # cannot start work or change the original operation.
        verified = await interpret(True)
        if state.revision != 1:
            return
        if verified != interpretation:
            interpretation = verified if verified.action == 'clarify' else CandidateReply('clarify')
    state.candidate_reply = interpretation
    if interpretation.action == 'other':
        state.pending_candidate, state.previous = None, {}
        turn.selection_model_requests += state.model_requests
        state.model_requests = 0
        if turn.payload.get('type', 'chat') == 'chat':
            turn.goal = None


def literal_rule_batch(query):
    """Offer only a complete explicit batch. A card cannot fill a missing operand."""
    from .default_tool_selection import literal_selection_inputs, selection_subjects
    from .pending_candidate import batch_rule_subjects
    from .scientific_obligations import ScientificObligationCompiler

    if 'smiles:2' not in selection_subjects(query):
        return None
    profile = ScientificObligationCompiler().compile(query)
    subjects = batch_rule_subjects(query, profile)
    if subjects and literal_selection_inputs(query, enable_rag=False) == subjects:
        return profile
    return None


async def bind_candidate_workflow(runtime, handler, turn, query, profile, *, scope=None, competing_cards=False):
    """Review the full batch request before planning. A table display has a separate contract."""
    from dataclasses import replace
    from functools import partial
    from .default_tool_selection import MolecularScope, review_batch_measurements, review_rule_scope
    from .decision_request import DecisionAdmissionError
    from .pending_candidate import batch_rule_subjects, descriptor_display
    from .goal_planning import GoalState
    from .scientific_obligations import ScientificObligationCompiler, explicit_descriptor_metrics
    if not competing_cards:
        scope = scope or descriptor_display(query, profile)
    subjects = None if scope else batch_rule_subjects(query, profile)
    if not scope and not subjects:
        return None

    async def review(callback, *args):
        if turn.selection_model_requests >= runtime.max_model_requests:
            raise DecisionAdmissionError('model_budget_exhausted')
        turn.selection_model_requests += 1
        return await runtime._literature_model_request(handler, turn, callback, *args,
                                                       timeout_seconds=30, max_tokens=360)

    def start_checks(confirmed):
        turn.goal = GoalState(query)
        turn.goal.model_requests = turn.selection_model_requests
        turn.goal.reviewed_scope = confirmed
        turn.goal.rule_dependency = confirmed.rule_dependency
        return 'goal'

    await runtime.application._refresh_llm_config_from_env()
    if scope:
        table = scope.table
        from .compound_descriptor_goal import checked_consultation, possible_descriptor_consultation
        from .descriptor_display_intent import (
            CLARIFY_COMPARISON, confirm_comparison, confirm_extrema, confirm_table_work,
            requested_display, review_subtraction, table_check_options, verify_display_columns,
        )
        if scope.review_measurements:
            verify = partial(review_batch_measurements, reserve_review=lambda: runtime._reserve_display_review(turn))
            confirmed = await review(verify, table, runtime.registry)
            if confirmed == 'discuss':
                return 'discuss'
            if confirmed is None:
                raise DecisionAdmissionError('request_clarification_required')
            if isinstance(confirmed, MolecularScope):
                return start_checks(confirmed)
            table = confirmed
            scope = replace(scope, table=table)
        options = table_check_options(scope, runtime.registry)
        open_request = not scope.review_measurements
        allow_columns = bool(open_request and not scope.operands
                             and profile and profile.missing_capabilities == ('metric:unreviewed',))
        display = await review(requested_display, query, scope, open_request, options, allow_columns)
        if display == 'select_columns':
            # Selection and its independent review still have to bind the full request.
            return None
        if scope.operands and display:
            from .property_comparison import literal_subtraction
            literal, _ = literal_subtraction(scope.unassigned[0], len(table.smiles.splitlines()))
            if not literal and await review(review_subtraction, query, scope, True) != display:
                raise DecisionAdmissionError('request_clarification_required')
        if isinstance(display, dict) and 'checks' in display:
            confirmed = await review(confirm_table_work, query, scope.unassigned, options)
            from src.agent.scientific_session.web_requirements import readonly_operation_text
            if confirmed != display or readonly_operation_text(query) != query.strip():
                raise DecisionAdmissionError('request_clarification_required',
                    question='请确认比较后还要做哪些检查，以及每项检查适用于哪些分子。')
            return start_checks(MolecularScope.from_measurements(
                query, table.smiles.splitlines(), table.metrics, display['checks']))
        if display == 'discuss':
            return 'discuss'
        # Verify the entire set without revealing proposed columns or directions.
        winners = display.get('extrema') if isinstance(display, dict) else display
        if winners and not await review(confirm_extrema, query, winners):
            raise DecisionAdmissionError('request_clarification_required', question=CLARIFY_COMPARISON)
        if isinstance(display, dict) and 'compare' in display:
            if not scope.operands:
                confirmed = await review(confirm_comparison, query, table.metrics)
                if (not confirmed or set(confirmed['compare']) != set(display['compare'])
                        or confirmed.get('order') != display.get('order')):
                    raise DecisionAdmissionError('request_clarification_required')
            turn.scientific_projection.comparison_metrics = display['compare']
            turn.scientific_projection.comparison_order = display.get('order')
            turn.scientific_projection.subtraction = display.get('subtract')
            turn.scientific_plan = table
        elif scope.inline:
            # An empty winner list with every clause covered means values only.
            # A separately confirmed measurement plan already binds all columns.
            if display is None:
                raise DecisionAdmissionError('request_clarification_required', question=CLARIFY_COMPARISON)
            if not display and not scope.review_measurements and profile.status != 'ready':
                # Pi accounted for every clause as values only. Let the ordinary
                # selector verify the unresolved fields before granting any work.
                return None
            turn.scientific_projection.display_extrema = display
            turn.scientific_plan = table
        elif display is None:
            raise DecisionAdmissionError('request_clarification_required')
        elif isinstance(display, dict) and 'values' in display:
            if not await review(verify_display_columns, table.metrics, display['values']):
                raise DecisionAdmissionError('request_clarification_required',
                    question='现有性质表不能确认全部要求。请说明还需要哪些指标，或是否只展示原表。')
            turn.scientific_projection.display_extrema = display['extrema']
            turn.scientific_plan = table
        elif isinstance(display, dict):
            from .compound_descriptor_goal import review_descriptor_work
            from functools import partial
            confirmed = await review(partial(
                review_descriptor_work, verbatim=True, expected_kinds=display['interpretations']), query)
            if not confirmed or confirmed[1] != table.original_query:
                raise DecisionAdmissionError('request_clarification_required')
            turn.scientific_projection.bind_consultation('descriptor_concept', display['discussion'],
                table.original_query, display['interpretations'], display['focus_metric'], enable_tools=True)
            turn.scientific_plan = table
        elif display:
            turn.scientific_plan = ScientificObligationCompiler().compile_bound_descriptors(
                query, 'property_calculator', table.smiles.splitlines(), metrics=table.metrics)
            turn.scientific_projection.display_extrema = display
        else:
            # An empty decision leaves work unresolved, even if the table
            # alone could compile. Only an independent interpretation can bind it.
            parts = (await checked_consultation(review, query, 'descriptor_concept')
                     if possible_descriptor_consultation(query, display_reviewed=True) else None)
            if not parts or parts[2] != table.original_query:
                raise DecisionAdmissionError('request_clarification_required')
            turn.scientific_projection.bind_consultation(*parts, enable_tools=True)
            turn.scientific_plan = table
        return 'display'

    from src.agent.contracts.descriptor_request import DESCRIPTOR_TOOLS
    metrics = explicit_descriptor_metrics(query)
    batch_tools = profile.required_tools if profile.status == 'ready' else ()
    # A residual phrase can be an instruction about the batch. Offer the
    # complete pair after batch_rule_subjects has validated its rows and fields.
    unresolved = profile.missing_capabilities == ('metric:unreviewed',)
    if unresolved and metrics and ScientificObligationCompiler.profile_tools(query) == DESCRIPTOR_TOOLS:
        batch_tools = DESCRIPTOR_TOOLS
    reader = partial(review_rule_scope, competing_cards=True) if competing_cards else review_rule_scope
    choice = await review(reader, query, subjects, batch_tools, metrics)
    if choice == 'discuss':
        return 'discuss'
    if choice in ('independent', 'all') and batch_tools == ('drug_likeness_assessment',):
        return 'rules'
    if choice == 'independent':
        # Keep independent checks in the compiled executor. It can deliver one
        # result if the other tool is unavailable, but a dependency must not.
        from .goal_tools import GoalTools
        from .measurement_permissions import ScopeQuestion, SubjectAuthority, review_execution_scope
        verify = partial(review_execution_scope, operation_tools=tuple(GoalTools.descriptor_options()),
                         subject_slots=subjects)
        confirmed = await review(verify, query, True)
        if isinstance(confirmed, ScopeQuestion):
            raise DecisionAdmissionError('request_clarification_required', question=confirmed.question)
        if confirmed == 'pause':
            raise DecisionAdmissionError('request_clarification_required', question='本轮已暂停，没有启动新的计算。')
        if (not isinstance(confirmed, SubjectAuthority) or confirmed.past_limits
                or set(confirmed.metrics) != set(metrics if unresolved else profile.metrics)
                or confirmed.work != dict.fromkeys(subjects, frozenset(batch_tools))):
            raise DecisionAdmissionError('request_clarification_required')
        if unresolved:
            turn.scientific_plan = ScientificObligationCompiler().compile_bound_descriptors(
                query, batch_tools, list(subjects.values()), metrics=confirmed.metrics)
        return 'rules'
    if not choice or choice == 'separate':
        raise DecisionAdmissionError('request_clarification_required',
            question='请确认本批需要哪些检查，以及哪些分子需要检查。')
    # Use the same independent whole-request measurement review as goal_start.
    # A previous scope can constrain that review but cannot supply tool inputs.
    turn.goal = GoalState(query, direct=True)
    turn.goal.model_requests = turn.selection_model_requests
    turn.goal.reviewed_rule_scope = (subjects, choice)
    return 'rules'


async def _read_goal_activity(runtime, handler, turn, owner):
    from .result_readback import available_reads, bind_read_request, propose_read, read_result
    from .web_business import WebTurnProjection

    state = turn.goal
    history = turn.scientific_update
    if (not history or not history[-1].get('activity_evidence') or state.revision != 1
            or state.pending_candidate or state.prior_read or state.model_requests >= runtime.max_model_requests):
        return None
    projection = WebTurnProjection(state.goal, owner, history)
    catalog = available_reads(projection)
    if 'activity' not in catalog:
        return None
    state.model_requests += 1
    read = await runtime._literature_model_request(handler, turn, propose_read, state.goal, catalog,
                                                   timeout_seconds=30, max_tokens=400)
    if state.revision != 1 or not read or read['source'] != 'activity' or read.get('remaining'):
        return None

    async def review(callback, *args):
        if state.model_requests >= runtime.max_model_requests:
            return None
        state.model_requests += 1
        return await runtime._literature_model_request(handler, turn, callback, *args,
                                                       timeout_seconds=30, max_tokens=300)

    read, positions = await bind_read_request(state.goal, read, catalog, review)
    if state.revision != 1:
        return None
    view = read_result(projection, read, enable_tools=False, verified_positions=positions)
    return {'status': view['status'], 'text': view['content']}, projection.entry


async def execute_goal(runtime, handler, sender, turn, destination, *, model_held=False):
    from .goal_planning import run_goal
    from .goal_tools import GoalTools

    state = turn.goal
    prior_read = state.prior_read
    trace = turn.trace_id
    owner = sender.scope['agent_session_id']
    state.session_id, state.trace_id = owner, trace
    tools = GoalTools(runtime.registry)
    from .activity_quantity import prior_assay, retain_assay
    state.prior_assay = prior_assay(turn.scientific_update, owner)
    from_chat = turn.payload.get('type', 'chat') == 'chat'
    if not state.reviewed_prediction:
        inherit_property_batch(state, turn.scientific_update, owner, tools,
                               check_catalog=None if from_chat else tools.catalog)
    if not from_chat and state.available_checks and len(sender.scientific_memory) > 2:
        from .result_readback import available_reads, prior_catalog_projection
        from .web_business import WebTurnProjection
        # The last socket slot is the pending turn. Older tables are read-only.
        view = WebTurnProjection(state.goal, owner, turn.scientific_update)
        prior = prior_catalog_projection(view, sender.scientific_memory[:-1])
        state.competing_descriptors = 'descriptors' in available_reads(prior)
    deadline = time.monotonic() + runtime.timeout_seconds
    async def write(method, *args, **kwargs):
        return await finish_on_cancel(asyncio.to_thread(method, *args, **kwargs))

    async def progress(revision, phase, message, tool=None):
        await write(runtime.store.append_event, dict(trace_id=trace, event='goal_' + phase, tool=tool,
                    payload={'revision': revision}))
        def capture():
            if state.revision != revision or turn.cancel_event.is_set() or turn.result_started:
                return None
            return json.dumps(dict(type='goal_progress', turn_id=turn.turn_id, trace_id=trace,
                       revision=revision, phase=phase, message=message, tool=tool,
                       **({'from_chat': True} if from_chat and phase == 'planning' else {})), ensure_ascii=False)
        await sender.send_text(None, capture=capture)

    await write(runtime.store.start_run, dict(trace_id=trace, session_id=owner, user_id=owner,
                skill_name='goal_analysis', status='running'), exclusive=True)
    status = 'failed'
    try:
        if not model_held:
            await runtime.application._refresh_llm_config_from_env()
        activity_read = (await _read_goal_activity(runtime, handler, turn, owner)
                         if not from_chat and not model_held else None)
        async with (nullcontext() if model_held else runtime._model_request(turn)):
            if activity_read and state.revision == 1:
                answer, entry = activity_read
                state.sealed = True
            else:
                entry = None
                answer = await run_goal(state, model=runtime.application.model, mode=runtime.wire_mode,
                    tools=tools, progress=progress, cancelled=turn.cancel_event.is_set,
                    input_limit=handler._input_limit(),
                    max_model_requests=runtime.max_model_requests - int(model_held or bool(prior_read)),
                    max_tool_attempts=12, worker_owner=turn.worker_owner, deadline=deadline)
            # Seal the revision before releasing the lease or queueing delivery.
            if turn.cancel_event.is_set():
                raise asyncio.CancelledError
            turn.result_started = True
            revision = state.revision
            status = answer['status']
            if state.draft and revision == 1 and status == 'completed':
                answer['text'] = state.draft + '\n\n' + answer['text']
            if prior_read and revision == 1 and state.filter_review:
                text = answer['text']
                if status == 'not_calculated':
                    text = '尚未完成新的计算。' + text
                ordered = (prior_read.text, text) if prior_read.read_first else (text, prior_read.text)
                answer['text'] = '\n\n'.join(ordered)
                if (status == 'completed' and not prior_read.verified) or (status == 'not_calculated' and prior_read.verified):
                    status = 'partial'
        message = turn.payload['message'] if prior_read and revision == 1 else state.goal
        details = {'metadata': {}}
        if (from_chat and state.direct and revision == 1 and status == 'not_calculated'
                and not (prior_read or state.reviewed_scope or state.condition or state.receipts
                         or state.admission_failure)):
            # A capability diagnostic may explain unbound work. Never replace
            # an explicit scope decision, clarification or provider failure.
            from .scientific_obligations import ScientificObligationCompiler
            if ScientificObligationCompiler.is_profile_candidate(message):
                plan = ScientificObligationCompiler().compile(message)
                if plan.status == 'rejected':
                    status, answer['text'] = plan.status, runtime._compiled_rejection_message(plan)
                    details = dict(metadata={'missing_capabilities': list(plan.missing_capabilities)},
                                   tool_result_sequence=[])
        update = entry or {'user': message, 'agent_used': True}
        if from_chat and revision == 1 and status == 'waiting_for_input' and state.rank_subjects:
            # Keep the verified table available for clarification, never a previous action.
            from .property_comparison import descriptor_context
            update.update(descriptor_context(turn.scientific_update, owner))
        turn.scientific_update = [update]
        if state.condition and status in {'completed', 'partial'} and state.completed_observations:
            turn.scientific_update[0]['conditional_goal'] = dict(session_id=owner, trace_id=trace,
                condition=state.condition, observations=state.completed_observations)
        if status in {'completed', 'partial'}:
            retain_assay(turn.scientific_update[0], state.delivered_assay, owner)
            if state.delivered_activity:
                turn.scientific_update[0]['activity_evidence'] = state.delivered_activity
            from .property_rows import selected_property_evidence, table_identity, table_record
            properties = [record for record in state.completed_observations.values()
                          if record['tool_name'] == 'property_calculator']
            # A preview may reuse a single verified row. Keep its physical receipt,
            # never the planner's temporary id or the preview's own trace.
            singles = [r for r in properties if len(r['facts']) == 1 and (
                r['revision'] == revision or
                (from_chat and state.condition and r['revision'] == 0 and r.get('row_sources')))]
            if len(singles) == 1:
                table = table_record(singles[0], owner, trace)
                single = selected_property_evidence(table, 1)
                turn.scientific_update[0]['property_evidence'] = single
                if state.condition and state.condition.selected(table['rows']) is not None:
                    turn.scientific_update[0]['conditional_goal']['table'] = (single['trace_id'], table_identity(single))
            batches = [(key, r) for key, r in state.completed_observations.items()
                       if r['tool_name'] == 'property_calculator' and len(r['facts']) > 1
                       and (r['revision'] > 0 or r.get('source_trace_id'))]
            if from_chat and len(batches) == 1:
                (key, batch), = batches
                table = table_record(batch, owner, trace)
                table.update(state.property_views.get(key, {}))
                turn.scientific_update[0]['batch_property_evidence'] = table
                if revision == 1 and batch['revision'] == 0:
                    position = batch.get('selected_position')
                    if state.current_rule_subject:
                        position = int(state.current_rule_subject.split(':')[1])
                    if position:
                        update['property_evidence'] = selected_property_evidence(table, position)
                if state.condition and state.condition.selected(table['rows']) is not None:
                    turn.scientific_update[0]['conditional_goal']['table'] = (table['trace_id'], table_identity(table))
            if from_chat or state.reviewed_prediction:
                from .goal_admet import delivered_candidate_evidence
                evidence = delivered_candidate_evidence(state.completed_observations, message, owner,
                    order_by=state.reviewed_scope.order_by if state.reviewed_scope else None)
                if evidence:
                    if state.reviewed_prediction and state.reviewed_prediction.step.admet_endpoints:
                        evidence['read_focus'] = dict(
                            positions=[1], endpoints=list(state.reviewed_prediction.step.admet_endpoints))
                    turn.scientific_update[0]['candidate_evidence'] = evidence
        if state.next_candidate_question is not None:
            turn.scientific_update[0]['chat_goal_waiting'] = True
        for frame in (dict(type='agent_result', final_answer=answer['text'], display_answer=answer['text'], **details),
                      dict(type='complete', content=answer['text'])):
            frame.update(status=status, trace_id=trace, goal_revision=revision)
            await destination.send_text(json.dumps(frame, ensure_ascii=False))
            if frame['type'] == 'agent_result' and status == 'completed' and state.ranked_lookup and answer.get('hits'):
                cards = handler._rag_info_payload(answer['hits'], '本地检索结果')
                await destination.send_text(json.dumps(cards, ensure_ascii=False))
    except asyncio.CancelledError:
        status = 'cancelled'
        raise
    finally:
        try:
            await write(runtime.store.update_run_metadata, trace, {
                'goal_revision': state.revision, 'goal_model_requests': state.model_requests,
                'goal_receipts': list(state.receipts),
                'property_views': [dict(view_id=r['view_id'], row_sources=r['row_sources'])
                                   for r in state.completed_observations.values() if r.get('view_id')]})
        finally:
            await write(runtime.store.update_run_status, trace, status)
