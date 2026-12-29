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
from src.agent.scientific_session.web_requirements import (
    ExternalOperationReview, compile_web_requirements, required_web_tools,
)
from .decision_request import DOCKING_SETUP_MESSAGE, DecisionAdmissionError, validate_request_envelope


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


def validated_molecular_input(query):
    """Validate the full original message before any partial selection can be used."""
    from src.agent.utils.validators import InputValidator

    molecular_input = InputValidator().analyze_molecular_input(query)
    if molecular_input.blocks_execution:
        raise DecisionAdmissionError('invalid_molecular_input' if molecular_input.validation_available
                                     else 'molecular_validation_unavailable')
    return molecular_input


def prepare_web_request(payload, *, session_id, trace_id, references=None,
                        config_generation=None, history=(), max_output_tokens=1500,
                        input_max_chars=24000, history_max_chars=2000,
                        scientific_input_max_chars=None,
                        allow_molecular_clarification=False, prior_target_context=None,
                        prior_candidate_context=None, prior_activity_context=None, tool_free_consultation=False,
                        implicit_records=None, draft_subjects=None,
                        descriptor_repeat_of=None, prediction_tool=None, prediction_smiles=(), prediction_rows=None,
                        prediction_row_count=None, missing_prediction_target=False, row_authority=None, target_accessions=None,
                        repeat_evaluation=None, reviewed_card=None,
                        reviewed_card_tools=None, reviewed_card_metrics=None, reviewed_card_scope=None,
                        reviewed_card_background=(), reviewed_card_speaker=False,
                        reviewed_missing_tools=None,
                        describe_literal_structures=False, target_view_fields=None, selected_target_identifier=None,
                        target_species_scope=None, target_role_review=None,
                        selected_local_lookup=False, reviewed_design=None, reviewed_comparison=None, reviewed_evaluation=None,
                        reviewed_optimization=None, operation_scope=None, review_unbound=False):
    envelope = validate_request_envelope(payload, session_id=session_id, trace_id=trace_id,
                                        config_generation=config_generation)
    from src.agent.contracts.activity_training_request import requests_activity_training
    query = envelope.query
    if row_authority is not None:
        from src.agent.contracts.table_reference import authorized_row_task
        if (not prediction_rows or not envelope.enable_tools or tool_free_consultation
                or type(row_authority) is not dict or row_authority.get('original') != query):
            raise DecisionAdmissionError('request_clarification_required')
        try:
            query = authorized_row_task(dict(tool=prediction_tool, smiles=list(prediction_smiles),
                rows=dict(prediction_rows), row_count=prediction_row_count), row_authority)
        except (TypeError, ValueError):
            raise DecisionAdmissionError('request_clarification_required') from None
    if not tool_free_consultation and requests_activity_training(query):
        # No training tool is available here. Pi may still establish a text-only turn.
        raise DecisionAdmissionError('activity_training_page_required') from ExternalOperationReview()
    try:
        if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= 8192:
            raise DecisionAdmissionError('invalid_decision_model_options')
        if any(type(value) is not int or value < 0 for value in (input_max_chars, history_max_chars)):
            raise DecisionAdmissionError('invalid_decision_model_options')
        if scientific_input_max_chars is not None and (
                type(scientific_input_max_chars) is not int or scientific_input_max_chars < 0):
            raise DecisionAdmissionError('invalid_decision_model_options')
        selected = None
        fresh_batch = reviewed_optimization == {'operation': 'fresh'}
        if tool_free_consultation:
            # Server-only decision from intent review or a frozen continuation. The wire
            # envelope cannot set this flag. It removes all capabilities and cannot bind a card.
            if tool_free_consultation is not True or envelope.reference is not None or envelope.selection is not None:
                raise DecisionAdmissionError('consultation_requires_clarification')
            count_supplied = False
        else:
            # The envelope's default is not caller authority. Preserve omitted/null
            # counts so canonical prose parsing can still determine the plan count.
            count_supplied = payload.get('mol_count') is not None
            if reviewed_design is not None:
                # The compiler rebinds the original clauses before validating the batch.
                # Only a real UI override belongs in the envelope metadata.
                from src.agent.contracts.generation_request import validate_generation_request_length
                validate_generation_request_length(query)
                requested_count = envelope.mol_count if count_supplied else None
            else:
                requested_count = preflight_generation_request(query, envelope.mol_count,
                    count_supplied=count_supplied, field='mol_count')
            molecular_input = validated_molecular_input(query)
            missing_subject = (allow_molecular_clarification is True
                               and envelope.reference is None and envelope.selection is None)
            if reviewed_design is not None:
                # Pi assigned a fresh batch. Its output nouns are not old card
                # references. A supplied pointer or an actual source still
                # requires the separate, session-bound reference workflow.
                from .scientific_references import explicit_ordinal
                if (envelope.reference is not None or envelope.selection is not None
                        or explicit_ordinal(query) is not None):
                    raise DecisionAdmissionError('scientific_reference_unavailable')
            elif (selected_target_identifier or target_accessions or selected_local_lookup) and not (
                    envelope.reference or envelope.selection):
                # A reviewed search has its own operand. It cannot borrow a molecule
                # from a display or discard an unresolved selection.
                from .scientific_references import explicit_ordinal
                if explicit_ordinal(query) is not None:
                    raise DecisionAdmissionError('scientific_reference_unavailable')
            elif prediction_rows:
                # Only the server can supply verified table rows. The compiler still checks
                # every ordinal and input. Never reinterpret that source as a generated card.
                if (not prediction_tool or envelope.reference is not None or envelope.selection is not None
                        or reviewed_card is not None or reviewed_card_scope is not None):
                    raise DecisionAdmissionError('scientific_reference_unavailable')
            elif references is not None and not missing_subject:
                try:
                    if reviewed_card_scope is not None:
                        from src.agent.contracts.measurement_scope import CardMeasurement
                        offer = references.card_offer(envelope.reference, envelope.selection, session_id=session_id)
                        if (not envelope.enable_tools or not offer or not isinstance(reviewed_card_scope, dict)
                                or reviewed_card_scope.get('count') != offer['row_count']
                                or reviewed_card_scope.get('selected') != offer['selected_position']):
                            raise ValueError('The reviewed selection is no longer available.')
                        verified = CardMeasurement.bind(query, reviewed_card_scope.get('decision'),
                            count=offer['row_count'], selected=offer['selected_position'])
                        selected = references.resolve_position(envelope.reference, envelope.selection,
                                                               verified.position, session_id=session_id)
                    else:
                        selected = references.resolve(query, envelope.reference, envelope.selection,
                            session_id=session_id, enable_tools=envelope.enable_tools,
                            **({'require_selection': True} if reviewed_card else
                               {'conditional_goal': True} if repeat_evaluation else {}))
                    if reviewed_card is not None and selected != reviewed_card:
                        raise ValueError('The selected card is no longer current.')
                    if not fresh_batch and reviewed_card_tools is None and reviewed_evaluation is None:
                        # Descriptor discussion cannot add an optimization target.
                        query = references.continuation_query(query, selected, session_id=session_id,
                                                             reviewed_optimization=reviewed_optimization)
                        if (reviewed_card and isinstance(reviewed_optimization, dict)
                                and 'card_target' in reviewed_optimization):
                            # Only the server-bound target travels on to the planner.
                            reviewed_optimization = dict(reviewed_optimization)
                            del reviewed_optimization['card_target']
                except ValueError as exc:
                    if exc.args == ('target_clarification_required',):
                        raise
                    raise DecisionAdmissionError('scientific_reference_unavailable') from None
            elif envelope.reference is not None or envelope.selection is not None:
                raise DecisionAdmissionError('scientific_reference_unavailable')
        if fresh_batch:
            from .scientific_references import explicit_ordinal
            from src.agent.contracts.concept_request import generation_restricted
            from src.agent.contracts.generation_request import parent_design_count
            from src.agent.contracts.target_request import analyze_target_request
            # Validate the exact selection again before dismissing it. Neither
            # reading may discard a row number or substitute a literal structure.
            if (selected is None or reviewed_card is None or envelope.selection is None
                    or explicit_ordinal(query) is not None or generation_restricted(query)):
                raise DecisionAdmissionError('request_clarification_required')
            requested_count = parent_design_count(query, payload.get('mol_count'))
            if requested_count is None:
                raise DecisionAdmissionError('request_clarification_required')
            count_supplied = True
            selected, history = None, ()
        context = AgentContext(query, trace_id, user_id=session_id, session_id=session_id,
            temperature=envelope.temperature, mol_count=envelope.mol_count,
            memory=history_pairs(list(history)), resolved_molecule=selected,
            metadata={'capabilities': {'scientific_tools': envelope.enable_tools and not tool_free_consultation,
                                       'rag': envelope.enable_rag and not tool_free_consultation},
                      'rag_count': envelope.rag_count,
                      'decision_output_limit': max_output_tokens,
                      'decision_input_max_chars': input_max_chars,
                      'decision_history_max_chars': history_max_chars})
        if reviewed_card_scope is not None:
            if reviewed_card is None or selected != reviewed_card:
                raise DecisionAdmissionError('scientific_reference_unavailable')
            context.metadata['reviewed_card_scope'] = reviewed_card_scope
        if reviewed_card_metrics is not None:
            if reviewed_card_tools is None or not isinstance(reviewed_card_metrics, (tuple, list)):
                raise DecisionAdmissionError('request_clarification_required')
            context.metadata['reviewed_card_metrics'] = list(reviewed_card_metrics)
        if reviewed_card_tools is not None:
            if selected is None or selected != reviewed_card:
                raise DecisionAdmissionError('scientific_reference_unavailable')
            context.metadata['reviewed_card_tools'] = list(reviewed_card_tools)
            if reviewed_card_speaker:
                context.metadata['reviewed_card_speaker'] = reviewed_card_speaker
            if reviewed_card_background:
                context.metadata['reviewed_card_background'] = list(reviewed_card_background)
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
            if draft_subjects is not None:
                context.metadata['draft_subjects'] = list(draft_subjects)
        if reviewed_design is not None:
            context.metadata['reviewed_design'] = reviewed_design
        if reviewed_comparison is not None:
            context.metadata['reviewed_comparison'] = reviewed_comparison
        if reviewed_evaluation is not None:
            context.metadata['reviewed_evaluation'] = reviewed_evaluation
        if fresh_batch:
            # The agreed operation and server-bound quantity suffice for an
            # untargeted batch. Preserve target-specific routing and checks.
            target = analyze_target_request(query)
            if not (target.targets or target.unknown or target.explicit or target.qualified):
                context.active_skill = 'molecular_design'
        elif reviewed_optimization is not None:
            context.metadata['reviewed_optimization'] = reviewed_optimization
            if (reviewed_card and query != envelope.query and isinstance(reviewed_optimization, dict)
                    and 'scope' in reviewed_optimization):
                # The server can append a verified target. Both model readings saw only the user turn.
                context.metadata['reviewed_card_question'] = envelope.query
        if operation_scope is not None:
            context.metadata['operation_scope'] = operation_scope
        if selected_local_lookup:
            # Set only after server-side scope review. Neither query nor count comes from the model.
            context.metadata['selected_local_lookup'] = selected_local_lookup
        if target_view_fields is not None:
            context.metadata['target_view_fields'] = list(target_view_fields)
        if selected_target_identifier is not None:
            context.metadata['selected_target_identifier'] = selected_target_identifier
        if target_role_review is not None:
            context.metadata['target_role_review'] = target_role_review
        if target_accessions is not None:
            from .default_tool_selection import check_accession_inputs
            if selected is not None:
                raise DecisionAdmissionError('scientific_reference_unavailable')
            check_accession_inputs(envelope.query, target_accessions, target_view_fields)
            context.metadata['selected_target_accessions'] = list(target_accessions)
        if target_species_scope and (target_accessions or selected_target_identifier):
            context.metadata['target_species_scope'] = target_species_scope
        if row_authority is not None:
            context.metadata['row_authority'] = row_authority
        if prediction_tool is not None:
            # Model-proposed structures have already been resolved to server-issued slots.
            # The immutable compiler checks them against the original input and permissions.
            context.metadata['selected_prediction'] = {'tool': prediction_tool, 'smiles': list(prediction_smiles)}
            if missing_prediction_target:
                context.metadata['selected_prediction']['missing_target'] = True
            if prediction_rows:
                context.metadata['selected_prediction']['rows'] = dict(prediction_rows)
                if prediction_row_count is not None:
                    context.metadata['selected_prediction']['row_count'] = prediction_row_count
        if count_supplied:
            context.metadata['requested_count'] = requested_count
        # Server-only admission from the reviewed compiler, never a wire flag.
        # The resolver still forbids tool dispatch until a valid subject exists.
        if not tool_free_consultation and allow_molecular_clarification is True:
            if reviewed_missing_tools == ('activity_predictor',):
                from .default_tool_selection import missing_activity_scope
                if not missing_subject or missing_activity_scope(query) is None:
                    raise DecisionAdmissionError('request_clarification_required')
                tools = reviewed_missing_tools
            else:
                from .scientific_obligations import ScientificObligationCompiler
                tools = ScientificObligationCompiler().clarification_tools(
                    query, reviewed=reviewed_missing_tools is not None)
            context.metadata['allow_molecular_clarification'] = True
            context.metadata['molecular_clarification_tools'] = list(tools)
        if (reviewed_missing_tools is not None and
                tuple(context.metadata.get('molecular_clarification_tools', ())) != reviewed_missing_tools):
            raise DecisionAdmissionError('request_clarification_required')
        allowed = frozenset() if tool_free_consultation else WEB_TOOLS
        if not envelope.enable_tools:
            allowed &= {'rag_search'}
        if not envelope.enable_rag:
            allowed -= {'rag_search'}
        requirements = compile_web_requirements(context, allowed_tools=allowed, review_unbound=review_unbound)
        if 'reviewed_design' in context.metadata:
            # The compiler has now rebound both readings against this exact query.
            from src.agent.contracts.property_ranking_request import design_work
            from src.agent.contracts.target_request import declared_design_target
            from .scientific_references import prior_molecule_reference
            background = reviewed_design.get('scope', {}).get('background', ())
            role = declared_design_target(query) if 'target_clause' in reviewed_design else None
            # A target declaration is not a parent molecule. Check all other
            # source references, including those outside the current work.
            if prior_molecule_reference(role.remaining if role else query,
                                        current_work=design_work(query, background)):
                raise DecisionAdmissionError('scientific_reference_unavailable')
        required = required_web_tools(requirements)
        if fresh_batch and ('llm_molecular_generator' not in required
                            or requirements.metadata.get('requested_count') != requested_count
                            or requirements.workflow_name not in ('molecular_design', 'target_driven_design')):
            raise DecisionAdmissionError('request_clarification_required')
        # A closed, synchronous chat fallback has no reviewed record scope.
        # Only an explicit read-only consultation may reopen it for evidence.
        allow_records = not required and (tool_free_consultation or not WEB_TOOLS.issubset(requirements.forbidden_tools))
        records = {key: value for key, value in (
            ('prior_target_context', prior_target_context), ('prior_candidate_context', prior_candidate_context),
            ('prior_activity_context', prior_activity_context)) if allow_records and value is not None}
        if (allow_records and not records and implicit_records is not None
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
        from src.agent.scientific_session.web_requirements import (
            LookupScopeRequired, MissingAdmetStructure, PredictionOptionsReview, UnroutedDocking, UnroutedRequest,
            UnboundOperationReview, UnroutedMeasurement, UnroutedPrediction,
        )
        from src.agent.tools.activity_input import ActivityTargetError
        if isinstance(exc, ActivityTargetError):
            raise DecisionAdmissionError('activity_target_conflict_or_unknown') from None
        if isinstance(exc, PredictionOptionsReview):
            raise DecisionAdmissionError('prediction_options_clarification_required') from exc
        if isinstance(exc, MissingAdmetStructure):
            raise DecisionAdmissionError('molecular_input_required') from exc
        if isinstance(exc, UnroutedDocking):
            raise DecisionAdmissionError('request_clarification_required', question=DOCKING_SETUP_MESSAGE) from exc
        if isinstance(exc, (UnroutedPrediction, UnroutedMeasurement, UnroutedRequest,
                            UnboundOperationReview, ExternalOperationReview, LookupScopeRequired)):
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
