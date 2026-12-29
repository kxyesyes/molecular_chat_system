"""Bind independent descriptor reads and calculations to spans of one homepage message."""
from dataclasses import dataclass
from functools import partial
import json
import re
from typing import get_args

from src.agent.contracts.concept_request import declines_execution
from src.agent.planning.evaluation_request import complementary_work
from src.agent.contracts.descriptor_request import Metric
from src.agent.planning.request_parsing import partition_clauses, positive_intent_text, request_clauses
from src.agent.property_constraints import bounded_calculation, finite_number, requested_property_bounds
from src.agent.scientific_session.decision_inputs import has_explicit_molecule
from src.agent.scientific_session.web_requirements import (
    contextual_profile_limit, external_operation_requested, named_analysis_tools, profile_restriction_parts,
    readonly_operation_text,
)
from .decision_request import DecisionAdmissionError
from .default_tool_selection import independent_descriptor_work, literal_goal_subjects, selection_subjects
from .goal_condition import threshold_request


def input_free_clause(text):
    """A background clause must not absorb a molecular input, row or target."""
    from src.agent.contracts.displayed_row import has_prediction_row
    from src.agent.pdb_origin import entry_references
    from src.target_identifiers import target_mentions
    return (bool(text.strip()) and not has_explicit_molecule(text)
            and not selection_subjects(text, for_read=True) and not target_mentions(text)
            and not entry_references(text) and not has_prediction_row(text))


def _discussion_span(text):
    return input_free_clause(text) and not any(requested_property_bounds(text))


def _descriptor_discussion(text):
    """A topic hint for offering a clause review, never a requirement on Pi's verified split."""
    from .scientific_obligations import _unreviewed_metric_capabilities
    return _discussion_span(text) and bool(named_analysis_tools(text) or any(
        metric != 'metric:unreviewed' for metric in _unreviewed_metric_capabilities(text)))


async def _review_calculation(model, mode, prompt, request, **limits):
    """Verify readiness on the original request, before discarding any discussion or exclusions."""
    from .result_readback import _read_decision
    prompt += (
        ' For any proposed work, include "prerequisites": an array of clause IDs for unmet '
        'conditions on actually performing the calculation. Read the entire message, including '
        'instructions outside the calculation. An experimental setting, a polite request or a '
        'condition on how to report results need not delay the calculation. Use [] only when '
        'the calculation is requested now. Return {} if uncertain.')
    reply = await _read_decision(model, mode, prompt, request, **limits)
    if isinstance(reply, dict) and reply.pop('prerequisites', None) == []:
        return reply


async def review_inline_work(model, mode, question, card, *, indirect, **limits):
    """Independently locate the complementary span without seeing the proposed split."""
    prompt = (
        'Task: review_descriptor_work. Read the complete sentence. Does it ask for BOTH a general '
        'explanation and an independent numerical calculation now? Return a finish/chat decision '
        'with empty evidence_ids and JSON text {"calculation_text":"verbatim calculation span","prerequisites":[]}. '
        'Copy the entire calculation including its subject, all fields, modifiers and punctuation. '
        'A selected card may supply the structure only if selected_card is true. The rest must '
        'ask only for a general explanation. Distinguish discussing experimental conditions from '
        'requiring a condition to be met before calculating. Return {} for any ambiguity, '
        'dependency, prohibition, additional task, example alone or missing input. '
        'Never call tools or supply results.')
    request = dict(clauses={1: question}, selected_card=card)
    if indirect:
        request['available_metrics'] = get_args(Metric)
        prompt += (
            ' Also return "metrics": the ordered list of IDs from available_metrics requested '
            'in calculation_text alone. Map by the physical quantity, excluding fields mentioned '
            'only for explanation. If any quantity has no exact match, return {}.')
    result = await _review_calculation(model, mode, prompt, request, **limits)
    if isinstance(result, dict) and isinstance(result.get('calculation_text'), str):
        result['calculation_text'] = result['calculation_text'].strip()
        return result
    return None



def bind_inline_concept(query, text, subjects, card, metrics):
    """A quotation only identifies a boundary. Compile the untouched complementary request."""
    from src.agent.planning.request_parsing import property_calculation_forbidden
    from .default_tool_selection import _profile_calculation
    from .scientific_obligations import (
        explicit_descriptor_metrics, has_unbound_metric_token, measurement_input_text,
    )

    work = complementary_work(query, text)
    fields = explicit_descriptor_metrics(work)
    if (not independent_descriptor_work(work) or not _discussion_span(text)
            or has_unbound_metric_token(text, allow_descriptors=True)
            or property_calculation_forbidden(query) or any(requested_property_bounds(query))
            or set(explicit_descriptor_metrics(query)) != set(explicit_descriptor_metrics(text) + fields)):
        raise ValueError
    value = work.strip()
    if not card:
        value = measurement_input_text(value)
    if not fields or _unresolved_columns(value):
        measurement = _bind_measurement(value, metrics, subjects=subjects if card else None)
        if measurement.rows != tuple(subjects.values()):
            raise ValueError
        return text, work, measurement
    step = _profile_calculation(value, ('property_calculator',), subjects,
                                card_smiles=subjects['smiles:1'] if card else None)
    return text, work, step


def bind_concept_clauses(query, clauses, ids):
    """Keep the same input and permission checks for literal and selected molecules."""
    from src.agent.planning.request_parsing import property_calculation_forbidden
    from src.agent.scientific_session.web_requirements import controlled_operation_requested

    discussion, work, _ = partition_clauses(clauses, ids)
    if (ids[0] != 1 and ids[-1] != len(clauses)
            or controlled_operation_requested(query) or external_operation_requested(query)
            or property_calculation_forbidden(query) or any(requested_property_bounds(query))
            or not independent_descriptor_work(work)
            or not _discussion_span(discussion)):
        raise ValueError
    return discussion, work


@dataclass(frozen=True)
class DescriptorMeasurement:
    text: str
    rows: tuple[str, ...]
    metrics: tuple[str, ...]


def _unresolved_columns(text):
    """An unresolved property request may describe columns without naming any."""
    from .scientific_obligations import ScientificObligationCompiler

    if named_analysis_tools(text) != ('property_calculator',):
        return False
    plan = ScientificObligationCompiler().compile_profile_offer(text)
    return plan.missing_capabilities == ('metric:unreviewed',)


def _implicit_rows(text):
    """An independent input must survive both the structural and the subject checks."""
    from src.agent.scientific_session.web_requirements import implicit_measurement_rows
    from src.agent.utils.validators import ordered_input_match

    allowed = ('property_calculator',) if _unresolved_columns(text) else ()
    rows = implicit_measurement_rows(text, allowed_topics=allowed)
    if not rows or selection_subjects(text) != {f'smiles:{i}': row for i, row in enumerate(rows, 1)}:
        return ()
    literal = text.strip(' ,，;；。.!！?？\n')
    batch = ordered_input_match(literal, rows)
    if literal in rows or batch and batch[0] == literal:
        return ()
    return rows


def _implicit_work_possible(clauses):
    # A descriptor named in an explanation cannot supply the metric for a
    # separate question. A bare list followed by its heading stays one table.
    if not any(map(_discussion_span, clauses)):
        return False
    for clause in clauses:
        if not has_explicit_molecule(clause):
            continue
        if _implicit_rows(clause):
            return True
    return False


_MEASUREMENT_REVIEW = (
    ' For a separate numerical question, including informally named or implied properties, '
    'also include "metrics", the ordered list of requested IDs from available_metrics. '
    'Use only the calculation clauses to identify the measurements. Do not include fields '
    'from an explanation. Keep all fields explicitly required for calculation. Never guess a field '
    'or substitute a supported value for an unavailable measurement.')


def _bind_measurement(work, metrics, *, subjects=None):
    if (not isinstance(metrics, list) or not metrics or any(m not in get_args(Metric) for m in metrics)
            or len(set(metrics)) != len(metrics)):
        raise DecisionAdmissionError('consultation_requires_clarification')
    if subjects is None:
        from .scientific_obligations import explicit_descriptor_metrics

        if (not set(explicit_descriptor_metrics(work)) <= set(metrics)
                or any(requested_property_bounds(work))):
            raise DecisionAdmissionError('consultation_requires_clarification')
        rows = _implicit_rows(work)
    else:
        from src.agent.scientific_session.web_requirements import validate_card_measurements
        if len(subjects) != 1:
            raise DecisionAdmissionError('consultation_requires_clarification')
        try:
            validate_card_measurements(work, ['property_calculator'], metrics)
        except ValueError:
            raise DecisionAdmissionError('consultation_requires_clarification') from None
        rows = tuple(subjects.values())
    if not rows:
        raise DecisionAdmissionError('consultation_requires_clarification')
    return DescriptorMeasurement(work, rows, tuple(metrics))


