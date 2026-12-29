"""Compile domain obligations, never execute a workflow or invoke a model."""
from __future__ import annotations

from dataclasses import fields, replace
import json
import math
import re

from src.agent.contracts.web_requirements import (
    WEB_PROFILE_REVISION, WEB_TOOLS, parse_web_requirements, plain_json, web_plan_digest,
)
from src.agent.contracts.concept_request import is_concept_explanation as _concept_explanation
from src.agent.contracts.descriptor_request import (
    ADMET_TOPIC, DESCRIPTOR_FIELD, DRUG_LIKENESS_REQUEST, PROFILE_TOOLS, PROPERTY_TOPIC,
    PREDICT_ACTION, mentions_admet_field,
)
from src.agent.contracts.target_request import LOOKUP_VERB
from src.agent.orchestrators.base import WorkflowStep
from src.agent.planning.compiler import PlanCompiler
from src.agent.planning.task_planner import TaskPlanner, WorkflowPlan
from src.agent.planning.request_parsing import (
    _NEGATION, extract_top_n, positive_intent_text, property_calculation_forbidden,
    partition_clauses, request_clause_parts, request_clauses, target_lookup_result_annotation,
)
from src.agent.workflows import WorkflowCatalog, WorkflowPolicy
from src.agent.utils.validators import InputValidator, question_smiles
from src.system.molecular_input_parser import expand_labeled_comparison
from .decision_bounds import context_value

_ERROR = 'invalid_web_requirements'
PREDICTION_SKILLS = {
    'admet_predictor': 'admet_assessment',
    'activity_predictor': 'activity_prediction',
    'reverse_target_predictor': 'reverse_target_prediction',
}
_PATTERNS = {
    'property_calculator': PROPERTY_TOPIC.pattern + '|' + DESCRIPTOR_FIELD.pattern,
    'drug_likeness_assessment': DRUG_LIKENESS_REQUEST.pattern,
    'admet_predictor': ADMET_TOPIC,
    'activity_predictor': r'活性|(?<![A-Za-z0-9_])(?:activity|potency|pIC50|IC50|inhibition)(?![A-Za-z0-9_])',
    'reverse_target_predictor': r'反向寻靶|反向预测靶点|\breverse\s+target',
    'rag_search': r'知识库|数据库|文献|\b(?:rag|knowledge\s+base|database|literature)\b',
    'target_database_search': rf'{LOOKUP_VERB}.*(?:靶点|结构|\btarget|\bPDB|\bprotein|\bUniProt\b)',
    'candidate_ranker': r'筛选|排序|\b(?:rank|ranking|screen)\b',
}


def _property_intent_text(text):
    """Keep ADMET properties distinct from an independent descriptor request."""
    return re.sub(r'(?<![A-Za-z0-9_])ADMET?\s*(?:的\s*)?(?:性质|属性)', 'ADMET', text, flags=re.I)


def named_analysis_tools(positive):
    """The named analysis families in positive request text, independent of any plan."""
    return tuple(name for name, pattern in _PATTERNS.items()
                 if re.search(pattern, _property_intent_text(positive) if name == 'property_calculator'
                              else positive, re.I))


def profile_topics(query):
    # Include compiler-recognized endpoints without changing unrelated routing
    # (e.g. discussion of a distribution). Keep any competing operation visible.
    topics = named_analysis_tools(query)
    if 'admet_predictor' not in topics and mentions_admet_field(query):
        return (*topics, 'admet_predictor')
    return topics


def single_descriptor_topic(query):
    """Defer one generic profile with one complete input to Pi's atomic selector.

    A topic and a molecule alone cannot authorize a multi-tool ADMET workflow.
    Leave explicit columns, mixed tasks and missing or malformed inputs with
    their existing coverage and clarification checks.
    """
    from src.agent.contracts.descriptor_request import UNREVIEWED_METRICS
    from src.agent.planning.request_parsing import looks_like_design
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.agent.tools.molecular_input import parse_molecular_smiles
    from src.system.molecular_input_parser import molecular_question_text
    if (profile_topics(query) not in (('property_calculator',), ('drug_likeness_assessment',))
            or DESCRIPTOR_FIELD.search(query) or any(pattern.search(query) for _, pattern in UNREVIEWED_METRICS)
            or readonly_operation_text(query) != query.strip()
            or looks_like_design(positive_intent_text(query))):
        return False
    try:
        return len(parse_molecular_smiles(molecular_question_text(query), BaseMolecularTool('profile_subject', ''))) == 1
    except ValueError:
        return False


def implicit_card_measurement(work):
    """Only a verified card can supply the missing structure, never a second input."""
    from src.agent.contracts.generation_request import has_generation_intent, requests_structural_modification
    from src.agent.contracts.property_ranking_request import supported_columns
    from src.agent.scientific_session.decision_inputs import has_explicit_molecule

    return (readonly_operation_text(work) == work.strip() and not has_explicit_molecule(work)
            and not has_generation_intent(DESCRIPTOR_FIELD.sub(' ', work))
            and not requests_structural_modification(work) and supported_columns(work))


def validate_card_measurements(query, tools, metrics):
    """Rebuild the constraints on a server-reviewed, single-subject measurement plan."""
    from typing import get_args
    from src.agent.contracts.descriptor_request import Metric, explicit_descriptor_metrics
    from src.agent.property_constraints import requested_property_bounds

    work = positive_intent_text(query) if profile_exclusions(query) else query
    if (tools != [name for name in PROFILE_TOOLS if name in tools]
            or not isinstance(metrics, list) or any(m not in get_args(Metric) for m in metrics)
            or len(set(metrics)) != len(metrics)
            or bool(metrics) != ('property_calculator' in tools)
            or not set(explicit_descriptor_metrics(work)) <= set(metrics)
            or not set(profile_topics(work)) <= set(tools)
            or any(requested_property_bounds(query)) or not implicit_card_measurement(work)):
        raise ValueError('task_requirements_not_authorized')


def card_operation_text(query, tools, reviewed, *, metrics=None):
    """Verify the supplied partition on admission and replay. Never infer clause IDs from tool names."""
    if type(reviewed) is not list:
        raise ValueError('task_requirements_not_authorized')
    work = query
    if reviewed:
        from src.agent.contracts.generation_request import batch_quantities
        from src.agent.planning.evaluation_request import background_has_operands

        clauses = request_clauses(query)
        background, work, _ = partition_clauses(clauses, reviewed)
        if (len(clauses) > 64 or len(tools) != 1 or background_has_operands(background)
                or batch_quantities(request_clauses(background))
                or InputValidator().analyze_molecular_input(background).candidates
                or readonly_operation_text(query, review_controlled=True) != query.strip()
                or readonly_operation_text(work) != work.strip()):
            raise ValueError('task_requirements_not_authorized')
        if metrics is not None:
            from src.agent.contracts.descriptor_request import explicit_descriptor_metrics
            fields = explicit_descriptor_metrics(work)
            if tuple(tools) != ('property_calculator',) or (fields and metrics != list(fields)):
                raise ValueError('task_requirements_not_authorized')
            validate_card_measurements(work, list(tools), metrics)
            return work
    elif controlled_operation_requested(positive_intent_text(query)):
        raise ValueError('task_requirements_not_authorized')

    # Only the agreed work can supply a requested operation. A topic may
    # occur in both the background and the current question.
    mentioned = profile_topics(work)
    if not reviewed and profile_exclusions(query):
        denied = forbidden_analysis_tools(query)
        if denied.intersection(tools):
            raise ValueError('task_requirements_not_authorized')
        work = positive_intent_text(query)
        active = profile_topics(work)
        if set(mentioned) - set(active) <= denied:
            mentioned = active
    if tuple(tools) == mentioned:
        return work
    if (not mentioned and len(tools) == 1 and tools[0] in PROFILE_TOOLS
            and implicit_card_measurement(work)):
        return work
    raise ValueError('task_requirements_not_authorized')


_CONTROLLED_ACTION = re.compile(r'训练|保存|写入|删除|上传|下载|确认单|'
                                r'\b(?:retrain|training|train|save|persist|delete|upload|download)\b', re.I)


def controlled_operation_requested(positive):
    return bool(_CONTROLLED_ACTION.search(positive))


def controlled_clause_ids(clauses):
    return [i for i, clause in enumerate(clauses, 1) if controlled_operation_requested(clause)]


def excluded_prediction(clause):
    """A named, explicitly denied predictor does not forbid an unrelated measurement."""
    from src.agent.contracts.concept_request import COMPUTATION_RESTRICTION, prediction_restricted

    match = COMPUTATION_RESTRICTION.search(clause)
    if not match or not prediction_restricted(match[0]):
        return False
    named = set(named_analysis_tools(clause))
    return bool(named and named <= PREDICTION_SKILLS.keys()
                and not COMPUTATION_RESTRICTION.search(clause, match.end()))


def profile_restriction_parts(clause):
    """Keep the whole restriction for review, including repeated negation markers."""
    from src.agent.contracts.concept_request import declines_execution
    parts = re.split(_NEGATION, clause, flags=re.I)
    if len(parts) < 2 or any(not tail.strip(' ，,。；;！？!?') for tail in parts[1:]):
        return None
    # Repeated markers can be part of a single presentation instruction.
    # Never merge independent tool bans or let a later stop escape validation.
    if len(parts) > 2 and (named_analysis_tools(clause)
                           or any(declines_execution(clause, tail) for tail in parts[1:])):
        return None
    return parts


def contextual_profile_limit(clause):
    """A separate restriction with context may be reviewed, never discarded by the parser."""
    from src.agent.contracts.concept_request import COMPUTATION_RESTRICTION, computation_restricted
    from src.agent.contracts.consultation_request import TOOL_USE

    return bool(COMPUTATION_RESTRICTION.search(clause) and not computation_restricted(clause)
                and not TOOL_USE.search(clause) and not profile_topics(clause)
                and positive_intent_text(clause) != clause)


def profile_exclusions(query, *, include_tool_bans=True, review_context=False):
    """Locate standalone exclusions for Pi review. Only the full planner can bind tool bans."""
    from src.agent.contracts.concept_request import COMPUTATION_RESTRICTION
    from src.agent.contracts.consultation_request import tool_free_consultation_requested
    from src.agent.contracts.displayed_row import prediction_operation_text

    if (positive_intent_text(query) == query or prediction_operation_text(query) != query
            or tool_free_consultation_requested(query)):
        return ()
    clauses = request_clauses(query)
    if not 1 < len(clauses) <= 64:
        return ()
    ids = []
    excluded = set()
    for i, clause in enumerate(clauses, 1):
        if (COMPUTATION_RESTRICTION.search(clause) and not excluded_prediction(clause)
                and not (review_context and contextual_profile_limit(clause))):
            return ()
        if positive_intent_text(clause) == clause:
            continue
        # A connective may precede the restriction. Check both sides so a
        # subject, named operation or extra instruction cannot be hidden there.
        parts = profile_restriction_parts(clause)
        if (not parts or named_analysis_tools(parts[0])
                or any(controlled_operation_requested(part) or external_operation_requested(part)
                       or InputValidator().extract_potential_smiles_candidates(part)
                       for part in parts if part.strip())):
            return ()
        excluded.update(named_analysis_tools(parts[1]))
        ids.append(i)
    # An exclusion can only remove capabilities that the original permission
    # check would also deny, regardless of the model's eventual tool choice.
    try:
        if excluded and (not include_tool_bans or not excluded <= forbidden_analysis_tools(query)):
            return ()
    except ValueError:
        return ()
    return tuple(ids) if len(ids) < len(clauses) else ()


def permitted_operation_text(query, *, review_delivery=False, review_limits=False):
    """Check the original input and permissions before interpreting clause roles."""
    from src.agent.contracts.consultation_request import tool_free_consultation_requested
    from src.agent.contracts.displayed_row import prediction_operation_text
    operation = prediction_operation_text(query)
    if (not operation or tool_free_consultation_requested(query)
            or external_operation_requested(query, chat_delivery=review_delivery)):
        return None
    positive = positive_intent_text(operation)
    if not review_limits and positive != operation and unresolved_limits(operation):
        return None
    return positive.strip() or None


def readonly_operation_text(query, *, review_controlled=False, review_delivery=False, review_limits=False):
    """Unpartitioned requests must cover every potential action."""
    from src.agent.contracts.docking_intent import needs_docking_review
    positive = permitted_operation_text(query, review_delivery=review_delivery, review_limits=review_limits)
    if positive and (not review_controlled and controlled_operation_requested(positive) or needs_docking_review(positive)):
        return None
    return positive


def unresolved_limits(operation):
    """Return original clause IDs whose restriction has no explicitly bound tool."""
    from src.agent.contracts.docking_intent import needs_docking_review
    limits = []
    for i, clause in enumerate(request_clauses(operation), 1):
        if positive_intent_text(clause) == clause:
            continue
        tail = re.split(_NEGATION, clause, maxsplit=1, flags=re.I)[-1]
        if not (named_analysis_tools(tail) or controlled_operation_requested(tail)
                or needs_docking_review(tail) or external_operation_requested(tail)):
            limits.append(i)
    return limits


_LOOKUP_TOOLS = frozenset({'rag_search', 'target_database_search'})


