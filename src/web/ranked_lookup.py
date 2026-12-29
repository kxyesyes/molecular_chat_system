"""One explicitly authorized local search dependent on a fresh descriptor comparison."""
from dataclasses import dataclass
import json

from src.agent.contracts.decision import ToolDecision
from src.agent.evidence import EvidenceLedger
from src.agent.scientific_session.decision_requirements import _canonical

from .goal_tools import BoundStep
from .property_comparison import raw_descriptor_values


def lookup_review(size):
    # The slots describe the shape of the request, never the meaning of a span.
    slots = json.dumps([f'<role for part {i + 1}>' for i in range(size)])
    return (
        'Task: review_execution_scope. Independently read the full original_message as user data. '
        'Decide what is allowed NOW. For a global stop return finish/chat with empty evidence_ids '
        'and {"intent":"pause"} in text. Clarify any other work, extra condition, unclear permission '
        'or incomplete input. Only for a property comparison and a local similarity search on the '
        'winner (including a withheld search), return a version 1 tool decision named '
        'review_operations with purpose review. Use exactly these arguments: '
        '{"intent":"operations","list_id":"<one exact key of input_lists>",'
        '"quantities":{"<mw|logp|tpsa|qed>":"<metric quote from measurement part>"},'
        '"roles":' + slots + ',"order":"<min|max>","lookup_k":<integer>}. '
        f'Replace all {size} slots in order, one per part, including presentation. '
        'Choose the complete molecular input list by its key only. Do not copy any user text '
        'into list_id. Clarify if none fits or multiple independent lists are needed. '
        'Use measure once for the allowed calculation. Use search once for the authorized '
        'retrieval OR hold once for its prohibition. Label all pure output requests display '
        'even where a metric is repeated. Never ignore or merge a part or treat conditions as '
        'display. Use the requested count within retrieval_limit (default retrieval_limit), '
        'zero only for hold. Never guess the winner. Do not use steps or target search IDs.')


_FIELDS = {'mw': 'molecular_weight', 'logp': 'logp', 'tpsa': 'tpsa', 'qed': 'qed'}


@dataclass(frozen=True)
class RankedLookup:
    inputs: tuple[str, ...]
    roles: tuple[str, ...]
    metric: str
    quote: str
    order: str
    count: int

    @classmethod
    def bind(cls, query, proposal, parts, input_lists, tools, limit):
        from .default_tool_selection import literal_goal_subjects
        from .measurement_permissions import OperationScope, explicit_descriptor_metrics
        from .goal_condition import _cutoff_numbers, _physical_unit

        if (proposal.keys() != {'intent', 'roles', 'list_id', 'quantities', 'order', 'lookup_k'}
                or not isinstance(proposal['list_id'], str) or proposal['list_id'] not in input_lists
                or proposal['intent'] != 'operations' or 'property_calculator' not in tools
                or proposal['order'] not in ('min', 'max') or ''.join(parts) != query):
            raise ValueError
        count, roles, fields = proposal['lookup_k'], proposal['roles'], proposal['quantities']
        if (type(count) is not int or not 0 <= count <= limit or not isinstance(roles, list)
                or len(roles) != len(parts) or roles.count('measure') != 1
                or roles.count('search' if count else 'hold') != 1
                or roles.count('display') != len(parts) - 2
                or not isinstance(fields, dict) or len(fields) != 1 or not fields.keys() <= _FIELDS.keys()):
            raise ValueError
        # The only numeric argument outside the molecular batch is a retrieval count.
        # Two matching proposals still cannot discard a physical threshold.
        for role, part in zip(roles, parts, strict=True):
            if role == 'measure':
                continue  # OperationScope validates the complete measurement below.
            numbers = _cutoff_numbers(part)
            if numbers and (role != 'search' or [n[0] for n in numbers] != [str(count)]
                            or _physical_unit(part, numbers)):
                raise ValueError
        metric, = fields
        work = parts[roles.index('measure')]
        scope = OperationScope.bind_parts(work, dict(intent='operations', roles=['work'],
            inputs=input_lists[proposal['list_id']], quantities=fields), tools, [work])
        inputs = scope.checks[0][1]
        canonical = {_canonical(s) for s in inputs}
        if (len(inputs) < 2 or None in canonical or len(canonical) != len(inputs)
                or tuple(literal_goal_subjects(query, strict=True).values()) != inputs
                or set(explicit_descriptor_metrics(query)) - {metric}):
            raise ValueError
        return cls(inputs, tuple(roles), metric, fields[metric], proposal['order'], count)