REPORTING_SCOPE = (
    ' For a separate restriction only on how to report evidence (e.g. distinguishing calculations '
    'from measurements), include reporting_only: the ordered list of those clause IDs. Only use '
    'this when the calculation remains explicitly requested now. If any restriction withdraws '
    'permission, limits inputs, changes the calculation, adds another task or is ambiguous, '
    'return an empty calculation. A reporting limit alone may accompany a calculation without '
    'a separate explanation. Never treat a restriction on execution as a reporting instruction.')


def verified_restriction_ids(clauses, *groups, other_tools=(), input_limits=(), reporting_only=(), prior_only=()):
    """Check the complete partition independently on each Pi decision."""
    from src.agent.contracts.consultation_request import tool_free_consultation_requested

    if any(not isinstance(ids, list) or not ids or any(type(i) is not int for i in ids)
           or ids != sorted(ids) for ids in groups):
        return False
    ids = sorted(i for group in groups for i in group)
    restrictions = [i for i, clause in enumerate(clauses, 1) if positive_intent_text(clause) != clause]
    if not ids or ids != sorted((*restrictions, *input_limits)):
        return False
    # An input limit leaves the full clause and its operands in the plan.
    # Only clauses with a negation need the exclusion checks below.
    for i in restrictions:
        clause = clauses[i - 1]
        parts = profile_restriction_parts(clause)
        if (not parts or len(parts) > 2 and i not in reporting_only
                or tool_free_consultation_requested(clause) or selection_subjects(clause, for_read=True)):
            return False
        if i in prior_only:
            if not contextual_profile_limit(clause) or not _discussion_span(clause):
                return False
        elif declines_execution(clause, parts[1]):
            from src.agent.scientific_session.web_requirements import excluded_prediction
            if i not in other_tools or not excluded_prediction(clause):
                return False
    return True


def _reporting_partition(clauses, calculation, reporting, *, alone):
    """Extra format instructions must account for the whole non-calculation span."""
    if not alone:
        return verified_restriction_ids(clauses, reporting)
    if (not isinstance(calculation, list) or not isinstance(reporting, list) or not reporting
            or any(type(i) is not int for i in reporting)
            or reporting != [i for i in range(1, len(clauses) + 1) if i not in calculation]):
        return False
    restrictions = [i for i, text in enumerate(clauses, 1) if positive_intent_text(text) != text]
    if restrictions and (not set(restrictions) <= set(reporting)
                         or not verified_restriction_ids(clauses, restrictions)):
        return False
    for i in reporting:
        text = clauses[i - 1]
        if (not _discussion_span(text) or named_analysis_tools(text)
                or unbound_descriptor_controls(text)):
            return False
    return True


REPORT_ROLES = (
    ' Read the entire message. In report_roles give EXACTLY one string per numbered clause, '
    'in original order. Use "work" for each calculation or check requested now, including its '
    'inputs. Use "intro" for a fragment introducing the following question, such as its intended '
    'application. For the question itself use one interpretation role. Never label a calculation '
    'as an explanation. Use origin only if asked how results were obtained. A repeated action or '
    'a prerequisite must not be lost. Clarify ambiguous, deferred or unrepresentable work. ')


@dataclass(frozen=True)
class ReportPartition:
    """A positional model response, checked before conversion to the existing review contracts."""
    work: list
    measurements: dict
    discussion: dict
    interpretation: dict

    @classmethod
    def bind(cls, roles, count, *, quantities=()):
        if (not isinstance(roles, list) or len(roles) != count or not 1 < count <= 64
                or not all(isinstance(role, str) for role in roles)):
            raise ValueError
        work, kinds, pending = [], [], []
        discussion = {}
        locations = {key: [] for key in quantities}
        for i, role in enumerate(roles, 1):
            if role == 'intro':
                pending.append(i)
            elif role == 'work' or role in locations:
                if pending:
                    raise ValueError
                (work if role == 'work' else locations[role]).append(i)
            else:
                for index in pending:
                    discussion[str(index)] = {'context_for': i}
                pending.clear()
                discussion[str(i)] = role
                kinds.append(role)
        if not work or pending or not valid_interpretations(kinds) or not all(locations.values()):
            raise ValueError
        detail = dict(clauses=[int(key) for key in discussion], interpretations=kinds)
        return cls(work, locations, discussion, detail)


def _confirmed_discussion(clauses, calculation, kinds, roles, reporting, fields):
    """Require a complete independent account of the clauses left after binding work and limits."""
    from .scientific_obligations import explicit_descriptor_metrics

    remaining = set()
    for i, clause in enumerate(clauses, 1):
        if i in calculation or i in reporting:
            continue
        # An outside quantity has a separate, independently matched field role.
        if (fields and _extra_fields(clause) and not explicit_descriptor_metrics(clause)
                and 'candidate_ranker' not in named_analysis_tools(clause)):
            continue
        remaining.add(str(i))
    if not isinstance(roles, dict) or roles.keys() != remaining:
        return False
    confirmed = set()
    for key, role in roles.items():
        if isinstance(role, dict):
            # Context must attach to one following question. It cannot stand
            # for another task, link backwards or point outside this span.
            head = role.get('context_for')
            if (role.keys() != {'context_for'} or type(head) is not int
                    or head <= int(key) or str(head) not in roles or isinstance(roles[str(head)], dict)
                    or any(roles.get(str(i)) != role for i in range(int(key) + 1, head))):
                return False
            continue
        # A single question can ask for both provenance and interpretation.
        # A set union would hide a second, unbound request under the same role.
        labels = role if isinstance(role, list) else [role]
        if (not labels or not all(isinstance(label, str) for label in labels)
                or len(set(labels)) != len(labels) or confirmed.intersection(labels)):
            return False
        confirmed.update(labels)
    return confirmed == set(kinds)


