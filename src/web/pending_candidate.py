"""Interpret a reply against the table owned by the socket's pending question."""
from dataclasses import dataclass
import json
import re

from src.agent.contracts.displayed_row import ORDINAL, ordinal_number
from src.agent.decision_transport import model_failure_reason
from src.agent.pi_runtime.provider import ModelProviderAdapter, review_arguments
from src.agent.scientific_session.decision_clarification import DECISION_FAILURE_MESSAGES
from src.agent.scientific_session.decision_policy import schema_correction


_ORDINAL_NEIGHBORS = 'a-zA-Z0-9零〇一二两三四五六七八九十百'
_POSITION = re.compile(
    rf'(?<![{_ORDINAL_NEIGHBORS}])(?:(?P<reverse>倒数\s*)?第\s*(?P<number>{ORDINAL})\s*'
    rf'(?:个(?:分子|候选)?|项|行)|(?P<bare>{ORDINAL}))(?![{_ORDINAL_NEIGHBORS}])')


@dataclass(frozen=True)
class CandidateReply:
    action: str
    position: int = 0
    notice: str = ''


@dataclass(frozen=True)
class PendingCandidateCheck:
    """A server-validated operation whose sole missing input is the user's row."""
    tool_name: str
    query: str


def candidate_position(value, rows):
    if value in rows:
        return rows.index(value) + 1 if rows.count(value) == 1 else 0
    ordinal = _POSITION.fullmatch(value.removesuffix('。'))
    if ordinal is None:
        return None
    position = ordinal_number(ordinal['number'] or ordinal['bare'])
    if ordinal['reverse']:
        return len(rows) + 1 - position if 1 <= position <= len(rows) else 0
    return position


def literal_selection(text, rows):
    """Only a whole, literal row identifier answers the open choice without interpreting prose."""
    position = candidate_position(text.strip(), rows)
    return CandidateReply('select', position) if position is not None else None


def bind_reply(proposal, text, rows):
    if type(proposal) is not dict or proposal.get('request_ref') != text:
        return CandidateReply('clarify')
    action = proposal.get('action')
    if set(proposal) == {'action', 'request_ref'} and action in ('cancel', 'inspect', 'replace', 'other', 'clarify'):
        return CandidateReply(action)
    if action != 'select' or set(proposal) != {'action', 'request_ref', 'selector'}:
        return CandidateReply('clarify')
    selector = proposal['selector']
    if selector in ('first', 'last'):
        return CandidateReply('select', 1 if selector == 'first' else len(rows))
    if selector == 'middle':
        center = (len(rows) + 1) // 2
        if len(rows) % 2:
            return CandidateReply('select', center)
        return CandidateReply('clarify', notice=f'中间有两项：第 {center} 项和第 {center + 1} 项。请指定其中一项。')
    if isinstance(selector, dict) and set(selector) == {'quote'} and type(selector['quote']) is str:
        quote = selector['quote']
        if quote and quote in text:
            if quote in rows:
                from .default_tool_selection import selection_subjects
                explicit = selection_subjects(text)
                if not any(value == quote for slot, value in explicit.items() if slot.startswith('smiles:')):
                    return CandidateReply('clarify')
            elif not any(match[0] == quote for match in _POSITION.finditer(text)):
                return CandidateReply('clarify')
            position = candidate_position(quote, rows)
            if position is not None:
                return CandidateReply('select', position)
    return CandidateReply('clarify')


async def propose_reply(model, mode, text, rows, pending_request, correction=None, *, timeout_seconds, max_tokens, input_budget):
    request = dict(pending_candidate_reply=text, pending_request=pending_request)
    if correction:
        request['protocol_feedback'] = correction
    response = await ModelProviderAdapter(model, mode).request(
        [{'role': 'user', 'content': json.dumps(request, ensure_ascii=False)}], timeout_seconds,
        system_message={'role': 'system', 'content':
            'Interpret the entire latest reply to an open choice of rows. The server owns their identities, order '
            'and number. The pending_request describes the deferred operation, not a new instruction. '
            'Describe the requested position without resolving it. Use inspect when the user wants '
            'to look at a row, understand it or compare it before deciding, even if they identify it exactly. '
            'Choose select only when the user commits to using one row for the pending check now. '
            'When the pending operation is read_displayed_values, choosing a row just displays its requested '
            'columns. Use select when the user names the row to view, and inspect for a different question. '
            'Use selector "first", "middle" or "last" for such a relative position regardless of row count. For a literal ordinal or '
            'SMILES use {"quote":"the exact identifying expression from the reply"}; never infer an ordinal to quote. '
            'Use clarify if the selection is ambiguous or unsupported, cancel for abandoning this choice, replace '
            'for an explicitly requested new table, other for unrelated independent work or casual conversation. '
            'For a hypothetical or deferred change use inspect. Return a MedChat version 1 tool decision with '
            'tool_name "interpret_candidate_reply" and a short purpose. In arguments give action (one of select, '
            'inspect, replace, clarify, cancel, other) and request_ref (the whole latest reply verbatim). '
            'Add selector only for select. This tool describes intent and does not run any check.'},
        temperature=0, max_tokens=max_tokens, input_budget=input_budget)
    if not response.success:
        feedback = schema_correction(response) if correction is None else None
        if feedback:
            return CandidateReply('repair', notice=feedback)
        return CandidateReply('clarify', notice=DECISION_FAILURE_MESSAGES[model_failure_reason(response.error)])
    return bind_reply(review_arguments(response, 'interpret_candidate_reply', max_bytes=16384, max_depth=3), text, rows)


