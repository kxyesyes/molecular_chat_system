"""Bind one or more reviewed predictions to the original structure and permitted tools."""
from dataclasses import asdict, dataclass, replace
import re

from src.agent.contracts.resolved_molecule import ResolvedScientificMolecule
from src.agent.planning.request_parsing import partition_clauses, positive_intent_text, request_clauses
from src.system.molecular_input_parser import measurement_input_text


REPORT_SCOPE_FIELDS = frozenset({'background_clauses', 'background_text', 'past_limits', 'reporting_only'})


_MEASUREMENTS = {
    'property_calculator': 'properties',
    'drug_likeness_assessment': 'rules',
    'admet_predictor': 'admet',
    'activity_predictor': 'activity',
    'reverse_target_predictor': 'targets',
    'target_database_search': 'structures',
}


def valid_report_tools(tools, available):
    """Pi orders independent measurements. A dependent read needs its source first."""
    if (type(tools) is not list or not 0 < len(tools) <= len(available)
            or any(type(name) is not str or name not in available for name in tools)
            or len(set(tools)) != len(tools)):
        return False
    return ('target_database_search' not in tools
            or 'reverse_target_predictor' in tools[:tools.index('target_database_search')])


def report_clauses(query):
    """Offer the same unaltered clauses to both readings, independently of a proposed plan."""
    clauses = request_clauses(query)
    return dict(enumerate(clauses, 1)) if 1 < len(clauses) <= 64 else {}


def report_permission_text(query, proposal):
    if 'past_limits' not in proposal:
        return query
    return current_permission_text(query, proposal.get('background_clauses'), proposal['past_limits'])


def current_permission_text(query, background, quotes):
    """Rebuild the permission check from whole clauses. Never rewrite the tool input."""
    from src.agent.contracts.concept_request import COMPUTATION_RESTRICTION, computation_restricted, prediction_restricted
    from src.agent.scientific_session.web_requirements import forbidden_analysis_tools, valid_setting_ids

    clauses = report_clauses(query)
    if (not valid_setting_ids(clauses, background) or type(quotes) is not dict or not quotes
            or not quotes.keys() <= {str(i) for i in background}
            or computation_restricted(query) or prediction_restricted(query)):
        raise ValueError('unverified_report_limit')
    for key, quote in quotes.items():
        clause = clauses[int(key)]
        # A bare prohibition has no separate context to cite. The scope must
        # be grounded in this exact clause, never in the present instruction.
        if (type(quote) is not str or not any(c.isalnum() for c in quote) or clause.count(quote) != 1
                or COMPUTATION_RESTRICTION.match(clause.strip())
                or not any(c.isalnum() for c in positive_intent_text(clause))
                or forbidden_analysis_tools(clause) != forbidden_analysis_tools(clause.replace(quote, ''))):
            raise ValueError('unverified_report_limit')
    return ''.join(text for i, text in clauses.items() if str(i) not in quotes)


def _same_ids(value, ids):
    return type(value) is list and value == ids and all(type(i) is int for i in value)


def _restriction_has_operands(query):
    """Neither a presentation limit nor an excluded tool can supply a report input."""
    from src.agent.planning.request_parsing import request_clause_parts
    from src.agent.scientific_session.decision_inputs import has_explicit_molecule
    from src.agent.tools.activity_input import requested_activity_targets

    for body, _ in request_clause_parts(query):
        active = positive_intent_text(body)
        if active != body:
            # Check the excluded span in isolation. Never parse the remaining
            # punctuation of a removed sentence as a new molecular field.
            excluded = body.removeprefix(active) if body.startswith(active) else body.removesuffix(active)
            if has_explicit_molecule(excluded) or requested_activity_targets(excluded):
                return True
    return False