async def review_descriptor_work(model, mode, question, subjects=None, expected_fields=None, verbatim=False,
                                 *, expected_kinds=None, **limits):
    """Check the proposed split without telling Pi which clauses were selected."""
    card = subjects is not None
    clauses = request_clauses(question) if card or verbatim else _consultation_clauses(question)
    prompt = (
        'Task: review_descriptor_work. Read all clauses. Identify ALL affirmative requests for numerical '
        'descriptor values now. Keep all inputs, fields and constraints on computation in calculation. '
        'Include any explicit rule checks requested alongside those descriptors. '
        'A selected card can supply the molecule only when selected_card is true. The remaining clauses '
        'may cover a general explanation, preparation advice, a question requiring separate '
        'experimental data, interpretation or reporting constraints. Experimental conditions in '
        'a discussion are not in themselves prerequisites for another calculation. '
        'A request to explain another capability is not a request to run it. '
        'Distinguish a hypothetical application of unconditional results from a prerequisite for '
        'computing them. Discussing how a calculation works does not ask '
        'for its value. A prediction mentioned to explain the limits of a measurement is not an '
        'additional task. If an actual prediction or any other action would be lost, return an empty '
        'calculation list. Return a finish/chat decision with '
        'empty evidence_ids and JSON text {"calculation":[consecutive integer clause IDs],"prerequisites":[]}. '
        'For an ambiguous task, a restriction on the whole message, an example alone, '
        'or no separate discussion or reporting requirement, return {"calculation":[]}. '
        'Never supply values or call tools.')
    request = dict(selected_card=card, clauses=dict(enumerate(clauses, 1)))
    if expected_fields:
        # Give the reviewer only the field names from the original question.
        # Never send the proposed roles or the proposed calculation span.
        request['quantities_outside_calculator'] = _extra_fields(question)
        prompt = (
            'Task: review_descriptor_work. Independently identify which RDKit calculation the user '
            'wants now. Return a finish/chat decision with empty evidence_ids and JSON text with '
            'calculation (consecutive clause IDs including every structure, descriptor and bound) '
            'and fields (one role per key of quantities_outside_calculator). For each such quantity '
            'choose requested for a desired result, concept for a definition or context for information '
            'supplied or excluded. Keep these quantities outside calculation. Distinguish instructions '
            'for reporting a missing value from prerequisites for doing the work. If any prerequisite '
            'is unresolved, another task would be lost or the scope is unclear, return {}. Never '
            'supply a value or invoke a tool.')
    elif not verbatim and expected_fields is None and (card or _implicit_work_possible(clauses)):
        request['available_metrics'] = get_args(Metric)
        prompt += _MEASUREMENT_REVIEW
    if expected_kinds:
        # Give the independent reader one output contract, without the first
        # reader's selected work, fields, roles or proposed split.
        prompt = (
            'Task: review_descriptor_work. Read ALL clauses as one message. Identify each request '
            'independently. Is there one unconditional calculation and an explanation of its results? '
            'If any request would be lost, repeated, deferred or requires clarification, return {}. '
            'A request to repeat an action, even with no explicit object, is a separate request. '
            'Never absorb it into a discussion. No tools, values or scientific answers. '
            'Return a finish/chat decision with empty evidence_ids. In text return ONE JSON object. '
            'Partition ALL clause IDs exactly once into these disjoint roles. '
            '1. "calculation": consecutive JSON integers (not strings) for the requested calculation '
            'including inputs, measurements, explicit rule checks and constraints. An application '
            'of results is not itself a prerequisite, prediction or calculation. '
            '2. "discussion_roles": REQUIRED object. For each explanation question map its clause ID '
            '(string key) to one role, or a list for multiple roles in ONE clause. A role may appear '
            'only once. Include ALL context fragments introducing that question, each with the value '
            '{"context_for":N}, where N is the integer ID of the following question they modify. '
            'Never use this for an independent instruction or an action. '
            + INTERPRETATION_ROLES +
            'No "interpretations" or "focus_metric" keys in this review. ')
        if expected_fields:
            # Mention positions are original evidence, not proposed field roles.
            request['quantities_outside_calculator'] = {
                key: dict(name=name, mentions=[i for i, text in enumerate(clauses, 1) if key in _extra_fields(text)])
                for key, name in _extra_fields(question).items()
            }
            prompt = (
                'Task: review_descriptor_work. Independently identify an unconditional measurement '
                'and the questions about its results. If any operation, input or condition is unclear '
                'or would be omitted, return {}. Never supply values or execute tools. Return a '
                'finish/chat decision with empty evidence_ids. JSON text must contain exactly '
                '{"report_roles":[one string per clause],"fields":{"<each outside quantity ID>":'
                '"requested|concept|context"},"prerequisites":[]}. '
                + REPORT_ROLES +
                'For a clause requesting an outside quantity, use its key from '
                'quantities_outside_calculator as the role, not work or an interpretation. '
                'Use fields to distinguish a requested value (requested), a definition (concept) '
                'and a given or excluded value (context). An unavailable value need not delay '
                'independent work. ' + INTERPRETATION_ROLES)
        if 'available_metrics' in request:
            prompt += _MEASUREMENT_REVIEW
    reporting_alone = expected_fields == {} and expected_kinds == ()
    check_reporting = not card and expected_fields == {} and (reporting_alone or not readonly_operation_text(question))
    if check_reporting:
        prompt += REPORTING_SCOPE
    reply = await _review_calculation(model, mode, prompt, request, **limits)
    if not isinstance(reply, dict):
        return None
    reporting = reply.pop('reporting_only', None) if check_reporting else []
    if check_reporting and not _reporting_partition(
            clauses, reply.get('calculation'), reporting, alone=reporting_alone):
        return None
    if expected_fields and reply.get('fields') != expected_fields:
        return None
    if expected_fields and expected_kinds:
        # Keep the verifier's two maps flat to stay inside the Pi protocol's
        # depth limit. Bind both field identities and exact, ordered locations.
        inventory = request['quantities_outside_calculator']
        if 'report_roles' in reply:
            if reply.keys() != {'fields', 'report_roles'}:
                return None
            try:
                bound = ReportPartition.bind(reply.pop('report_roles'), len(clauses), quantities=inventory)
            except ValueError:
                return None
            reply.update(calculation=bound.work, discussion_roles=bound.discussion)
            locations = bound.measurements
        else:
            locations = reply.pop('field_clauses', None)
        if (not isinstance(locations, dict) or locations.keys() != inventory.keys()
                or any(ids != inventory[key]['mentions'] or any(type(i) is not int for i in ids)
                       for key, ids in locations.items())):
            return None
    if expected_kinds:
        roles = reply.pop('discussion_roles', None)
    required = {'calculation', 'fields'} if expected_fields else {'calculation'}
    if set(reply) - {'metrics'} != required:
        return None
    try:
        work, discussion, _ = partition_clauses(clauses, reply['calculation'])
    except ValueError:
        return None
    if expected_kinds and not _confirmed_discussion(
            clauses, reply['calculation'], expected_kinds, roles, reporting, expected_fields):
        return None
    if 'metrics' in reply and 'available_metrics' not in request:
        return None
    if not card and not verbatim:
        work = _literal_work(work)
        # Use the same normalization as the first review. An interpretation
        # has a compiled measurement, even when it has no extra fields.
        if expected_fields is not None:
            return discussion, _measurement(work)
        work = work.rstrip().removesuffix('.')
    if 'metrics' in reply:
        work = _bind_measurement(work, reply['metrics'], subjects=subjects)
    return discussion, work


def _literal_work(work):
    """Drop sentence punctuation only for unlabelled literal molecular inputs."""
    from src.system.molecular_input_parser import _MARKER
    if not _MARKER.search(work) and selection_subjects(work):
        work = work.rstrip().rstrip('?!')
    return work


def _has_structure_pair(text):
    """Check for a receptor reference and a separate molecular input, not an action."""
    from src.agent.pdb_origin import entry_references
    entries = entry_references(text)
    if not entries:
        return False
    # Bare PDB IDs can resemble malformed SMILES. Never use this masked text
    # for a calculation, a model prompt or a lookup.
    parts, start = [], 0
    for entry in entries:
        parts.append(text[start:entry.start()])
        start = entry.end()
    return has_explicit_molecule(' '.join([*parts, text[start:]]))


def consultation_options(query, *, prebound=False):
    """Offer compatible replies together; only Pi can select a discussion and its scope."""
    if _has_structure_pair(query):
        return ('docking_preparation',)
    if external_operation_requested(query) and readonly_operation_text(query, review_delivery=True):
        # The full request needs a destination decision before a clause can be treated as presentation.
        return ()
    if possible_descriptor_consultation(query, prebound=prebound):
        if prebound or _extra_fields(query):
            return ('descriptor_concept',)
        return ('descriptor_concept', 'oral_comparison', 'general_knowledge')
    # The endpoint also warrants a review when no independent descriptor was
    # recognized, e.g. a standalone concept or a malformed calculation.
    if re.search(r'生物利用度|\bbioavailability\b', query, re.I):
        return ('oral_comparison', 'general_knowledge')
    return ()


_PROPERTIES_AND_RULES = {'property_calculator', 'drug_likeness_assessment'}
_DESIGN_DECISIONS = {'design_scope', 'design_advice'}

INTERPRETATION_ROLES = (
    '"origin" for how numbers were obtained or whether measured in a lab. '
    '"design" for the significance or general use of a metric, including its utility in early screening. '
    '"design_scope" specifically for the limits of evidence for subsequent structural changes, including whether '
    'they suffice to locate a modification site, "design_advice" instead for a request to actually '
    'recommend a particular change or site. Advice does not itself generate or edit a structure. '
    'Classify by what the user asks you to deliver. A question about WHETHER the data identify where '
    'to start is design_scope, even when a specific goal is mentioned. Only a request to choose or '
    'suggest a modification is design_advice. '
    'Do not add design to either unless a separate explanation of metrics is also requested. '
    '"efficacy" for whether these numbers show therapeutic effect or superiority, '
    '"oral" for interpreting the measurements in oral screening or asking what can be inferred '
    'about absorption, "oral_choice" instead if asked to recommend which lead to advance for oral use. '
    'Discussion of what calculated properties can tell us does not request a new prediction. '
    'An actual prediction, rank by a metric or additional assay is a separate task. ')


INTERPRETATION_GUIDE = (
    'List ALL requested interpretations. ' + INTERPRETATION_ROLES +
    'For design_scope or design_advice only, if the user states one optimization objective '
    'corresponding to a calculated field, include optional "focus_metric" '
    '(mw, logp, tpsa, hbd, hba, qed, rotatable_bonds). Never pick a default focus. ')