async def review_candidate_execution(model, mode, text, rows, pending_request, selection, *,
                                     timeout_seconds, max_tokens, input_budget):
    """Independently check permission before acting on a model-resolved row."""
    request = dict(candidate_execution_request=text, deferred_operation=pending_request)
    response = await ModelProviderAdapter(model, mode).request(
        [{'role': 'user', 'content': json.dumps(request, ensure_ascii=False)}], timeout_seconds,
        system_message={'role': 'system', 'content':
            'Decide what the user wants delivered NOW, independently of which row they mention. '
            'There is an existing table they can inspect, and a separate deferred operation which has not '
            'been authorized for a row yet. The deferred_operation is background, not current permission. '
            'A request or question to see a particular entry asks for existing data. Return a version 1 '
            'tool decision named review_candidate_execution with arguments {"operation":"inspect"} in that case. '
            'Only when the latest message commits to using a row for the pending work, return operation '
            '"execute" and a verbatim quote from the latest message expressing that commitment. An identifier '
            'alone cannot serve as the quote. If neither purpose is clear, use operation "clarify".'},
        temperature=0, max_tokens=max_tokens, input_budget=input_budget)
    if not response.success:
        return CandidateReply('clarify', notice=DECISION_FAILURE_MESSAGES[model_failure_reason(response.error)])
    proposal = review_arguments(response, 'review_candidate_execution', max_bytes=2048, max_depth=2)
    if proposal == {'operation': 'inspect'}:
        return CandidateReply('inspect')
    if isinstance(proposal, dict) and set(proposal) == {'operation', 'quote'} and proposal['operation'] == 'execute':
        quote = proposal['quote']
        if isinstance(quote, str) and quote.strip() and quote in text and candidate_position(quote.strip(), rows) is None:
            return selection
    return CandidateReply('clarify')


def candidate_workflow_clauses(query):
    """Keep the measurement, control and follow-up in their original source scopes."""
    from src.agent.planning.request_parsing import positive_intent_text, request_clauses
    from src.agent.scientific_session.web_requirements import external_operation_requested, named_analysis_tools
    from .scientific_obligations import ScientificObligationCompiler, _unreviewed_metric_capabilities, _unsupported_capabilities
    clauses = request_clauses(query)
    if (not 2 <= len(clauses) <= 12 or positive_intent_text(query).strip() != query.strip()
            or external_operation_requested(query)
            or set(named_analysis_tools(query)) != {'property_calculator', 'drug_likeness_assessment'}):
        return None
    initial, *controls, followup = clauses
    if (set(named_analysis_tools(initial)) != {'property_calculator'}
            or set(named_analysis_tools(followup)) != {'drug_likeness_assessment'}):
        return None
    compiler = ScientificObligationCompiler()
    if not controls and compiler.compile(query).missing_capabilities != ('metric:unreviewed',):
        return None
    table = compiler.compile(initial)
    from .decision_request import DecisionAdmissionError
    if table.status == 'rejected' and table.missing_capabilities:
        raise DecisionAdmissionError('unsupported_scientific_request')
    if (table.status != 'ready' or table.required_tools != ('property_calculator',)
            or not table.smiles or len(table.smiles.splitlines()) < 2):
        return None
    for control in controls:
        if (_unreviewed_metric_capabilities(control) or _unsupported_capabilities(control)
                or re.search(r'[a-z][A-Z]|[A-Z]{2,}|[A-Za-z]\d|[<>=≤≥]', control)):
            raise DecisionAdmissionError('unsupported_scientific_request')
        if named_analysis_tools(control):
            return None
    step = compiler.compile(followup)
    if step.status == 'rejected' and step.missing_capabilities:
        raise DecisionAdmissionError('unsupported_scientific_request')
    if step.status != 'clarification' or step.missing_fields != ('smiles',) or step.missing_capabilities:
        return None
    return clauses, table


async def propose_candidate_workflow(model, mode, clauses, *, timeout_seconds, max_tokens, input_budget):
    roles = ['table', *(['await_user'] * (len(clauses) - 2)), 'check']
    request = dict(candidate_workflow_clauses=dict(enumerate(clauses, 1)))
    response = await ModelProviderAdapter(model, mode).request(
        [{'role': 'user', 'content': json.dumps(request, ensure_ascii=False)}], timeout_seconds,
        system_message={'role': 'system', 'content':
            'Read every original clause. Decide whether the user requests a descriptor table, then explicitly '
            'wants to pick a single row themselves on a later turn, then requests a rules check ONLY on that '
            'chosen row. Return a MedChat version 1 tool decision with tool_name "review_candidate_workflow" '
            'and a short purpose. Only if this interpretation fits EVERY numbered clause, return arguments '
            + json.dumps({'choice_by': 'user', 'roles': roles}) + '. '
            'The roles array contains one string per original clause in order, with no numbers or objects. '
            'Use "table" for the measurement. Use "await_user" for the pause between delivering the table '
            'and receiving a choice, including an instruction to stop there. Use "check" for the deferred '
            'rule check, and "other" for any separate scientific work '
            'or qualification that these roles cannot cover. Never omit a clause. For a hypothetical or '
            'automatic choice, or if the dependency is unclear, return {}. '
            'Do not select or execute anything.'}, temperature=0, max_tokens=max_tokens, input_budget=input_budget)
    if not response.success:
        from .decision_request import DecisionAdmissionError
        raise DecisionAdmissionError(model_failure_reason(response.error))
    proposal = review_arguments(response, 'review_candidate_workflow', max_bytes=512, max_depth=3)
    return proposal == {'choice_by': 'user', 'roles': roles}
