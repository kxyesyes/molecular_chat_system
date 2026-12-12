"""Bind a requested descriptor extremum before reading or displaying any winner."""
import asyncio
import json
import re

from src.agent.contracts.decision import DecisionProtocolError, FinishDecision, ToolDecision, decode_protocol_json
from src.agent.pi_runtime.provider import ModelProviderAdapter
from src.agent.planning.request_parsing import positive_intent_text
from src.system.redaction import contains_secret_material
from .scientific_obligations import DESCRIPTOR_COMPARATIVE, ScientificObligationCompiler, requested_descriptor_metrics


_FIELD = {'mw': 'molecular_weight'}


def extremum_basis(text, field, order):
    """True/False for explicit compatible/conflicting operands, None for a semantic review."""
    clause = positive_intent_text(text).strip(' \t\r\n，,。.!！?？；;')
    matches = list(DESCRIPTOR_COMPARATIVE.finditer(clause))
    metrics = {_FIELD.get(m, m) for m in requested_descriptor_metrics(clause)}
    if len(metrics) == 1 and field not in metrics:
        return False
    if not matches:
        if ScientificObligationCompiler.is_bare_generic_molecule_request(clause):
            return False
        return None
    if len(matches) != 1:
        return None
    word = (matches[0][1] or matches[0][2]).lower()
    if word in ('轻','重') or word.startswith(('light','heav')):
        metrics.add('molecular_weight')
    if word in ('亲油','亲脂','疏水'):
        metrics.add('logp')
    direction = 'min' if word in ('轻','小','低','lighter','lightest','lower','lowest') else 'max'
    if order != direction or metrics and field not in metrics:
        return False
    # Conditional or negated comparisons may describe an example without requesting the winner.
    if clause != text.strip(' \t\r\n，,。.!！?？；;') or re.search(r'如果|假设|除非|若|未必|并非|不一定|\b(?:if|unless|suppose|not)\b', clause, re.I):
        return None
    return True if len(metrics) == 1 else None


async def verify_extrema(model, mode, question, requests, *, reserve, timeout_seconds, max_tokens, input_budget, previous_goal=None):
    checks = [extremum_basis(r['request_ref'], r['field'], r['order']) for r in requests]
    if False in checks:
        return False
    if all(checks):
        return True
    clauses = list(dict.fromkeys(r['request_ref'] for r in requests))
    reviews = await read_extrema(model, mode, question, clauses, reserve=reserve, timeout_seconds=timeout_seconds,
                                 max_tokens=max_tokens, input_budget=input_budget, previous_goal=previous_goal)
    if reviews is None:
        return False
    expected = [{'clause': clauses.index(r['request_ref']), 'field': r['field'], 'order': r['order']} for r in requests]
    return len(reviews) == len(expected) and all(r in reviews for r in expected)


async def read_extrema(model, mode, question, clauses, *, reserve, timeout_seconds, max_tokens, input_budget, previous_goal=None):
    if (timeout_seconds <= 0 or contains_secret_material(question) or previous_goal and contains_secret_material(previous_goal)
            or reserve is not None and not reserve()):
        return None
    from .displayed_science import FIELDS
    prompt = ('Independently interpret the original question. Choose action "tool", tool_name '
              '"review_descriptor_display", with a short purpose and arguments containing only "extrema", an array. '
              'Each requested comparison identifying a winner contributes one object with exactly three keys: '
              '"clause" (zero-based index in clauses), "field" (one of ' + ', '.join(FIELDS) + '), and '
              '"order" ("max" for the greatest value or "min" for the least). This is an intent review; '
              'never return a molecule, row, measurement, or scientific answer. An if-clause can state the '
              'criterion for selecting a row: include it when the question asks which candidate meets that '
              'criterion, including selection for a subsequent check. A hypothetical statement about a candidate does not itself ask for a winner. '
              'For calculated logP, more hydrophobic means higher logP and less hydrophobic means lower logP. '
              'Only count requests for the identity of an extreme. Endpoints mentioned as operands of a numeric '
              'spread do not request their identities. If the user requests a winner and separately asks for '
              'the spread, return just the winner direction. For a list, difference, illustration, or an '
              'excluded or ambiguous ranking return an empty array.')
    payload = {'question': question, 'clauses': clauses}
    if previous_goal is not None:
        payload['previous_goal'] = previous_goal
        prompt += (' The question revises the previous goal. Infer an implicit measure from that context. '
                   'Selecting a row for a subsequent check also requests an extreme. Determine the direction '
                   'from the current instruction even when it differs from the previous one.')
    content = json.dumps(payload, ensure_ascii=False)
    try:
        response = await asyncio.wait_for(ModelProviderAdapter(model, mode).request(
            [{'role': 'user', 'content': content}], timeout_seconds,
            system_message={'role': 'system', 'content': prompt}, temperature=0,
            max_tokens=min(max_tokens, 350), input_budget=input_budget), timeout_seconds)
    except (asyncio.TimeoutError, DecisionProtocolError):
        return None
    if not response.success:
        return None
    decision = response.decision
    if isinstance(decision, FinishDecision) and decision.response_kind == 'chat' and not decision.evidence_ids:
        try:
            data = decode_protocol_json(decision.text, max_bytes=2048, max_depth=4)
        except DecisionProtocolError:
            return None
    elif isinstance(decision, ToolDecision) and decision.tool_name == 'review_descriptor_display':
        data = decision.arguments
    else:
        return None
    if not isinstance(data, dict) or set(data) != {'extrema'} or not isinstance(data['extrema'], list):
        return None
    reviews = data['extrema']
    if any(not isinstance(r, dict) or type(r.get('clause')) is not int for r in reviews):
        return None
    return reviews