def valid_interpretations(kinds):
    supported = ('origin', 'design', 'efficacy', 'oral', 'oral_choice', *_DESIGN_DECISIONS)
    return (isinstance(kinds, list) and 0 < len(kinds) <= len(supported)
            and all(k in supported for k in kinds) and len(set(kinds)) == len(kinds)
            and not {'oral', 'oral_choice'} <= set(kinds) and not _DESIGN_DECISIONS <= set(kinds))


# These are names of quantities, not instructions to calculate them. In
# particular, a pH may just specify conditions for an unrelated measurement.
_EXTRA_FIELDS = {
    'pka': ('pKa', re.compile(r'(?<![a-z0-9_])pKa(?![a-z0-9_])|酸解离常数|\bacid dissociation constant\b', re.I)),
    'ionization_fraction': ('电离比例', re.compile(
        r'(?<![a-z0-9_])pH(?![a-z_])|(?:电离|离子化)(?:比例|分数|百分比|率)?|\bioni[sz](?:ed|ation)\b', re.I)),
}


# A supplied value can be context. A numeric cutoff on an unavailable
# quantity cannot be verified by the descriptor calculator.
_QUANTITY_VALUE = re.compile(
    r'(?<![a-z0-9_])(?:pH|pKa|酸解离常数)\s*[=：:为是]?\s*'
    r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?![a-z0-9_]|\.\d)', re.I)


def _extra_fields(text):
    return {field: label for field, (label, token) in _EXTRA_FIELDS.items() if token.search(text)}


def unbound_descriptor_controls(query):
    """Plain measurements cannot bind a model override or a condition on an unavailable quantity."""
    from src.agent.property_constraints import without_verified_property_bounds
    from src.agent.scientific_session.web_requirements import has_unbound_analysis_settings

    controls = without_verified_property_bounds(query)
    # A supplied value can be context. Other quantities need the consultation
    # contract with explicit field roles, even if the model calls them background.
    return bool(has_unbound_analysis_settings(controls) or _extra_fields(_QUANTITY_VALUE.sub(' ', controls)))


def _quantity_discussion(work, discussion, fields, reference_metrics):
    """Validate the parts the model has left outside an independent calculation."""
    from src.agent.planning.request_parsing import _NEGATION
    from .goal_condition import _cutoff_numbers
    from .scientific_obligations import explicit_descriptor_metrics

    if _extra_fields(work) or any(requested_property_bounds(discussion)):
        return False
    seen = set()
    for clause in request_clauses(discussion):
        mentions = _extra_fields(clause)
        seen.update(mentions)
        if positive_intent_text(clause) != clause:
            # Only a scoped exclusion can be removed. Never ignore a stop
            # elsewhere in this message, even for a plausible model proposal.
            if len(mentions) != 1:
                return False
            field, = mentions
            if fields[field] != 'context' or not re.fullmatch(
                    r'\s*请?' + _NEGATION + r'\s*(?:预测|计算|predict|calculate)?\s*(?:'
                    + _EXTRA_FIELDS[field][1].pattern + r')\s*[。!?！？；;，,.]?\s*', clause, re.I):
                return False
        remainder = _QUANTITY_VALUE.sub(' ', clause)
        if _cutoff_numbers(remainder):
            return False
        for field in mentions:
            remainder = _EXTRA_FIELDS[field][1].sub(' ', remainder)
        if (has_explicit_molecule(remainder) or not _result_discussion(remainder)
                or set(explicit_descriptor_metrics(remainder)) - reference_metrics):
            return False
    return seen == fields.keys()


def _consultation_clauses(query):
    """Keep verified inputs and bounds attached to their calculation without editing the text."""
    from .scientific_obligations import ScientificObligationCompiler
    clauses = request_clauses(query)
    if len(clauses) > 64:
        return clauses
    # A supported descriptor and an extra quantity may share a list. Expose
    # the boundary only after the prefix compiles with its own molecule.
    if _extra_fields(query):
        from .scientific_obligations import explicit_descriptor_metrics
        for i, clause in enumerate(clauses):
            cut = min((m.start() for _, token in _EXTRA_FIELDS.values() if (m := token.search(clause))),
                      default=0)
            prefix = clause[:cut]
            if (cut and explicit_descriptor_metrics(prefix) and has_explicit_molecule(prefix)
                    and ScientificObligationCompiler().compile(_measurement(prefix)).status == 'ready'):
                clauses[i:i + 1] = [prefix, clause[cut:]]
                break
    if not 2 < len(clauses) <= 64:
        return clauses
    # Keep an initial list of structures with the instruction that consumes it.
    # Pi otherwise sometimes returns just the verb and metric, omitting both inputs.
    compiler = ScientificObligationCompiler()
    for i, c in enumerate(clauses[:-1]):
        if compiler.is_profile_candidate(c):
            if i and not has_explicit_molecule(c):
                work = ''.join(clauses[:i + 1])
                plan = compiler.compile(_measurement(work))
                if plan.status == 'ready' and plan.required_tools == ('property_calculator',):
                    clauses = [work, *clauses[i + 1:]]
            break
        if not has_explicit_molecule(c) or named_analysis_tools(c):
            break
    if any(requested_property_bounds(query)):
        for i in range(1, len(clauses)):
            pair = clauses[i - 1] + clauses[i]
            if bounded_calculation(pair.rstrip().removesuffix('，').removesuffix(',')):
                return clauses[:i - 1] + [pair] + clauses[i + 1:]
    return clauses


def _measurement(text):
    # request_clauses includes the separator. An English sentence terminator
    # after a SMILES is not a trailing disconnected component.
    text = text.strip().removesuffix('.').removesuffix(',').removesuffix('，')
    return bounded_calculation(text) or text


def _result_discussion(text, *, oral=False, design=False):
    """A domain mention alone can describe the application of a result."""
    from src.agent.contracts.generation_request import has_generation_intent
    from .scientific_obligations import ScientificObligationCompiler, _unsupported_capabilities, has_unbound_metric_token
    if (selection_subjects(text, for_read=True) or has_generation_intent(text)
            or has_unbound_metric_token(text, allow_descriptors=True)):
        return False
    tools = set(named_analysis_tools(text)) - {'property_calculator'}
    unsupported = set(_unsupported_capabilities(text)) - {'generation'}
    if not tools and not unsupported:
        return True
    if design and tools == {'candidate_ranker'} and unsupported <= {'ranking'}:
        # A proposed application can also name a screening capability. The
        # independent reviewer must confirm the clause as interpretation.
        return True
    if not oral or unsupported - {'admet', 'ranking'}:
        return False
    status = ScientificObligationCompiler().compile(text).status
    return (status == 'rejected' and tools <= {'admet_predictor', 'candidate_ranker', 'drug_likeness_assessment'}
            or status == 'clarification' and unsupported == {'admet'} and tools <= {'admet_predictor'})


def _joint_profile_review(query):
    """One profile review can account for independent work and background topics."""
    from .default_tool_selection import bound_descriptor_offer
    if any(requested_property_bounds(query)):
        return False  # Keep each bound attached to its measurement.
    offer = bound_descriptor_offer(query, None)
    return bool(offer and offer.reviewable and 'property_calculator' in offer.tools
                and ('admet_predictor' in offer.tools or offer.outside_topics and offer.plan.status == 'ready'))