class LookupScopeRequired(ValueError):
    """A source needs review. Pi cannot supply the search input."""


def competing_index_topic(query):
    """Use topic mentions to request a second reading, never to select a tool."""
    return bool(set(profile_topics(query)) - _LOOKUP_TOOLS)


def _lookup_structures(text):
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.system.molecular_input_parser import measurement_input_text, molecular_message_text
    parser = BaseMolecularTool('lookup_inputs', '')
    return question_smiles(molecular_message_text(measurement_input_text(text, parser)), parser)


def _lookup_inputs(query, *, lookup_smiles, speaker, roles=()):
    """Check every structure field without interpreting which operations the user wants."""
    analysis = InputValidator().analyze_molecular_input(query)
    if speaker and (speaker is not True or not lookup_smiles
                    or speaker_input_rows(query, source=analysis) != (lookup_smiles,)):
        return False
    if lookup_smiles is None:
        if analysis.potential_smiles:
            return False
    elif (type(lookup_smiles) is not str or not lookup_smiles or analysis.blocks_execution
          or analysis.valid_smiles != (lookup_smiles,) or not analysis.validation_available):
        return False
    else:
        # The prose scanner can miss a malformed second structure. Bind the
        # reviewed operand only if every supplied field parses in full.
        try:
            operand = speaker_input_candidate(query) if speaker else query
            if not speaker and 'input' in roles:
                # Only a standalone operand followed by a new sentence. Never
                # trim a labelled field or a dot within a disconnected SMILES.
                parts = list(request_clause_parts(query, punctuation_only=True))
                i = roles.index('input')
                body, boundary = parts[i]
                if (body.strip() == lookup_smiles and boundary == '.' and i + 1 < len(parts)
                        and parts[i + 1][0][:1].isspace()):
                    parts[i] = body, ';'
                    operand = ''.join(body + end for body, end in parts)
            if _lookup_structures(operand) != [lookup_smiles]:
                return False
        except ValueError:
            return False
    return True


def bind_lookup_roles(query, roles, smiles):
    """Bind an exclusive local search to the original, ordered parts on admission and replay."""
    from src.agent.contracts.table_reference import HOLDABLE_OPERATIONS

    parts = request_clauses(query, punctuation_only=True)
    choices = {'task', 'input', 'display'} | {'hold:' + name for name in HOLDABLE_OPERATIONS}
    if (type(roles) is not list or not 1 <= len(roles) == len(parts) <= 64
            or roles.count('task') != 1 or roles.count('input') > 1 or ''.join(parts) != query
            or any(type(r) is not str or r not in choices for r in roles)
            or any(not part.strip() for part in parts)):
        raise ValueError('task_requirements_not_authorized')
    # A display instruction contributes no operands or execution rights.
    from src.system.molecular_input_parser import MolecularInputMissing
    for part, role in zip(parts, roles):
        if role != 'display':
            continue
        try:
            _lookup_structures(part)
        except MolecularInputMissing:
            continue
        raise ValueError('task_requirements_not_authorized')
    # A separate input must actually supply this molecule. It cannot absorb
    # a second task, nor can a held part lend the search its operand.
    source = parts[roles.index('input' if 'input' in roles else 'task')]
    if (type(smiles) is not str or not smiles or smiles not in source
            or InputValidator().analyze_molecular_input(source).valid_smiles != (smiles,)):
        raise ValueError('task_requirements_not_authorized')
    return tuple(roles)


def _compile_structure_lookup(context, allowed):
    """A reviewed literal search may never become another workflow, including on replay."""
    meta = context.metadata
    scope = meta['operation_scope']
    if (context.active_skill or context.resolved_molecule or 'rag_search' not in allowed
            or meta.get('selected_local_lookup') is not True
            or meta.keys() - {'capabilities', 'decision_input_max_chars', 'decision_history_max_chars',
                              'decision_output_limit', 'rag_count', 'requested_count',
                              'selected_local_lookup', 'operation_scope'}
            or scope.keys() - {'speaker'} != {'operation', 'lookup_roles', 'lookup_smiles'}
            or scope['operation'] != 'rag_search'):
        raise ValueError('task_requirements_not_authorized')
    original = context.query
    smiles = scope['lookup_smiles']
    speaker = 'speaker' in scope
    bind_lookup_roles(original, scope['lookup_roles'], smiles)
    if (speaker and scope['speaker'] is not True
            or not _lookup_inputs(original, lookup_smiles=smiles, speaker=speaker, roles=scope['lookup_roles'])):
        raise ValueError('task_requirements_not_authorized')
    # The index embeds its query verbatim. Keep the request in the ledger, but
    # never embed surrounding prose or a held operation as part of the structure.
    plan = TaskPlanner().plan(replace(context, active_skill='rag_search', query=smiles))
    if (plan.workflow_name != 'rag_search' or len(plan.steps) != 1
            or plan.steps[0].tool_name != 'rag_search' or plan.steps[0].input_data != smiles):
        raise ValueError('task_requirements_not_authorized')
    compiled = PlanCompiler().compile(plan, WorkflowCatalog().require('rag_search'))
    return _seal_web_plan(context_value(context), compiled.plan, compiled.dependencies, WEB_TOOLS - {'rag_search'})


def local_lookup_candidate(query, *, lookup_smiles=None, speaker=False):
    """An index proposal cannot replace a bound operation or override permissions."""
    from src.agent.contracts.activity_training_request import requests_activity_training
    from src.agent.contracts.consultation_request import mentions_assay_concentration
    from src.agent.contracts.displayed_row import has_prediction_row
    from src.agent.contracts.generation_request import has_generation_intent
    from src.agent.contracts.target_request import analyze_target_request
    from src.target_search.exact_pdb import has_pdb_constraint
    from .decision_inputs import has_explicit_molecule

    if (readonly_operation_text(query) != query.strip() or has_generation_intent(query)
            or 'rag_search' in forbidden_analysis_tools(query)):
        return False
    if not _lookup_inputs(query, lookup_smiles=lookup_smiles, speaker=speaker):
        return False
    target = analyze_target_request(query)
    if target.targets:
        return single_lookup_subject(query) is not None
    if has_prediction_row(query):
        return False
    return not (has_pdb_constraint(query)
                or mentions_assay_concentration(query) or requests_activity_training(query)
                or competing_index_topic(query) and has_explicit_molecule(query))


def _names(values):
    if type(values) not in (list, tuple, set, frozenset) or len(values) > 32:
        raise ValueError(_ERROR)
    if any(type(v) is not str or v not in WEB_TOOLS for v in values):
        raise ValueError(_ERROR)
    return frozenset(values)


def _tuple_paths(value, path=''):
    paths = [path] if type(value) is tuple else []
    if type(value) in (tuple, list):
        for index, item in enumerate(value):
            paths += _tuple_paths(item, path + '/' + str(index))
    elif type(value) is dict:
        for key, item in value.items():
            paths += _tuple_paths(item, path + '/' + key.replace('~', '~0').replace('/', '~1'))
    return paths


def _step_wire(step):
    raw = {f.name: getattr(step, f.name) for f in fields(WorkflowStep)}
    raw['tuple_paths'] = sorted(_tuple_paths(step.input_data, '/input_data') + _tuple_paths(step.metadata, '/metadata'))
    return plain_json(raw)


def workflow_steps(requirements):
    """Return detached exact WorkflowSteps, restoring every recorded tuple."""
    requirements = parse_web_requirements(requirements)
    steps = []
    for step in requirements.steps:
        raw = plain_json(step)
        paths = set(raw.pop('tuple_paths'))
        def restore(value, path=''):
            if type(value) is dict:
                return {k: restore(v, path + '/' + k.replace('~', '~0').replace('/', '~1')) for k, v in value.items()}
            if type(value) is list:
                items = [restore(v, path + '/' + str(i)) for i, v in enumerate(value)]
                return tuple(items) if path in paths or path == '/preconditions' else items
            return value
        steps.append(WorkflowStep(**restore(raw)))
    return steps


def _separate_descriptor_subjects(positive, denied_clauses):
    """Release a global conflict only for literal, disjoint operands of this tool."""
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.system.molecular_input_parser import parse_molecular_inputs
    parser = BaseMolecularTool('descriptor_scope', '')
    try:
        subjects = {r.canonical_smiles for r in parse_molecular_inputs(positive, parser)}
        for tail in denied_clauses:
            # The prohibited descriptor must belong specifically to a complete
            # structure. A general ban with an example is still a general ban.
            descriptor = _PATTERNS['property_calculator']
            bound = re.fullmatch(r'\s*(?:计算|评估|分析)?\s*([!-~]+?)\s*的\s*(?:' + descriptor + r')\s*', tail, re.I)
            if not bound:
                bound = re.fullmatch(r'\s*(?:calculate|compute|assess)\s+(?:' + descriptor +
                                     r')\s+(?:of|for)\s+([!-~]+)\s*', tail, re.I)
            if not bound:
                return False
            excluded = parse_molecular_inputs('SMILES: ' + bound[1], parser)
            if len(excluded) != 1 or excluded[0].canonical_smiles in subjects:
                return False
    except ValueError:
        return False
    return bool(subjects and denied_clauses)


def forbidden_analysis_tools(query, *, positive_descriptor_inputs=False, legacy_activity=False):
    # Reuse the routing/planning negation scope, not substring removal from an
    # arbitrary positive query. A prohibited default endpoint is never granted.
    positive = positive_intent_text(query)
    denied = set()
    descriptor_clauses = []
    for clause, _ in request_clause_parts(query):
        if positive_intent_text(clause).strip() == clause.strip():
            continue
        tail = re.split(_NEGATION, clause, maxsplit=1, flags=re.I)
        if len(tail) == 2:
            # A prohibited operation with no object covers every predictor.
            # A named exclusion must still be scoped to the requested family.
            if not tail[0].strip() and re.fullmatch(PREDICT_ACTION, tail[1].strip()):
                denied.update(PREDICTION_SKILLS)
            for name, pattern in _PATTERNS.items():
                if re.search(pattern, tail[1], re.I):
                    denied.add(name)
                    if name == 'property_calculator':
                        descriptor_clauses.append(tail[1])
    if property_calculation_forbidden(query):
        denied.add('property_calculator')
    # Explicit simultaneous positive/negative endpoint demands need clarification.
    for name in tuple(denied):
        if re.search(_PATTERNS[name], positive, re.I):
            if (name == 'property_calculator' and positive_descriptor_inputs
                    and _separate_descriptor_subjects(positive, descriptor_clauses)):
                denied.remove(name)
                continue
            if name == 'property_calculator' and 'llm_molecular_generator' not in denied:
                from src.agent.contracts.generation_request import has_generation_intent
                if has_generation_intent(positive):
                    continue  # A design constraint does not authorize calculation.
            raise ValueError('request_clarification_required')
    from src.agent.contracts.concept_request import generation_restricted, prediction_restricted
    from src.agent.tools.molecular_input import _MARKER
    if (positive_descriptor_inputs or _MARKER.search(query)) and generation_restricted(query):
        denied.add('llm_molecular_generator')
    if prediction_restricted(query):
        # The general catalog never grants a tool on the strength of a proposed split.
        # Only the synchronous, already bound activity workflow has no Pi reviewer.
        scoped = False
        if legacy_activity:
            from src.agent.contracts.descriptor_request import SINGLE_PROFILE_ACTION
            from src.agent.tools.activity_input import activity_prediction_query
            work = activity_prediction_query(query)
            scoped = (work != query and readonly_operation_text(work) == work
                      and set(named_analysis_tools(work)) == {'activity_predictor'}
                      and SINGLE_PROFILE_ACTION.search(work) is not None)
        denied.update(name for name in PREDICTION_SKILLS if not scoped or name != 'activity_predictor')
        # An inferred topic is not permission to search when the scope is unresolved.
        if 'rag_search' not in named_analysis_tools(positive):
            denied.add('rag_search')
    return frozenset(denied)


def _reverse_display_ranking_covered(query, tools, workflow):
    if workflow != 'reverse_target_prediction' or tools != {'reverse_target_predictor'}:
        return False
    # Showing an existing rank in the fresh reverse result is presentation,
    # not candidate design. Keep every other rank/screen demand uncovered.
    remaining, count = re.subn(r'\bshow\s+rank\s+1\s+target\b', '', query, flags=re.I)
    return bool(count) and not re.search(
        _PATTERNS['candidate_ranker'] + r'|\bcandidate_ranker\b', remaining, re.I)


class UnboundOperationReview(ValueError):
    """No verified operand or plan. Pi can review intent without any tool authority."""


class ExternalOperationReview(ValueError):
    """The requested operation is outside the available tool set."""


class UnroutedDocking(ValueError):
    """Only the docking controller can prepare a task. Ordinary chat may still explain it."""


class MissingAdmetStructure(ValueError):
    """The sole admitted prediction needs a structure from the user."""


class UnroutedRequest(ValueError):
    """The legacy plan cannot account for the request. No operation has been authorized."""


class UnroutedMeasurement(ValueError):
    """The input list is valid, but no registered analysis has been selected yet."""

    def __init__(self, rows):
        super().__init__('uncovered_web_obligation')
        self.rows = rows


