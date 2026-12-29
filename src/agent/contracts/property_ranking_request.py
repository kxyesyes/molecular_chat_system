"""Bind a proposed analysis of a generated batch to the original request."""
from dataclasses import dataclass, replace
import re

from src.agent.contracts.descriptor_request import DESCRIPTOR_FIELD, PROFILE_ACTION, UNREVIEWED_METRICS
from src.agent.contracts.generation_request import (
    DEFAULT_GENERATION_COUNT, GenerationRequestError, has_generation_intent, preflight_generation_request,
    manual_batch_subjects, unquantified_molecular_clauses,
    batch_quantities, ends_in_batch_quantity, generation_stop_ids, molecular_batch_operand,
    requests_structural_modification, validate_generation_count,
)
from src.agent.contracts.target_request import analyze_target_request, declared_design_target, joined_target_projection
from src.target_identifiers import TARGET_PATTERN


_TOOLS = {'properties': 'property_calculator', 'activity': 'activity_predictor',
          'admet': 'admet_predictor', 'rank': 'candidate_ranker'}
_STANDALONE = frozenset({'context', 'background', 'exclude', 'reporting_only'})
_UNTARGETED_TOOLS = {'properties': 'property_calculator', 'lipinski': 'drug_likeness_assessment'}
_PREDICTORS = frozenset({_TOOLS['activity'], _TOOLS['admet']})


@dataclass(frozen=True)
class DesignPlan:
    analyses: frozenset[str]
    excluded: frozenset[str]
    implicit: bool
    assignments: tuple[frozenset[str], ...]
    background: tuple[int, ...]
    count: int
    stated_count: int | None
    complete_scope: bool = False
    resume_at: int | None = None
    return_count: int | None = None

    @property
    def requires_legacy_check(self):
        return self.stated_count is not None or self.implicit or bool(self.background)