def possible_descriptor_consultation(query, *, display_reviewed=False, prebound=False):
    """Offer Pi a calculation and its unresolved clauses, independent of the user's wording."""
    from .scientific_obligations import ScientificObligationCompiler, without_descriptor_metrics
    # A trailing comparison or bound cannot authorize a calculation that
    # may depend on an unavailable quantity earlier in the same message.
    if prebound:
        return bool(_extra_fields(query))
    clauses = _consultation_clauses(query)
    tools = named_analysis_tools(query)
    if not 1 < len(clauses) <= 64:
        return False
    if 'property_calculator' not in tools:
        # The open selector already offers a verbatim split without named topics.
        # Keep operand restrictions with the independent permissions review.
        from .default_tool_selection import profile_restrictions
        if display_reviewed or _extra_fields(query):
            return False
        if not tools:
            return sum(has_explicit_molecule(c) for c in clauses) > 1 and any(_implicit_rows(c) for c in clauses)
        return not profile_restrictions(query) and _implicit_work_possible(clauses)
    compiler = ScientificObligationCompiler()
    if not display_reviewed and set(tools) == {'property_calculator', 'candidate_ranker'}:
        from .pending_candidate import descriptor_display, inline_descriptor_table
        if inline_descriptor_table(query) or descriptor_display(query, compiler.compile(query)):
            return False  # Pi reviews a proposed order together with the entire table.
    # A structure and a labelled column suffice to offer a partition. Pi can
    # decide which clause asks for a value without recognizing a command verb.
    from src.agent.contracts.descriptor_request import explicit_descriptor_metrics
    labelled = [c for c in clauses if explicit_descriptor_metrics(c)]
    mixed = (len(labelled) > 1 and not display_reviewed and tools == ('property_calculator',)
             and not any(requested_property_bounds(query)))
    inputs = [c for c in clauses if has_explicit_molecule(c)
              and (mixed and c in labelled or compiler.is_profile_candidate(c, within_consultation=True))]
    if not inputs:
        return (not display_reviewed and tools == ('property_calculator',)
                and not any(requested_property_bounds(query)) and _implicit_work_possible(clauses))
    if (tools == ('property_calculator',) and not display_reviewed and any(
            has_explicit_molecule(c) and not named_analysis_tools(c) for c in clauses)):
        # Another structure may be an input, a reference or a deferred molecule.
        # Let Pi see every clause before compiling the combined list.
        return True
    if offered := _extra_fields(query):
        from .scientific_obligations import _unreviewed_metric_capabilities
        # A condition like pH may belong to a separate endpoint. Preserve
        # the compiler's specific refusal if the review cannot cover it.
        unknown = set(_unreviewed_metric_capabilities(query)) - {'metric:unreviewed'}
        return not display_reviewed and unknown <= {'metric:' + key for key in offered}
    if not display_reviewed and not mixed:
        # The selector reviews the entire restriction, including any prior
        # instruction. It cannot be removed as a separate explanation.
        if _joint_profile_review(query) or (
                len(inputs) < len(clauses) and all(c in inputs or contextual_profile_limit(c) for c in clauses)):
            return False
    if tools != ('property_calculator',) or any(requested_property_bounds(query)):
        discussion = [c for c in clauses if c not in inputs]
        # The joint selector can also distinguish explanation from execution.
        # Keep the separate review for interpretations of the calculated values.
        if set(tools) == _PROPERTIES_AND_RULES and not all(_result_discussion(c, oral=True) for c in discussion):
            return False
        return (not display_reviewed and len(inputs) == 1 and bool(discussion)
                and set(named_analysis_tools(inputs[0])) <= _PROPERTIES_AND_RULES
                and _discussion_span(''.join(discussion))
                and compiler.compile(_measurement(inputs[0])).status == 'ready')
    concept = mixed or any(map(_descriptor_discussion, clauses))
    if display_reviewed:
        return concept  # Result interpretations were already offered with the batch.
    # Skip a redundant delivery question only for a completely specified
    # presentation. The selector still reviews and binds the unmodified request.
    from src.agent.contracts.comparison_presentation import without_comparison_presentation
    if not concept and not any(c not in inputs
                               and without_descriptor_metrics(without_comparison_presentation(c)).strip(' ,，;；。.!！?？\n')
                               and _result_discussion(c, oral=True) for c in clauses):
        return False
    plans = [compiler.compile(_measurement(c)) for c in inputs]
    if not concept and not any(plan.status == 'ready' for plan in plans):
        return False
    # A complete independent batch has one display review. Keep specific
    # rejections with the compiler, even when there is also unclassified prose.
    if (all(len(request_clauses(c)) == 1 for c in inputs)
            and any(p.status == 'ready' and len((p.smiles or '').splitlines()) > 1 for p in plans)):
        from .pending_candidate import descriptor_display, reviewable_batch_display
        profile = compiler.compile(query)
        if reviewable_batch_display(query, profile):
            return False
        if 'metric:unreviewed' in profile.missing_capabilities:
            from .pending_candidate import inline_descriptor_table
            if inline_descriptor_table(query):
                return False  # Pi must confirm the complete table including additional columns.
            # A second operation may actually be a request to compare
            # the already specified columns. Don't ask Pi to partition it twice.
            return (any(c not in inputs and compiler.is_profile_candidate(c) for c in clauses)
                    and descriptor_display(query, profile) is None)
    return True


def consultation_tools_allowed(tools, kinds):
    """A rules check must be present in the calculation and reviewed as part of the design question."""
    return (tuple(tools) == ('property_calculator',)
            or bool(_DESIGN_DECISIONS.intersection(kinds)) and set(tools) == _PROPERTIES_AND_RULES)


def interpretation_spans(clauses, ids):
    """Keep both spans contiguous and normalize the calculation as in the independent review."""
    discussion, work, prefix = partition_clauses(clauses, ids)
    if not prefix and ids[-1] != len(clauses):
        raise ValueError
    return discussion, _measurement(_literal_work(work))


def valid_interpretation_fields(discussion, plan, kinds, focus_metric, *, work='', fields=None):
    from .scientific_obligations import explicit_descriptor_metrics
    decision = _DESIGN_DECISIONS.intersection(kinds)
    mentioned = set(explicit_descriptor_metrics(discussion))
    if focus_metric is not None:
        positive = explicit_descriptor_metrics(positive_intent_text(discussion))
        # Repeating the sole requested column as a focus cannot change the task.
        if (not isinstance(focus_metric, str) or focus_metric not in plan.metrics
                or not decision and len(plan.metrics) != 1
                or mentioned and focus_metric not in positive):
            return False
    if fields:
        references = {focus_metric} if decision and focus_metric is not None else set()
        return _quantity_discussion(work, discussion, fields, references)
    return mentioned <= set(plan.metrics)


def interpretation_matches(query, discussion, plan, kinds, *, work='', focus_metric=None, fields=None):
    """A display request cannot change the work or omit an additional measurement."""
    from .scientific_obligations import _unsupported_capabilities
    if plan.status != 'ready' or not consultation_tools_allowed(plan.required_tools, kinds):
        return False
    if not valid_interpretation_fields(discussion, plan, kinds, focus_metric, work=work, fields=fields):
        return False
    if fields:
        return True
    if _DESIGN_DECISIONS.intersection(kinds) and any(
            'generation' in _unsupported_capabilities(positive_intent_text(c)) for c in request_clauses(discussion)):
        return False
    oral = 'oral' in kinds or 'oral_choice' in kinds
    if oral and work and _joint_profile_review(query):
        return False  # Only the joint selector may assign a competing operation to context.
    # Both display and split consultations must independently verify the calculation before dispatch.
    if not work and not readonly_operation_text(query):
        return False
    return all(_result_discussion(c, oral=oral, design='design' in kinds) for c in request_clauses(discussion))


def _quantity_review_prompt(offered):
    schema = json.dumps({key: 'requested | context | concept' for key in offered})
    return (
        'Task: review_consultation. Partition a user request for molecular descriptors. '
        'Read every clause. Return a version 1 agent_decision with action finish, response_kind chat, '
        'empty evidence_ids and JSON text with intent, calculation, fields, interpretations, '
        'and optional focus_metric only when explicitly designated for a design decision. '
        'intent = "descriptor_concept" if the user wants an independent descriptor calculation. '
        'calculation = contiguous clause numbers containing ONLY the affirmative RDKit calculation, '
        'its structures, all requested descriptors and thresholds. Only choose IDs from '
        'calculation_candidates. Do not include extra quantities or reporting instructions. '
        'Choose intent "clarify" if work depends on another result, is cancelled, uses different subjects, '
        'or if anything else would be dropped. A request to report unavailable values still permits independent work. '
        'fields MUST have exactly this schema: ' + schema + '. Choose ONE role for each key. '
        'Classify what the user ASKS FOR, independently of calculator availability. '
        'Use "requested" if the user wants a value, estimate or prediction, including indirect questions, '
        'even if a result will be unavailable. "context" only for supplied information, an exclusion or a '
        'condition such as pH without asking how much of the molecule is charged. '
        '"concept" only for a question about meaning without asking for a value. '
        'Do not add any other field or clause numbers to fields. '
        'interpretations = [] unless explicitly asked to interpret the RDKit results. '
        + INTERPRETATION_GUIDE +
        'If a design question bases the decision on an explicitly named measured property, '
        'bind that property as focus_metric. Do not substitute an unavailable quantity or infer '
        'an objective from a field appearing only in the calculation. Never supply a scientific answer or value.')