def implicit_measurement_rows(query, *, bound_rows=(), allowed_topics=(), review_delivery=False):
    """Bind complete literal structures without using an imperative as a tool name."""
    from src.agent.contracts.displayed_row import has_prediction_row
    from src.agent.contracts.generation_request import has_generation_intent, requests_structural_modification
    from src.agent.contracts.property_ranking_request import supported_columns
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.agent.tools.molecular_input import parse_molecular_smiles
    from src.system.molecular_input_parser import molecular_question_text
    from src.system.redaction import contains_secret_material

    if (set(profile_topics(query)) - set(allowed_topics) or has_prediction_row(query)
            or has_generation_intent(query) or requests_structural_modification(query)
            or contains_secret_material(query)
            or readonly_operation_text(query, review_delivery=review_delivery) != query.strip()):
        return ()
    # _prediction_plan already validated each selected row against the whole
    # input using the tool's own parser, including labelled fields and targets.
    rows = bound_rows
    if not rows:
        try:
            rows = tuple(parse_molecular_smiles(molecular_question_text(query), BaseMolecularTool('measurement', '')))
        except ValueError:
            return ()
    return rows if supported_columns(query, structures=rows) else ()


class UnroutedPrediction(ValueError):
    """One recognized prediction obligation, with no compiled step to execute it."""
    def __init__(self, tool_name):
        self.tool_name = tool_name
        super().__init__('uncovered_web_obligation')


class PredictionOptionsReview(UnroutedPrediction):
    """A potential setting needs scope review before a prediction can be bound."""


def has_unbound_analysis_settings(query, workflow=None, *, reviewed_comparison=False):
    """Check controls left over after the selected operation binds its parameters."""
    if re.search(
            r'(?:我的|自己的|自定义|专用)(?:的)?\s*(?:模型|分类器|回归器)|'
            r'(?:指定|切换|选择)(?:的)?\s*(?:模型|分类器|回归器)|'
            r'(?:使用|采用|用|\buse(?: the)?|\busing(?: the)?)\s*(?!default\b)[A-Za-z][\w.-]*\s*(?:模型|分类器|回归器|model\b)|'
            r'\b(?:model[_ -]?id|(?:my|custom|specific)\s+(?:(?:activity|prediction)\s+)?(?:model|classifier|regressor))\b|'
            r'(?:阈值|threshold|cut[ -]?off)\s*(?:为|是|设为|of|to|at|[=:：])?\s*\d|'
            r'\d+(?:\.\d+)?\s*(?:作为|为|as)\s*[\w -]{0,16}(?:阈值|threshold|cut[ -]?off)',
            query, re.I):
        return True
    # Reviewed batch operands are already bound to the display contract.
    # Retain the legacy ambiguity check only for routes without that binding.
    if not reviewed_comparison and re.search(
            r'(?:大于|小于|高于|低于|[<>]=?|[≥≤]|\b(?:above|below)\b)\s*\d', query, re.I):
        return True
    if workflow == 'reverse_target_prediction' and re.search(
            r'三维|3\s*D|药效团|pharmacophore|(?:只|仅)(?:用|使用)|'
            r'(?:使用|采用|用|\buse|\busing)\s*(?:the\s+)?[A-Za-z0-9_-]+\s*(?:指纹|fingerprint)|'
            r'(?:物种|organism|species)\s*(?:为|是|[:=：])|排在(?:前|后)|'
            r'升序|降序|从低到高|从高到低|\b(?:ascending|descending)\b', query, re.I):
        return True
    return False


def valid_setting_ids(clauses, ids):
    """Only complete, distinct clauses in the original order can be set aside."""
    return (type(ids) is list and 0 < len(ids) < len(clauses) <= 64
            and all(type(i) is int and 1 <= i <= len(clauses) for i in ids)
            and ids == sorted(set(ids)))


def validate_prediction_controls(query, workflow, *, reviewed_comparison=False, chat_delivery=False,
                                 operation_scope=None, offer_review=False, bound_task=False):
    """Reject explicit settings the registered prediction cannot bind."""
    from src.agent.tools.activity_input import (
        activity_prediction_query, requested_activity_species, requested_activity_targets,
    )

    original = query
    if not bound_task:
        if workflow == 'activity_prediction':
            query = activity_prediction_query(query)
        query = positive_intent_text(query)
    reason = 'prediction_options_clarification_required'
    if _external_action(query, chat_delivery=chat_delivery):
        raise ValueError(reason)
    # Only activity prediction binds a species. Asking to show the species
    # column of a reverse result is distinct from selecting an organism.
    try:
        species = requested_activity_species(query)
    except ValueError:
        raise ValueError(reason) from None
    if species and workflow != 'activity_prediction':
        raise ValueError(reason)
    if workflow == 'reverse_target_prediction' and requested_activity_targets(query):
        # The reverse predictor accepts a molecule only. A named target
        # cannot be preserved by silently substituting this tool.
        raise ValueError(reason)
    if workflow == 'activity_prediction' and len(requested_activity_targets(query)) > 1:
        raise ValueError('target_clarification_required')
    settings_text = query
    if type(operation_scope) is dict and 'prior_settings' in operation_scope:
        tool = operation_scope.get('operation')
        if type(tool) is not str or PREDICTION_SKILLS.get(tool) != workflow:
            raise ValueError(reason)
        check_operation_scope(original, tool, operation_scope)
        # Only the unsupported-option scan uses the remaining clauses. Inputs,
        # targets, endpoints, ownership and permissions still use the entire turn.
        settings_text = positive_intent_text(''.join(
            clause for i, clause in enumerate(request_clauses(original), 1)
            if i not in operation_scope['prior_settings']))
    if has_unbound_analysis_settings(settings_text, workflow, reviewed_comparison=reviewed_comparison):
        if offer_review and operation_scope is None:
            # A settings question can be discussion even in one clause. Only
            # separately verified background can ever qualify an actual call.
            for predictor, skill in PREDICTION_SKILLS.items():
                if workflow == skill:
                    raise PredictionOptionsReview(predictor)
        raise ValueError(reason)


def external_operation_requested(query, *, chat_delivery=False):
    """Delivery wording needs scope review. No review can enable an external operation."""
    return _external_action(positive_intent_text(query), chat_delivery=chat_delivery)


def _external_action(positive, *, chat_delivery):
    if re.search(r'邮件|写入|删除|下载|上传|导出|运行命令|执行命令|(?:记录|存)(?:到|入)|'
                 r'\b(?:email|delete|download|upload|export|shell|execute\s+code)\b', positive, re.I):
        return True
    return not chat_delivery and bool(re.search(
        r'发送|发给|给[^，。！？;?!\n]{1,20}发(?:送|一份)|\bsend\b', positive, re.I))


SCOPED_PREDICTORS = frozenset({'activity_predictor', 'reverse_target_predictor'})
_SINGLE_OPERATIONS = SCOPED_PREDICTORS | {'rag_search'}


def operation_clauses(query, tool, *, require_review=False, reviewed_row=False):
    """Always review lookups, compound requests and scopes with a required independent reading."""
    if tool not in _SINGLE_OPERATIONS and not (require_review and tool in PREDICTION_SKILLS):
        return ()
    clauses = request_clauses(query, punctuation_only=reviewed_row)
    return clauses if require_review or tool == 'rag_search' or len(clauses) > 1 else ()


def check_prediction_limits(query, tool, prior=()):
    """A restriction remains in force unless both readings identified its entire clause as past context."""
    from src.agent.contracts.concept_request import COMPUTATION_RESTRICTION, computation_restricted
    from src.agent.activity_evidence_inspection import rerun_prohibited

    if computation_restricted(query):
        raise ValueError('task_requirements_not_authorized')
    for i, clause in enumerate(request_clauses(query), 1):
        if i not in prior and (COMPUTATION_RESTRICTION.search(clause)
                               or tool == 'activity_predictor' and rerun_prohibited(clause)):
            raise ValueError('task_requirements_not_authorized')


def check_operation_scope(query, tool, scope, *, reviewed_row=False):
    if type(scope) is not dict:
        raise ValueError('task_requirements_not_authorized')
    # Rebuild the original numbered clauses on replay. A verified pronoun
    # changes only operand parsing, never the text used to check restrictions.
    scope = dict(scope)
    speaker = 'speaker' in scope
    clauses = operation_clauses(query, tool, reviewed_row=reviewed_row,
                                require_review=reviewed_row or tool in _SINGLE_OPERATIONS
                                or speaker or 'prior_settings' in scope)
    if speaker:
        if scope.pop('speaker') is not True:
            raise ValueError('task_requirements_not_authorized')
        if tool in SCOPED_PREDICTORS:
            _, text = prediction_speaker_inputs(query, tool, allow_missing_target=True)
            clauses = request_clauses(text)
        elif tool != 'rag_search' or 'lookup_smiles' not in scope:
            raise ValueError('task_requirements_not_authorized')
    if 'lookup_smiles' in scope:
        smiles = scope.pop('lookup_smiles')
        if (tool != 'rag_search' or not smiles
                or not local_lookup_candidate(query, lookup_smiles=smiles, speaker=speaker)):
            raise ValueError('task_requirements_not_authorized')
        validate_operation_roles(clauses, tool, scope)
        # Never promote an example or a background molecule to the query.
        active = ''.join(c for c, role in zip(clauses, scope['roles']) if role in ('task', 'input'))
        if InputValidator().analyze_molecular_input(active).valid_smiles != (smiles,):
            raise ValueError('task_requirements_not_authorized')
    prior = ()
    if 'prior_settings' in scope:
        prior = scope.pop('prior_settings')
        if tool not in PREDICTION_SKILLS or not valid_setting_ids(clauses, prior):
            raise ValueError('task_requirements_not_authorized')
    reporting = ()
    if 'reporting_only' in scope:
        reporting = scope.pop('reporting_only')
        if tool not in SCOPED_PREDICTORS or not valid_setting_ids(clauses, reporting):
            raise ValueError('task_requirements_not_authorized')
    report = ()
    if 'report_clauses' in scope:
        report = scope.pop('report_clauses')
        if (tool != 'activity_predictor' or reviewed_row or not valid_setting_ids(clauses, report)
                or report != controlled_clause_ids(clauses)):
            raise ValueError('task_requirements_not_authorized')
    permission_text = query
    if prior and 'past_limits' in scope:
        from src.agent.planning.evaluation_request import current_permission_text
        permission_text = current_permission_text(query, prior, scope.pop('past_limits'))
    check_clause_operands(query, clauses, tool, scope)
    if any(scope['roles'][i - 1] != 'presentation' for i in (*reporting, *report)):
        raise ValueError('task_requirements_not_authorized')
    if tool in SCOPED_PREDICTORS:
        from src.agent.contracts.displayed_row import prediction_operation_text
        # Row exclusions are part of operand verification. For other limits
        # both readings must agree on each complete clause, including on replay.
        operation = prediction_operation_text(query)
        if not operation or (operation != query and reporting):
            raise ValueError('task_requirements_not_authorized')
        # For an independently authorized task, the original input, task
        # and holds are already bound. Never infer new limits by cutting words
        # out of its text. Keep the explicit stop check below.
        single_task = reviewed_row and not (prior or speaker or reporting) and scope['roles'] == ['task']
        if (not single_task and operation == query
                and set(unresolved_limits(query)) - set(prior) != set(reporting)):
            raise ValueError('task_requirements_not_authorized')
    if any(scope['roles'][i - 1] != 'context' for i in prior):
        raise ValueError('task_requirements_not_authorized')
    if tool in PREDICTION_SKILLS:
        check_prediction_limits(query, tool, prior)
    return permission_text


def check_clause_operands(query, clauses, tool, scope):
    """The original request supplies input values. Only task and input clauses can own them."""
    validate_operation_roles(clauses, tool, scope)
    if tool == 'rag_search':
        return
    from src.agent.contracts.displayed_row import has_prediction_row
    from .decision_inputs import has_explicit_molecule

    active = []
    for clause, role in zip(clauses, scope['roles']):
        if role in ('input', 'task'):
            active.append(clause)
        elif has_explicit_molecule(clause) or has_prediction_row(clause):
            raise ValueError('task_requirements_not_authorized')
    if tool == 'activity_predictor' and len(active) != len(clauses):
        from src.agent.tools.activity_input import (
            requested_activity_endpoint, requested_activity_species, requested_activity_targets,
        )
        # Never rewrite the original tool payload or infer a missing target
        # from background text. Check the same settings with and without it.
        work = ''.join(active)
        from src.activity.request_selection import ActivityModelRequest

        def settings(text):
            # Displaying the default endpoint does not change the prediction.
            return (requested_activity_targets(text), requested_activity_species(text),
                    requested_activity_endpoint(text) or ActivityModelRequest.endpoint)

        if settings(query) != settings(work):
            raise ValueError('task_requirements_not_authorized')


def validate_operation_roles(clauses, tool, scope):
    """Check a blind reading against the server's own clauses and proposed operation."""
    if (not clauses or type(scope) is not dict or set(scope) != {'operation', 'roles'}
            or scope['operation'] != tool):
        raise ValueError('task_requirements_not_authorized')
    roles = scope['roles']
    if (type(roles) is not list or len(roles) != len(clauses) or roles.count('task') != 1
            or any(role not in ('task', 'input', 'context', 'presentation') for role in roles)):
        raise ValueError('task_requirements_not_authorized')


