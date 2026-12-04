"""Offer Pi existing generation and descriptor operations with their original input clauses."""
from src.agent.contracts.generation_request import has_generation_intent
from src.agent.planning.request_parsing import request_clauses
from src.agent.scientific_session.web_requirements import external_operation_requested
from src.system.redaction import contains_secret_material
from .goal_condition import threshold_request
from .result_readback import _read_decision
from .scientific_obligations import ScientificObligationCompiler


def independent_inputs(query):
    clauses = request_clauses(query)
    if (len(clauses) != 2 or contains_secret_material(query) or not has_generation_intent(query)
            or threshold_request(query) or external_operation_requested(query)):
        return None
    roles = []
    for clause in clauses:
        if has_generation_intent(clause):
            roles.append('independent_design')
        else:
            # The clause splitter retains its delimiter for Pi. A descriptor
            # compiler given a trailing English comma or period reads it as SMILES.
            descriptor_text = clause.strip()
            if descriptor_text.endswith((',', '.')):
                descriptor_text = descriptor_text[:-1]
            plan = ScientificObligationCompiler().compile(descriptor_text)
            if (plan.status != 'ready' or plan.required_tools != ('property_calculator',)
                    or not plan.canonical_smiles or '\n' in plan.canonical_smiles):
                return None
            roles.append('user_molecule')
    return roles if len(set(roles)) == 2 else None


async def review_inputs(model, mode, query, roles, **limits):
    prompt = ('Review input ownership and execution order. The proposed steps run in the order of the original '
              'clauses. user_molecule measures only the explicitly written structure; independent_design creates '
              'new candidates using only its own clause, without using the other molecule or its calculated values. '
              'Return a finish decision with response_kind chat, empty evidence_ids, and text containing only JSON. '
              'Use {"inputs":[the two offered roles in order]} only if this preserves the complete request. '
              'If a clause relies on an earlier result, an implied seed, a condition, previous conversation, '
              'confirmation or missing information, return {}. Never supply structures or tool arguments.')
    proposal = await _read_decision(model, mode, prompt,
        {'clauses': request_clauses(query), 'offered_inputs': roles}, **limits)
    return proposal == {'inputs': roles}
