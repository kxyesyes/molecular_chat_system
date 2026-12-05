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
from src.agent.contracts.retrieval_scope import database_sources, publication_source_named, unresolved_database_scope
from src.agent.orchestrators.base import WorkflowStep
from src.agent.planning.compiler import PlanCompiler
from src.agent.planning.task_planner import TaskPlanner, WorkflowPlan
from src.agent.planning.request_parsing import (
    CONTROLLED_ACTION, LOOKUP_ACTION, WEB_ACTION, _NEGATION, external_operation_requested, extract_top_n, positive_intent_text,
    property_calculation_forbidden, request_clauses, target_lookup_result_annotation, web_action_clauses,
)
from src.agent.workflows import WorkflowCatalog, WorkflowPolicy
from src.agent.utils.validators import InputValidator
from .decision_bounds import context_value

_ERROR = 'invalid_web_requirements'
PREDICTION_SKILLS = {
    'admet_predictor': 'admet_assessment',
    'activity_predictor': 'activity_prediction',
    'reverse_target_predictor': 'reverse_target_prediction',
}
_PATTERNS = {
    'property_calculator': r'性质|属性|理化|描述符|分子量|(?<![A-Za-z0-9_])(?:propert(?:y|ies)|descriptors?|MW|logP|TPSA|QED|HBA|HBD)(?![A-Za-z0-9_])',
    'drug_likeness_assessment': r'类药(?:性|规则)|成药性|lipinski|veber|五规则|rule\s+of\s+five|drug[ -]?likeness',
    'admet_predictor': r'(?<![A-Za-z0-9_])admet?(?![A-Za-z0-9_])|吸收|分布|代谢|排泄|毒性',
    'activity_predictor': r'活性|(?<![A-Za-z0-9_])(?:activity|potency|pIC50|IC50|inhibition)(?![A-Za-z0-9_])',
    'reverse_target_predictor': r'反向寻靶|反向预测靶点|\breverse\s+target',
    'rag_search': r'知识库|数据库|文献|\b(?:rag|knowledge\s+base|database|literature)\b',
    'target_database_search': r'(?:查找|检索|搜索|查询|find|search|lookup|look\s+up).*(?:靶点|结构|\btarget|\bPDB|\bprotein|\bUniProt\b)',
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


def readonly_operation_text(query):
    """Keep independent affirmative work; a general prohibition stays outside read-only selection."""
    from src.agent.contracts.consultation_request import tool_free_consultation_requested
    from src.agent.contracts.displayed_row import prediction_operation_text
    from src.agent.contracts.docking_intent import explicit_docking_action
    from src.agent.planning.request_parsing import request_clauses
    operation = prediction_operation_text(query)
    if not operation or tool_free_consultation_requested(query):
        return None
    positive = positive_intent_text(operation)
    if (CONTROLLED_ACTION.search(positive) or external_operation_requested(query)
            or explicit_docking_action(positive)):
        return None
    if positive != operation:
        for clause in request_clauses(operation):
            if positive_intent_text(clause) == clause:
                continue
            tail = re.split(_NEGATION, clause, maxsplit=1, flags=re.I)[-1]
            if not (named_analysis_tools(tail) or CONTROLLED_ACTION.search(tail)
                    or explicit_docking_action(tail) or external_operation_requested(tail)):
                return None
    return positive.strip() or None


def _ordinary_knowledge_lookup(query):
    # A whole request for explanatory material, not a prefix that can mask
    # another operation. Domain/tool coverage still runs independently.
    return re.fullmatch(r'\s*请?\s*(?:检索|搜索|查找)关于\s*'
        r'[A-Za-z0-9_+#/.\- ]{1,80}\s*的(?:普通|开发)?说明[。.!！]?\s*', query) is not None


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


def forbidden_analysis_tools(query, *, positive_descriptor_inputs=False):
    # Reuse the routing/planning negation scope, not substring removal from an
    # arbitrary positive query. A prohibited default endpoint is never granted.
    positive = positive_intent_text(query)
    denied = set()
    descriptor_clauses = []
    for clause in re.split(r'[;；。\n,，]', query):
        if positive_intent_text(clause).strip() == clause.strip():
            continue
        tail = re.split(_NEGATION, clause, maxsplit=1, flags=re.I)
        if len(tail) == 2:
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
    return frozenset(denied)


def _comparison_ranking_covered(query, tools, workflow):
    from src.agent.evidence_followup import comparison_tools
    if workflow != 'comprehensive_evaluation' or tools != set(comparison_tools(query)):
        return False
    # These are the existing report's evidence-ordering semantics, not a
    # candidate-design ranker call. Remove only the supported phrases: any
    # additional ranking/screening demand must still have its own obligation.
    remaining, count = re.subn(
        r'按(?:可用且通过检查的证据|活性证据|预测\s*pIC50\s*降序)排序',
        '', query, flags=re.I)
    remaining, english_count = re.subn(r'^(\s*compare)\s+and\s+rank\b',
        r'\1', remaining, flags=re.I)
    # Only the report's default evidence ordering is supported here. An
    # explicit English criterion/direction must never be silently replaced.
    if re.search(r'\b(?:by|ascending|descending|order)\b', remaining, re.I):
        return False
    return (bool(count or english_count)
        and bool(re.search(_PATTERNS['activity_predictor'], remaining, re.I))
        and not re.search(_PATTERNS['candidate_ranker'] + r'|\bcandidate_ranker\b', remaining, re.I))


def _reverse_display_ranking_covered(query, tools, workflow):
    if workflow != 'reverse_target_prediction' or tools != {'reverse_target_predictor'}:
        return False
    # Showing an existing rank in the fresh reverse result is presentation,
    # not candidate design. Keep every other rank/screen demand uncovered.
    remaining, count = re.subn(r'\bshow\s+rank\s+1\s+target\b', '', query, flags=re.I)
    return bool(count) and not re.search(
        _PATTERNS['candidate_ranker'] + r'|\bcandidate_ranker\b', remaining, re.I)


class UnroutedDocking(ValueError):
    """Only the docking controller can prepare a task. Ordinary chat may still explain it."""


class UnroutedPrediction(ValueError):
    """One recognized prediction obligation, with no compiled step to execute it."""
    def __init__(self, tool_name):
        self.tool_name = tool_name
        super().__init__('uncovered_web_obligation')


def _validate_prediction_controls(query, workflow):
    """Reject explicit settings the registered prediction cannot bind."""
    from src.agent.tools.activity_input import (
        activity_prediction_query, requested_activity_species, requested_activity_targets,
    )

    if workflow == 'activity_prediction':
        query = activity_prediction_query(query)
    query = positive_intent_text(query)
    reason = 'prediction_options_clarification_required'
    if external_operation_requested(query) or re.search(
            r'(?:我的|自己的|自定义|专用)(?:的)?\s*(?:模型|分类器|回归器)|'
            r'(?:指定|切换|选择)(?:的)?\s*(?:模型|分类器|回归器)|'
            r'(?:使用|采用|用|\buse(?: the)?|\busing(?: the)?)\s*(?!default\b)[A-Za-z][\w.-]*\s*(?:模型|分类器|回归器|model\b)|'
            r'\b(?:model[_ -]?id|(?:my|custom|specific)\s+(?:(?:activity|prediction)\s+)?(?:model|classifier|regressor))\b|'
            r'(?:阈值|threshold|cut[ -]?off)\s*(?:为|是|设为|of|to|at|[=:：])?\s*\d|'
            r'\d+(?:\.\d+)?\s*(?:作为|为|as)\s*[\w -]{0,16}(?:阈值|threshold|cut[ -]?off)|'
            r'(?:大于|小于|高于|低于|[<>]=?|[≥≤]|\b(?:above|below)\b)\s*\d',
            query, re.I):
        raise ValueError(reason)
    if workflow == 'reverse_target_prediction' and re.search(
            r'三维|3\s*D|药效团|pharmacophore|(?:只|仅)(?:用|使用)|'
            r'(?:使用|采用|用|\buse|\busing)\s*(?:the\s+)?[A-Za-z0-9_-]+\s*(?:指纹|fingerprint)|'
            r'(?:物种|organism|species)\s*(?:为|是|[:=：])|排在(?:前|后)|'
            r'升序|降序|从低到高|从高到低|\b(?:ascending|descending)\b', query, re.I):
        raise ValueError(reason)
    # Only activity prediction binds a species. Asking to show the species
    # column of a reverse result is distinct from selecting an organism.
    try:
        species = requested_activity_species(query)
    except ValueError:
        raise ValueError(reason) from None
    if species and workflow != 'activity_prediction':
        raise ValueError(reason)
    if workflow == 'activity_prediction' and len(requested_activity_targets(query)) > 1:
        raise ValueError('target_clarification_required')


def _coverage(query, steps, workflow, *, repeated_evaluation=False, allow_lookup=False, publication_discovery=False):
    """Check all explicit operation families; no ignored trailing demands.

    This does not claim general natural-language understanding. Unknown action
    clauses fail closed, while constraints remain in the immutable original
    query for the existing domain validators/optimization verifier.
    """
    from src.agent.contracts.generation_request import has_generation_intent
    from src.agent.evidence_followup import comparison_tools
    from src.agent.planning.comparison_request import comparison_request
    if comparison_tools(query) and not comparison_request(query).supported:
        raise ValueError('uncovered_comparison_obligation')
    positive = positive_intent_text(query)
    tools = {s.tool_name for s in steps}
    if external_operation_requested(query):
        raise ValueError('unsupported_scientific_request')
    from src.agent.contracts.docking_intent import explicit_docking_action
    if explicit_docking_action(positive):
        raise UnroutedDocking('docking_consent_required')
    target_lookup_annotation = target_lookup_result_annotation(query)
    generation_requested = (
        (has_generation_intent(query) and not target_lookup_annotation)
        or any(
            has_generation_intent(clause)
            and not target_lookup_result_annotation(clause)
            for clause in re.split(r'[;；。\n]', positive)
        )
    )
    if generation_requested and 'llm_molecular_generator' not in tools:
        raise ValueError('uncovered_web_obligation')
    if tools and 'rag_search' not in tools and not publication_discovery:
        for part in request_clauses(positive):
            for clause in web_action_clauses(part):
                if publication_source_named(clause) and tools.isdisjoint(named_analysis_tools(clause)):
                    # This separate request for publications has no step in the scientific plan.
                    raise ValueError('uncovered_web_obligation')
    missing_lookup = False
    unrouted_prediction = None
    for name in named_analysis_tools(re.sub(r'(?:若|如果)(?:模型或)?数据库不可用', '', positive)):
        if name in tools:
            continue
        if name == 'rag_search' and workflow == 'ordinary_chat' and unresolved_database_scope(positive):
            # Pi can explain the supplied material or clarify the source; other obligations still apply.
            continue
        if publication_discovery and name == 'rag_search':
            missing_lookup = True
            continue
        if name == 'candidate_ranker' and (
                _comparison_ranking_covered(positive, tools, workflow)
                or _reverse_display_ranking_covered(positive, tools, workflow)):
            continue
        # Generation adjectives/bounds are not independent calculation calls.
        if 'llm_molecular_generator' in tools and name in {'drug_likeness_assessment', 'property_calculator'}:
            if not re.search(r'(?:计算|评估|calculate|assess)\s*[^;；。]{0,30}(?:' + _PATTERNS[name] + ')', positive, re.I):
                continue
        if not tools and name in PREDICTION_SKILLS and unrouted_prediction is None:
            unrouted_prediction = name
            continue
        raise ValueError('uncovered_web_obligation')
    # Detect later independent imperatives outside the bounded domain catalog.
    clauses = web_action_clauses(positive)
    for clause in clauses:
        if repeated_evaluation and clause == positive.strip():
            # The whole operation was already interpreted and checked against this
            # read-only workflow. Independent trailing imperatives still need coverage.
            continue
        if re.search(r'生成|设计|优化|全面|综合|降低|提高|改善|\b(?:generat\w*|design|optimi[sz]\w*|comprehensive|lower|higher)\b', clause, re.I):
            continue
        if any(re.search(pattern, clause, re.I) for pattern in _PATTERNS.values()):
            continue
        if tools == {'rag_search'} and _ordinary_knowledge_lookup(positive):
            continue
        command = re.match(r'(?:请\s*|please\s+)?(?:再|并|然后)?(?:(?P<lookup>' + LOOKUP_ACTION + r')|'
                           r'计算|预测|评估|执行|运行|处理|制作|(?:calculate|predict|assess|execute|run|make|process)\b)'
                           r'\s*[:：]?\s*', clause, re.I)
        if command:
            if command['lookup'] and publication_discovery:
                missing_lookup = True
                continue
            subject = clause[command.end():]
            if (allow_lookup and command['lookup'] and len(clauses) == 1 and subject
                    and not CONTROLLED_ACTION.search(subject)
                    and not re.search(WEB_ACTION + r'|[，,；;]|然后|并且|以及|\bthen\b', subject, re.I)):
                # No compiled steps. Pi can propose a lookup or ask which source to use.
                continue
            raise ValueError('uncovered_web_obligation')
    if unrouted_prediction:
        raise UnroutedPrediction(unrouted_prediction)
    return missing_lookup


def _prediction_plan(context, tool, selected=None):
    """Bind an atomic prediction to the requested, validated molecules in order."""
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.agent.tools.molecular_input import parse_molecular_smiles
    from .decision_inputs import effective_molecule

    from src.agent.contracts.displayed_row import (
        bind_descriptor_ordinals, descriptor_positions, has_prediction_row, prediction_list_indices,
        prediction_operation_text,
    )

    query = context.query
    operation = prediction_operation_text(query)
    if operation is None:
        raise ValueError('prediction_row_clarification_required')
    scoped_operation = readonly_operation_text(query)
    if scoped_operation is None or (not selected and positive_intent_text(operation) != operation):
        raise ValueError('request_clarification_required')
    parser = BaseMolecularTool('web-input', '')
    reference = effective_molecule(context)
    molecular_query = positive_intent_text(query) if selected else query
    if selected and 'rows' in selected:
        rows = selected['rows']
        if reference or type(rows) is not dict or not rows:
            raise ValueError('molecular_input_required')
        # Older sealed requests stored only absolute selected rows.
        count = selected['row_count'] if 'row_count' in selected else max(map(int, rows))
        if type(count) is not int or not 1 <= count <= 100 or set(rows) != {str(i) for i in descriptor_positions(query, count)}:
            raise ValueError('molecular_input_required')
        # Bind the complete selection before removing negated operations. Trimming
        # “rows 2–3 should not be predicted” changes which rows the range denotes.
        molecular_query = positive_intent_text(bind_descriptor_ordinals(query, rows, count))
    if tool == 'activity_predictor':
        from src.agent.tools.activity_input import parse_activity_input, requested_activity_endpoint
        source = {'query': query, 'smiles': [reference.canonical_smiles]} if reference else molecular_query
        _, smiles, target = parse_activity_input(source, parser)
        if not target:
            raise ValueError('target_clarification_required')
        requested_activity_endpoint(query)
    else:
        if tool == 'reverse_target_predictor':
            from src.agent.routing.reverse_request import reverse_molecular_input_query
            molecular_query = reverse_molecular_input_query(molecular_query)
        smiles = [reference.canonical_smiles] if reference else parse_molecular_smiles(molecular_query, parser)
    if not (selected and 'rows' in selected):
        smiles = [smiles[i] for i in prediction_list_indices(query, smiles)]
    if tool == 'reverse_target_predictor' and len(smiles) != 1:
        raise ValueError('request_clarification_required')
    payload = {'query': query, 'smiles': smiles} if tool == 'activity_predictor' else '\n'.join(smiles)
    if selected and selected['smiles'] != smiles:
        if has_prediction_row(query):
            raise ValueError('prediction_row_clarification_required')
        raise ValueError('molecular_input_required')
    workflow = PREDICTION_SKILLS[tool]
    step_name, output_key = ('admet', 'admet') if tool == 'admet_predictor' else (workflow, 'result')
    return WorkflowPlan(workflow, [WorkflowStep(step_name, tool, payload, output_key=output_key)],
                        {'input_type': 'molecule', 'atomic': True})


def compile_web_requirements(context, *, allowed_tools):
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
    consultation = context.metadata.get('tool_free_consultation') is True
    if consultation and (context.active_skill or allowed or caps.get('scientific_tools', True)
                         or caps.get('rag', True)):
        raise ValueError('task_requirements_not_authorized')
    catalog = WorkflowCatalog()
    policy = catalog.get(context.active_skill) if context.active_skill else None
    explanation = not context.active_skill and (consultation or _concept_explanation(context.query))
    selected = context.metadata.get('selected_prediction')
    accessions = context.metadata.get('selected_target_accessions')
    if accessions is not None:
        if selected is not None or explanation or context.active_skill or 'target_database_search' not in allowed:
            raise ValueError('task_requirements_not_authorized')
        policy = catalog.require('target_database_search')
    if selected is not None:
        if (type(selected) is not dict or set(selected) not in (
                {'tool', 'smiles'}, {'tool', 'smiles', 'rows'}, {'tool', 'smiles', 'rows', 'row_count'})
                or selected['tool'] not in PREDICTION_SKILLS or selected['tool'] not in allowed
                or explanation or context.active_skill):
            raise ValueError('task_requirements_not_authorized')
        policy = catalog.require(PREDICTION_SKILLS[selected['tool']])
    if context.active_skill and policy is None:
        raise ValueError('unsupported_scientific_request')
    from src.agent.planning.composite_request import (
        parse_target_structure_molecule_request,
    )
    if policy is None and not explanation and parse_target_structure_molecule_request(context.query) is not None:
        policy = catalog.require('target_structure_molecule_analysis')
    publication_discovery = False
    if policy is None and not explanation:
        from src.agent.router import SkillRouter
        # A confirmed server identity supplies the molecular subject for
        # routing just as it does for TaskPlanner. Keep the original request
        # unchanged in the sealed requirements and never read model history.
        routing_query = (context.resolved_molecule.routing_query(context.query)
                         if context.resolved_molecule is not None else context.query)
        from src.agent.routing.reverse_request import reverse_rank_routing_query
        routing_query = reverse_rank_routing_query(routing_query)
        decision = SkillRouter(catalog).decide(routing_query, llm=None)
        policy = catalog.get(decision.selected_skill) if decision.selected_skill else None
        publication_discovery = (context.resolved_molecule is None and
            (policy is None or policy.name in {'rag_search', 'target_database_search'})
            and publication_source_named(context.query))
        if publication_discovery and (policy is None or policy.name == 'rag_search'):
            # A publication mention cannot authorize the local index. The ordinary Pi decision
            # can retrieve published sources, clarify the question or simply answer.
            policy = None
        from src.agent.contracts.descriptor_request import descriptor_topic_without_action
        if (not context.resolved_molecule and not publication_discovery and (policy is None or policy.name == 'admet_assessment')
                and set(named_analysis_tools(routing_query)) <= {'property_calculator', 'drug_likeness_assessment'}
                and not external_operation_requested(routing_query) and descriptor_topic_without_action(routing_query)):
            # A workflow suggestion inferred from a topic cannot itself authorize any tool.
            # An ordinary chat with bound subjects can now ask Pi what the user actually wants.
            policy, explanation = None, True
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
        if (policy is None and not explanation and decision.requires_confirmation
                and decision.reasons != ['Routing confidence is below the execution threshold']):
            raise ValueError('request_clarification_required')
        if policy is None and _ordinary_knowledge_lookup(context.query):
            policy = catalog.require('rag_search')
        if policy is None and caps.get('rag', True):
            molecular_input = InputValidator().analyze_molecular_input(context.query)
            # The Web's bare-structure retrieval is an explicit obligation,
            # not an optional legacy fallback. Match the entire current query
            # so a molecular prefix cannot hide another requested operation.
            if (not molecular_input.blocks_execution
                    and molecular_input.valid_smiles == (context.query.strip(),)):
                policy = catalog.require('rag_search')
    positive_descriptors = (not context.active_skill and not context.resolved_molecule and policy is not None
                            and policy.name == 'admet_assessment' and selected is None)
    forbidden = WEB_TOOLS if consultation else forbidden_analysis_tools(
        context.query, positive_descriptor_inputs=positive_descriptors)
    if (not context.active_skill and policy is not None and policy.name == 'target_driven_design'
            and {'activity_predictor', 'admet_predictor'} <= forbidden
            and re.match(r'\s*(?:请\s*)?(?:仅|只)\s*(?:生成|设计)', context.query)):
        policy = catalog.require('molecular_design')
    if policy is None:
        if not explanation:
            _coverage(context.query, [], 'ordinary_chat', allow_lookup=caps.get('scientific_tools', True),
                      publication_discovery=publication_discovery)
        plan = WorkflowPlan('ordinary_chat', [], {})
        dependencies = {}
    else:
        if policy.name == 'docking_simulation':
            raise UnroutedDocking('docking_consent_required')
        if policy.name in PREDICTION_SKILLS.values():
            _validate_prediction_controls(context.query, policy.name)
        from src.agent.contracts.generation_request import preflight_generation_request
        preflight_generation_request(context.query, context.metadata.get('requested_count'),
            count_supplied='requested_count' in context.metadata,
            active_molecular_skill='llm_molecular_generator' in policy.allowed_tools)
        from src.agent.contracts.displayed_row import has_prediction_row
        if accessions is not None:
            # Server-issued slots already identify each subject. Keep the original
            # question for coverage, species and resolution checks in the binding.
            plan = WorkflowPlan('target_database_search', [WorkflowStep('target_database_search',
                'target_database_search', accessions, output_key='result')], {'input_type': 'target_hint', 'atomic': True})
        elif selected:
            plan = _prediction_plan(context, selected['tool'], selected)
        elif (not context.active_skill and policy.name in PREDICTION_SKILLS.values()
              and has_prediction_row(context.query)
              and len(InputValidator().analyze_molecular_input(context.query).valid_smiles) > 1):
            tool = next(name for name, skill in PREDICTION_SKILLS.items() if skill == policy.name)
            plan = _prediction_plan(context, tool)
        else:
            work_query = context.query
            # A resumed molecular input binds against the original step query.
            if (not context.active_skill and policy.name == 'admet_assessment'
                    and context.metadata.get('allow_molecular_clarification') is not True):
                work_query = positive_intent_text(context.query)
            plan = TaskPlanner().plan(replace(context, active_skill=policy.name, query=work_query))
        repeated_evaluation = (policy.name == 'comprehensive_evaluation'
                               and bool(context.metadata.get('repeat_evaluation')))
        if repeated_evaluation:
            reference = context.resolved_molecule
            values = ((reference.canonical_smiles,) if reference
                      else InputValidator().analyze_molecular_input(context.query).valid_smiles)
            if len(values) != 1:
                raise ValueError('molecular_input_required')
            # Keep the whole request for coverage and downstream target options.
            # Every direct calculation must use the same verified structure.
            plan.steps = [replace(step, input_data=(
                {'smiles': values[0], 'query': context.query} if step.tool_name == 'activity_predictor' else values[0]))
                if not (step.input_from or step.input_binding) else step for step in plan.steps]
        if not plan.steps:
            raise ValueError(plan.metadata.get('reason', 'request_clarification_required'))
        positive = positive_intent_text(context.query)
        explicit_descriptors = (re.search(r'分子量|分子式|\b(?:MW|logP|TPSA|QED|HBA|HBD|molecular\s+weight)\b',
                                          positive, re.I)
                                and not re.search(r'全面|综合|\bcomprehensive\b', positive, re.I))
        if (not context.active_skill and plan.workflow_name == 'admet_assessment'
                and (re.search(_PATTERNS['admet_predictor'], positive, re.I) or explicit_descriptors)):
            plan.steps = [replace(step, required=True, continue_on_error=False)
                          if step.tool_name == 'admet_predictor' else step
                          for step in plan.steps
                          if step.tool_name == 'admet_predictor'
                          or re.search(_PATTERNS[step.tool_name],
                                       _property_intent_text(positive) if step.tool_name == 'property_calculator' else positive,
                                       re.I)]
        from src.agent.contracts.property_ranking_request import design_analysis_tools
        design_tools = design_analysis_tools(context.query) if policy.name == 'target_driven_design' else ()
        if design_tools and (not context.active_skill or 'candidate_ranker' in design_tools):
            plan.steps = [s for s in plan.steps if s.tool_name in design_tools or
                          s.tool_name in ('target_database_search', 'llm_molecular_generator')]
        if 'candidate_ranker' in design_tools:
            # Bind the requested evidence and rank the full generated batch.
            # A template's optional output cannot refer to an unrequested step.
            plan.metadata['docking_top_n'] = plan.metadata['requested_count']
            rank = plan.steps[-1]
            predictors = tuple(s.output_key for s in plan.steps if s.tool_name in PREDICTION_SKILLS)
            metadata = dict(rank.metadata, docking_top_n=plan.metadata['requested_count'],
                            workflow_output_keys=('molecules', 'properties', *predictors),
                            workflow_optional_output_keys=predictors,
                            required_evidence=['properties', *predictors])
            keys = ('docking_top_n', 'target', 'endpoint', 'units', 'required_evidence')
            if not predictors:
                metadata['ranking_scope'] = 'properties_only'
                keys += ('ranking_scope',)
            plan.steps[-1] = replace(rank, metadata={**metadata, 'workflow_metadata_keys': keys})
        if (plan.workflow_name == 'molecular_design'
                and not any(s.tool_name == 'property_calculator' for s in plan.steps)
                and 'property_calculator' not in forbidden
                and re.search(r'(?:计算|评估|calculate|assess)\s*[^;；。]{0,30}(?:' + _PATTERNS['property_calculator'] + ')',
                              positive_intent_text(context.query), re.I)):
            # The legacy planner adds this exact bound step for numeric bounds.
            # Explicit calculation is the same obligation, not an opaque tool.
            from src.agent.planning.step_templates import molecular_design_steps
            plan.steps.insert(1, molecular_design_steps(plan.steps[0].input_data, include_properties=True)[1])
            plan.metadata['atomic'] = False
        plan.steps = [s for s in plan.steps if s.tool_name not in forbidden]
        if (plan.workflow_name == 'target_driven_design' and extract_top_n(positive, default=0)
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
            if not context.active_skill and not re.search(_PATTERNS['activity_predictor'], positive, re.I):
                plan.steps = [s for s in plan.steps if s.tool_name != 'activity_predictor']
            outputs = {step.output_key for step in plan.steps if step.output_key}
            plan.steps = [replace(step, metadata={**step.metadata,
                'workflow_output_keys': tuple(key for key in step.metadata['workflow_output_keys'] if key in outputs),
                'workflow_optional_output_keys': tuple(key for key in step.metadata['workflow_optional_output_keys'] if key in outputs)})
                if step.tool_name == 'lead_optimization_verifier' else step for step in plan.steps]
        if context.metadata.get('allow_molecular_clarification') is True:
            # The Web compiler seals its exact obligations; the broader legacy
            # ADMET template must not add a new assessment during clarification.
            pending = _names(context.metadata.get('molecular_clarification_tools', ()))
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
            # property request must instead contain its own valid structure,
            # never a chemical name or a structure borrowed from chat history.
            if (not context.active_skill and step.tool_name in {'property_calculator', 'admet_predictor'}
                    and not (step.input_binding or step.input_from)):
                if type(step.input_data) is not str:
                    raise ValueError(_ERROR)
                molecular_input = InputValidator().analyze_molecular_input(step.input_data)
                if (molecular_input.blocks_execution or (not molecular_input.valid_smiles
                        and context.metadata.get('allow_molecular_clarification') is not True)):
                    raise ValueError('molecular_input_required')
        missing_lookup = _coverage(context.query, plan.steps, plan.workflow_name, repeated_evaluation=repeated_evaluation,
                                   publication_discovery=publication_discovery)
        if (context.metadata.get('review_local_retrieval') is True
                and not context.active_skill and context.resolved_molecule is None
                and policy.name == 'rag_search' and database_sources(positive_intent_text(context.query)) == {'local'}
                and not missing_lookup and len(plan.steps) == 1):
            # A submitted molecular lookup with retrieval switched off already has
            # a definitive outcome. Keep its structure out of model requests.
            if (not caps.get('rag', True)
                    and re.match(r'\s*(?:请\s*|please\s+)?' + LOOKUP_ACTION, context.query, re.I)
                    and InputValidator().analyze_molecular_input(context.query).valid_smiles):
                raise ValueError('rag_disabled')
            # The source binds one possible action. A model choice is still needed before
            # the same original request is compiled with the actual retrieval obligation.
            plan, dependencies = WorkflowPlan('ordinary_chat', [], {'local_retrieval_step': plan.steps[0].name}), {}
        elif missing_lookup:
            # An inferred target search did not cover the request. Keep the original question
            # for Pi without granting a target lookup or any molecular computation.
            plan, dependencies = WorkflowPlan('ordinary_chat', [], {}), {}
        else:
            planned_tools = {s.tool_name for s in plan.steps}
            if 'rag_search' in planned_tools and not caps.get('rag', True):
                raise ValueError('rag_disabled')
            if not planned_tools <= allowed:
                raise ValueError('task_requirements_not_authorized')
            compiled = PlanCompiler().compile(plan, policy)
            plan, dependencies = compiled.plan, compiled.dependencies
    raw = dict(version='1', profile=WEB_PROFILE_REVISION, workflow_name=plan.workflow_name,
        request=original, steps=[_step_wire(s) for s in plan.steps],
        dependencies=plain_json(dependencies), metadata=plain_json(plan.metadata),
        forbidden_tools=sorted(forbidden))
    if original['metadata'].get('local_search_topic_required') is True:
        from src.agent.contracts.retrieval_scope import local_retrieval_in_scope
        if (plan.workflow_name != 'rag_search' or len(plan.steps) != 1 or original['resolved_molecule']
                or original['active_skill'] or not local_retrieval_in_scope(original['query'])):
            raise ValueError('task_requirements_not_authorized')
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
