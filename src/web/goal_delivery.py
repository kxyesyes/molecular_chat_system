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


def inherit_property_batch(state, history, owner, tools):
    """Hand the last delivered descriptor table to Pi under its producing version."""
    from .default_tool_selection import requests_ranked_rule_check, selection_subjects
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
    explicit = list(selection_subjects(state.goal).values())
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
    if state.filter_reply in ('preview', 'defer') and not explicit:
        state.referenced_smiles = tuple(values)
    if not state.rule_dependency and requests_ranked_rule_check(state.goal):
        state.rank_subjects = {f'smiles:{i}': value for i, value in enumerate(values, 1)}


async def execute_chat_goal(runtime, handler, sender, turn, destination, *, referenced_smiles=(), dependency=None):
    """Continue a normal chat under the model lease that selected the planner."""
    from .goal_planning import GoalState
    turn.goal = GoalState(turn.payload['message'], referenced_smiles=referenced_smiles)
    turn.goal.rule_dependency = dependency
    await execute_goal(runtime, handler, sender, turn, destination, model_held=True)


def is_pending_chat_choice(sender, payload):
    return bool(isinstance(sender.pending_goal_candidate, tuple) and sender.scientific_memory
            and sender.scientific_memory[-1].get('chat_goal_waiting')
            and isinstance(payload.get('message'), str) and payload.get('enable_tools', True) is True
            and not (payload.get('reference') or payload.get('selection')))


async def interpret_waiting_choice(runtime, handler, turn):
    from .pending_candidate import (
        CandidateReply, PendingCandidateCheck, literal_selection, propose_reply, review_candidate_execution,
    )
    state = turn.goal
    if not (state and state.revision == 1 and isinstance(state.pending_candidate, tuple)):
        return
    key, pending = state.pending_candidate
    if record := state.previous.get(key):
        rows = record['arguments']['smiles']
        if literal_selection(state.goal, rows) is not None:
            return
        await runtime.application._refresh_llm_config_from_env()
        pending_request = pending.query if isinstance(pending, PendingCandidateCheck) else pending

        async def review(callback, *extra, max_tokens):
            if state.revision != 1 or state.model_requests >= runtime.max_model_requests:
                return None
            state.model_requests += 1
            return await runtime._literature_model_request(handler, turn, callback, state.goal, rows,
                pending_request, *extra, timeout_seconds=25, max_tokens=max_tokens)

        interpretation = await review(propose_reply, max_tokens=500)
        if interpretation and interpretation.action == 'repair':
            interpretation = await review(propose_reply, interpretation.notice, max_tokens=500)
        if interpretation and interpretation.action == 'select' and 1 <= interpretation.position <= len(rows):
            interpretation = await review(review_candidate_execution, interpretation, max_tokens=220)
        if state.revision != 1:
            return
        state.candidate_reply = interpretation or CandidateReply('clarify')
        if state.candidate_reply.action == 'other':
            state.pending_candidate, state.previous = None, {}
            if turn.payload.get('type', 'chat') == 'chat':
                turn.selection_model_requests += state.model_requests
                turn.goal = None


async def bind_candidate_workflow(runtime, handler, turn, query):
    """Hand a clause-verified, user-selected dependency to the goal loop."""
    from .pending_candidate import PendingCandidateCheck, candidate_workflow_clauses, propose_candidate_workflow
    from .goal_planning import GoalState
    scope = candidate_workflow_clauses(query)
    if scope is None:
        return False
    clauses, table = scope
    if turn.selection_model_requests >= runtime.max_model_requests:
        return False
    await runtime.application._refresh_llm_config_from_env()
    turn.selection_model_requests += 1
    if turn.goal:
        turn.goal.model_requests += 1
    if not await runtime._literature_model_request(handler, turn, propose_candidate_workflow, clauses,
                                                   timeout_seconds=25, max_tokens=160):
        return False
    if turn.goal is not None and turn.goal.revision != 1:
        return False
    if turn.goal is None:
        turn.goal = GoalState(query)
        turn.goal.model_requests = turn.selection_model_requests
    turn.goal.choice_after_table = (table, PendingCandidateCheck('drug_likeness_assessment', clauses[-1]))
    return True


async def _read_goal_activity(runtime, handler, turn, owner):
    from .result_readback import available_reads, propose_read, read_result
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
    view = read_result(projection, read, enable_tools=False)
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
    inherit_property_batch(state, turn.scientific_update, owner, tools)
    from_chat = turn.payload.get('type', 'chat') == 'chat'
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
            if prior_read and revision == 1:
                source, verified, read_first = prior_read
                text = answer['text']
                if status == 'not_calculated':
                    text = '尚未完成新的计算。' + text
                answer['text'] = '\n\n'.join((source, text) if read_first else (text, source))
                if (status == 'completed' and not verified) or (status == 'not_calculated' and verified):
                    status = 'partial'
        message = turn.payload['message'] if prior_read and revision == 1 else state.goal
        turn.scientific_update = [entry or {'user': message, 'agent_used': True}]
        if state.condition and status in {'completed', 'partial'} and state.completed_observations:
            turn.scientific_update[0]['conditional_goal'] = dict(session_id=owner, trace_id=trace,
                condition=state.condition, observations=state.completed_observations)
        if status in {'completed', 'partial'}:
            if state.delivered_activity:
                turn.scientific_update[0]['activity_evidence'] = state.delivered_activity
            properties = [record for record in state.completed_observations.values()
                          if record['tool_name'] == 'property_calculator' and record['revision'] > 0]
            if len(properties) == 1 and len(properties[0]['facts']) == 1 and properties[0]['revision'] == revision:
                from rdkit import Chem
                record, = properties
                row, = record['facts']
                source = record['row_sources'][0] if record.get('row_sources') else {}
                turn.scientific_update[0]['property_evidence'] = dict(
                    session_id=owner, trace_id=source.get('trace_id', trace),
                    evidence_id=source.get('evidence_id') or record['id'], smiles=row['smiles'],
                    canonical_smiles=Chem.CanonSmiles(row['smiles']), molecular_weight=row['molecular_weight'],
                    logp=row['logp'], tool_version=record['tool_version'],
                    descriptor_row=row, row_sources=record.get('row_sources', []))
            batches = [r for r in state.completed_observations.values() if r['tool_name'] == 'property_calculator'
                       and len(r['facts']) > 1 and (r['revision'] > 0 or r.get('source_trace_id'))]
            if from_chat and len(batches) == 1:
                from .property_rows import table_identity, table_record
                batch, = batches
                table = table_record(batch, owner, trace)
                turn.scientific_update[0]['batch_property_evidence'] = table
                if state.condition and state.condition.selected(table['rows']) is not None:
                    turn.scientific_update[0]['conditional_goal']['table'] = (table['trace_id'], table_identity(table))
            if from_chat:
                from .goal_admet import delivered_candidate_evidence
                evidence = delivered_candidate_evidence(state.completed_observations, message, owner)
                if evidence:
                    turn.scientific_update[0]['candidate_evidence'] = evidence
        if isinstance(state.next_candidate_question, tuple):
            turn.scientific_update[0]['chat_goal_waiting'] = True
        for frame in (dict(type='agent_result', final_answer=answer['text'], display_answer=answer['text'], metadata={}),
                      dict(type='complete', content=answer['text'])):
            frame.update(status=status, trace_id=trace, goal_revision=revision)
            await destination.send_text(json.dumps(frame, ensure_ascii=False))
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