def _presentation_limits(clauses, limits, *, reviewed=False):
    """Do not reopen a stopped operation for review as a display preference."""
    from src.agent.contracts.concept_request import declines_execution
    from src.agent.scientific_session.web_requirements import profile_restriction_parts

    for i in limits:
        clause = clauses[i - 1]
        parts = profile_restriction_parts(clause)
        if reviewed and not parts:
            # Two readers can agree on a format without a negation marker.
            # A malformed restriction or a new measurement cannot disappear here.
            from src.agent.planning.request_parsing import _NEGATION
            if (re.search(_NEGATION, clause, re.I) or declines_execution(clause, clause)
                    or not _report_fields_covered(clause, ())):
                return False
            continue
        if not parts or any(declines_execution(clause, tail) for tail in parts[1:]):
            return False
    return True


def report_permitted(query, proposal):
    """The catalog describes capabilities. Only a proposed call needs authorization."""
    from src.agent.contracts.concept_request import COMPUTATION_RESTRICTION
    from src.agent.scientific_session.web_requirements import (
        forbidden_analysis_tools, permitted_operation_text, unresolved_limits,
    )

    try:
        current = report_permission_text(query, proposal)
        if not permitted_operation_text(current, review_limits=True):
            return False
        # Keep original clause IDs even when an earlier restriction has expired.
        # Presentation roles never remove text from permission or input checks.
        past = proposal.get('past_limits', {})
        limits = [i for i in unresolved_limits(query) if str(i) not in past]
        if limits or 'reporting_only' in proposal:
            if not limits or not _same_ids(proposal.get('reporting_only'), limits):
                return False
            if not _presentation_limits(request_clauses(query), limits):
                return False
        if _restriction_has_operands(current):
            return False
        denied = forbidden_analysis_tools(current)
        return not denied.intersection(proposal['tools']) and not any(
            COMPUTATION_RESTRICTION.search(c) and not forbidden_analysis_tools(c)
            for c in request_clauses(current))
    except ValueError:
        return False


def complementary_work(query, text):
    """Use only the rest of the original text after an unambiguous edge quotation."""
    from src.agent.contracts.concept_request import COMPUTATION_RESTRICTION
    if not isinstance(text, str) or not text.strip() or query.count(text) != 1:
        raise ValueError
    if query.startswith(text):
        work = query[len(text):]
    elif query.endswith(text):
        work = query[:-len(text)]
    else:
        raise ValueError
    # A verbatim quote can still split a prohibition across the two spans.
    boundary = len(text) if query.startswith(text) else len(work)
    if any(m.start() < boundary < m.end() for m in COMPUTATION_RESTRICTION.finditer(query)):
        raise ValueError
    if not work.strip():
        raise ValueError
    return work


def report_parts(query, proposal):
    """Return the verified edge and its exact complement. The caller decides what may be omitted."""
    if 'background_text' in proposal:
        if 'background_clauses' in proposal or 'past_limits' in proposal or len(request_clauses(query)) > 64:
            raise ValueError
        text = proposal['background_text']
        return text, complementary_work(query, text)
    if 'background_clauses' not in proposal:
        return '', query
    ids = proposal['background_clauses']
    clauses = list(report_clauses(query).values())
    background, work, first = partition_clauses(clauses, ids)
    if not first and ids[-1] != len(clauses):
        raise ValueError
    return background, work


def report_covers(query, proposal, topics, *, structures=()):
    """Only an agreed, input-free background can explain an omitted analysis."""
    from src.agent.scientific_session.web_requirements import readonly_operation_text

    missing = topics - set(proposal['tools'])
    if 'background_clauses' not in proposal and 'background_text' not in proposal:
        return not missing and bool(readonly_operation_text(query, review_limits=True))
    return valid_analysis_background(query, proposal, missing=missing, structures=structures)


def valid_analysis_background(query, proposal, *, missing=frozenset(), structures=()):
    try:
        background, work = report_parts(query, proposal)
        unrestricted = background
        if 'past_limits' in proposal:
            clauses = report_clauses(query)
            unrestricted = ''.join(clauses[i] for i in proposal['background_clauses']
                                   if str(i) not in proposal['past_limits'])
        if 'background_text' in proposal:
            # A quotation must not cut a structure or change its target. Keep
            # the original report operands, including duplicate structures.
            from src.agent.tools.activity_input import requested_activity_targets
            if (requested_activity_targets(query) != requested_activity_targets(work)
                    or structures and report_structures(work)[0] != structures):
                return False
        return (positive_intent_text(unrestricted) == unrestricted
                and valid_analysis_spans(background, work, missing=missing))
    except ValueError:
        return False