@dataclass(frozen=True)
class DesignInputs:
    target: str | None
    count: int | None
    clauses: tuple[str, ...]
    batch_clause: int | None = None
    quantities: tuple[tuple[int, int], ...] = ()
    target_clause: int | None = None  # one-based source index for a possible target list
    subjects: tuple[int, ...] = ()  # possible outputs without a usable text quantity
    manual_override: bool = False
    needs_source_choice: bool = False  # offer alongside lookup, never preempt an existing source

    @property
    def analysis_tools(self):
        return _TOOLS if self.target is not None else _UNTARGETED_TOOLS

    def _matches_target(self, reading):
        return (self.target_clause is None or
                type(reading.get('target_clause')) is int and reading['target_clause'] == self.target_clause)

    @property
    def can_defer(self):
        return self.batch_clause is not None or bool(self.quantities or self.subjects)

    def bind(self, reviewed) -> DesignPlan | None:
        """Rebuild the plan from server records, including any independent scope check."""
        from src.agent.contracts.consultation_request import tool_free_consultation_requested
        if (type(reviewed) is not dict or 'clauses' not in reviewed
                or tool_free_consultation_requested(''.join(self.clauses))):
            return None
        groups = reviewed['clauses']
        proposal = {k: v for k, v in reviewed.items() if k not in ('source', 'scope')}
        plan = self.propose(proposal)
        if plan is None:
            return None
        # Live decisions always account for the complete question. Older
        # receipts retain their original, more restrictive coverage checks.
        scope = reviewed.get('scope')
        complete = type(scope) is dict and 'unassigned' in scope
        if not complete and (self.target is None or plan.return_count is not None
                             or ['reporting_only'] in groups or self.needs_prerequisite_review):
            return None  # Earlier decisions do not cover reporting limits or prerequisites.
        if not complete and self.subjects:
            # Earlier records were admitted only for a recognized generation clause.
            if self.target_clause is not None or not any(
                    'generate' in roles and has_generation_intent(clause)
                    for clause, roles in zip(self.clauses, groups)):
                return None
        if not complete and self.target_clause is not None:
            # A legacy receipt never walked every clause. It can only replay
            # an adjacent count accepted by the original operand parser.
            if self.batch_clause != self.target_clause or not design_inputs(''.join(self.clauses), legacy=True):
                return None
        if not complete and not plan.requires_legacy_check:
            return plan if set(reviewed) == {'clauses'} else None
        if (reviewed.get('source') != ''.join(self.clauses)
                or not self.matches_scope(groups, scope, plan, complete=complete)):
            return None
        return replace(plan, complete_scope=complete)

    @property
    def needs_prerequisite_review(self):
        from src.agent.scientific_session.web_requirements import controlled_operation_requested
        return controlled_operation_requested(''.join(self.clauses))

    def matches_scope(self, groups, scope, plan, *, complete=True):
        if type(scope) is not dict or not self._matches_target(scope):
            return False
        scope = scope.copy()
        if plan.resume_at is not None:
            if type(scope.get('resume_at')) is not int or scope.pop('resume_at') != plan.resume_at:
                return False
        if self.needs_prerequisite_review or plan.resume_at is not None:
            if not complete or not plan.background or scope.pop('prerequisites', None) != []:
                return False
        if self.target_clause is not None:
            del scope['target_clause']
        if plan.stated_count is not None:
            if type(scope.get('new_count')) is not int:
                return False
            if scope.pop('new_count') != plan.stated_count:
                return False
        if plan.return_count is not None:
            if type(scope.get('return_count')) is not int or scope.pop('return_count') != plan.return_count:
                return False
        # Compare both directions, including missing actions. JSON true and 1.0
        # must not alias the first clause when Python compares the lists.
        expected = {'generate', *self.analysis_tools}
        if complete:
            if scope.pop('unassigned', None) != []:
                return False
            expected.update(role for role in _STANDALONE if [role] in groups)
        elif plan.background:
            expected.add('background')
        if set(scope) != expected:
            return False
        return all(type(ids) is list and all(type(i) is int for i in ids)
                   and ids == [i for i, group in enumerate(groups, 1) if role in group]
                   for role, ids in scope.items())

    def propose(self, proposal) -> DesignPlan | None:
        """Validate a first reading. Only bind() can authorize the measurements."""
        from src.agent.planning.request_parsing import positive_intent_text
        from src.agent.scientific_session.decision_inputs import has_explicit_molecule
        from src.agent.scientific_session.web_requirements import named_analysis_tools

        query = ''.join(self.clauses)
        if type(proposal) is not dict:
            return None
        keys = {'clauses', 'quantity_ids'} if self.quantities else {'clauses'}
        if self.target and self.quantities and 'rank_quantity_id' in proposal:
            keys.add('rank_quantity_id')
        resume_at = proposal.get('resume_at')
        if 'resume_at' in proposal or generation_stop_ids(self.clauses):
            if type(resume_at) is not int:
                return None
            keys.add('resume_at')
        if self.target_clause is not None:
            keys.add('target_clause')
        if (set(proposal) != keys or not self._matches_target(proposal)
                or not supported_columns(query) or has_explicit_molecule(query)):
            return None
        tools = self.analysis_tools
        permitted = tools.keys() | {'generate'} | _STANDALONE
        groups = proposal['clauses']
        if type(groups) is not list or len(groups) != len(self.clauses):
            return None
        roles = set()
        excluded = set()
        implicit = False
        background = []
        property_basis = False
        selected = []
        ids = []
        if self.quantities:
            ids = proposal['quantity_ids']
            if (type(ids) is not list or not ids
                    or any(type(i) is not int or not 1 <= i <= len(self.quantities) for i in ids)
                    or ids != sorted(set(ids))):
                return None
            selected = [self.quantities[i - 1] for i in ids]
        return_count = None
        if 'rank_quantity_id' in proposal:
            slot = proposal['rank_quantity_id']
            if type(slot) is not int or not 1 <= slot <= len(self.quantities) or slot in ids:
                return None
            clause, return_count = self.quantities[slot - 1]
            if type(groups[clause]) is not list or 'rank' not in groups[clause]:
                return None
        contributions = {i for i, _ in selected}
        if self.quantities and self.batch_clause is not None and self.batch_clause not in contributions:
            return None
        for index, (clause, group) in enumerate(zip(self.clauses, groups)):
            if (type(group) is not list or not group
                    or any(type(role) is not str or role not in permitted for role in group)
                    or len(set(group)) != len(group)
                    or len(group) > 1 and _STANDALONE.intersection(group)):
                return None
            positive = positive_intent_text(clause)
            if group == ['reporting_only']:
                from src.agent.contracts.concept_request import declines_execution
                from src.agent.planning.request_parsing import _NEGATION
                parts = re.split(_NEGATION, clause, flags=re.I)
                if (len(parts) != 2 or positive == clause or named_analysis_tools(clause)
                        or declines_execution(clause, parts[1])):
                    return None
                continue
            if group == ['context'] and positive != clause and not named_analysis_tools(clause):
                # A context label cannot dispose of an unresolved restriction.
                return None
            if group == ['background']:
                background.append(index + 1)
                continue
            names = set(named_analysis_tools(positive))
            mentioned = names if positive == clause else set(named_analysis_tools(clause))
            if group == ['exclude']:
                # A standalone prohibition can name the endpoints before or after
                # the negative. Never waive a mixed instruction or another action.
                excludable = _PREDICTORS if self.target else _PREDICTORS.union(tools.values())
                if (not mentioned or not mentioned <= excludable or positive == clause
                        or names and names != mentioned or has_generation_intent(clause)):
                    return None
                excluded.update(mentioned)
                continue
            required = names.copy()
            claimed = {tools[r] for r in group if r in tools}
            if positive != clause and claimed & _PREDICTORS and names == mentioned:
                # No endpoint was removed by the negative span. Its scope
                # may include the preceding list, so do not run that list.
                return None
            # An overall ranking may mention properties as its basis. A
            # single-field ordering is not the aggregate ranker's contract.
            if 'rank' in group:
                if DESCRIPTOR_FIELD.search(positive) or positive.strip() != clause.strip():
                    return None
                property_basis |= 'property_calculator' in names and 'properties' not in group
                required.discard('property_calculator')
            if required - claimed:
                return None
            if claimed - names - {'candidate_ranker'}:
                # An outcome can identify a measurement without naming its tool.
                # Require a second reading of the entire request before dispatch.
                if positive != clause:
                    return None
                implicit = True
            if 'generate' in group:
                if selected:
                    if index not in contributions or positive != clause:
                        return None
                    contributions.remove(index)
                elif 'generate' in roles:
                    return None
                elif self.batch_clause is not None:
                    if index != self.batch_clause:
                        return None
                elif self.subjects:
                    if index not in self.subjects:
                        return None
                elif not has_generation_intent(positive):
                    return None
            roles.update(group)
        if background or resume_at is not None:
            if not valid_design_background(self.clauses, background, resume_at=resume_at):
                return None
            if resume_at is not None and 'generate' not in groups[resume_at - 1]:
                return None
        if property_basis and roles.intersection({'activity', 'admet'}):
            return None  # The combined ranker cannot ignore a supplied prediction.
        if contributions or 'generate' not in roles or ('rank' in roles and 'properties' not in roles):
            return None
        analyses = frozenset(tools[r] for r in roles if r in tools)
        if analyses & excluded:
            return None
        try:
            total = sum(validate_generation_count(n) for _, n in selected)
            stated = validate_generation_count(total) if selected else None
            count = validate_generation_count(self.count if self.count is not None else stated)
        except GenerationRequestError:
            return None
        if return_count is not None and not 1 <= return_count <= count:
            return None
        # A requested shortlist still ranks the full batch. No operand on a
        # ranking clause may disappear from an otherwise complete proposal.
        if 'rank' in roles and any('rank' in groups[index] and i not in ids
                                   and i != proposal.get('rank_quantity_id')
                                   for i, (index, _) in enumerate(self.quantities, 1)):
            return None
        actions = dict(tools, generate='llm_molecular_generator')
        assignments = tuple(frozenset(actions[r] for r in group if r in actions) for group in groups)
        return DesignPlan(analyses, frozenset(excluded), implicit, assignments, tuple(background), count, stated,
                          resume_at=resume_at, return_count=return_count)