def _unassigned_design_parts(parts, assigned, clause):
    """A named result and the batch it describes can belong to the same fragment."""
    from src.agent.contracts.generation_request import has_generation_intent, molecular_batch_operand

    generation = 'llm_molecular_generator'
    # Only independent confirmation can bind a measurement with no explicit
    # name. Neither a named tool nor the batch can cover another command.
    implicit = assigned.difference(named_analysis_tools(clause), {generation, 'candidate_ranker'})
    remaining = []
    for part in parts:
        if assigned.intersection(named_analysis_tools(part)):
            continue
        if generation in assigned and (has_generation_intent(part) or molecular_batch_operand([part])):
            continue
        remaining.append(part)
    return remaining if len(remaining) > len(implicit) else ()


def _coverage(query, steps, workflow, *, repeated_evaluation=False, non_actions=(), report=None, lookup_source=None,
              bound_card=False, prediction_rows=(), optimization=None, operation_scope=None, design=None):
    """Check all explicit operation families; no ignored trailing demands.

    This does not claim general natural-language understanding. Unknown action
    clauses fail closed, while constraints remain in the immutable original
    query for the existing domain validators/optimization verifier.
    """
    from src.agent.contracts.generation_request import has_generation_intent
    from src.agent.evidence_followup import comparison_tools
    from src.agent.planning.comparison_request import comparison_request
    # Both report bindings verified the partition against this exact question.
    # Use it only for outstanding work, never to rewrite input or permissions.
    work = query
    background = design.background if design else (optimization or {}).get('background_clauses')
    if background:
        from src.agent.contracts.property_ranking_request import design_work
        work = design_work(query, background)
    if report:
        from src.agent.planning.evaluation_request import report_parts
        _, work = report_parts(query, report)
    comparison = report is not None and 'rows' in report
    # Only synchronous callers need the legacy grammar. A reviewed report
    # has already bound its order and measurements to both readings.
    legacy_comparison = () if comparison else comparison_tools(work)
    if legacy_comparison:
        request = comparison_request(work)
        # A display instruction cannot be the only source for an activity step.
        if not request.supported or 'activity_predictor' not in named_analysis_tools(request.obligation_text):
            raise ValueError('uncovered_comparison_obligation')
    positive = positive_intent_text(query)
    tools = {s.tool_name for s in steps}
    if 'llm_molecular_generator' in tools:
        from src.agent.contracts.generation_request import generation_stop_ids
        # A fallback plan has no independently verified change of instruction.
        resumed = design.resume_at if design else (optimization or {}).get('resume_at')
        if resumed is None and generation_stop_ids(request_clauses(query)):
            raise ValueError('request_clarification_required')
    if lookup_source and (lookup_source not in _LOOKUP_TOOLS or tools != {lookup_source}
                          or len(steps) != 1 or workflow != lookup_source):
        raise ValueError('task_requirements_not_authorized')
    if external_operation_requested(query):
        if workflow == 'ordinary_chat' and not steps and not named_analysis_tools(positive) and not has_generation_intent(query):
            raise ExternalOperationReview('unsupported_scientific_request')
        raise ValueError('unsupported_scientific_request')
    from src.agent.contracts.docking_intent import needs_docking_review
    if report is None and needs_docking_review(positive):
        raise UnroutedDocking('docking_consent_required')
    if bound_card and operation_scope is None:
        # Card admission already checked the complete measurement scope, including
        # extra operands and generation requests, against the live selection.
        # Re-reading a field name as a command can invent a generation task.
        return
    # Without an executable plan a topic or verb cannot decide intent.
    # Only the runtime can obtain a reviewed source for this request.
    uncovered = UnroutedRequest if workflow == 'ordinary_chat' and not steps else ValueError
    if report and not comparison:
        # Both readings selected a report on an existing structure. A word
        # such as "structure" cannot request generation on its own. A stated
        # output quantity still needs a plan that can satisfy it.
        from src.agent.contracts.generation_request import parent_design_count
        if parent_design_count(query):
            raise ValueError('uncovered_web_obligation')
    elif 'llm_molecular_generator' not in tools:
        # A bound field is not a new molecular operand. Check for additional
        # generation work outside the fields, keeping the tool input intact.
        remaining = DESCRIPTOR_FIELD.sub(' ', work) if tools == {'property_calculator'} else work
        if (has_generation_intent(remaining) and not target_lookup_result_annotation(remaining)
                or any(has_generation_intent(clause) and not target_lookup_result_annotation(clause)
                       for clause in re.split(r'[;；。\n]', positive_intent_text(remaining)))):
            raise uncovered('uncovered_web_obligation')
    if lookup_source == 'rag_search' and operation_scope is not None:
        # One unchanged search, independently reviewed against every original
        # clause. Topic names alone do not add calculations to this plan.
        if steps[0].input_data != query:
            raise ValueError('task_requirements_not_authorized')
        check_operation_scope(query, lookup_source, operation_scope)
        return
    unrouted_prediction = None
    topics = positive_intent_text(work) if background else positive
    for name in named_analysis_tools(re.sub(r'(?:若|如果)(?:模型或)?数据库不可用', '', topics)):
        if name in tools or name in non_actions:
            continue
        if name == 'candidate_ranker' and (
                comparison or _reverse_display_ranking_covered(positive, tools, workflow)
                or legacy_comparison and workflow == 'comprehensive_evaluation' and tools == set(legacy_comparison)):
            continue
        # Generation adjectives/bounds are not independent calculation calls.
        if 'llm_molecular_generator' in tools and name in {'drug_likeness_assessment', 'property_calculator'}:
            if not re.search(r'(?:计算|评估|calculate|assess)\s*[^;；。]{0,30}(?:' + _PATTERNS[name] + ')', positive, re.I):
                continue
        # A protein identifier and a database mention can refer to the
        # same operation. A legacy route cannot decide which source owns it.
        if name in _LOOKUP_TOOLS and (workflow in _LOOKUP_TOOLS or workflow == 'ordinary_chat'):
            if lookup_source:
                continue
            if single_lookup_subject(query):
                raise LookupScopeRequired('uncovered_web_obligation')
        if not tools and name in PREDICTION_SKILLS and unrouted_prediction is None:
            unrouted_prediction = name
            continue
        raise uncovered('uncovered_web_obligation')
    if operation_scope is not None:
        if len(steps) != 1 or workflow != PREDICTION_SKILLS.get(steps[0].tool_name, steps[0].tool_name):
            raise ValueError('task_requirements_not_authorized')
        check_operation_scope(query, steps[0].tool_name, operation_scope)
        return
    if report is not None or (design and design.complete_scope):
        # Two readings cover the entire question. All named operations,
        # permissions and inputs have been checked above, independently of verbs.
        return
    # Detect later independent imperatives outside the bounded domain catalog.
    action = (r'(?:计算|预测|评估|执行|运行|查询|查找|检索|搜索|处理|制作|生成|设计|优化|筛选|排序|'
              r'calculate\b|predict\b|assess\b|execute\b|run\b|find\b|search\b|make\b|process\b|'
              r'generate\b|design\b|rank\b|screen\b)')
    boundary = (r'[;；。\n]|\band\s+then\b|(?:[，,]|并且|并|然后|以及|\band\b)\s*'
                r'(?=(?:请\s*|please\s+)?' + action + ')')
    parent_sources = tuple(value['source'] for value in optimization['objectives'].values()
                           if type(value) is dict) if optimization else ()
    if design is None:
        unchecked = re.split(boundary, topics, flags=re.I)
    else:
        # Keep Pi's original clause numbers. One clause may bind several
        # actions, but surplus work cannot borrow coverage from another clause.
        unchecked = []
        for text, assigned in zip(request_clauses(query), design.assignments, strict=True):
            positive_clause = positive_intent_text(text)
            parts = [part for part in re.split(boundary, positive_clause, flags=re.I) if part.strip()]
            if not assigned:
                unchecked.extend(parts)
            elif len(parts) > 1:
                unchecked.extend(_unassigned_design_parts(parts, assigned, positive_clause))
    lookup_seen = False
    unbound = False
    bound_rows = ()
    for clause in unchecked:
        clause = clause.strip()
        if not clause:
            continue
        if repeated_evaluation and clause == positive.strip():
            # The whole operation was already interpreted and checked against this
            # read-only workflow. Independent trailing imperatives still need coverage.
            continue
        if re.search(r'生成|设计|优化|全面|综合|降低|提高|改善|\b(?:generat\w*|design|optimi[sz]\w*|comprehensive|lower|higher)\b', clause, re.I):
            continue
        imperative = re.match(r'(?:请)?(?:再|并|然后)?(?:计算|预测|评估|执行|运行|查询|查找|检索|搜索|处理|制作)|(?:please\s+)?(?:calculate|predict|assess|execute|run|find|search|make|process)\b', clause, re.I)
        actions = re.findall(action, clause, re.I)
        single_lookup = len(actions) == 1 and re.fullmatch(LOOKUP_VERB, actions[0], re.I)
        if single_lookup and lookup_source:
            # Pi bound the complete request. A qualifier such as "search scope"
            # is not necessarily a second command. Other work still needs coverage.
            continue
        if single_lookup and (not tools and workflow == 'ordinary_chat'
                              or tools == {'rag_search'} and len(steps) == 1 and steps[0].input_data == query):
            if lookup_seen and imperative:
                raise LookupScopeRequired('uncovered_web_obligation')
            lookup_seen = True
            continue
        if any(re.search(pattern, clause, re.I) for pattern in _PATTERNS.values()):
            continue
        # A single planned lookup already identifies its object. A second imperative
        # or a different identifier must still pass the ordinary coverage checks.
        if (workflow == 'target_database_search' and len(steps) == 1
                and re.search(LOOKUP_VERB, clause, re.I) and len(actions) == 1):
            from src.agent.contracts.target_request import analyze_target_request
            request = analyze_target_request(clause)
            if not request.needs_clarification and request.targets == (steps[0].input_data,):
                continue
            if imperative and single_lookup_subject(query):
                raise LookupScopeRequired('uncovered_web_obligation')
        if imperative:
            # An independently verified goal phrase identifies this operation.
            # It cannot cover a second imperative in this or another clause.
            if len(actions) == 1 and any(source in clause for source in parent_sources):
                continue
            # A compiled prediction covers one operation. The initial Pi
            # selection has no such restriction on how the user phrases it.
            if tools and (not prediction_rows or unbound or len(actions) != 1):
                if workflow == 'molecular_design' and design is None:
                    raise UnroutedRequest('uncovered_web_obligation')
                if (len(steps) == 1 and workflow == PREDICTION_SKILLS.get(steps[0].tool_name)
                        and operation_clauses(query, steps[0].tool_name)):
                    raise UnroutedPrediction(steps[0].tool_name)
                raise ValueError('uncovered_web_obligation')
            unbound = True
            if clause == positive.strip() and len(steps) == 1:
                bound_rows = prediction_rows
    if unbound:
        if not lookup_seen and (rows := implicit_measurement_rows(query, bound_rows=bound_rows)):
            if workflow == 'ordinary_chat':
                raise UnroutedMeasurement(rows)
            if prediction_rows == rows:
                return
        raise uncovered('uncovered_web_obligation')
    if unrouted_prediction:
        raise UnroutedPrediction(unrouted_prediction)
    if lookup_seen and not tools:
        # A complete molecular subject can be an operand for a new calculation
        # or variant. A verb alone cannot require knowledge-base access.
        if workflow == 'ordinary_chat' and len(rows := implicit_measurement_rows(query)) == 1:
            raise UnroutedMeasurement(rows)
        raise LookupScopeRequired('uncovered_web_obligation')