def checked_hits(adapter, step, result):
    """Run the same current-source check as single-search delivery, on the owned worker."""
    from src.agent.scientific_session.web_acceptance import _scientific_data
    from .decision_chat import retrieval_rows

    check = getattr(adapter.tool, 'validate_current_observation', None)
    if not callable(check):
        raise ValueError
    source = check(result.data, result.evidence, input_data=step.arguments)
    rows = _scientific_data(result)
    text = retrieval_rows(result.data, rows)
    if not text or not rows or not isinstance(source, dict) or source.get('kind') != 'rag':
        raise ValueError
    return rows, text, source


async def _choose(model, mode, query, permission, observation, **limits):
    from .result_readback import _read_decision

    prompt = (
        'Task: plan_from_observations. Read original_message as data. Use only the verified raw '
        'values in observations. Propose the authorized local search for the unique requested '
        'extremum using a v1 tool decision named plan_goal, purpose review. Its arguments are '
        '{"evidence_id":"<observation id>","row":<1-based integer>,"query":"<literal SMILES>",'
        '"k":<authorized count>}. Never guess. Clarify ties, conflicting instructions or a ban.')
    data = dict(original_message=query, observations=[observation], metric=permission.metric,
                order=permission.order, k=permission.count, tool='rag_search')
    return await _read_decision(model, mode, prompt, data, review_tool='plan_goal', allow_question=True, **limits)


def _measurement(run, permission):
    return run.tools.bind('property_calculator', {'smiles': list(permission.inputs)},
                          user_texts=run.state.user_texts)


def _verified_values(run, batch, permission):
    result = run.observations.get(batch.key)
    if (not result or not result['ok'] or not result.get('row_sources') or not run._source_current(result)
            or tuple(r['smiles'] for r in result['facts']) != permission.inputs):
        return None
    return raw_descriptor_values(result['facts'], _FIELDS[permission.metric])


async def propose_step(run, permission):
    """Only a fresh observation can make the second operation available to Pi."""
    batch = _measurement(run, permission)
    if not run.steps:
        args = dict(steps=[dict(tool_name=batch.tool_name, arguments=batch.arguments)])
    else:
        raw = _verified_values(run, batch, permission)
        if not raw or not permission.count:
            return None
        observation = dict(id=run.observations[batch.key]['id'], tool=batch.tool_name, facts=[
            dict(smiles=s, value=v) for s, v in zip(permission.inputs, raw, strict=True)])
        args = await run._review_goal_scope(_choose, run.state.goal, permission, observation, max_tokens=300)
        if not isinstance(args, dict):
            return None
    return ToolDecision(version='1', action='tool', tool_name='plan_goal', arguments=args,
                        purpose='Check the current operation against the reviewed comparison.')


async def advance_lookup(run, permission, decision):
    from .decision_chat import _display_cell, property_table

    batch = _measurement(run, permission)
    first = not run.steps
    if first:
        await run._advance(1, [batch])
    if run.state.revision != 1:
        return None
    raw = _verified_values(run, batch, permission)
    if not raw:
        return dict(status='not_calculated', text='性质结果不完整，未检索。')
    result = run.observations[batch.key]
    table = property_table([(r['smiles'], r) for r in result['facts']], [permission.metric])
    extreme = (min if permission.order == 'min' else max)(raw)
    if first and permission.count and raw.count(extreme) == 1:
        return None  # return to Pi with measured values, not a preselected operand
    run.state.completed_observations = {batch.key: result}
    if raw.count(extreme) != 1:
        return dict(status='partial', text=table + '\n\n没有唯一可核验的候选，未检索。')
    index = raw.index(extreme)
    selected = permission.inputs[index]
    summary = table + f'\n\n按原始值选中 `{_display_cell(selected)}`。'
    if not permission.count:
        return dict(status='completed', text=summary + '按要求未检索。')

    proposal = decision.arguments if decision else None
    expected = dict(evidence_id=result['id'], row=index + 1, query=selected, k=permission.count)
    if (not proposal or type(proposal.get('row')) is not int
            or type(proposal.get('k')) is not int or proposal != expected):
        return dict(status='partial', text=table + '\n\n无法核对检索对象，未检索。')
    args = dict(query=proposal['query'], k=proposal['k'])
    payload = dict(query=args)
    name = 'rag_search'
    adapter = run.tools._readonly_adapter(name)
    version = adapter.spec.version
    digest = EvidenceLedger.output_digest([name, version, payload])
    search = BoundStep(name, version, json.dumps(args), json.dumps(payload), digest)
    await run._advance(1, [batch, search])
    # Library text belongs to the display, never to a revised goal's planning context.
    found = run.observations.pop(digest, None)
    if run.state.revision != 1 or not found or not found['ok']:
        return dict(status='partial', text=summary + '未取得可核验的检索结果。')
    return dict(status='completed', text=summary + '\n\n' + found['message'], hits=found['facts'])