def valid_design_background(clauses, ids, *, resume_at=None):
    """Only complete input-free clauses can describe prior work or a later use."""
    from src.agent.contracts.displayed_row import has_prediction_row
    from src.agent.contracts.generation_request import parent_design_count
    from src.agent.planning.request_parsing import positive_intent_text
    from src.agent.property_constraints import requested_property_bounds
    from src.agent.scientific_session.decision_inputs import has_explicit_molecule
    from src.agent.scientific_session.web_requirements import controlled_operation_requested, valid_setting_ids

    if not valid_setting_ids(clauses, ids):
        return False
    superseded = set()
    if resume_at is not None:
        from src.agent.contracts.concept_request import parent_design_restricted
        from src.agent.contracts.generation_request import contains_batch_quantity
        from src.agent.scientific_session.web_requirements import named_analysis_tools
        superseded = generation_stop_ids(clauses).union(
            i for i, clause in enumerate(clauses, 1) if parent_design_restricted(clause))
        if (type(resume_at) is not int or not superseded.issubset(ids)
                or not max(superseded, default=ids[0]) < resume_at <= len(clauses) or resume_at in ids):
            return False
        current = clauses[resume_at - 1]
        if not current.strip() or positive_intent_text(current) != current:
            return False
        for i in ids:
            clause = clauses[i - 1]
            if contains_batch_quantity(clause) or (i in superseded and (
                    named_analysis_tools(clause) or controlled_operation_requested(clause))):
                return False
    try:
        for i, clause in enumerate(clauses, 1):
            if i in ids:
                if (i not in superseded and positive_intent_text(clause) != clause or has_prediction_row(clause)
                        or has_explicit_molecule(clause) or TARGET_PATTERN.search(clause)
                        or parent_design_count(clause) or any(requested_property_bounds(clause))):
                    return False
            elif controlled_operation_requested(clause):
                return False
    except GenerationRequestError:
        return False
    return True