def _prediction_plan(context, tool, selected=None):
    """Bind an atomic prediction to the requested, validated molecules in order."""
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.agent.tools.molecular_input import parse_molecular_smiles
    from .decision_inputs import effective_molecule, has_explicit_molecule

    from src.agent.contracts.displayed_row import (
        descriptor_positions, has_prediction_row, prediction_list_indices,
        prediction_operation_text,
    )

    query = context.query
    operation = prediction_operation_text(query)
    if operation is None:
        raise ValueError('prediction_row_clarification_required')
    operand_query = query
    scope = context.metadata.get('operation_scope')
    scoped = bool(selected and scope and tool in SCOPED_PREDICTORS)
    if scoped:
        # Validate independently before considering a qualified instruction.
        # A proposed tool, a prior setting or an isolated I cannot grant a call.
        check_operation_scope(query, tool, scope)
        if 'speaker' in scope:
            if context.resolved_molecule or 'rows' in selected or has_prediction_row(query):
                raise ValueError('task_requirements_not_authorized')
            operand_query = reviewed_prediction_text(context)
    # A presentation field cannot grant a write. Only the independently
    # confirmed report clauses may explain an otherwise controlled term.
    if (not readonly_operation_text(query, review_limits=scoped,
                                    review_controlled=scoped and 'report_clauses' in scope)
            or not selected and positive_intent_text(operation) != operation):
        raise ValueError('request_clarification_required')
    parser = BaseMolecularTool('web-input', '')
    reference = effective_molecule(context)
    bound_smiles = [reference.canonical_smiles] if reference else None
    if selected and 'rows' in selected:
        rows = selected['rows']
        if reference or type(rows) is not dict or not rows or has_explicit_molecule(query):
            raise ValueError('molecular_input_required')
        # Older sealed requests stored only absolute selected rows.
        count = selected['row_count'] if 'row_count' in selected else max(map(int, rows))
        if type(count) is not int or not 1 <= count <= 100:
            raise ValueError('molecular_input_required')
        # Resolve exclusions and order against the complete display. Row values
        # are data, never prose to splice into the question and parse again.
        positions = descriptor_positions(query, count)
        if set(rows) != {str(i) for i in positions}:
            raise ValueError('molecular_input_required')
        bound_smiles = [rows[str(i)] for i in positions]
        if tool != 'activity_predictor':
            for value in bound_smiles:
                if not isinstance(value, str) or parse_molecular_smiles('SMILES: ' + value, parser) != [value]:
                    raise ValueError('molecular_input_required')
    if bound_smiles is None:
        # Do not crop a reviewed request a second time before binding its inputs.
        molecular_query = operand_query if scoped or not selected else positive_intent_text(operand_query)
    if tool == 'activity_predictor':
        from src.agent.tools.activity_input import parse_activity_input, requested_activity_endpoint
        source = {'query': query, 'smiles': bound_smiles} if bound_smiles is not None else molecular_query
        _, smiles, target = parse_activity_input(source, parser)
        if selected and selected.get('missing_target'):
            # A reviewed quantity request can freeze its input while the user
            # supplies a target. A row, target or other operand cannot be guessed.
            if (target or reference or has_prediction_row(query) or not smiles
                    or operand_query != molecular_query or selected['smiles'] != smiles):
                raise ValueError('task_requirements_not_authorized')
            requested_activity_endpoint(query)
            return _bound_prediction(tool, query, smiles)
        if not target:
            raise ValueError('target_clarification_required')
        requested_activity_endpoint(query)
    elif bound_smiles is not None:
        smiles = bound_smiles
    else:
        if tool == 'reverse_target_predictor':
            from src.agent.routing.reverse_request import reverse_molecular_input_query
            molecular_query = reverse_molecular_input_query(molecular_query)
        if tool == 'admet_predictor':
            smiles = question_smiles(molecular_query, parser)
        else:
            smiles = parse_molecular_smiles(molecular_query, parser)
    # A verified card already bound its ordinal against the original display.
    # Never interpret that ordinal again against the one-element tool input.
    if bound_smiles is None:
        smiles = [smiles[i] for i in prediction_list_indices(query, smiles)]
    if tool == 'reverse_target_predictor' and len(smiles) != 1:
        raise ValueError('request_clarification_required')
    if selected and selected['smiles'] != smiles:
        if has_prediction_row(query):
            raise ValueError('prediction_row_clarification_required')
        raise ValueError('molecular_input_required')
    return _bound_prediction(tool, query, smiles, reference)


def _bound_prediction(tool, query, smiles, reference=None):
    payload = ({'query': query, 'smiles': reference.canonical_smiles if reference else smiles}
               if tool == 'activity_predictor' else '\n'.join(smiles))
    workflow = PREDICTION_SKILLS[tool]
    step_name, output_key = ('admet', 'admet') if tool == 'admet_predictor' else (workflow, 'result')
    return WorkflowPlan(workflow, [WorkflowStep(step_name, tool, payload, output_key=output_key)],
                        {'input_type': 'molecule', 'atomic': True})


def validate_discussion_only(query):
    """Check that an empty plan covers the full request when Pi cannot review intent."""
    _coverage(query, [], 'ordinary_chat')


def unbound_review_scope(query):
    """Constrain abstention and second readings, never select a workflow."""
    from src.agent.contracts.activity_training_request import requests_activity_training
    from src.agent.contracts.consultation_request import mentions_assay_concentration
    from src.agent.contracts.target_request import analyze_target_request
    from src.target_search.exact_pdb import has_pdb_constraint

    target = analyze_target_request(query)
    if (target.explicit or target.unknown or target.targets or has_pdb_constraint(query)
            or mentions_assay_concentration(query) or requests_activity_training(query)
            or InputValidator().analyze_molecular_input(query).potential_smiles):
        return None
    # An unresolved reference or a permission limit can rule out execution.
    # Neither establishes that the user wants an operation in the first place.
    if (target.qualified or readonly_operation_text(query) != query.strip()
            or 'rag_search' in forbidden_analysis_tools(query)):
        return 'discussion'
    topics = set(profile_topics(query))
    if topics:
        return 'lookup' if topics == {'rag_search'} else 'operation'
    try:
        validate_discussion_only(query)
    except LookupScopeRequired:
        return 'lookup'
    except UnroutedRequest:
        return 'operation'
    return 'optional'


def valid_target_batch_fields(fields):
    return (isinstance(fields, list) and bool(fields)
            and all(field in ('identity', 'function', 'experimental', 'structures') for field in fields)
            and len(fields) == len(set(fields)) and not {'experimental', 'structures'}.issubset(fields))


def lookup_accessions(query):
    from src.target_identifiers import ACCESSION_TOKEN
    from src.target_search.remote_clients import _is_uniprot_accession
    return [m[1] for m in ACCESSION_TOKEN.finditer(query) if _is_uniprot_accession(m[1].upper())]


def named_lookup_input(query, *, for_review=False, species_scope=None):
    """Offer explicit names in order. Only a bound request may authorize a lookup."""
    from src.agent.contracts.target_request import analyze_target_request
    from src.agent.scientific_session.decision_inputs import has_explicit_molecule
    from src.agent.tools.activity_input import requested_target_species
    from src.target_identifiers import MAX_TARGET_LOOKUPS, target_mentions
    from src.target_search.exact_pdb import has_pdb_constraint

    original = query
    if species_scope:
        from src.agent.tools.activity_input import reviewed_target_species
        _, query = reviewed_target_species(query, (), species_scope)
    request = analyze_target_request(query)
    ids = lookup_accessions(original)
    if (not 1 <= len(request.targets) <= MAX_TARGET_LOOKUPS or (request.qualified and not for_review)
            or has_pdb_constraint(query) or (not ids and has_explicit_molecule(query))):
        return None
    if ids and not for_review:
        # Only accept a complete, unambiguous pair understood by the tool.
        # Never turn a mixed or malformed request into a name-only lookup.
        from src.agent.tools.target_database_tool import _EXPLICIT_ACCESSION_QUERY, _NAMED_ACCESSION
        if (len(ids) != 1 or len(request.targets) != 1 or not _EXPLICIT_ACCESSION_QUERY.fullmatch(original)
                or not _NAMED_ACCESSION.search(original)):
            return None
    if request.unknown:
        # A comma may end a list and start a sentence. Offer that ambiguity
        # only to the independent batch reviews. Keep separate identifiers,
        # qualifications and anything still unknown inside a clause blocked.
        clauses = request_clauses(query)
        if (len(request.targets) == 1 or len(clauses) < 2
                or any(not word.isalpha() or word.isupper() for word in request.unknown)
                or any(analyze_target_request(clause).unknown for clause in clauses)
                or any(body.strip().isascii() and body.strip() in request.unknown
                       for body, _ in request_clause_parts(query))):
            return None
    work = readonly_operation_text(query, review_limits=True)
    if not work or set(named_analysis_tools(work)) - _LOOKUP_TOOLS:
        return None
    if not for_review and work != query.strip():
        # A mention in a prohibition is still available for discussion. For
        # execution, rebind all names and account for each excluded operation.
        if target_mentions(work) != request.targets:
            return None
        for clause in request_clauses(query):
            if positive_intent_text(clause) != clause:
                denied = forbidden_analysis_tools(clause, positive_descriptor_inputs=True)
                if not denied or denied & _LOOKUP_TOOLS or target_mentions(clause):
                    return None
    if not for_review:
        try:
            requested_target_species(query)
        except ValueError:
            return None
    return request.targets[0] if len(request.targets) == 1 else list(request.targets)


def single_lookup_subject(query):
    subject = named_lookup_input(query)
    return subject if isinstance(subject, str) else None


def prediction_speaker_inputs(query, tool, *, allow_missing_target=False):
    """The chosen tool and the independent structure parser must reproduce every input."""
    rows = speaker_input_rows(query)
    if not rows:
        raise ValueError('molecular_input_required')
    text = speaker_input_candidate(query)
    if tool == 'activity_predictor':
        from src.agent.tools.activity_input import parse_activity_input
        from src.agent.tools.base_tool import BaseMolecularTool
        _, values, target = parse_activity_input(text, BaseMolecularTool('subjects', ''))
        if not target and not allow_missing_target:
            raise ValueError('target_clarification_required')
    elif tool == 'reverse_target_predictor' and len(rows) == 1:
        from src.agent.routing.reverse_request import reverse_subjects
        values = reverse_subjects(text)
    else:
        raise ValueError('task_requirements_not_authorized')
    if tuple(values) != rows or len(request_clauses(text)) != len(request_clauses(query)):
        raise ValueError('molecular_input_required')
    return values, text


def reviewed_prediction_text(context):
    """Rebuild the sealed speaker reading for execution and evidence checks."""
    scope = getattr(context, 'metadata', {}).get('operation_scope')
    if (type(scope) is dict and scope.get('operation') in SCOPED_PREDICTORS
            and scope.get('speaker') is True and context.resolved_molecule is None):
        selected = context.metadata.get('selected_prediction')
        missing = type(selected) is dict and selected.get('missing_target') is True
        return prediction_speaker_inputs(context.query, scope['operation'], allow_missing_target=missing)[1]
    return context.query

def speaker_token_offset(query):
    """Locate a possible first-person token for a separate role decision."""
    from src.system.molecular_input_parser import _MARKER

    if _MARKER.search(query) or re.search(r'[;；\r\n]', query):
        return None
    # An isolated atom, a list member and a quoted value remain authoritative.
    # Do not require a particular auxiliary or command verb in ordinary prose.
    match = re.search(r'(?:^\s*|\b[A-Za-z]{2,}[ \t]+)(I)[ \t]+([a-z]{2,})\b', query)
    if not match or (query[:match.start(1)].strip() and len(re.findall(r'\bI\b', query)) != 1):
        return None
    # When more than one I occurs only the leading speaker is a candidate.
    # Keep every later token, including iodine in a list.
    return match.start(1)


def speaker_input_candidate(query):
    """A possible alternative reading, not permission to discard a structure."""
    offset = speaker_token_offset(query)
    if offset is not None:
        return (query[:offset] + query[offset + 1:].lstrip(' \t')).strip()
    return None


def card_speaker_text(query):
    """Rebuild one possible speaker reading, without dropping a supplied molecule."""
    from .decision_inputs import has_explicit_molecule

    text = speaker_input_candidate(query)
    if (text and has_explicit_molecule(query) and not InputValidator().analyze_molecular_input(query).candidates
            and not profile_topics(query) and implicit_card_measurement(text)):
        return text
    return None


def speaker_input_rows(query, *, source=None, report_rows=()):
    """Match complete fields without promoting a list member to speaker."""
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.agent.utils.validators import ordered_input_match
    from src.system.molecular_input_parser import molecular_question_text

    text = speaker_input_candidate(query)
    if not text:
        return ()
    if source is None:
        source = InputValidator().analyze_molecular_input(query)
    # Full report fields can include structures the prose scanner missed.
    # Require the independent complete parse below to reproduce every row.
    rows = report_rows or source.valid_smiles
    if (source.blocks_execution or not rows or not set(source.valid_smiles) <= set(rows)
            or (len(rows) == 1 or not report_rows) and any(len(row) < 2 for row in rows)):
        return ()
    # Never collapse an ordered pair, or two atoms separated only by
    # one word at the end of the question, into a single molecule.
    if (ordered_input_match(query, ('I', rows[0]))
            or re.search(r'\bI\s+\S+\s+' + re.escape(rows[0]) + r'[?!]?\s*$', query)):
        return ()
    try:
        values = question_smiles(molecular_question_text(text), BaseMolecularTool('subjects', ''))
    except ValueError:
        return ()
    return rows if tuple(values) == rows else ()


def parent_role_candidate(query, *, source=None):
    """Offer a literal for review, never a correction to a calculator's input."""
    from src.agent.contracts.target_request import parent_target_text
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.system.molecular_input_parser import _MARKER, molecular_question_text

    if _MARKER.search(query):
        return None
    if source is None:
        source = InputValidator().analyze_molecular_input(query)
    if source.blocks_execution or len(source.valid_smiles) != 1:
        return None
    parent, = source.valid_smiles
    if speaker_input_rows(query, source=source):
        return parent
    if len(parent) < 2 or parent_target_text(query, parent) == query:
        return None
    try:
        rows = question_smiles(molecular_question_text(query), BaseMolecularTool('parent', ''))
    except ValueError:
        return None
    return parent if rows == [parent] else None