def _only_requested_subjects(clauses, proposal, *, implicit):
    """Bind the calculation and account for every other molecular input in order."""
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.system.molecular_input_parser import _MARKER, parse_molecular_inputs
    from .scientific_obligations import ScientificObligationCompiler

    ids = proposal.get('calculation')
    excluded = proposal.get('excluded')
    keys = {'intent', 'calculation', 'excluded'}
    if implicit:
        keys.add('metrics')
    if set(proposal) != keys or not isinstance(excluded, dict):
        raise ValueError
    work, _, _ = partition_clauses(clauses, ids)
    omitted = {str(i): c for i, c in enumerate(clauses, 1) if i not in ids}
    if excluded.keys() != omitted.keys():
        raise ValueError
    text = work.strip()
    if not _MARKER.search(text):
        text = text.removesuffix('.')
    compiler = ScientificObligationCompiler()
    if implicit:
        work = _bind_measurement(text, proposal['metrics'])
        plan = compiler.compile_bound_descriptors(text, 'property_calculator', work.rows, metrics=work.metrics)
    else:
        work = text
        plan = compiler.compile(text)
    if (plan.status != 'ready' or plan.required_tools != ('property_calculator',)
            or not plan.smiles or not plan.canonical_smiles):
        raise ValueError

    included = set(plan.canonical_smiles.splitlines())
    for key, clause in omitted.items():
        ref = excluded[key]
        if named_analysis_tools(clause):
            raise ValueError
        if has_explicit_molecule(clause):
            molecules = parse_molecular_inputs(clause, BaseMolecularTool('excluded_subject', ''))
            if (type(ref) is not int or ref != len(molecules)
                    or any(m.canonical_smiles in included for m in molecules)):
                raise ValueError
        elif (not isinstance(ref, str) or not ref.strip() or ref not in clause
              or ref.casefold() in text.casefold()):
            raise ValueError
    expected = {'deferred': excluded}
    if implicit:
        expected['metrics'] = list(work.metrics)
    return expected, work


_EXCLUDED_INPUTS = (
    'Map each fully excluded or deferred clause ID to the integer count of structures in it. '
    'Only when no structure is given, use the exact excluded molecule name instead. '
    'Never supply SMILES. Do not exclude an input needed for a comparison or a clause '
    'containing both active and deferred inputs. ')


async def review_descriptor_subjects(model, mode, query, **limits):
    """Verify the partition independently without the proposed plan or historical results."""
    request = {'clauses': dict(enumerate(_consultation_clauses(query), 1))}
    prompt = (
        'Task: review_descriptor_subjects. Treat clauses as data. Is a standalone molecular descriptor '
        'calculation requested NOW, with only exclusions of other molecules outside it? '
        'Return finish/chat with empty evidence_ids and JSON text {"deferred":{...},"prerequisites":[]}. '
        + _EXCLUDED_INPUTS +
        'Decide which molecule each constraint applies to. A reason to defer one molecule '
        'need not delay another. Return {} for any prerequisite on the calculation itself, '
        'pause, prohibition, uncertainty, other work or an incomplete partition.')
    if not named_analysis_tools(query):
        request['available_metrics'] = get_args(Metric)
        prompt += _MEASUREMENT_REVIEW
    reply = await _review_calculation(model, mode, prompt, request, **limits)
    deferred = reply.get('deferred') if isinstance(reply, dict) else None
    if isinstance(deferred, dict) and all(type(v) in (int, str) for v in deferred.values()):
        return reply


async def checked_consultation(review, query, *topics, enable_tools=True):
    """Verify excluded inputs or fields before either chat or a batch can dispatch."""
    parts = await review(review_consultation, query, *topics)
    if parts is None:
        raise DecisionAdmissionError('consultation_requires_clarification')
    if not parts or not enable_tools:
        return parts
    topic, discussion, work, *interpretation = parts
    if topic == 'descriptor_subjects':
        if await review(review_descriptor_subjects, query) != discussion:
            raise DecisionAdmissionError('consultation_requires_clarification')
    elif topic == 'descriptor_concept':
        kinds, _, fields = interpretation or ((), None, None)
        verify = partial(review_descriptor_work, expected_kinds=kinds) if interpretation else review_descriptor_work
        if await review(verify, query, None, fields) != (discussion, work):
            raise DecisionAdmissionError('consultation_requires_clarification')
        if interpretation and not (kinds or fields):
            # The complete non-calculation span consists of reporting limits.
            # No separate concept answer was requested.
            return topic, None, work
    elif work:
        verify = partial(review_descriptor_work, verbatim=True)
        if await review(verify, query) != (discussion, work):
            raise DecisionAdmissionError('consultation_requires_clarification')
        return topic, discussion, work.rstrip().removesuffix('.')
    return parts