def background_has_operands(background):
    """Do not discard molecular inputs, row references, targets, counts or thresholds."""
    from src.agent.contracts.displayed_row import has_prediction_row
    from src.agent.contracts.generation_request import parent_design_count
    from src.agent.property_constraints import requested_property_bounds
    from src.agent.pdb_origin import entry_references
    from src.agent.scientific_session.decision_inputs import has_explicit_molecule
    from src.agent.tools.activity_input import requested_activity_targets

    return bool(entry_references(background) or has_explicit_molecule(background) or has_prediction_row(background)
                or requested_activity_targets(background) or parent_design_count(background)
                or any(requested_property_bounds(background)))


def valid_analysis_spans(background, work, *, missing=frozenset()):
    """Context may explain omitted topics but cannot supply operands or remove active work."""
    from src.agent.contracts.descriptor_request import PROFILE_TOOLS
    from src.agent.scientific_session.web_requirements import (
        PREDICTION_SKILLS, named_analysis_tools, readonly_operation_text,
    )

    active = set(named_analysis_tools(positive_intent_text(work)))
    # The same topic can occur in both periods. Only a mention confined
    # to the background may account for a tool absent from the proposal.
    return bool(missing <= set(PROFILE_TOOLS).union(PREDICTION_SKILLS)
                and readonly_operation_text(work, review_limits=True)
                and set(named_analysis_tools(positive_intent_text(background))) - active == missing
                and not background_has_operands(background))


def _report_fields_covered(text, tools):
    """Check scientific IDs only. Broad topic hints also match layout and ordinary prose."""
    from src.agent.contracts.descriptor_request import ADMET_ENDPOINT_ID, explicit_descriptor_metrics

    if 'admet_predictor' not in tools and (ADMET_ENDPOINT_ID.search(text)
            or re.search(r'\bADMET?\b', text, re.ASCII | re.I)):
        return False
    metrics = set(explicit_descriptor_metrics(text))
    if 'drug_likeness_assessment' in tools:
        metrics.discard('qed')
    return not metrics or 'property_calculator' in tools


def report_authorized(query, proposal, review):
    """All live report calls require a separate, exhaustive permission reading.

    Clause IDs address the original message. Neither a topic nor an offered
    tool implies consent. Only complete, operand-free holds can be set aside.
    """
    from src.agent.contracts.concept_request import COMPUTATION_RESTRICTION, computation_restricted
    from src.agent.planning.request_parsing import REQUEST_PROHIBITION
    from src.agent.scientific_session.web_requirements import valid_setting_ids

    permission = review.get('permission') if type(review) is dict else None
    if type(permission) is not dict or permission.keys() != {'now', 'holds'}:
        return False
    clauses = request_clauses(query)
    if not 1 <= len(clauses) <= 64 or ''.join(clauses) != query:
        return False
    holds = proposal.get('holds', {})
    if (type(holds) is not dict or not holds and 'holds' in proposal
            or holds.keys() - _MEASUREMENTS.keys() or holds.keys() & set(proposal['tools'])):
        return False
    confirmed = permission['holds']
    if type(confirmed) is not dict or confirmed.keys() != {_MEASUREMENTS[t] for t in holds}:
        return False
    held = set()
    for tool, ids in holds.items():
        if not valid_setting_ids(clauses, ids) or not _same_ids(confirmed[_MEASUREMENTS[tool]], ids):
            return False
        held.update(ids)
    try:
        background, work = report_parts(query, proposal)
        if background and background_has_operands(background):
            return False
        if 'past_limits' in proposal:
            quotes = proposal['past_limits']
            if (not isinstance(quotes, dict) or not quotes or not proposal.get('background_clauses')
                    or not quotes.keys() <= {str(i) for i in proposal['background_clauses']}):
                return False
            for key, value in quotes.items():
                clause = clauses[int(key) - 1]
                if (type(value) is not str or clause.count(value) != 1 or not any(c.isalnum() for c in value)
                        or not any(c.isalnum() for c in clause.replace(value, ''))
                        or re.search(REQUEST_PROHIBITION, value, re.I)):
                    return False
        excluded = set(proposal.get('background_clauses', ()))
        reporting = proposal.get('reporting_only', [])
        if 'reporting_only' in proposal and (not valid_setting_ids(clauses, reporting)
                or not _presentation_limits(clauses, reporting, reviewed=True)):
            return False
        if (excluded & held or (excluded | held).intersection(reporting)
                or any(background_has_operands(clauses[i - 1]) for i in held.union(reporting))):
            return False
        excluded.update(held)
        excluded.update(reporting)
        active = [i for i in range(1, len(clauses) + 1) if i not in excluded]
        if not active or not _same_ids(permission['now'], active):
            return False
        # Explicit stops are vetoes. A restriction must have a verified role,
        # never be silently counted as an affirmative calculation clause.
        if computation_restricted(query):
            return False
        if 'background_text' in proposal:
            if held or reporting:
                return False
            current = request_clauses(work)
        else:
            current = [clauses[i - 1] for i in active]
        if any(COMPUTATION_RESTRICTION.search(c) or re.match(REQUEST_PROHIBITION, c.strip(), re.I)
               for c in current):
            return False
        # Check column coverage only in the agreed current work. An unbound
        # field cannot create a tool call or be dropped from a complete report.
        return _report_fields_covered(''.join(current), proposal['tools'])
    except ValueError:
        return False