def _parent_design(context, proposal, allowed):
    """Rebuild the proposed operation without trusting model-supplied structures or counts."""
    from src.agent.contracts.concept_request import parent_design_restricted
    from src.agent.contracts.generation_request import DEFAULT_GENERATION_COUNT, parent_design_count
    from src.agent.utils.validators import InputValidator

    query = context.query
    source = InputValidator().analyze_molecular_input(query)
    card = context.resolved_molecule
    literal = None if card else parent_role_candidate(query, source=source)
    fields = {'operation', 'parent_id', 'count', 'checks', 'objectives'}
    current = query
    if type(proposal) is not dict:
        raise ValueError('task_requirements_not_authorized')
    resume = 'resume_at' in proposal or parent_design_restricted(query)
    if resume or 'background_clauses' in proposal or controlled_operation_requested(query):
        from src.agent.contracts.property_ranking_request import design_work, valid_design_background
        from src.agent.planning.evaluation_request import report_matches_review
        question = query
        if 'reviewed_card_question' in context.metadata:
            from src.target_identifiers import canonical_target_identifier
            question = context.metadata['reviewed_card_question']
            original, _, target = query.rpartition('\n靶点: ')
            if not card or original != question or canonical_target_identifier(target) != target:
                raise ValueError('task_requirements_not_authorized')
        expected = dict(source=question, prerequisites=[])
        if resume:
            scope = proposal.get('scope')
            if (type(proposal.get('resume_at')) is not int or type(scope) is not dict
                    or type(scope.get('resume_at')) is not int):
                raise ValueError('task_requirements_not_authorized')
            fields.add('resume_at')
            expected['resume_at'] = proposal['resume_at']
        background = proposal.get('background_clauses')
        if (not valid_design_background(request_clauses(question), background, resume_at=expected.get('resume_at'))
                or not report_matches_review(question, proposal, proposal.get('scope'), **expected)):
            raise ValueError('task_requirements_not_authorized')
        if resume:
            current = design_work(query, background)
        fields.update({'background_clauses', 'scope'})
    if literal:
        fields.add('parent_literal')
    if (source.blocks_execution or (source.potential_smiles if card else len(source.valid_smiles) != 1)
            or set(proposal) != fields or proposal.get('parent_literal') != literal
            or proposal['operation'] != 'optimize' or proposal['parent_id'] != ('card' if card else 'input')
            or type(proposal['count']) is not int
            or proposal['count'] != parent_design_count(current, context.metadata.get('requested_count'),
                                                        default=DEFAULT_GENERATION_COUNT)):
        raise ValueError('task_requirements_not_authorized')
    from src.agent.tools.lead_optimization_verifier import LeadOptimizationVerifier
    objectives = proposal['objectives']
    checks = proposal['checks']
    if (type(checks) is not list or any(type(tool) is not str for tool in checks)
            or len(set(checks)) != len(checks)
            or not set(checks) <= {'activity_predictor', 'admet_predictor'} & allowed):
        raise ValueError('task_requirements_not_authorized')
    # Pi independently confirmed the checks. Validate the evidence each goal
    # needs instead of asking users to name the provider of that evidence.
    if type(objectives) is not dict or LeadOptimizationVerifier.parse_objectives(
            query, reviewed=objectives, checks=checks, background=proposal.get('background_clauses'),
            resume_at=proposal.get('resume_at'))[1]:
        raise ValueError('request_clarification_required')
    if any(tool not in checks for metric, tool in LeadOptimizationVerifier.predictors.items()
           if metric in objectives):
        raise ValueError('task_requirements_not_authorized')
    for tool in checks:
        validate_prediction_controls(query, PREDICTION_SKILLS[tool])
    return frozenset(checks), literal, current


def _compile_table_prediction(context, allowed):
    """Recreate one independently authorized step without routing the request again."""
    from src.agent.contracts.table_reference import authorized_row_task
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.agent.tools.molecular_input import parse_molecular_smiles
    from .decision_inputs import has_explicit_molecule

    meta = context.metadata
    if (context.active_skill or context.resolved_molecule or meta.keys() - {
            'capabilities', 'decision_input_max_chars', 'decision_history_max_chars',
            'decision_output_limit', 'rag_count', 'selected_prediction', 'row_authority',
            'operation_scope', 'requested_count'}):
        raise ValueError('task_requirements_not_authorized')
    query, selected = context.query, meta.get('selected_prediction')
    proof = meta['row_authority']
    if authorized_row_task(selected, proof) != query:
        raise ValueError('task_requirements_not_authorized')
    tool = selected['tool']
    if (tool not in PREDICTION_SKILLS or tool not in allowed
            or proof.get('source') != 'message' and has_explicit_molecule(proof['original'])):
        raise ValueError('task_requirements_not_authorized')
    scope = meta.get('operation_scope')
    if tool in SCOPED_PREDICTORS or scope is not None or proof.get('held_operations'):
        if type(scope) is not dict or 'speaker' in scope:
            raise ValueError('task_requirements_not_authorized')
        check_operation_scope(query, tool, scope, reviewed_row=True)
    else:
        check_prediction_limits(query, tool)

    # Scientific options and structures still have to be valid for this exact tool.
    workflow = PREDICTION_SKILLS[tool]
    # Do not trim an approved task again. Truncation would hide requested
    # custom settings, unsupported thresholds or a conflicting target.
    validate_prediction_controls(query, workflow, operation_scope=scope, bound_task=True)
    parser = BaseMolecularTool('web-input', '')
    values = selected['smiles']
    if tool == 'activity_predictor':
        from src.agent.tools.activity_input import parse_activity_input, requested_activity_endpoint
        _, actual, target = parse_activity_input({'query': query, 'smiles': values}, parser)
        if not target:
            raise ValueError('target_clarification_required')
        requested_activity_endpoint(query)
    else:
        actual = parse_molecular_smiles('SMILES: ' + values[0], parser)
    if actual != values:
        raise ValueError('molecular_input_required')
    plan = _bound_prediction(tool, query, values)
    compiled = PlanCompiler().compile(plan, WorkflowCatalog().require(workflow))
    return _seal_web_plan(context_value(context), compiled.plan, compiled.dependencies, WEB_TOOLS - {tool})