def design_work(query, background):
    """Exclude only agreed one-based background clauses, keeping other clauses separate."""
    from src.agent.planning.request_parsing import request_clauses
    if not background:
        return query
    skip = frozenset(background)
    return ''.join('\n' if i in skip else clause
                   for i, clause in enumerate(request_clauses(query), 1))


def _reviewable_target_clause(target, clauses, quantities, subjects, *, legacy):
    """Offer a possible clause break, never an alternative target identifier."""
    if any(not word.isalpha() or word.isupper() for word in target.unknown):
        return None
    positions = [i for i, text in enumerate(clauses) if TARGET_PATTERN.search(text)]
    if len(positions) != 1:
        return None
    index = positions[0]
    head = clauses[index]
    # A molecular subject before the target can introduce another
    # instruction in the same clause. Keep a standalone list member, a
    # second identity, or an identifier with digits out of this offer.
    anchors = list(TARGET_PATTERN.finditer(head))
    sources = set(subjects) | {i for i, _ in quantities}
    if len(anchors) == 1 and len(target.unknown) == 1 and index in sources:
        anchor, = anchors
        projected = joined_target_projection(head, anchor.end(), target.unknown[0])
        prefix = [head[:anchor.start()]]
        if projected and (molecular_batch_operand(prefix) or subjects and unquantified_molecular_clauses(prefix)):
            checked = analyze_target_request(''.join((*clauses[:index], projected, *clauses[index + 1:])))
            if not checked.needs_clarification and checked.targets == target.targets:
                return index + 1, index
    if head[-1] not in ',，' or index + 1 not in sources:
        return None
    end = len(head[:-1].rstrip())
    if not any(m.end() == end for m in TARGET_PATTERN.finditer(head)):
        return None
    # A standalone identifier remains a possible second target. A whole
    # phrase, however, can occupy one token in the target-list grammar.
    # Require both Pi readings to bind that very clause to generation.
    items = [c.strip().rstrip(',，。.!！?？;；').strip() for c in clauses[index + 1:]]
    if any(item.isascii() and item in target.unknown for item in items):
        return None
    item = items[0]
    # With competing quantities, the first may count a different protein.
    if (item in target.unknown and (legacy or len(quantities) > 1)
            and not ends_in_batch_quantity(item) and not molecular_batch_operand([item])):
        return None
    from src.agent.tools.activity_input import requested_target_species
    try:
        requested_target_species(''.join(clauses))
    except ValueError:
        return None
    # Test just this boundary. Other labels, lists and qualifications
    # must still resolve to the same identity. Pi sees the unedited text.
    projection = ''.join((*clauses[:index], head[:-1] + '；', *clauses[index + 1:]))
    checked = analyze_target_request(projection)
    if not checked.needs_clarification and checked.targets == target.targets:
        return index + 1, index + 1
    return None


