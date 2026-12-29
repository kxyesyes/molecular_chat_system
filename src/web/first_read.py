"""A single optional handoff from the first Pi read, scoped to one live model lease."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


# This is static protocol text. User input stays in a user message.
REVIEW_GUIDE = (
    ' First consider the whole current message, including any quoted inputs and prohibitions. '
    'If the user needs a separate authorization decision (including a fresh ligand check, '
    'a new action on specific rows of a displayed table, a docking form, missing inputs for one, '
    'or a pause on new work), request a scope review '
    'instead of classifying it as the narrower task below. This grants no action or permission. '
    'Do not request this merely for translation, discussion, or reading a previous result. ')
INTENT_GUIDE = REVIEW_GUIDE + (
    'For that handoff use kind="request_scope_review", history_relation="none", unresolved=false. ')
READ_GUIDE = REVIEW_GUIDE + (
    'For that handoff use finish/chat with empty evidence_ids and just '
    '{"route":"request_scope_review"} in text. Otherwise follow the instructions below. ')


@dataclass(eq=False, repr=False)
class FirstRead:
    envelope: object
    controller: object
    previous: object
    structure: object
    consumed: bool = False
    start_requests: int = 0

    @property
    def sources(self):
        return dict(cards=bool(self.envelope.reference), selection=bool(self.envelope.selection),
                    previous_receptor=bool(self.structure))


class ScopeReviewRequested(Exception):
    """Unwind the current reader before starting a separate authorization transaction."""

    def __init__(self, offer, proposal=None, *, row_position=None, suggested_tools=()):
        super().__init__()
        self.offer = offer
        self.proposal = proposal
        self.row_position = row_position
        self.suggested_tools = frozenset(suggested_tools)


@dataclass(eq=False, repr=False)
class _Reader:
    turn: object
    model: object


_active = ContextVar('home_first_read', default=None)


@contextmanager
def offer_review(turn, model):
    """A provider callback can only consume this offer on its original turn."""
    reader = _Reader(turn, model)
    token = _active.set(reader)
    try:
        yield
    finally:
        # A child task can still hold a copy of the context after its parent
        # leaves the gate. Revoke the shared reader before restoring the caller.
        reader.turn = reader.model = None
        _active.reset(token)


def first_read(model):
    current = _active.get()
    if current is None or current.model is not model or current.turn is None:
        return None
    turn = current.turn
    offer = getattr(turn, 'scope_offer', None)
    if (offer is None or offer.consumed or turn.dispatching
            or not 0 <= turn.selection_model_requests - offer.start_requests <= 1
            or turn.cancel_event.is_set()):
        return None
    offer.consumed = True
    return offer


def reviewable_request(model, prompt, payload):
    """Supply the complete original message even when this reader uses numbered clauses."""
    offer = first_read(model)
    if not offer:
        return None, prompt, payload
    original = offer.envelope.query
    if original not in payload.values():
        payload = dict(payload, original_message=original)
    return offer, READ_GUIDE + prompt, payload


def check_review_request(offer, decision, data, *, allowed_suggestions=()):
    """Only an explicit protocol response can yield the current model lease."""
    from src.agent.contracts.decision import FinishDecision
    from .decision_request import DecisionAdmissionError

    if not isinstance(data, dict):
        return
    if data.get('route') == 'request_scope_review':
        tools = ()
    elif offer and allowed_suggestions and data.keys() == {'new_tools'}:
        # A bare suggestion from the restrictions reader names possible work.
        # It has no inputs, holds or authorization of its own.
        tools = data['new_tools']
        if (not isinstance(tools, list) or not tools
                or any(not isinstance(t, str) or t not in allowed_suggestions for t in tools)
                or len(set(tools)) != len(tools)):
            raise DecisionAdmissionError('request_clarification_required')
    else:
        return
    if (not offer or not isinstance(decision, FinishDecision) or decision.response_kind != 'chat'
            or decision.evidence_ids or len(data) != 1):
        raise DecisionAdmissionError('request_clarification_required')
    raise ScopeReviewRequested(offer, suggested_tools=tools)