def compile_web_requirements(context, *, allowed_tools, review_unbound=False):
    """Build a sealed plan using only existing deterministic planning functions."""
    original = context_value(context)
    allowed = _names(allowed_tools)
    if not context.query.strip() or not 0 <= context.temperature <= 2 or not math.isfinite(context.temperature):
        raise ValueError(_ERROR)
    caps = context.metadata.get('capabilities', {})
    if type(caps) is not dict or any(type(caps.get(k, True)) is not bool for k in ('scientific_tools', 'rag')):
        raise ValueError(_ERROR)
    if not caps.get('scientific_tools', True):
        allowed &= {'rag_search'}
    if not caps.get('rag', True):
        allowed -= {'rag_search'}
    scope = context.metadata.get('operation_scope')
    if type(scope) is dict and 'lookup_roles' in scope:
        return _compile_structure_lookup(context, allowed)
    if 'row_authority' in context.metadata:
        return _compile_table_prediction(context, allowed)
    consultation = context.metadata.get('tool_free_consultation') is True
    if consultation and (context.active_skill or allowed or caps.get('scientific_tools', True)
                         or caps.get('rag', True)):
        raise ValueError('task_requirements_not_authorized')
    pending = (_names(context.metadata.get('molecular_clarification_tools', ()))
               if context.metadata.get('allow_molecular_clarification') is True else frozenset())
    catalog = WorkflowCatalog()
    policy = catalog.get(context.active_skill) if context.active_skill else None
    selected = context.metadata.get('selected_prediction')
    card_tools = context.metadata.get('reviewed_card_tools')
    if card_tools is None and context.metadata.get('reviewed_card_tool') is not None:
        card_tools = [context.metadata['reviewed_card_tool']]
    accessions = context.metadata.get('selected_target_accessions')
    identifier = context.metadata.get('selected_target_identifier')
    role_review = context.metadata.get('target_role_review')
    if role_review is not None and identifier is None:
        raise ValueError('task_requirements_not_authorized')
    if identifier is not None:
        fields = context.metadata.get('target_view_fields')
        scope = context.metadata.get('target_species_scope')
        if accessions is not None or context.resolved_molecule is not None or not fields:
            raise ValueError('task_requirements_not_authorized')
        if role_review is not None:
            from src.agent.contracts.target_lookup import checked_named_selection
            verified, _ = checked_named_selection(context.query, fields, scope, role_review)
        elif isinstance(identifier, dict):
            from src.agent.contracts.target_lookup import checked_structure_input
            verified = checked_structure_input(context.query, identifier, fields, scope)
        else:
            verified = named_lookup_input(context.query, species_scope=scope)
        if identifier != verified or isinstance(identifier, list) and not valid_target_batch_fields(fields):
            raise ValueError('task_requirements_not_authorized')
    lookup_input = identifier if identifier is not None else accessions
    if identifier is not None and lookup_accessions(context.query):
        # The tool checks both the accession and gene on the returned row.
        lookup_input = context.query
    evaluation = report = None
    report_background = set()
    if 'reviewed_evaluation' in context.metadata:
        from src.agent.planning.evaluation_request import evaluation_inputs
        inputs = evaluation_inputs(context.query, allowed, card=context.resolved_molecule)
        report = context.metadata['reviewed_evaluation']
        evaluation = inputs.bind(report) if inputs else None
        if (not evaluation or context.active_skill or consultation
                or card_tools is not None or pending or selected is not None or lookup_input is not None
                or {'reviewed_design', 'reviewed_comparison', 'reviewed_optimization'}.intersection(context.metadata)):
            raise ValueError('task_requirements_not_authorized')
        if len(evaluation) == 1 and evaluation[0] in PREDICTION_SKILLS:
            policy = catalog.require(PREDICTION_SKILLS[evaluation[0]])
        else:
            policy = catalog.require('comprehensive_evaluation')
    comparison = None
    if 'reviewed_comparison' in context.metadata:
        from src.agent.planning.comparison_request import comparison_inputs
        inputs = comparison_inputs(context.query, allowed)
        report = context.metadata['reviewed_comparison']
        comparison = inputs.bind(report) if inputs else None
        if (not comparison or context.active_skill or context.resolved_molecule or consultation or card_tools is not None
                or pending or selected is not None or lookup_input is not None or 'reviewed_design' in context.metadata):
            raise ValueError('task_requirements_not_authorized')
        validate_prediction_controls(context.query, 'activity_prediction', reviewed_comparison=True)
        # Every reviewed comparison uses the same canonical batch. Changing
        # display order must never change the structures sent to a tool.
        policy = catalog.require('comprehensive_evaluation')
    scoped_report = bool(report and 'permission' in report['review'])
    if (comparison or evaluation) and not scoped_report:
        # Both bindings have verified the exact complement of the calculation clauses.
        # Keep unrelated obligations (e.g. retrieval or ranking) in the coverage check.
        from src.agent.planning.evaluation_request import evaluation_topics
        report_background = evaluation_topics(context.query) - set(comparison or evaluation)
    design = None
    if 'reviewed_design' in context.metadata:
        from src.agent.contracts.property_ranking_request import design_inputs
        inputs = design_inputs(context.query, context.metadata.get('requested_count'),
                               reviewed=context.metadata['reviewed_design'])
        if (not inputs or context.active_skill or consultation or context.resolved_molecule
                or card_tools is not None or pending or selected is not None or lookup_input is not None):
            raise ValueError('task_requirements_not_authorized')
        design = inputs.bind(context.metadata['reviewed_design'])
        if design is None:
            raise ValueError('task_requirements_not_authorized')
        for predictor in design.analyses.intersection(PREDICTION_SKILLS):
            validate_prediction_controls(context.query, PREDICTION_SKILLS[predictor])
        policy = catalog.require('target_driven_design' if inputs.target else 'molecular_design')
    parent_literal = None
    execution_query = context.query
    if design and design.resume_at is not None:
        from src.agent.contracts.property_ranking_request import design_work
        execution_query = design_work(context.query, design.background)
    optimization = context.metadata.get('reviewed_optimization')
    if optimization is not None:
        if (policy or context.active_skill or consultation or card_tools is not None or pending
                or selected is not None or lookup_input is not None):
            raise ValueError('task_requirements_not_authorized')
        checks, parent_literal, execution_query = _parent_design(context, optimization, allowed)
        policy = catalog.require('hit_to_lead_optimization')
    coverage_query = card_query = context.query
    card_scope = context.metadata.get('reviewed_card_scope')
    if card_scope is not None:
        from src.agent.contracts.measurement_scope import CardMeasurement
        if (not isinstance(card_scope, dict) or set(card_scope) != {'count', 'selected', 'decision'}
                or card_tools != ['property_calculator']
                or any(key in context.metadata for key in ('reviewed_card_background', 'reviewed_card_speaker',
                                                            'operation_scope', 'repeat_evaluation'))):
            raise ValueError('task_requirements_not_authorized')
        measurement = CardMeasurement.bind(context.query, card_scope['decision'],
                                           count=card_scope['count'], selected=card_scope['selected'])
        if list(measurement.metrics) != context.metadata.get('reviewed_card_metrics'):
            raise ValueError('task_requirements_not_authorized')
    measured_card = 'reviewed_card_metrics' in context.metadata
    if measured_card and card_tools is None:
        raise ValueError('task_requirements_not_authorized')
    if 'reviewed_card_speaker' in context.metadata:
        card_query = card_speaker_text(context.query)
        if (context.metadata['reviewed_card_speaker'] is not True or not card_query
                or not isinstance(card_tools, list) or (not measured_card and len(card_tools) != 1)):
            raise ValueError('task_requirements_not_authorized')
    if card_tools is not None:
        if (context.resolved_molecule is None or context.active_skill or consultation or pending
                or selected is not None or lookup_input is not None
                or not isinstance(card_tools, list) or not card_tools
                or any(t not in PROFILE_TOOLS or t not in allowed for t in card_tools)):
            raise ValueError('task_requirements_not_authorized')
        ids = context.metadata.get('reviewed_card_background', [])
        metrics = context.metadata.get('reviewed_card_metrics')
        if measured_card and type(metrics) is not list:
            raise ValueError('task_requirements_not_authorized')
        if card_scope is not None:
            coverage_query = measurement.measure
        elif measured_card and ids == []:
            validate_card_measurements(card_query, card_tools, metrics)
        else:
            work = card_operation_text(card_query, card_tools, ids, metrics=metrics)
            if ids:
                coverage_query = work
        # Keep the reference-bound planner and dispatch checks. A reviewed
        # card must not be routed a second time or grow into the full bundle.
        policy = catalog.require('admet_assessment')
    pending_profile = bool(pending) and pending.issubset(PROFILE_TOOLS)
    if pending_profile or pending == {'activity_predictor'}:
        # A validated empty input has a frozen tool list. Do not classify the
        # question again or let the profile template add a second analysis.
        if (context.resolved_molecule or context.active_skill or consultation
                or selected is not None or lookup_input is not None or not pending <= allowed):
            raise ValueError('task_requirements_not_authorized')
        policy = catalog.require('admet_assessment' if pending_profile else 'activity_prediction')
    if lookup_input is not None:
        if selected is not None or consultation or context.active_skill or 'target_database_search' not in allowed:
            raise ValueError('task_requirements_not_authorized')
        policy = catalog.require('target_database_search')
    if selected is not None:
        if (type(selected) is not dict or set(selected) not in (
                {'tool', 'smiles'}, {'tool', 'smiles', 'rows'}, {'tool', 'smiles', 'rows', 'row_count'},
                {'tool', 'smiles', 'missing_target'})
                or selected['tool'] not in PREDICTION_SKILLS or selected['tool'] not in allowed
                or consultation or context.active_skill):
            raise ValueError('task_requirements_not_authorized')
        if 'missing_target' in selected and (selected['missing_target'] is not True
                                             or selected['tool'] != 'activity_predictor'
                                             or context.resolved_molecule):
            raise ValueError('task_requirements_not_authorized')
        policy = catalog.require(PREDICTION_SKILLS[selected['tool']])
    if context.active_skill and policy is None:
        raise ValueError('unsupported_scientific_request')
    # A reviewed source is bound before the synchronous fallback. Replaying
    # the receipt must not infer a different action from the search topic.
    scoped_lookup = False
    if 'selected_local_lookup' in context.metadata:
        search_scope = context.metadata.get('operation_scope')
        scoped_lookup = search_scope is not None
        lookup_smiles = search_scope.get('lookup_smiles') if type(search_scope) is dict else None
        speaker = type(search_scope) is dict and search_scope.get('speaker') is True
        if (context.metadata['selected_local_lookup'] is not True or policy is not None or consultation
                or pending or context.metadata.get('repeat_evaluation') or 'target_view_fields' in context.metadata
                or context.resolved_molecule
                or not local_lookup_candidate(context.query, lookup_smiles=lookup_smiles, speaker=speaker)
                or competing_index_topic(context.query) and not scoped_lookup):
            raise ValueError('task_requirements_not_authorized')
        policy = catalog.require('rag_search')
    explanation = consultation or (policy is None and _concept_explanation(context.query))
    from src.agent.planning.composite_request import (
        parse_target_structure_molecule_request,
    )
    bare_structure = False
    if policy is None and not explanation and not context.resolved_molecule:
        # An exact SMILES is the Web's similarity-search input. A molecular
        # prefix cannot hide more work, and disabling RAG cannot select a tool.
        molecular_input = InputValidator().analyze_molecular_input(context.query)
        bare_structure = (not molecular_input.blocks_execution
                          and molecular_input.valid_smiles == (context.query.strip(),))
    defer_descriptor = False
    if bare_structure:
        if caps.get('rag', True):
            policy = catalog.require('rag_search')
    elif policy is None and not explanation and parse_target_structure_molecule_request(context.query) is not None:
        policy = catalog.require('target_structure_molecule_analysis')
    elif review_unbound and policy is None and not explanation and not context.resolved_molecule:
        # A live, unbound turn has exhausted the verified input offers. A
        # routing guess cannot supply a missing operand or veto a discussion.
        raise UnboundOperationReview()
    elif policy is None and not explanation and (
            allowed or context.resolved_molecule or unbound_review_scope(context.query) != 'optional'):
        # A closed, unbound chat needs no routing suggestion. Full request
        # coverage is still checked below, including when rebuilding a receipt.
        from src.agent.router import SkillRouter
        # A confirmed server identity supplies the molecular subject for
        # routing just as it does for TaskPlanner. Keep the original request
        # unchanged in the sealed requirements and never read model history.
        routing_query = (context.resolved_molecule.routing_query(context.query)
                         if context.resolved_molecule is not None else context.query)
        from src.agent.routing.reverse_request import reverse_prediction_candidate
        decision = SkillRouter(catalog).decide(routing_query, llm=None)
        policy = catalog.get(decision.selected_skill) if decision.selected_skill else None
        if (policy is None and decision.reasons == ['target_reference_required']
                and reverse_prediction_candidate(routing_query)):
            # A display rank can refer to the requested prediction. Compile the
            # original input for Pi review without rewriting it as a command.
            policy = catalog.require('reverse_target_prediction')
        if (not context.resolved_molecule and (policy is None or policy.name == 'admet_assessment')
                and single_descriptor_topic(routing_query)):
            policy, defer_descriptor = None, True
        if policy is not None and policy.name == 'activity_prediction':
            from src.agent.contracts.generation_request import has_generation_intent
            molecular_input = InputValidator().analyze_molecular_input(routing_query)
            if (molecular_input.valid_smiles and not molecular_input.blocks_execution
                    and has_generation_intent(routing_query)
                    and re.search(r'优化|hit-to-lead|lead optimization|optimi[sz]e',
                                  positive_intent_text(routing_query), re.I)):
                policy = catalog.require('hit_to_lead_optimization')
        if decision.requires_confirmation:
            if 'target_clarification_required' in decision.reasons:
                raise ValueError('target_clarification_required')
        if (policy is None and not defer_descriptor and decision.requires_confirmation
                and decision.reasons != ['Routing confidence is below the execution threshold']):
            raise ValueError('request_clarification_required')
    positive_descriptors = (not context.active_skill and not context.resolved_molecule and policy is not None
                            and policy.name == 'admet_assessment' and selected is None and not report)
    # An explanation has no callable tools. Its subject cannot conflict with
    # a ban on running that analysis. A deferred measurement still needs the
    # ordinary checks when Pi selects a tool.
    scope = context.metadata.get('operation_scope')
    if scope is not None and (report or type(scope) is not dict):
        raise ValueError('task_requirements_not_authorized')
    if report:
        # Both readings are bound to the original question and inputs above.
        # The receipt may never add any other tool on compilation or replay.
        forbidden = WEB_TOOLS.difference(comparison or evaluation)
    elif card_scope is not None:
        # Only the independently verified operation may be proposed, including on replay.
        forbidden = WEB_TOOLS.difference(card_tools)
    elif design is not None and design.complete_scope and design.analyses:
        # Generation alone does not determine whether a lookup is needed.
        # bind() checked the original source, every clause, target, count and
        # independent permission reading. Reuse that exact set also on replay.
        approved = design.analyses | {'llm_molecular_generator'}
        if inputs.target:
            approved |= {'target_database_search'}
        forbidden = WEB_TOOLS.difference(approved)
    else:
        # A selected tool or a dictionary of clause roles alone is not
        # authority for all the operands and options of a workflow.
        permission_text = execution_query
        if selected and scope and 'past_limits' in scope:
            permission_text = check_operation_scope(context.query, selected['tool'], scope)
        forbidden = WEB_TOOLS if explanation else forbidden_analysis_tools(
            permission_text, positive_descriptor_inputs=positive_descriptors,
            legacy_activity=(policy is not None and policy.name == 'activity_prediction'
                             and not (context.active_skill or selected or scope or report or context.resolved_molecule)))
    if design is not None:
        forbidden |= design.excluded
    if (not context.active_skill and policy is not None and policy.name == 'target_driven_design'
            and {'activity_predictor', 'admet_predictor'} <= forbidden):
        analyses = design.analyses if design is not None else named_analysis_tools(positive_intent_text(context.query))
        if not analyses:
            policy = catalog.require('molecular_design')
    if policy is None:
        if 'operation_scope' in context.metadata:
            raise ValueError('task_requirements_not_authorized')
        if not (explanation or defer_descriptor):
            validate_discussion_only(context.query)
        plan = WorkflowPlan('ordinary_chat', [], {})
        dependencies = {}
    else:
        if policy.name == 'docking_simulation':
            raise UnroutedDocking('docking_consent_required')
        if not report and policy.name in PREDICTION_SKILLS.values():
            validate_prediction_controls(context.query, policy.name,
                operation_scope=scope,
                offer_review=not (context.active_skill or selected or pending or design or card_tools))
        if selected and scope and scope.get('prior_settings'):
            # Both the selection and the independent role check must put the
            # competing prediction wholly in the past. Keep every argument
            # and permission check on the original question.
            from src.agent.planning.evaluation_request import evaluation_topics, report_covers
            topics = evaluation_topics(context.query)
            omitted = topics - {selected['tool']}
            if omitted and omitted <= PREDICTION_SKILLS.keys():
                partition = dict(tools=[selected['tool']], background_clauses=scope['prior_settings'])
                if report_covers(context.query, partition, topics):
                    report_background = omitted
        from src.agent.contracts.generation_request import preflight_generation_request
        preflight_generation_request(context.query, design.count if design else context.metadata.get('requested_count'),
            count_supplied=design is not None or 'requested_count' in context.metadata,
            active_molecular_skill='llm_molecular_generator' in policy.allowed_tools)
        from src.agent.contracts.displayed_row import has_prediction_row
        if lookup_input is not None:
            # Server-issued slots already identify each subject. Keep the original
            # question for coverage, species and resolution checks in the binding.
            plan = WorkflowPlan('target_database_search', [WorkflowStep('target_database_search',
                'target_database_search', lookup_input, output_key='result')], {'input_type': 'target_hint', 'atomic': True})
        elif selected:
            plan = _prediction_plan(context, selected['tool'], selected)
        elif policy.name == 'activity_prediction' and scope and 'speaker' in scope:
            if context.resolved_molecule or has_prediction_row(context.query):
                raise ValueError('task_requirements_not_authorized')
            values, _ = prediction_speaker_inputs(context.query, 'activity_predictor')
            plan = _bound_prediction('activity_predictor', context.query, values)
        elif design is not None:
            lookup_target = inputs.target if policy.name == 'target_driven_design' else None
            plan = TaskPlanner().bound_design_plan(
                execution_query, {'requested_count': design.count}, lookup_target=lookup_target,
                analyses=design.analyses, return_count=design.return_count)
        elif evaluation is not None:
            # The report already bound the exact input and predictor settings.
            # Parsing negation-stripped prose a second time can invent a molecular field.
            if policy.name == 'comprehensive_evaluation':
                plan = inputs.plan(evaluation)
            else:
                plan = _bound_prediction(evaluation[0], inputs.query, [inputs.smiles], inputs.card)
        elif comparison is not None:
            plan = TaskPlanner.comparison_plan(context.query, inputs.smiles, comparison,
                context.metadata['reviewed_comparison']['order'])
        elif card_tools or pending_profile:
            from src.agent.planning.step_templates import admet_steps
            tools = card_tools or list(context.metadata['molecular_clarification_tools'])
            subject = context.resolved_molecule.canonical_smiles if card_tools else context.query
            steps = admet_steps(subject, include_admet='admet_predictor' in tools)
            steps = [replace(step, required=True, continue_on_error=False)
                     for step in steps if step.tool_name in tools]
            if [step.tool_name for step in steps] != tools:
                raise ValueError('task_requirements_not_authorized')
            plan = WorkflowPlan(policy.name, steps, {'input_type': 'molecule'})
        elif (not context.active_skill and policy.name in PREDICTION_SKILLS.values()
              and (policy.name == 'activity_prediction' and expand_labeled_comparison(context.query) != context.query
                   or has_prediction_row(context.query)
                   and len(InputValidator().analyze_molecular_input(context.query).valid_smiles) > 1)):
            tool = next(name for name, skill in PREDICTION_SKILLS.items() if skill == policy.name)
            plan = _prediction_plan(context, tool)
        else:
            work_query = execution_query
            # A resumed molecular input binds against the original step query.
            if (not context.active_skill and policy.name == 'admet_assessment'
                    and context.metadata.get('allow_molecular_clarification') is not True):
                work_query = positive_intent_text(context.query)
            metadata = context.metadata
            if optimization is not None:
                metadata = {**metadata, 'requested_count': optimization['count']}
            work = replace(context, active_skill=policy.name, query=work_query, metadata=metadata)
            plan = TaskPlanner().plan(work, parent_literal=parent_literal)
        repeated_evaluation = (policy.name == 'comprehensive_evaluation'
                               and bool(context.metadata.get('repeat_evaluation')))
        if repeated_evaluation:
            reference = context.resolved_molecule
            values = ((reference.canonical_smiles,) if reference
                      else InputValidator().analyze_molecular_input(context.query).valid_smiles)
            if len(values) != 1:
                raise ValueError('molecular_input_required')
            from src.agent.tools.activity_input import evaluation_activity_query
            activity_query = evaluation_activity_query(context.query, None if reference else values[0])
            # Only the target parser needs a disambiguated view. Coverage and
            # the sealed request still see the original question.
            plan.steps = [replace(step, input_data=(
                {'smiles': values[0], 'query': activity_query} if step.tool_name == 'activity_predictor' else values[0]))
                if not (step.input_from or step.input_binding) else step for step in plan.steps]
        if not plan.steps:
            raise ValueError(plan.metadata.get('reason', 'request_clarification_required'))
        positive = None if report else positive_intent_text(context.query)
        explicit_descriptors = (not report and DESCRIPTOR_FIELD.search(positive)
                                and not re.search(r'全面|综合|\bcomprehensive\b', positive, re.I))
        if (not (report or selected or card_tools or pending_profile or context.active_skill) and plan.workflow_name == 'admet_assessment'
                and (re.search(_PATTERNS['admet_predictor'], positive, re.I) or explicit_descriptors)):
            plan.steps = [replace(step, required=True, continue_on_error=False)
                          if step.tool_name == 'admet_predictor' else step
                          for step in plan.steps
                          if step.tool_name == 'admet_predictor'
                          or re.search(_PATTERNS[step.tool_name],
                                       _property_intent_text(positive) if step.tool_name == 'property_calculator' else positive,
                                       re.I)]
        # An empty reviewed set ends at generation. Only a missing plan
        # leaves the default template intact for legacy callers.
        design_tools = design.analyses if design is not None else None
        if design is None and policy.name == 'target_driven_design':
            from src.agent.contracts.property_ranking_request import design_analysis_tools
            legacy = design_analysis_tools(context.query)
            if legacy and (not context.active_skill or 'candidate_ranker' in legacy):
                design_tools = legacy
        if design_tools is not None:
            plan.steps = [s for s in plan.steps if s.tool_name in design_tools or
                          s.tool_name in ('target_database_search', 'llm_molecular_generator')]
        if design_tools and 'candidate_ranker' in design_tools:
            # Bind the requested evidence and rank the full generated batch.
            # A template's optional output cannot refer to an unrequested step.
            if design is None:
                plan.metadata['docking_top_n'] = plan.metadata['requested_count']
            rank = plan.steps[-1]
            predictors = tuple(s.output_key for s in plan.steps if s.tool_name in PREDICTION_SKILLS)
            metadata = dict(rank.metadata, docking_top_n=plan.metadata['docking_top_n'],
                            workflow_output_keys=('molecules', 'properties', *predictors),
                            workflow_optional_output_keys=predictors,
                            required_evidence=['properties', *predictors])
            keys = ('docking_top_n', 'target', 'endpoint', 'units', 'required_evidence')
            if not predictors:
                metadata['ranking_scope'] = 'properties_only'
                keys += ('ranking_scope',)
            plan.steps[-1] = replace(rank, metadata={**metadata, 'workflow_metadata_keys': keys})
        if (design is None and plan.workflow_name == 'molecular_design'
                and not any(s.tool_name == 'property_calculator' for s in plan.steps)
                and 'property_calculator' not in forbidden
                and re.search(r'(?:计算|评估|calculate|assess)\s*[^;；。]{0,30}(?:' + _PATTERNS['property_calculator'] + ')',
                              positive_intent_text(context.query), re.I)):
            # The legacy planner adds this exact bound step for numeric bounds.
            # Explicit calculation is the same obligation, not an opaque tool.
            from src.agent.planning.step_templates import molecular_design_steps
            plan.steps.insert(1, molecular_design_steps(plan.steps[0].input_data, include_properties=True)[1])
            plan.metadata['atomic'] = False
        if (design is None and plan.workflow_name == 'target_driven_design' and extract_top_n(positive, default=0)
                and any(s.tool_name == 'activity_predictor' for s in plan.steps)
                and not re.search(_PATTERNS['activity_predictor'], positive, re.I)):
            from src.activity.family_contract import resolve_activity_family
            target = plan.metadata['target_hint']
            try:
                resolve_activity_family(target)
            except ValueError:
                plan.metadata['unsupported_activity_target'] = target
                plan.steps = [s for s in plan.steps if s.tool_name != 'activity_predictor']
                rank = plan.steps[-1]
                if rank.tool_name == 'candidate_ranker':
                    metadata = dict(rank.metadata)
                    for key in ('workflow_output_keys', 'workflow_optional_output_keys'):
                        metadata[key] = tuple(output for output in metadata[key] if output != 'activity')
                    if not metadata.get('required_evidence'):
                        metadata['required_evidence'] = ['properties']
                        metadata['workflow_metadata_keys'] += ('required_evidence',)
                    plan.steps[-1] = replace(rank, metadata=metadata)
        if plan.workflow_name == 'hit_to_lead_optimization':
            if optimization is not None:
                plan.steps = [s for s in plan.steps if s.tool_name not in PREDICTION_SKILLS or s.tool_name in checks]
            elif not context.active_skill and not re.search(_PATTERNS['activity_predictor'], positive, re.I):
                plan.steps = [s for s in plan.steps if s.tool_name != 'activity_predictor']
            outputs = {step.output_key for step in plan.steps if step.output_key}
            verified = {}
            if optimization is not None:
                verified.update(reviewed_objectives=optimization['objectives'], reviewed_checks=optimization['checks'])
                if 'background_clauses' in optimization:
                    verified['reviewed_background'] = optimization['background_clauses']
                if 'resume_at' in optimization:
                    verified['reviewed_resume_at'] = optimization['resume_at']
                verified['workflow_metadata_keys'] = tuple(verified)
            plan.steps = [replace(step, metadata={**step.metadata, **verified,
                'workflow_output_keys': tuple(key for key in step.metadata['workflow_output_keys'] if key in outputs),
                'workflow_optional_output_keys': tuple(key for key in step.metadata['workflow_optional_output_keys'] if key in outputs)})
                if step.tool_name == 'lead_optimization_verifier' else step for step in plan.steps]
        # A template is not independent permission for the remainder of a
        # conflicting plan. Never turn a veto into a different workflow.
        if any(s.tool_name in forbidden for s in plan.steps):
            raise ValueError('request_clarification_required')
        if context.metadata.get('allow_molecular_clarification') is True and not pending_profile:
            # Other workflows also keep only their frozen missing-input steps.
            if not pending or not pending <= {s.tool_name for s in plan.steps}:
                raise ValueError('request_clarification_required')
            plan.steps = [s for s in plan.steps if s.tool_name in pending]
        if not plan.steps:
            raise ValueError('request_clarification_required')
        for step in plan.steps:
            # Raw Web admission has no preselected workflow. Explicit domain
            # contexts may still model a missing-input clarification, whose
            # resolver prevents dispatch until that input has been supplied.
            # Generated candidates are supplied by their declared dependency;
            # selected references are already bound by TaskPlanner. A raw
            # molecule-based step needs its own valid structure, never a
            # chemical name or a structure borrowed from chat history.
            if (not context.active_skill and step.tool_name == 'activity_predictor'
                    and not (step.input_binding or step.input_from or context.resolved_molecule)
                    and isinstance(step.input_data, str) and 'activity_predictor' not in pending):
                # A declined or invalid clarification must not fall through
                # to a target-only call in the ordinary workflow.
                from .decision_inputs import has_explicit_molecule
                if not has_explicit_molecule(step.input_data):
                    raise ValueError('molecular_input_required')
            if (not context.active_skill and step.tool_name in {
                    'property_calculator', 'admet_predictor', 'reverse_target_predictor'}
                    and not (step.input_binding or step.input_from)):
                if type(step.input_data) is not str:
                    raise ValueError(_ERROR)
                if step.tool_name == 'reverse_target_predictor':
                    from src.agent.routing.reverse_request import reverse_subjects
                    subjects = reverse_subjects(step.input_data)
                    if len(subjects) > 1:
                        raise ValueError('request_clarification_required')
                    if not subjects and context.metadata.get('allow_molecular_clarification') is not True:
                        raise ValueError('molecular_input_required')
                    continue
                if evaluation is not None:
                    # evaluation_inputs has revalidated the complete field and its
                    # original question. Never rescan a bound SMILES as prose.
                    if step.input_data != inputs.smiles:
                        raise ValueError('molecular_input_required')
                    continue
                molecular_input = InputValidator().analyze_molecular_input(step.input_data)
                if (molecular_input.blocks_execution or (not molecular_input.valid_smiles
                        and context.metadata.get('allow_molecular_clarification') is not True)):
                    if (not molecular_input.candidates and plan.workflow_name == 'admet_assessment'
                            and len(plan.steps) == 1 and step.tool_name == 'admet_predictor'):
                        raise MissingAdmetStructure('molecular_input_required')
                    raise ValueError('molecular_input_required')
        bound_card = measured_card or bool(card_tools and not profile_topics(context.query)
                                          and len(request_clauses(context.query)) == 1)
        lookup_source = None
        if lookup_input is not None and context.metadata.get('target_view_fields'):
            lookup_source = 'target_database_search'
        elif scoped_lookup or context.metadata.get('selected_local_lookup') and single_lookup_subject(context.query):
            lookup_source = 'rag_search'
        if not scoped_report:
            _coverage(coverage_query, plan.steps, plan.workflow_name, repeated_evaluation=repeated_evaluation,
                      report=report, lookup_source=lookup_source, operation_scope=context.metadata.get('operation_scope'),
                      non_actions=design.excluded if design is not None else report_background,
                      bound_card=bound_card, design=design, optimization=optimization,
                      prediction_rows=tuple(selected['smiles']) if selected and not context.resolved_molecule else ())
        planned_tools = {s.tool_name for s in plan.steps}
        if optimization is not None and (plan.workflow_name != 'hit_to_lead_optimization'
                or plan.metadata.get('requested_count') != optimization['count']
                or not {'property_calculator', 'llm_molecular_generator', 'lead_optimization_verifier'} <= planned_tools
                or planned_tools.intersection(PREDICTION_SKILLS) != checks):
            raise ValueError('task_requirements_not_authorized')
        reviewed_tools = evaluation or comparison
        if reviewed_tools and tuple(s.tool_name for s in plan.steps) != reviewed_tools:
            raise ValueError('task_requirements_not_authorized')
        if design is not None:
            expected = design.analyses | {'llm_molecular_generator'}
            if policy.name == 'target_driven_design':
                expected |= {'target_database_search'}
                if plan.metadata.get('target_hint') != inputs.target:
                    raise ValueError('task_requirements_not_authorized')
            elif plan.steps[0].input_data.get('query') != execution_query:
                raise ValueError('task_requirements_not_authorized')
            if planned_tools != expected or plan.metadata.get('requested_count') != design.count:
                raise ValueError('task_requirements_not_authorized')
        if 'rag_search' in planned_tools and not caps.get('rag', True):
            raise ValueError('rag_disabled')
        if not planned_tools <= allowed:
            if (planned_tools == {'target_database_search'} and 'rag_search' in allowed
                    and not context.active_skill and lookup_input is None and single_lookup_subject(context.query)
                    and local_lookup_candidate(context.query)):
                raise LookupScopeRequired('uncovered_web_obligation')
            raise ValueError('task_requirements_not_authorized')
        compiled = PlanCompiler().compile(plan, policy)
        plan, dependencies = compiled.plan, compiled.dependencies
    return _seal_web_plan(original, plan, dependencies, forbidden)