def report_matches_review(query, proposal, review, **expected):
    """Only an independent identification of all remaining work can confirm an exclusion."""
    if isinstance(review, dict) and 'permission' in review:
        if 'measurements' not in expected or 'tools' not in proposal or not report_authorized(query, proposal, review):
            return False
        expected['permission'] = review['permission']
    if 'reporting_only' in proposal:
        if not isinstance(review, dict) or not _same_ids(review.get('reporting_only'), proposal['reporting_only']):
            return False
        expected['reporting_only'] = proposal['reporting_only']
    if 'background_text' in proposal:
        try:
            _, work = report_parts(query, proposal)
        except ValueError:
            return False
        return review == dict(expected, calculation_text=work.strip(), prerequisites=[])
    if 'background_clauses' in proposal:
        from src.agent.scientific_session.web_requirements import readonly_operation_text

        # Legacy receipts without prerequisite review cannot set aside a potential action.
        if not isinstance(review, dict):
            return False
        if 'past_limits' in proposal:
            # The second reader sees neither the plan nor its temporal quotations.
            expected['past_limits'] = [i for i in report_clauses(query) if str(i) in proposal['past_limits']]
            if not _same_ids(review.get('past_limits'), expected['past_limits']):
                return False
        if 'past_limits' in proposal or 'prerequisites' in review or not readonly_operation_text(query):
            expected['prerequisites'] = []
        ids = proposal['background_clauses']
        # A complete multi-tool goal can occupy just one clause, with no exclusions.
        expected['calculation'] = [i for i, _ in enumerate(request_clauses(query), 1) if i not in ids]
        return review == expected and all(type(i) is int for i in review['calculation'])
    return review == expected


def evaluation_topics(query):
    """Check explicit coverage, never infer an entire workflow from a report title."""
    from src.agent.scientific_session.web_requirements import named_analysis_tools
    return set(named_analysis_tools(positive_intent_text(query))).intersection(_MEASUREMENTS)


def deferred_report_clauses(query, *, card=False):
    """A mention outside the operand clause needs interpretation, not an extra tool."""
    from src.agent.contracts.displayed_row import has_prediction_row
    from src.agent.scientific_session.decision_inputs import has_explicit_molecule
    from src.agent.scientific_session.web_requirements import unresolved_limits

    clauses = list(report_clauses(query).values())
    topics = evaluation_topics(query)
    if not clauses or not topics or not _presentation_limits(clauses, unresolved_limits(query)):
        return ()
    has_operand = has_prediction_row if card else has_explicit_molecule
    attached = {name for clause in clauses if has_operand(clause) for name in evaluation_topics(clause)}
    return clauses if topics - attached else ()