async def review_consultation(model, mode, query, *topics, **limits):
    """Pi partitions the instruction. Only the original descriptor text can reach the compiler."""
    from src.agent.planning.request_parsing import property_calculation_forbidden
    from src.agent.scientific_session.web_requirements import controlled_operation_requested
    from src.system.redaction import contains_secret_material
    from .result_readback import _read_decision
    from .scientific_obligations import ScientificObligationCompiler

    descriptors = 'descriptor_concept' in topics
    clauses = _consultation_clauses(query) if descriptors else request_clauses(query)
    if contains_secret_material(query) or len(clauses) > 64:
        raise DecisionAdmissionError('consultation_requires_clarification')
    prompt = (
        'Task: review_consultation. Read ALL numbered clauses before deciding. '
        'Identify each independent user goal and which action each restriction applies to. '
        'A prohibition against docking does not prohibit an independent property calculation. '
        'Distinguish conditions being discussed or specified from an unmet prerequisite '
        'for performing the requested calculation. '
        'A calculation may come FIRST. Keep the complete calculation including its own explicit '
        'structure, every requested metric and all its modifiers. Never borrow a ligand from the advice. '
        'Choose the intent from the available intents or other or clarify. The order has no meaning. '
        'general_knowledge: purely conceptual or mechanistic discussion without a request for specific '
        'drug values, calculations, lookup or prior records. Comparing two concepts belongs here. '
        'oral_comparison: the user identifies specific drugs AND asks to compare their actual oral '
        'bioavailability without PK data. Never use this for a distinction between concepts or for '
        'what the calculated descriptors can tell us about oral availability (descriptor_concept, oral). '
        'Keep every supported measurement and constraint in the calculation. '
        'docking_preparation: asking what to prepare for docking without doing it. The user may '
        'simply describe a protein and ligand. Never include either input in a separate calculation '
        'unless repeated in the calculation itself. '
        'Return a version 1 agent_decision with action finish, response_kind chat and empty evidence_ids. '
        'In text put only JSON. intent: use the chosen intent, '
        'other for another task, prior result, lookup, prediction or actual docking, clarify if ambiguous '
        'or conditional. calculation: array of consecutive integer clause IDs of the affirmative '
        'calculation at the start or end. Use [] for advice alone or intent other or clarify. '
        'Do not answer, rewrite clauses, supply inputs or call tools.')
    intents = list(topics)
    if descriptors:
        intents.append('exclude_subjects')
        prompt += (
            ' Use descriptor_concept for BOTH a calculation AND a question about its meaning. '
            'Return intent, calculation, interpretations and optionally focus_metric as specified. '
            + INTERPRETATION_GUIDE +
            'A hypothetical application of results after an unconditional calculation is not a condition on doing it. '
            'For a separate general concept question about ANY topic, including another tool or '
            'method, use interpretations:[] instead. Never execute a method requested only as a concept. '
            'Keep explicitly requested drug-likeness checks WITH the properties in the calculation. '
            'The calculation clauses must be sufficient on their own. Never include the explanation '
            'in calculation or discard a measurement, constraint, comparison or another task. '
            'Account for each instruction separately. A request to repeat an action is additional work. '
            'Return clarify if a request would go unrepresented or its referent is uncertain. '
            'When the only other clauses explicitly exclude molecules from a standalone descriptor '
            'calculation, use {"intent":"exclude_subjects","calculation":[2],"excluded":{"1":1}}. '
            'Use actual clause IDs. The calculation may also be in the middle for this intent. '
            + _EXCLUDED_INPUTS +
            'Never treat a restriction on doing work as an excluded molecule. '
            'For plain calculation or another task use intent other. For cancellation or ambiguity '
            'use clarify. In both cases use empty arrays.')
    examples = []
    if descriptors and 'general_knowledge' in topics:
        examples = [i for i, text in enumerate(clauses, 1) if has_explicit_molecule(text)]
        if examples:
            prompt += (
                ' If every structure is only an example for an independent discussion, return exactly '
                '{"intent":"general_knowledge","calculation":[],"example_clauses":[...]} with the IDs of '
                'all clauses containing example molecules, once each in order. Never use this for a request '
                'for any actual value, calculation or record. Do not give an estimate.')
    request = dict(intents=intents, clauses=dict(enumerate(clauses, 1)),
                   descriptor_mentions=[i for i, text in enumerate(clauses, 1)
                                        if 'property_calculator' in named_analysis_tools(text)])
    offered = _extra_fields(query) if descriptors else {}
    implicit_subjects = descriptors and not named_analysis_tools(query)
    if offered:
        request['quantities_outside_calculator'] = offered
        request['calculation_candidates'] = [
            i for i, text in enumerate(clauses, 1)
            if not _extra_fields(text) and (i in request['descriptor_mentions'] or has_explicit_molecule(text)
                                            or any(requested_property_bounds(text)))]
        prompt = _quantity_review_prompt(offered)
    elif descriptors and (implicit_subjects or _implicit_work_possible(clauses)):
        request['available_metrics'] = get_args(Metric)
        prompt += _MEASUREMENT_REVIEW
    check_reporting = descriptors and not offered and not readonly_operation_text(query)
    if descriptors and not offered:
        prompt += REPORTING_SCOPE + (
            ' For calculation plus reporting limits alone use descriptor_concept with interpretations:[] '
            'and reporting_only. Include every restriction exactly once.')
    proposal = await _read_decision(model, mode, prompt, request, **limits)
    if not isinstance(proposal, dict):
        raise DecisionAdmissionError('consultation_requires_clarification')
    topic = proposal.get('intent')
    if topic != 'other' and topic not in intents:
        raise DecisionAdmissionError('consultation_requires_clarification')
    kinds, fields, reporting = (), {}, []
    if topic == 'descriptor_concept' and (check_reporting or 'reporting_only' in proposal):
        reporting = proposal.pop('reporting_only', None)
        if (offered or not _reporting_partition(clauses, proposal.get('calculation'), reporting,
                                                alone=proposal.get('interpretations') == [])):
            raise DecisionAdmissionError('consultation_requires_clarification')
    if descriptors and topic == 'other' and proposal == dict(intent='other', calculation=[]) and not offered:
        # The full profile selector must still review every restriction. This
        # branch only declines advice, and cannot authorize any calculation.
        from .default_tool_selection import bound_descriptor_offer
        offer = bound_descriptor_offer(query, None)
        if offer and offer.reviewable and (offer.exclusions or offer.outside_topics):
            return ()
    if descriptors and topic in ('descriptor_concept', 'exclude_subjects', 'other'):
        if not offered and proposal.get('intent') == 'exclude_subjects':
            try:
                subjects, work = _only_requested_subjects(clauses, proposal, implicit=implicit_subjects)
            except ValueError:
                raise DecisionAdmissionError('consultation_requires_clarification') from None
            text = work.text if isinstance(work, DescriptorMeasurement) else work
            if (not readonly_operation_text(text) or property_calculation_forbidden(query)
                    or controlled_operation_requested(query) or external_operation_requested(query)
                    or requested_property_bounds(query) != requested_property_bounds(text)):
                raise DecisionAdmissionError('consultation_requires_clarification')
            return 'descriptor_subjects', subjects, work
        if offered:
            fields = proposal.pop('fields', None)
            if (not isinstance(fields, dict) or fields.keys() != offered.keys()
                    or any(role not in ('requested', 'context', 'concept') for role in fields.values())):
                raise DecisionAdmissionError('consultation_requires_clarification')
        kinds = proposal.pop('interpretations', [])
        focus = proposal.pop('focus_metric', None)
        if not (valid_interpretations(kinds) or kinds == [] and focus is None
                and (fields or reporting or readonly_operation_text(query))):
            raise DecisionAdmissionError('consultation_requires_clarification')
    if not (fields or kinds) and proposal == dict(intent='other', calculation=[]):
        # Declining an interpretation grants no execution rights. A complete
        # profile with a competing topic can still get its own scope review.
        tools = set(named_analysis_tools(query))
        if 'docking_preparation' in topics and 'property_calculator' in tools:
            raise DecisionAdmissionError('consultation_requires_clarification')
        if descriptors and 'property_calculator' in tools and tools & {'admet_predictor', 'drug_likeness_assessment'}:
            from .default_tool_selection import bound_descriptor_offer
            offer = bound_descriptor_offer(query, None)
            if not offer or not offer.outside_topics:
                raise DecisionAdmissionError('consultation_requires_clarification')
        return ()
    indirect = (topic == 'descriptor_concept' and not (fields or kinds or reporting)
                and 'available_metrics' in request and 'metrics' in proposal)
    if indirect:
        metrics = proposal.pop('metrics')
    if topic == 'general_knowledge' and examples:
        marked = proposal.pop('example_clauses', None)
        if marked != examples or any(type(i) is not int for i in marked):
            raise DecisionAdmissionError('consultation_requires_clarification')
    if (proposal.keys() != {'intent', 'calculation'}
            or controlled_operation_requested(positive_intent_text(query)) or external_operation_requested(query)):
        raise DecisionAdmissionError('consultation_requires_clarification')
    ids = proposal['calculation']
    if topic == 'general_knowledge':
        if ids != [] or not examples and has_explicit_molecule(query):
            raise DecisionAdmissionError('consultation_requires_clarification')
        return 'general_knowledge', query, ''
    if topic not in topics:
        raise DecisionAdmissionError('consultation_requires_clarification')
    discussion, work = query, ''
    if ids != []:
        try:
            work, discussion, _ = partition_clauses(clauses, ids)
        except ValueError:
            raise DecisionAdmissionError('consultation_requires_clarification') from None
        # Both operands must be intact. Joining advice around the calculation can lose a later action.
        if (ids[0] != 1 and ids[-1] != len(clauses)
                or offered and not set(ids).issubset(request['calculation_candidates'])
                or property_calculation_forbidden(query)
                or not independent_descriptor_work(work)
                or not indirect and not consultation_tools_allowed(named_analysis_tools(work), kinds)
                or topic != 'descriptor_concept' and not ScientificObligationCompiler.is_profile_candidate(work)):
            raise DecisionAdmissionError('consultation_requires_clarification')
        if topic == 'descriptor_concept':
            work = _literal_work(work)
    if fields or kinds or reporting:
        if reporting and not kinds and len(ids) + len(reporting) != len(clauses):
            raise DecisionAdmissionError('consultation_requires_clarification')
        measurement = _measurement(work)
        if (not measurement or not has_explicit_molecule(measurement)
                or not interpretation_matches(query, discussion, ScientificObligationCompiler().compile(measurement),
                                              kinds, work=work, focus_metric=focus, fields=fields)):
            raise DecisionAdmissionError('consultation_requires_clarification')
        return topic, discussion, measurement, tuple(kinds), focus, fields
    if topic == 'descriptor_concept':
        if not work or not has_explicit_molecule(work) or not _discussion_span(discussion):
            raise DecisionAdmissionError('consultation_requires_clarification')
    else:
        from src.agent.pdb_origin import entry_references
        if (named_analysis_tools(positive_intent_text(discussion)) or entry_references(work)
                or work and not has_explicit_molecule(work)):
            raise DecisionAdmissionError('consultation_requires_clarification')
        if topic == 'docking_preparation':
            if not _has_structure_pair(discussion):
                raise DecisionAdmissionError('consultation_requires_clarification')
        elif descriptors and (not work or has_explicit_molecule(discussion)):
            raise DecisionAdmissionError('consultation_requires_clarification')
        return topic, discussion, work
    # Drop only sentence punctuation. Keep measurements and limits in the original span.
    work = work.rstrip().removesuffix('.')
    return topic, discussion, _bind_measurement(work, metrics) if indirect else work


