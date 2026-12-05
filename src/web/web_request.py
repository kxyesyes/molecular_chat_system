"""Immutable preparation for the complete Web domain; never executes science."""
from dataclasses import dataclass
import json

from src.agent.contracts import AgentContext
from src.agent.contracts.generation_request import preflight_generation_request
from src.agent.contracts.resolved_molecule import ResolvedScientificMolecule
from src.agent.contracts.web_requirements import (
    WEB_PROFILE_REVISION, WEB_TOOLS, WEB_REQUIREMENTS_MAX_BYTES, WebTaskRequirements, plain_json,
)
from src.agent.scientific_session.decision_bounds import context_value, validate_json
from src.agent.scientific_session.decision_history import history_pairs
from src.agent.scientific_session.web_requirements import compile_web_requirements, required_web_tools
from .decision_request import DecisionAdmissionError, validate_request_envelope


@dataclass(frozen=True)
class PreparedWebDecision:
    _context_json: str
    request_kind: str
    allowed_tools: frozenset[str]
    required_tools: frozenset[str]
    requirements: WebTaskRequirements
    config_generation: str | None
    binding_profile: str = WEB_PROFILE_REVISION

    @property
    def context(self):
        raw = json.loads(self._context_json)
        if raw['resolved_molecule'] is not None:
            raw['resolved_molecule'] = ResolvedScientificMolecule(**raw['resolved_molecule'])
        return AgentContext(**raw)


