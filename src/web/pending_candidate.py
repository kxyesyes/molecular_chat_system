"""Interpret a reply against the table owned by the socket's pending question."""
from dataclasses import dataclass
import json
import re

from src.agent.contracts.decision import DecisionProtocolError, FinishDecision, decode_protocol_json
from src.agent.contracts.displayed_row import displayed_row_position
from src.agent.pi_runtime.provider import ModelProviderAdapter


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
    return displayed_row_position(value, count=len(rows))


def short_reply(text, rows):
    value = text.strip().removeprefix('我选').strip()
    if value.rstrip('。.!！').casefold() in ('取消', '取消选择', '取消这次选择', 'cancel'):
        return CandidateReply('cancel')
    position = candidate_position(value, rows)
    return CandidateReply('select', position) if position is not None else None


def relative_candidate(selector, count):
    if selector in ('first', 'last'):
        return CandidateReply('select', 1 if selector == 'first' else count)
    center = (count + 1) // 2
    if count % 2:
        return CandidateReply('select', center)
    return CandidateReply('clarify', notice=f'中间有两项：第 {center} 项和第 {center + 1} 项。请指定其中一项。')


def bind_reply(proposal, text, rows):
    if type(proposal) is not dict or proposal.get('request_ref') != text:
        return CandidateReply('clarify')
    action = proposal.get('action')
    if set(proposal) == {'action', 'request_ref'} and action in ('cancel', 'inspect', 'replace', 'other', 'clarify'):
        return CandidateReply(action)
    if action != 'select' or set(proposal) != {'action', 'request_ref', 'selector'}:
        return CandidateReply('clarify')
    selector = proposal['selector']
    if selector in ('first', 'middle', 'last'):
        return relative_candidate(selector, len(rows))
    if isinstance(selector, dict) and set(selector) == {'quote'} and type(selector['quote']) is str:
        quote = selector['quote']
        if quote and quote in text:
            if quote in rows:
                from .default_tool_selection import selection_subjects
                explicit = selection_subjects(text)
                if not any(value == quote for slot, value in explicit.items() if slot.startswith('smiles:')):
                    return CandidateReply('clarify')
            else:
                digits = 'a-zA-Z0-9零〇一二两三四五六七八九十百'
                if not re.search(f'(?<![{digits}])' + re.escape(quote) + f'(?![{digits}])', text):
                    return CandidateReply('clarify')
            position = candidate_position(quote, rows)
            if position is not None:
                return CandidateReply('select', position)
    return CandidateReply('clarify')


async def propose_reply(model, mode, text, rows, *, timeout_seconds, max_tokens, input_budget):
    request = dict(pending_candidate_reply=text)
    response = await ModelProviderAdapter(model, mode).request(
        [{'role': 'user', 'content': json.dumps(request, ensure_ascii=False)}], timeout_seconds,
        system_message={'role': 'system', 'content':
            'Interpret the entire latest reply to an open choice of rows. The server owns their identities, order '
            'and number. Describe the requested position without resolving it. A question about what a row means '
            'or which row matches a condition is inspect, '
            'not permission to execute the pending goal. Choose select only when the user chooses one row to use now. '
            'Use selector "first", "middle" or "last" for such a relative position regardless of row count. For a literal ordinal or '
            'SMILES use {"quote":"the exact identifying expression from the reply"}; never infer an ordinal to quote. '
            'Use clarify if the selection is ambiguous or unsupported, cancel for abandoning this choice, replace '
            'for an explicitly requested new table, other for unrelated independent work or casual conversation. '
            'Use inspect for hypothetical/deferred changes about the displayed table. Return a version 1 finish/chat '
            'decision with empty evidence_ids and JSON in text: {"action":"select|inspect|replace|clarify|cancel|other",'
            '"request_ref":"the whole latest reply verbatim"}. Add selector only for select.'},
        temperature=0, max_tokens=max_tokens, input_budget=input_budget)
    decision = response.decision
    if response.success and isinstance(decision, FinishDecision) and decision.response_kind == 'chat' and not decision.evidence_ids:
        try:
            return bind_reply(decode_protocol_json(decision.text, max_bytes=16384, max_depth=3), text, rows)
        except (ValueError, DecisionProtocolError):
            pass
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
        if (named_analysis_tools(control)
                or not re.search(r'我|您|用户|人工|手动|回复|确认|选择|挑|\b(?:I|me|my|we|our|user|human|reply|choice|choose|pick|wait)\b',
                                 control, re.I)):
            return None
    step = compiler.compile(followup)
    if step.status == 'rejected' and step.missing_capabilities:
        raise DecisionAdmissionError('unsupported_scientific_request')
    if step.status != 'clarification' or step.missing_fields != ('smiles',) or step.missing_capabilities:
        return None
    return clauses, table


async def propose_candidate_workflow(model, mode, clauses, *, timeout_seconds, max_tokens, input_budget):
    request = dict(candidate_workflow_clauses=dict(enumerate(clauses, 1)))
    response = await ModelProviderAdapter(model, mode).request(
        [{'role': 'user', 'content': json.dumps(request, ensure_ascii=False)}], timeout_seconds,
        system_message={'role': 'system', 'content':
            'Read every original clause. Decide whether the user requests a descriptor table, then explicitly '
            'wants to pick a single row themselves on a later turn, then requests a rules check ONLY on that '
            'chosen row. All clauses and qualifications must be covered. For exactly that dependency, return '
            'a version 1 finish/chat decision with empty evidence_ids and JSON in text: '
            '{"table":<descriptor clause number>,"choice_by":"user","check":<rules clause number>}. '
            'For other meanings, negation, hypothetical choice, '
            'other scientific requirements, choosing by rank or automatically selecting a row, return {}. '
            'Do not select or execute anything.'}, temperature=0, max_tokens=max_tokens, input_budget=input_budget)
    decision = response.decision
    if response.success and isinstance(decision, FinishDecision) and decision.response_kind == 'chat' and not decision.evidence_ids:
        try:
            proposal = decode_protocol_json(decision.text, max_bytes=256, max_depth=2)
            return (type(proposal) is dict and type(proposal.get('table')) is int
                    and proposal == {'table': 1, 'choice_by': 'user', 'check': len(clauses)})
        except (ValueError, DecisionProtocolError):
            pass
    return False