def interpret_descriptors(result, view, kinds, question, focus_metric=None, fields=None, *, metrics=()):
    """Bind all requested explanations to the same verified property receipts."""
    from src.agent.contracts.result import RunOutcome
    from src.agent.evidence import EvidenceLedger
    from .decision_chat import PROPERTY_COLUMNS, scientific_display_answer, web_scientific_display

    if result.outcome not in (RunOutcome.COMPLETED, RunOutcome.PARTIAL):
        return view
    observations = [item for item in result.tool_results if item.tool_name == 'property_calculator']
    verified = bool(observations) and all(
        item.success and item.error is None and item.data and item.quality.get('validated') is True
        and item.quality.get('evidence_id') and not item.quality.get('demo_mode') and not item.quality.get('fallback_used')
        and item.provenance and item.provenance.tool_name == item.tool_name and item.provenance.input_digest
        and not item.provenance.demo_mode and not item.provenance.fallback_used
        and item.provenance.output_digest in (None, EvidenceLedger.output_digest(item.data))
        and all(isinstance(row, dict) and isinstance(row.get('properties'), dict) and row['properties']
                for row in item.data)
        for item in observations)
    if view is None:
        answer = ''
        if verified:
            if len(observations) != len(result.tool_results):
                answer = web_scientific_display(result, concise=True)
            else:
                answer = scientific_display_answer(observations, concise=True,
                                                   metrics=metrics or result.metadata.get('metrics'))
        view = {'final_answer': answer or '', 'summary_answer': answer or '', 'status': result.outcome.value}
    warnings = view.setdefault('warnings', [])
    missing = [label for key, (label, _) in _EXTRA_FIELDS.items() if fields and fields.get(key) == 'requested']
    if missing:
        warnings.append('本次未计算 ' + '、'.join(missing) + '。')
        if fields.get('ionization_fraction') == 'requested':
            warnings.append('评估电离比例需要可靠的 pKa、相关电离状态和适用条件。')
    if not verified:
        note = '本次未能核实性质结果，无法据此解释。'
        for field in ('final_answer', 'summary_answer'):
            view[field] = (view.get(field) or '').rstrip() + '\n\n' + note
        view.update(status='partial', success=False, partial=True)
        return view
    notes = []
    if 'origin' in kinds:
        notes.append('表中性质和描述符由 RDKit 根据输入结构计算，非实测值。')
    if 'efficacy' in kinds:
        notes.append('不能仅凭这些计算性质证明哪个分子的药效更好。'
                     '它们描述分子的理化特征，不直接测量靶点结合、功能活性或临床疗效。'
                     '需要明确比较的生物作用和实验条件，并结合相应的实验活性、药代及安全性证据。')
    if _DESIGN_DECISIONS.intersection(kinds):
        baseline = '可以先按优化目标选定表中的指标，作为比较候选结构的基准。'
        if focus_metric:
            label, key = next((label, key) for metric, label, key in PROPERTY_COLUMNS if metric == focus_metric)
            if all(row['properties'].get(key) is not None for item in observations for row in item.data):
                baseline = f'针对你的优化目标，可以表中的 {label} 为比较基准。'
            else:
                warnings.append(f'部分结果缺少 {label}，无法完整比较。')
        notes.append(baseline + '这些数值描述整分子的性质，无法据此确定优先改动的位点。'
                     '评估某个位点的贡献需要比较仅该处不同的结构，并在相同条件下验证目标性质。')
    if notes:
        for field in ('final_answer', 'summary_answer'):
            view[field] = '\n\n'.join([view.get(field) or '', *notes]).strip()
    if 'design_advice' in kinds:
        warnings.append('缺少位点贡献证据，针对该分子的具体优化建议尚未生成。')
    if 'oral_choice' in kinds:
        warnings.append('仅凭这些描述符无法确定哪个分子更适合口服筛选，还需要筛选目标、溶解度、渗透性、代谢和安全性等相关证据。')
    if question is not None or 'oral' in kinds or 'oral_choice' in kinds:
        warnings.append('计算已完成，但结果解释尚未生成。')
        if question is not None and not _DESIGN_DECISIONS.intersection(kinds):
            view['concept_question'] = question
    if warnings or result.outcome == RunOutcome.PARTIAL:
        view.update(status='partial', success=False, partial=True)
    return view


def possible_descriptor_goal(query, history):
    """An earlier measurement and fresh inputs are enough to offer a split to Pi."""
    previous = history[-1] if history else {}
    if not previous.get('descriptor_carry', previous).get('property_evidence'):
        return None
    clauses = request_clauses(query)
    if (2 <= len(clauses) <= 64 and not external_operation_requested(query)
            and 'smiles:1' in literal_goal_subjects(query)):
        return clauses
    return None


@dataclass(frozen=True)
class DescriptorRead:
    original_message: str
    source_request: str
    text: str
    verified: bool
    read_first: bool


@dataclass(frozen=True)
class CompoundDescriptorGoal:
    read_clause: str
    work_clause: str
    fields: tuple[str, ...]
    read_first: bool

    @classmethod
    def bind(cls, proposed, clauses):
        """Only remove the source question. Keep the remaining clauses in the original order."""
        from src.agent.contracts.descriptor_request import explicit_descriptor_metrics

        fields = proposed.get('fields')
        if (proposed.keys() != {'operation', 'source_clauses', 'fields'} or proposed['operation'] != 'descriptor_origin'
                or type(fields) is not list or not 1 <= len(fields) <= 2
                or any(field not in ('logp', 'molecular_weight') for field in fields) or len(set(fields)) != len(fields)):
            raise ValueError
        read_text, work_text, read_first = partition_clauses(clauses, proposed['source_clauses'])
        whole = ''.join(clauses)
        named = {'molecular_weight' if m == 'mw' else m for m in explicit_descriptor_metrics(read_text)}
        if (named and named != set(fields)
                or set(named_analysis_tools(read_text)) - {'property_calculator'}
                or 'smiles:1' not in literal_goal_subjects(work_text, strict=True)
                or threshold_request(whole) and not threshold_request(work_text)):
            raise ValueError
        return cls(read_text, work_text, tuple(fields), read_first)

    def read(self, query, record):
        return DescriptorRead(query, self.read_clause, *self.origin(record), self.read_first)

    def origin(self, record):
        from rdkit import Chem
        smiles = record.get('canonical_smiles')
        named = [v for k, v in selection_subjects(self.read_clause).items() if k.startswith('smiles:')]
        if not smiles or any(Chem.CanonSmiles(value) != smiles for value in named):
            return '无法核对所问结构在上一轮的性质记录和来源。', False
        lines, complete = [], True
        for field in self.fields:
            label = 'logP' if field == 'logp' else '分子量'
            if not finite_number(record.get(field)):
                lines.append(f'旧记录缺少可核对的{label}。')
                complete = False
            elif field == 'logp':
                lines.append(f"{smiles} 的 logP 为 {record[field]:g}，来自 RDKit 对该结构的估算。")
            else:
                lines.append(f"{smiles} 的分子量为 {record[field]:g} Da，由 RDKit 根据结构计算。")
        return '\n'.join(lines), complete


ORIGIN_GUIDE = (
    ' For TWO independent operations, the origin of a previously displayed descriptor AND new '
    'property or drug-likeness work on explicit molecules, choose '
    '{"operation":"descriptor_origin","source_clauses":[1],"fields":["logp"]}. '
    'Use the actual consecutive one-based clause numbers asking ONLY about the prior source. '
    'This question may precede, follow or interrupt the new request. Preserve every other clause, '
    'including cutoffs, restrictions, pending actions and input lists. Choose fields only for the '
    'prior source (logp, molecular_weight). Never use this for a read alone, a comparison of old and '
    'new values, a condition on the prior evidence, another operation, or uncertainty. '
    'Do not supply values or structures.')


async def propose_descriptor_goal(model, mode, clauses, record, **limits):
    """A goal or an active cutoff needs a split before entering the planner."""
    from .result_readback import _read_decision
    source = None
    if record.get('canonical_smiles'):
        fields = [k for k in ('logp', 'molecular_weight') if finite_number(record.get(k))]
        source = {'smiles': record['canonical_smiles'], 'fields': fields}
    request = dict(clauses=dict(enumerate(clauses, 1)), previous_descriptor_record=source)
    prompt = ('Return a version 1 finish/chat decision with empty evidence_ids and JSON text. '
              'Consider all numbered clauses. Return {} unless both tasks are present.' + ORIGIN_GUIDE)
    value = await _read_decision(model, mode, prompt, request, **limits)
    if value == {}:
        return None
    if isinstance(value, dict):
        try:
            return CompoundDescriptorGoal.bind(value, clauses)
        except ValueError:
            pass
    raise DecisionAdmissionError('request_clarification_required')