def prepare_web_request(payload, *, session_id, trace_id, references=None,
                        config_generation=None, history=(), max_output_tokens=1500,
                        input_max_chars=24000, history_max_chars=2000,
                        scientific_input_max_chars=None,
                        allow_molecular_clarification=False, prior_target_context=None,
                        prior_candidate_context=None, prior_activity_context=None, tool_free_consultation=False,
                        implicit_records=None, review_local_retrieval=False, local_search_topic_required=False,
                        descriptor_repeat_of=None, prediction_tool=None, prediction_smiles=(), prediction_rows=None,
                        prediction_row_count=None, target_accessions=None, repeat_evaluation=None, reviewed_card=None,
                        describe_literal_structures=False, reviewed_consultation_query=None):
    envelope = validate_request_envelope(payload, session_id=session_id, trace_id=trace_id,
                                        config_generation=config_generation)
    from src.agent.contracts.activity_training_request import requests_activity_training
    if requests_activity_training(envelope.query):
        raise DecisionAdmissionError('activity_training_page_required')
    try:
        if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= 8192:
            raise DecisionAdmissionError('invalid_decision_model_options')
        if any(type(value) is not int or value < 0 for value in (input_max_chars, history_max_chars)):
            raise DecisionAdmissionError('invalid_decision_model_options')
        if scientific_input_max_chars is not None and (
                type(scientific_input_max_chars) is not int or scientific_input_max_chars < 0):
            raise DecisionAdmissionError('invalid_decision_model_options')
        selected = None
        query = envelope.query
        if tool_free_consultation:
            from src.agent.contracts.consultation_request import (
                asks_about_given_information, mentions_assay_concentration, tool_free_consultation_requested,
                unbound_molecular_question)
            from src.agent.contracts.docking_intent import explicit_docking_action
            if (tool_free_consultation is not True
                    or not (reviewed_consultation_query == query
                            or tool_free_consultation_requested(query) or mentions_assay_concentration(query)
                            or explicit_docking_action(query) or unbound_molecular_question(query)
                            or asks_about_given_information(query, prior_activity_context=prior_activity_context,
                                                            prior_candidate_context=prior_candidate_context))
                    or envelope.reference is not None or envelope.selection is not None):
                raise DecisionAdmissionError('consultation_requires_clarification')
            count_supplied = False
        else:
            # The envelope's default is not caller authority. Preserve omitted/null
            # counts so canonical prose parsing can still determine the plan count.
            count_supplied = payload.get('mol_count') is not None
            requested_count = preflight_generation_request(query, envelope.mol_count,
                count_supplied=count_supplied, field='mol_count')
            from src.agent.utils.validators import InputValidator
            molecular_input = InputValidator().analyze_molecular_input(query)
            if molecular_input.blocks_execution:
                raise DecisionAdmissionError('invalid_molecular_input' if molecular_input.validation_available
                                             else 'molecular_validation_unavailable')
            missing_subject = (allow_molecular_clarification is True
                               and envelope.reference is None and envelope.selection is None)
            if references is not None and not missing_subject:
                try:
                    selected = references.resolve(query, envelope.reference, envelope.selection,
                        session_id=session_id, enable_tools=envelope.enable_tools,
                        **({'conditional_goal': True} if repeat_evaluation or reviewed_card else {}))
                    if reviewed_card is not None and selected != reviewed_card:
                        raise ValueError('The selected card is no longer current.')
                    query = references.continuation_query(query, selected, session_id=session_id)
                except ValueError:
                    raise DecisionAdmissionError('scientific_reference_unavailable') from None
            elif envelope.reference is not None or envelope.selection is not None:
                raise DecisionAdmissionError('scientific_reference_unavailable')
        context = AgentContext(query, trace_id, user_id=session_id, session_id=session_id,
            temperature=envelope.temperature, mol_count=envelope.mol_count,
            memory=history_pairs(list(history)), resolved_molecule=selected,
            metadata={'capabilities': {'scientific_tools': envelope.enable_tools and not tool_free_consultation,
                                       'rag': envelope.enable_rag and not tool_free_consultation},
                      'rag_count': envelope.rag_count,
                      'decision_output_limit': max_output_tokens,
                      'decision_input_max_chars': input_max_chars,
                      'decision_history_max_chars': history_max_chars})
        if repeat_evaluation is not None:
            repeat_evaluation.validate(envelope, molecular_input, selected)
            context.active_skill = 'comprehensive_evaluation'
            context.metadata['repeat_evaluation'] = repeat_evaluation.metadata()
        if descriptor_repeat_of is not None and selected is not None:
            # A requested recomputation has its own reference claim. Retrying that
            # same calculation still uses the same prior trace and claim.
            context.metadata['descriptor_repeat_of'] = descriptor_repeat_of
        if tool_free_consultation:
            context.metadata['tool_free_consultation'] = True
        if target_accessions is not None:
            context.metadata['selected_target_accessions'] = list(target_accessions)
        if prediction_tool is not None:
            # Model-proposed structures have already been resolved to server-issued slots.
            # The immutable compiler checks them against the original input and permissions.
            context.metadata['selected_prediction'] = {'tool': prediction_tool, 'smiles': list(prediction_smiles)}
            if prediction_rows:
                context.metadata['selected_prediction']['rows'] = dict(prediction_rows)
                if prediction_row_count is not None:
                    context.metadata['selected_prediction']['row_count'] = prediction_row_count
        if count_supplied:
            context.metadata['requested_count'] = requested_count
        # Server-only admission from the reviewed compiler, never a wire flag.
        # The resolver still forbids tool dispatch until a valid subject exists.
        if not tool_free_consultation and allow_molecular_clarification is True:
            from .scientific_obligations import ScientificObligationCompiler
            context.metadata['allow_molecular_clarification'] = True
            context.metadata['molecular_clarification_tools'] = list(
                ScientificObligationCompiler().clarification_tools(query))
        elif not tool_free_consultation and envelope.reference is None and envelope.selection is None:
            from src.agent.tools.activity_input import is_bare_generic_activity_request
            if is_bare_generic_activity_request(query):
                context.metadata['allow_molecular_clarification'] = True
                context.metadata['molecular_clarification_tools'] = ['activity_predictor']
        allowed = frozenset() if tool_free_consultation else WEB_TOOLS
        if not envelope.enable_tools:
            allowed &= {'rag_search'}
        if not envelope.enable_rag:
            allowed -= {'rag_search'}
        if local_search_topic_required:
            context.metadata['local_search_topic_required'] = True
        if review_local_retrieval:
            from src.agent.contracts.retrieval_scope import database_sources
            from src.agent.planning.request_parsing import positive_intent_text
            if database_sources(positive_intent_text(query)) == {'local'}:
                context.metadata['review_local_retrieval'] = True
        requirements = compile_web_requirements(context, allowed_tools=allowed)
        required = required_web_tools(requirements)
        records = {key: value for key, value in (
            ('prior_target_context', prior_target_context), ('prior_candidate_context', prior_candidate_context),
            ('prior_activity_context', prior_activity_context)) if value is not None}
        if (not required and not records and implicit_records is not None
                and envelope.reference is None and envelope.selection is None):
            available = implicit_records()
            # Incidental context cannot crowd out the actual question. Keep the
            # complete record set or omit it, never silently drop rows or fields.
            if len(json.dumps(available, ensure_ascii=False, separators=(',', ':'))) <= history_max_chars:
                records = available
        if (describe_literal_structures and not required and envelope.reference is None
                and envelope.selection is None and query == envelope.query):
            from .default_tool_selection import literal_structure_context
            if structures := literal_structure_context(query):
                records = {**records, 'input_structures': structures}
        if not required and records:
            # A server-owned snapshot supports interpretation only. Seal it in
            # the same immutable request and provider budget as the question.
            projected = plain_json(requirements)
            context.metadata.update(records)
            projected['request']['metadata'].update(records)
            # Capacity errors must not masquerade as ambiguous user intent.
            # Validate before context_value's smaller allocation boundary and
            # before the immutable-plan codec turns all errors into one code.
            validate_json(projected, max_bytes=WEB_REQUIREMENTS_MAX_BYTES,
                          reason='invalid_web_requirements', capacity_reason='decision_input_budget_exceeded')
            requirements = compile_web_requirements(context, allowed_tools=allowed)
        if required == frozenset({'activity_predictor'}):
            from types import SimpleNamespace
            from src.agent.scientific_session.decision_inputs import activity_input_target
            from src.agent.scientific_session.decision_policy import DecisionBoundaryError
            try:
                activity_input_target(SimpleNamespace(context=context, input_queries=[query]))
            except DecisionBoundaryError as exc:
                if str(exc) == 'activity_target_conflict_or_unknown':
                    raise DecisionAdmissionError('activity_target_conflict_or_unknown') from None
                raise
        if required and scientific_input_max_chars is not None and scientific_input_max_chars != input_max_chars:
            # Classification is server-owned. Freeze the chosen budget into
            # both the context and its compiled request before any execution;
            # never change a prepared plan or lift a limit after overflow.
            context.metadata['decision_input_max_chars'] = scientific_input_max_chars
            requirements = compile_web_requirements(context, allowed_tools=allowed)
        # The model may select only actions compiled from this original request.
        return PreparedWebDecision(json.dumps(context_value(context), ensure_ascii=False,
            allow_nan=False), 'scientific' if required else 'chat', required, required,
            requirements, envelope.config_generation)
    except DecisionAdmissionError:
        raise
    except (ValueError, TypeError) as exc:
        from src.agent.scientific_session.web_requirements import UnroutedDocking, UnroutedPrediction
        if isinstance(exc, (UnroutedPrediction, UnroutedDocking)):
            # The compiler reason lets the runtime review intent without granting a tool.
            raise DecisionAdmissionError('request_clarification_required') from exc
        if exc.args == ('decision_input_budget_exceeded',):
            raise DecisionAdmissionError('decision_input_budget_exceeded') from None
        # Forward only this closed admission reason, never exception text or
        # diagnostics from validators, generation preflight or dependencies.
        if type(exc) is ValueError and exc.args in (
                ('molecular_input_required',), ('target_clarification_required',),
                ('prediction_options_clarification_required',), ('prediction_row_clarification_required',), ('rag_disabled',)):
            raise DecisionAdmissionError(exc.args[0]) from None
        raise DecisionAdmissionError('request_clarification_required') from None