def partition_measurement(query, available_tools, scope):
    """Confirm clause ownership before a separate review of the proposed measurement."""
    from src.agent.scientific_session.web_requirements import check_clause_operands, unresolved_limits

    if type(scope) is not dict or scope.get('operation') not in available_tools:
        raise ValueError('unverified_measurement')
    tool = scope['operation']
    check_clause_operands(query, list(report_clauses(query).values()), tool, scope)
    background = [i for i, role in enumerate(scope['roles'], 1) if role == 'context']
    proposal = dict(tools=[tool])
    reporting = [i for i in unresolved_limits(query) if scope['roles'][i - 1] == 'presentation']
    if reporting:
        proposal['reporting_only'] = reporting
    if background:
        proposal['background_clauses'] = background
    return proposal


@dataclass(frozen=True)
class EvaluationInputs:
    query: str
    smiles: str
    available_tools: tuple[str, ...]
    card: ResolvedScientificMolecule | None = None
    verify_structure: bool = False
    speaker_text: str | None = None

    @property
    def operand_query(self):
        return self.speaker_text or measurement_input_text(self.query)

    @property
    def source_fields(self):
        # A one-row review cannot be replayed against another card, even with identical SMILES.
        return {'source': self.query, **({'card': asdict(self.card)} if self.card else {})}

    @property
    def can_repeat(self):
        # The separate repeat protocol checks counts only. A provisional
        # interpretation of the operand cannot authorize multiple full runs.
        return (not self.verify_structure and self.operand_query == self.query
                and set(self.available_tools) == set(_MEASUREMENTS))

    def deferred_clauses(self):
        return deferred_report_clauses(self.query, card=self.card is not None)

    def proposed_partition(self, scope):
        from src.agent.scientific_session.web_requirements import PREDICTION_SKILLS
        proposal = partition_measurement(self.query, self.available_tools, scope)
        tool, = proposal['tools']
        if ('background_clauses' not in proposal and tool not in PREDICTION_SKILLS
                and evaluation_topics(self.query) == {tool}):
            # Keep field-level checks for a descriptor with a separate input.
            return None
        return dict(row=1, **proposal)

    def accepts(self, proposal, *, scoped=False):
        fields = REPORT_SCOPE_FIELDS | {'holds'} if scoped else REPORT_SCOPE_FIELDS
        if type(proposal) is not dict or set(proposal) - fields != {'row', 'tools'}:
            return False
        tools = proposal['tools']
        if (type(proposal['row']) is not int or proposal['row'] != 1
                or not valid_report_tools(tools, self.available_tools)):
            return False
        from src.agent.scientific_session.web_requirements import PREDICTION_SKILLS
        requested = set(tools)
        if scoped:
            return bool(requested.intersection(PREDICTION_SKILLS) or 'background_clauses' in proposal
                        or 'background_text' in proposal or 'holds' in proposal)
        topics = evaluation_topics(self.query)
        structures = () if self.card else (self.smiles,)
        if not report_permitted(self.query, proposal) or not report_covers(
                self.query, proposal, topics, structures=structures):
            return False
        # A background prediction need not become a step. Without an independently
        # reviewed exclusion, descriptor-only requests keep their own workflow.
        return bool(requested.intersection(PREDICTION_SKILLS) or topics - requested)

    def matches_review(self, proposal, review):
        expected = dict(measurements=[_MEASUREMENTS[t] for t in proposal['tools']])
        if self.verify_structure:
            expected['structure'] = self.smiles
        if self.speaker_text:
            expected['role'] = 'speaker'
        return report_matches_review(self.query, proposal, review, **expected)

    def bind(self, record):
        source = self.source_fields
        if type(record) is not dict or any(record.get(k) != v for k, v in source.items()):
            return None
        proposal = {k: v for k, v in record.items() if k not in source and k not in ('review', 'admet_endpoints')}
        review = record.get('review')
        scoped = type(review) is dict and 'permission' in review
        if not self.accepts(proposal, scoped=scoped) or not self.matches_review(proposal, review):
            return None
        from src.agent.contracts.property_ranking_request import supported_columns
        from src.agent.scientific_session.web_requirements import PREDICTION_SKILLS, validate_prediction_controls
        tools = proposal['tools']
        if not self.card and 'reverse_target_predictor' in tools:
            from src.agent.routing.reverse_request import reverse_subjects
            if reverse_subjects(self.operand_query) != [self.smiles]:
                return None
        fields = self.query
        if 'admet_endpoints' in record:
            # Only the server attaches catalog IDs after checking both reads and the source quotes.
            # They are output columns, never new inputs, tools or prediction settings.
            from src.agent.admet_readback import _ENDPOINT, _column_pattern
            endpoints = record['admet_endpoints']
            if ('admet_predictor' not in tools or type(endpoints) is not list
                    or any(type(k) is not str or not _ENDPOINT.fullmatch(k) for k in endpoints)
                    or len(set(endpoints)) != len(endpoints)):
                return None
            if endpoints:
                fields = _column_pattern(endpoints).sub(' ', fields)
        if 'activity_predictor' in tools:
            from src.agent.contracts.descriptor_request import UNREVIEWED_METRICS
            from src.agent.tools.activity_input import (
                parse_activity_input, requested_activity_endpoint, requested_activity_targets,
            )
            from src.agent.tools.base_tool import BaseMolecularTool
            # A full discovery report can explicitly record missing target data.
            # An assay of a supplied target must bind it before any other step.
            if 'reverse_target_predictor' not in tools or requested_activity_targets(self.query):
                payload = ({'smiles': self.smiles, 'query': self.query} if self.card
                           else self.speaker_text or self.query)
                _, values, target = parse_activity_input(payload, BaseMolecularTool('evaluation', ''))
                if not target or values != [self.smiles] or requested_activity_endpoint(self.query) not in (None, 'pIC50'):
                    return None
                fields = dict(UNREVIEWED_METRICS)['pic50'].sub(' ', fields)
            fields = re.sub(r'(?<![A-Za-z0-9_-])RG-MPNN(?![A-Za-z0-9_-])', ' ', fields, flags=re.I)
        # A prose parser may skip an invalid neighbour in an enumerated
        # structure list. A one-row report cannot silently retain just the valid row.
        literal = re.escape(self.smiles)
        neighbour = rf'[a-zA-Z0-9_\]]\s*、\s*{literal}|{literal}\s*、\s*[a-zA-Z0-9_\[]'
        if re.search(neighbour, fields) or not supported_columns(fields, structures=(self.smiles,)):
            return None
        if not self.card:
            # An adjacent identifier cannot be a SMILES. Known output
            # columns were removed above, before checking for extra operands.
            from src.agent.utils.validators import ordered_input_match
            for identifier in re.findall(r'[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+', fields):
                if (ordered_input_match(fields, (self.smiles, identifier))
                        or ordered_input_match(fields, (identifier, self.smiles))):
                    return None
        for tool in tools:
            if tool in PREDICTION_SKILLS:
                validate_prediction_controls(self.query, PREDICTION_SKILLS[tool])
        return tuple(tools)

    def plan(self, tools):
        from src.agent.planning.step_templates import report_steps
        from src.agent.planning.task_planner import WorkflowPlan

        steps = []
        for step in report_steps(self.query, tools):
            # Downstream structures can only consume the verified target output.
            # Activity keeps the original target and prediction options.
            if not step.input_from:
                value = ({'smiles': self.smiles, 'query': self.query}
                         if step.tool_name == 'activity_predictor' else self.smiles)
                step = replace(step, input_data=value)
            if len(tools) == 1:
                step = replace(step, required=True, continue_on_error=False)
            steps.append(step)
        return WorkflowPlan('comprehensive_evaluation', steps, {'input_type': 'molecule'})