def design_inputs(query: object, requested_count=None, *, legacy=False, reviewed=None) -> DesignInputs | None:
    """Offer possible batch operands. Only a verified plan can authorize generation."""
    from src.agent.planning.request_parsing import extract_top_n, request_clauses
    from src.agent.scientific_session.decision_inputs import has_explicit_molecule

    if not isinstance(query, str):
        return None
    targeted = bool(TARGET_PATTERN.search(query))
    if legacy and not targeted:
        return None
    clauses = tuple(request_clauses(query))
    stops = generation_stop_ids(clauses) if not legacy else ()

    def possible_operands(parts):
        # The count parser rejects an entire request if any clause is negated.
        # Offer only provisional operands, preserving indices and all original text for Pi.
        return tuple('\n' if i in stops else part for i, part in enumerate(parts, 1)) if stops else parts

    if not targeted:
        from src.agent.contracts.docking_intent import needs_docking_review
        if needs_docking_review(query):
            return None
        # A quantity is only a possible operand, even without a familiar
        # generation verb or molecule noun. Only the UI can replace a bad size.
        manual_override = False
        if requested_count is not None:
            try:
                validate_generation_count(requested_count)
            except GenerationRequestError:
                return None
        from src.agent.property_constraints import without_descriptor_quantities
        # Number only possible output sizes. Keep full source clauses for
        # both readings, permission checks and evaluation of the constraints.
        try:
            operands = possible_operands(clauses)
            quantities = batch_quantities([without_descriptor_quantities(c) for c in operands])
        except GenerationRequestError as exc:
            # An ordinal, truncated input or multiple possible operands stay unresolved.
            if requested_count is None or not isinstance(exc.value, str):
                return None
            manual_override = True
            quantities = ()
        subjects = (manual_batch_subjects(operands) if manual_override else
                    unquantified_molecular_clauses(operands, require_noun=False) if not quantities else ())
        if not (subjects or quantities):
            return None
    if has_explicit_molecule(query) or requests_structural_modification(query):
        return None
    if (legacy or not targeted) and extract_top_n(query, default=0):
        return None
    if not targeted:
        from src.agent.planning.request_parsing import positive_intent_text
        from src.agent.scientific_session.web_requirements import named_analysis_tools
        target = analyze_target_request(query)
        if (target.explicit or target.unknown or target.qualified or not supported_columns(query)
                or set(named_analysis_tools(positive_intent_text(query))) - set(_UNTARGETED_TOOLS.values())):
            return None
        if subjects:
            return DesignInputs(None, requested_count or DEFAULT_GENERATION_COUNT, clauses,
                                subjects=subjects, manual_override=manual_override,
                                needs_source_choice=not manual_override)
        # Counts of reasons, examples or local results are not necessarily
        # numbers of molecules. A standalone count gets the same source choice.
        return DesignInputs(None, requested_count, clauses, quantities=quantities,
                            needs_source_choice=not named_analysis_tools(query))
    # A receipt without a target-clause binding must still pass the original parser.
    bind_source = not legacy and (reviewed is None or type(reviewed) is dict and 'target_clause' in reviewed)
    role = declared_design_target(query) if bind_source else None
    ambiguous = None
    if role:
        target_clause, operands = role.operands(clauses)
        identifier = role.identifier
    else:
        target = analyze_target_request(query)
        if len(target.targets) != 1 or target.qualified:
            return None
        target_clause, operands = None, clauses
        identifier = target.targets[0]
        if target.unknown:
            ambiguous = target
    try:
        operands = possible_operands(operands)
        quantities = batch_quantities(operands)
        if quantities and not legacy and (reviewed is None or type(reviewed) is dict and 'quantity_ids' in reviewed):
            # A final operand can have no following noun. Only extend the end
            # so the indices of earlier quantities and original clauses stay stable.
            from src.agent.property_constraints import without_descriptor_quantities
            tail = operands[-1].rstrip().rstrip('。.!！?？') + ' '
            if ends_in_batch_quantity(without_descriptor_quantities(tail)):
                quantities = batch_quantities((*operands[:-1], tail))
        if requested_count is not None:
            validate_generation_count(requested_count)
        subjects = () if legacy else unquantified_molecular_clauses(operands, require_noun=role is None)
        # A single target can also be the starting point for new work.
        # Do not require a known output noun. Both readings must independently
        # locate the sole source clause, including when replaying a receipt.
        if bind_source and not (role or subjects or quantities):
            from src.agent.scientific_session.web_requirements import named_analysis_tools
            sources = [i for i, text in enumerate(clauses, 1) if TARGET_PATTERN.search(text)]
            if len(sources) != 1:
                return None
            target_clause, = sources
            subjects = unquantified_molecular_clauses(operands, require_noun=False)
            analyses = set(named_analysis_tools(query))
            if not subjects or not analyses.issubset(_TOOLS.values()) or not supported_columns(query):
                return None
            # A comma can start an instruction regardless of whether the
            # target-list parser happens to recognize its first word.
            boundary = _reviewable_target_clause(target, clauses, (), subjects, legacy=False)
            if boundary:
                return DesignInputs(identifier, requested_count or DEFAULT_GENERATION_COUNT, clauses,
                                    batch_clause=boundary[1], target_clause=target_clause, subjects=subjects)
            if ambiguous:
                return None
            # Only a target alone or a single activity analysis has its own
            # subject review. A joint request needs one plan for all steps.
            return DesignInputs(identifier, requested_count or DEFAULT_GENERATION_COUNT, clauses,
                                target_clause=target_clause, subjects=subjects,
                                needs_source_choice=not analyses or analyses == {_TOOLS['activity']})
        if subjects:
            # No design role can own a database lookup or other unsupported
            # operation. Keep e.g. experimental structures with their record.
            from src.agent.scientific_session.web_requirements import named_analysis_tools
            subjects = tuple(i for i in subjects
                             if set(named_analysis_tools(clauses[i])).issubset(_TOOLS.values()))
        if (role or subjects) and not supported_columns(query):
            if role:
                return None
            subjects = ()
        if role or subjects or ambiguous:
            if not (subjects or quantities):
                return None
            batch_clause = None
            if subjects:
                # Only descriptor values were present. A setting supplies the
                # size, never the decision to create a new batch.
                quantities = ()
                if requested_count is None:
                    requested_count = DEFAULT_GENERATION_COUNT
            if ambiguous:
                boundary = _reviewable_target_clause(ambiguous, clauses, quantities, subjects, legacy=not bind_source)
                if boundary is None:
                    return None
                target_clause, batch_clause = boundary
            return DesignInputs(identifier, requested_count, clauses, batch_clause,
                                quantities, target_clause, subjects)
        # Multiple sizes or a possible stop make a whole-query count unreliable.
        # Bind only the operands identified in two independent readings.
        if len(quantities) > 1 or (stops and quantities):
            return DesignInputs(identifier, requested_count, clauses, quantities=quantities)
        count = preflight_generation_request(query, requested_count, count_supplied=requested_count is not None)
        explicit = count is not None and (requested_count is None or has_generation_intent(query))
        operand = None if explicit and requested_count is not None else molecular_batch_operand(clauses)
        if not explicit:
            # A quantity cannot turn a record request with incompatible
            # fields into a batch. Never choose an operation by its topic.
            if not supported_columns(query):
                return None
            if operand is None:
                if not quantities:
                    return None
                return DesignInputs(identifier, requested_count, clauses, quantities=quantities)
        if operand is not None:
            index, amount = operand
            return DesignInputs(identifier, requested_count if requested_count is not None else amount,
                                clauses, None if explicit else index)
    except GenerationRequestError:
        return None
    return DesignInputs(identifier, count, clauses)