def _seal_web_plan(original, plan, dependencies, forbidden):
    raw = dict(version='1', profile=WEB_PROFILE_REVISION, workflow_name=plan.workflow_name,
        request=original, steps=[_step_wire(s) for s in plan.steps],
        dependencies=plain_json(dependencies), metadata=plain_json(plan.metadata),
        forbidden_tools=sorted(forbidden))
    raw['plan_sha256'] = web_plan_digest(raw)
    return parse_web_requirements(raw)


def required_web_tools(requirements, required_tools=()):
    """Every planned action remains an obligation, including optional attempts."""
    requirements = parse_web_requirements(requirements)
    return frozenset(s.tool_name for s in requirements.steps) | _names(required_tools)


def prepare_web_requirements(value, *, context, request_kind, allowed_tools, required_tools):
    requirements = parse_web_requirements(value)
    if request_kind not in ('chat', 'scientific'):
        raise ValueError(_ERROR)
    if (request_kind == 'scientific') != bool(requirements.steps):
        raise ValueError('inconsistent_web_requirements')
    required = required_web_tools(requirements, required_tools)
    if not required <= _names(allowed_tools) or required & set(requirements.forbidden_tools):
        raise ValueError('task_requirements_not_authorized')
    rebuilt = compile_web_requirements(context, allowed_tools=allowed_tools)
    if rebuilt != requirements:
        raise ValueError('web_requirements_context_mismatch')
    return requirements