def supports_evaluation(registered):
    """A separate report decision is only needed for cross-domain capabilities."""
    from src.agent.contracts.descriptor_request import PROFILE_TOOLS

    supported = set(registered).intersection(_MEASUREMENTS)
    return len(supported) >= 2 and not supported.issubset(PROFILE_TOOLS)


def evaluation_offer(query, registered, *, card=None):
    """Decide whether to offer a choice. A sealed step may later have just one permission."""
    if not supports_evaluation(registered):
        return None
    inputs = evaluation_inputs(query, registered, card=card)
    return inputs if inputs and supports_evaluation(inputs.available_tools) else None


def reviewed_report_text(query, record, tools):
    """Reconstruct the verified operand spelling for dispatch and evidence checks only."""
    speaker = record.get('review', {}).get('role') == 'speaker'
    if not speaker and ('rows' in record or measurement_input_text(query) == query):
        return query
    if 'rows' in record:
        from .comparison_request import comparison_inputs
        inputs = comparison_inputs(query, tools)
    else:
        inputs = evaluation_inputs(query, tools)
    if (not inputs or speaker != bool(inputs.speaker_text)
            or set(inputs.bind(record) or ()) != set(tools)):
        raise ValueError('invalid_report_subject')
    return inputs.speaker_text if speaker else inputs.operand_query