def supported_columns(query, *, structures=()):
    """Check requested field IDs outside the complete, validated structures."""
    for value in structures:
        query = re.sub(r'(?<![A-Za-z0-9_])' + re.escape(value) + r'(?![A-Za-z0-9_])', ' ', query)
    # Activity is a separate, explicitly bound prediction step in a design.
    if any(pattern.search(query) for key, pattern in UNREVIEWED_METRICS if key not in {'activity', 'potency'}):
        return False
    residual = TARGET_PATTERN.sub(' ', DESCRIPTOR_FIELD.sub(' ', query))
    residual = re.sub(r'\b(?:SMILES|ADMET?)\b', ' ', residual, flags=re.ASCII | re.I)
    return not re.search(r'[a-z][A-Z]|[A-Z]{2,}|[A-Za-z]\d', PROFILE_ACTION.sub(' ', residual))


def design_analysis_tools(query: object) -> frozenset[str]:
    """Compatibility for synchronous callers with no Pi proposal, using explicit fields only."""
    from src.agent.planning.request_parsing import positive_intent_text
    from src.agent.contracts.docking_intent import needs_docking_review
    from src.agent.scientific_session.web_requirements import forbidden_analysis_tools, named_analysis_tools

    inputs = design_inputs(query, legacy=True)
    if not inputs or inputs.can_defer or not supported_columns(query) or needs_docking_review(query):
        return frozenset()
    try:
        if forbidden_analysis_tools(query):
            return frozenset()
    except ValueError:
        return frozenset()
    tools = set()
    property_basis = False
    for clause in inputs.clauses:
        positive = positive_intent_text(clause)
        names = set(named_analysis_tools(positive))
        if '排名' in positive:
            names.add('candidate_ranker')
        if 'candidate_ranker' in names:
            if DESCRIPTOR_FIELD.search(clause):
                return frozenset()
            property_basis |= 'property_calculator' in names
        tools.update(names)
    if property_basis and tools.intersection({'activity_predictor', 'admet_predictor'}):
        return frozenset()
    return frozenset(tools) if 'property_calculator' in tools and tools <= set(_TOOLS.values()) else frozenset()