def report_structures(query, *, source=None):
    """Offer the same provisional reading to both report sizes, before deduplication."""
    from src.agent.evidence_followup import comparison_structures
    from src.agent.scientific_session.web_requirements import speaker_input_candidate, speaker_input_rows

    # A successful parse can still contain the speaker as an extra iodine
    # atom. Only Pi's independent role and exact structure check can bind it.
    alternative = speaker_input_candidate(query)
    if alternative:
        try:
            rows = comparison_structures(alternative)
        except ValueError:
            rows = ()
        if rows and speaker_input_rows(query, source=source, report_rows=rows) == rows:
            return rows, alternative
    return comparison_structures(query), None


def evaluation_inputs(query, allowed_tools, *, card=None):
    """Rebuild the operand and catalog under the permissions in effect at this step."""
    from src.agent.contracts.displayed_row import has_prediction_row
    from src.system.molecular_input_parser import molecular_question_text
    from src.agent.scientific_session.web_requirements import external_operation_requested
    from src.agent.utils.validators import InputValidator
    from src.system.redaction import contains_secret_material

    if ((card is None and has_prediction_row(query))
            or external_operation_requested(query) or contains_secret_material(query)):
        return None
    verify_structure = False
    speaker_text = None
    try:
        parsed = InputValidator().analyze_molecular_input(query)
        if parsed.blocks_execution:
            return None
        if card is not None:
            from src.agent.scientific_session.decision_inputs import has_explicit_molecule
            if not isinstance(card, ResolvedScientificMolecule) or parsed.potential_smiles or has_explicit_molecule(query):
                return None
            # The reference service has checked the original display position. It is not a report row.
            smiles = card.canonical_smiles
        else:
            # Count complete fields before deduplication. The prose scanner
            # can miss a whole SMILES even when the tool parser validates it.
            text = molecular_question_text(measurement_input_text(query))
            rows, speaker_text = report_structures(text, source=parsed)
            if len(rows) != 1 or (parsed.valid_smiles and parsed.valid_smiles != rows):
                return None
            smiles, = rows
            verify_structure = not parsed.valid_smiles or bool(speaker_text)
            if verify_structure:
                from src.agent.tools.base_tool import BaseMolecularTool
                from src.agent.utils.validators import question_smiles
                # Do not promote a lone letter, a domain label or a negated input.
                parser = BaseMolecularTool('evaluation', '')
                if len(smiles) < 2 or question_smiles(positive_intent_text(speaker_text or text), parser) != [smiles]:
                    return None
    except ValueError:
        return None
    available = set(allowed_tools)
    if 'reverse_target_predictor' not in available:
        available.discard('target_database_search')
    tools = tuple(t for t in _MEASUREMENTS if t in available)
    return EvaluationInputs(query, smiles, tools, card, verify_structure, speaker_text) if tools else None
