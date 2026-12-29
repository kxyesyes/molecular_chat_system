from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
from typing import Any

from src.agent.contracts import AgentContext
from src.agent.contracts.target_request import analyze_target_request, TARGET_CLARIFICATION
from src.agent.contracts.generation_request import (
    DEFAULT_GENERATION_COUNT,
    GenerationRequestError,
    MAX_GENERATION_COUNT,
    MIN_GENERATION_COUNT,
    build_generation_request,
    generation_request_error_details,
)
from src.agent.orchestrators.base import WorkflowStep
from src.agent.evidence_followup import comparison_tools, ranking_requested, _requested_smiles
from src.agent.property_constraints import requested_property_bounds

from . import request_parsing, step_templates, workflow_selection
from src.target_search.exact_pdb import has_pdb_constraint, parse_gene_structure_lookup
from src.target_identifiers import MAX_TARGET_LOOKUPS


@dataclass
class WorkflowPlan:
    workflow_name: str
    steps: list[WorkflowStep]
    metadata: dict[str, Any] = field(default_factory=dict)


class TaskPlanner:
    """Convert routed skills and user text into deterministic workflow plans."""

    MIN_GENERATION_COUNT = MIN_GENERATION_COUNT
    MAX_GENERATION_COUNT = MAX_GENERATION_COUNT
    DEFAULT_GENERATION_COUNT = DEFAULT_GENERATION_COUNT

    def plan(self, context: AgentContext, *, parent_literal: str | None = None) -> WorkflowPlan:
        molecule = context.resolved_molecule
        if molecule is None and parent_literal is None:
            return self._plan(context)
        if parent_literal is not None and (molecule or context.active_skill != 'hit_to_lead_optimization'):
            raise ValueError('task_requirements_not_authorized')
        smiles = molecule.canonical_smiles if molecule else parent_literal
        bound_query = molecule.routing_query(context.query) if molecule else context.query
        plan = self._plan(replace(context, query=bound_query), parent_literal=parent_literal)
        structure_tools = {"property_calculator", "drug_likeness_assessment",
                           "admet_predictor", "reverse_target_predictor"}
        for index, step in enumerate(plan.steps):
            # Preserve compiled upstream bindings and all generation semantics.
            if step.input_data == bound_query and not step.input_binding:
                if step.tool_name in structure_tools:
                    plan.steps[index] = replace(step, input_data=smiles)
                elif step.tool_name == "activity_predictor":
                    plan.steps[index] = replace(step, input_data={"smiles": smiles, "query": context.query})
        return plan

    def _plan(self, context: AgentContext, *, parent_literal=None) -> WorkflowPlan:
        skill = context.active_skill or ""
        query = context.query
        selected = workflow_selection.select_workflow(skill, query, looks_like_design=self._looks_like_design)

        if selected == "admet_assessment":
            return self._admet_plan(query)

        if selected == "comprehensive_evaluation":
            return self._comprehensive_plan(query)

        if selected == "target_driven_design":
            return self._target_driven_design_plan(query, context.metadata)

        if selected == "hit_to_lead_optimization":
            from src.agent.contracts.target_request import parent_target_text
            request = analyze_target_request(parent_target_text(query, parent_literal) if parent_literal else query)
            if (request.explicit or request.targets) and request.needs_clarification:
                return self._target_clarification_plan(skill, request.targets)
            return self._lead_optimization_plan(query, context.metadata)

        if selected == "molecular_design":
            request = analyze_target_request(query)
            if (request.explicit or request.targets) and request.needs_clarification:
                return self._target_clarification_plan(skill, request.targets)
            return self._molecular_design_plan(query, context.metadata)

        if selected == "target_database_search":
            # Only lookup inputs use this view. Keep context.query intact for
            # audit/history and leave generation's target collection unchanged.
            lookup_query = request_parsing.target_lookup_text(query)
            target_request = analyze_target_request(lookup_query)
            search_input = self._extract_target_hint(lookup_query)
            if (
                len(target_request.targets) > 1
                and not target_request.unknown
                and not target_request.qualified
            ):
                # TargetDatabaseTool searches at most five distinct queries.
                # Reject the whole comparison rather than silently omit a target.
                if len(target_request.targets) > MAX_TARGET_LOOKUPS:
                    plan = self._target_clarification_plan(skill, target_request.targets)
                    plan.metadata["message"] = "每次最多比较 5 个靶点，请缩小比较范围后重试。"
                    return plan
                search_input = list(target_request.targets)
            if has_pdb_constraint(lookup_query) or re.search(
                r'(?<![A-Za-z0-9_-])UniProt(?:\s+(?:ID|accession))?\s*[:：=]?\s*(?=[A-Za-z0-9])',
                lookup_query, re.I,
            ):
                # Preserve both the constraint and any qualification/conflict
                # for deterministic tool validation, not only a target hint.
                search_input = lookup_query
            elif exact_gene := parse_gene_structure_lookup(lookup_query):
                search_input = exact_gene
            return WorkflowPlan(
                workflow_name="target_database_search",
                steps=[
                    WorkflowStep(
                        name="target_database_search",
                        tool_name="target_database_search",
                        input_data=search_input,
                        output_key="result",
                    )
                ],
                metadata={"input_type": "target_hint", "atomic": True},
            )

        if selected == "target_structure_molecule_analysis":
            return self._target_structure_molecule_analysis_plan(query)

        if selected == "docking_simulation" and self._looks_like_unauthorized_tool_request(query):
            return WorkflowPlan(
                workflow_name="docking_simulation",
                steps=[],
                metadata={
                    "input_type": "rejected_unauthorized_tool_request",
                    "reason": "unauthorized_tool_request",
                },
            )

        if selected == "docking_simulation" and isinstance(
            context.metadata.get("docking_input"), dict
        ):
            return WorkflowPlan(
                workflow_name="docking_simulation",
                steps=[
                    WorkflowStep(
                        name="docking_simulation",
                        tool_name="molecular_docking",
                        input_data=context.metadata["docking_input"],
                        output_key="result",
                    )
                ],
                metadata={"input_type": "structured_docking", "atomic": True},
            )

        atomic_tools = {
            "activity_prediction": "activity_predictor",
            "reverse_target_prediction": "reverse_target_predictor",
            "docking_simulation": "molecular_docking",
            "rag_search": "rag_search",
        }
        if selected in atomic_tools:
            return WorkflowPlan(
                workflow_name=skill,
                steps=[
                    WorkflowStep(
                        name=skill,
                        tool_name=atomic_tools[selected],
                        input_data=query,
                        output_key="result",
                    )
                ],
                metadata={"input_type": "query", "atomic": True},
            )

        return WorkflowPlan(
            workflow_name=skill or "single_step",
            steps=[],
            metadata={"reason": "no deterministic workflow matched"},
        )

    def _admet_plan(self, query: str) -> WorkflowPlan:
        steps = step_templates.admet_steps(query, include_admet=self._wants_admet(query))
        if request_parsing.restricted_properties(query):
            steps = [step for step in steps if step.tool_name == "property_calculator"]
        return WorkflowPlan(
            workflow_name="admet_assessment",
            steps=steps,
            metadata={"input_type": "molecule"},
        )

    def _comprehensive_plan(self, query: str) -> WorkflowPlan:
        requested_tools = comparison_tools(query)
        if requested_tools:
            # Dispatch the same validated, bounded canonical identities that
            # the evidence presenter uses; equivalent SMILES are one candidate.
            smiles = _requested_smiles(query)
            if not smiles:
                return WorkflowPlan("comprehensive_evaluation", [],
                    {"reason": "comparison_input_required", "message": "请提供不超过 16 个明确有效的候选 SMILES。"})
            return self.comparison_plan(query, smiles, requested_tools,
                                        'pic50_desc' if ranking_requested(query) else 'input')
        return WorkflowPlan(
            workflow_name="comprehensive_evaluation",
            steps=step_templates.comprehensive_steps(query),
            metadata={"input_type": "molecule"},
        )

    @staticmethod
    def comparison_plan(query, smiles, requested_tools, order) -> WorkflowPlan:
        from src.agent.contracts.comparison_presentation import ACTIVITY_RANKINGS
        # Every endpoint gets the same batch, regardless of report order.
        batch = "\n".join(smiles)
        steps = [replace(step, required=False, continue_on_error=True,
            input_data=({"smiles": list(smiles), "query": query}
                        if step.tool_name == "activity_predictor" else batch))
            for step in step_templates.report_steps(query, requested_tools)]
        metadata = {"input_type": "explicit_comparison", "requested_tools": list(requested_tools)}
        if order != 'input':
            metadata["ranking_criterion"] = ACTIVITY_RANKINGS[order].criterion
        return WorkflowPlan("comprehensive_evaluation", steps, metadata)

    def _target_driven_design_plan(
        self,
        query: str,
        request_metadata: dict[str, Any] | None = None,
    ) -> WorkflowPlan:
        target_hint = self._extract_target_hint(query)
        target_request = analyze_target_request(query)
        if target_request.needs_clarification:
            return self._target_clarification_plan("target_driven_design", target_request.targets)
        return self.bound_design_plan(query, request_metadata or {}, lookup_target=target_hint)

    def bound_design_plan(
        self, query: str, request_metadata: dict[str, Any], *, lookup_target: str | None,
        analyses: frozenset[str] | None = None, return_count: int | None = None,
    ) -> WorkflowPlan:
        """Use the resolved identity only when the authorized workflow includes lookup."""
        if lookup_target is None:
            return self._molecular_design_plan(query, request_metadata, analyses=analyses)
        target_hint = lookup_target
        requested_count: Any = None
        try:
            requested_count = request_parsing.requested_count(
                query, request_metadata, default=self.DEFAULT_GENERATION_COUNT,
                extract_count=self._extract_requested_count,
            )
        except GenerationRequestError as exc:
            rejected_value = (
                exc.value if exc.value is not None else requested_count
            )
            return self._rejected_target_count_plan(
                target_hint,
                rejected_value,
                classification=generation_request_error_details(exc),
            )
        if analyses is None:
            docking_top_n = self._extract_top_n(query, default=min(5, requested_count))
            ranking_evidence = self._requested_ranking_evidence(query)
        else:
            # The web compiler binds evidence to the steps in the reviewed plan.
            docking_top_n = requested_count if return_count is None else return_count
            ranking_evidence = ()
        target_step_kwargs = {
            "target_hint": target_hint,
            "generation_request": build_generation_request(query, requested_count),
            "docking_top_n": docking_top_n,
        }
        if ranking_evidence:
            target_step_kwargs["required_evidence"] = ranking_evidence
        return WorkflowPlan(
            workflow_name="target_driven_design",
            steps=step_templates.target_design_steps(**target_step_kwargs),
            metadata={
                "target_hint": target_hint,
                "requested_count": requested_count,
                "docking_top_n": docking_top_n,
            },
        )

    @staticmethod
    def _target_structure_molecule_analysis_plan(query: str) -> WorkflowPlan:
        from src.agent.planning.composite_request import (
            parse_target_structure_molecule_request,
        )

        request = parse_target_structure_molecule_request(query)
        if request is None:
            return WorkflowPlan(
                workflow_name="target_structure_molecule_analysis",
                steps=[],
                metadata={
                    "input_type": "invalid_composite_request",
                    "reason": "request_clarification_required",
                },
            )
        smiles = "\n".join(request.smiles)
        if request.function_admet_only:
            steps = [
                WorkflowStep("target_search", "target_database_search", request.target,
                             output_key="target", capability="target.structure.search",
                             output_contract="TargetStructureSet@1"),
                WorkflowStep("admet", "admet_predictor", smiles,
                             output_key="admet", capability="molecule.admet",
                             output_contract="AdmetAssessmentSet@1"),
            ]
            if request.property_smiles is not None:
                steps.append(WorkflowStep("properties", "property_calculator", request.property_smiles,
                    output_key="properties", capability="molecule.properties",
                    output_contract="PropertyAssessmentSet@1"))
            return WorkflowPlan(
                workflow_name="target_structure_molecule_analysis",
                steps=steps,
                metadata={"input_type": "explicit_composite_request", "target": request.target,
                          "smiles": list(request.smiles)},
            )
        return WorkflowPlan(
            workflow_name="target_structure_molecule_analysis",
            steps=[
                WorkflowStep(
                    "target_search", "target_database_search", request.target,
                    output_key="target", capability="target.structure.search",
                    output_contract="TargetStructureSet@1",
                ),
                WorkflowStep(
                    "properties", "property_calculator", smiles,
                    output_key="properties", capability="molecule.properties",
                    output_contract="PropertyAssessmentSet@1",
                ),
                WorkflowStep(
                    "admet", "admet_predictor", smiles,
                    output_key="admet", required=False, continue_on_error=True,
                    capability="molecule.admet",
                    output_contract="AdmetAssessmentSet@1",
                ),
            ],
            metadata={
                "input_type": "explicit_composite_request",
                "target": request.target,
                "smiles": list(request.smiles),
            },
        )

    def _molecular_design_plan(
        self,
        query: str,
        request_metadata: dict[str, Any] | None = None,
        *, analyses: frozenset[str] | None = None,
    ) -> WorkflowPlan:
        request_metadata = request_metadata or {}
        requested_count: Any = None
        try:
            requested_count = request_parsing.requested_count(
                query, request_metadata, default=self.DEFAULT_GENERATION_COUNT,
                extract_count=self._extract_requested_count,
            )
        except GenerationRequestError as exc:
            rejected_value = (
                exc.value if exc.value is not None else requested_count
            )
            return WorkflowPlan(
                workflow_name="molecular_design",
                steps=[],
                metadata={
                    "input_type": "rejected_generation_request",
                    "atomic": True,
                    "requested_count": rejected_value,
                    **generation_request_error_details(exc),
                    "supported_requested_count": {
                        "min": self.MIN_GENERATION_COUNT,
                        "max": self.MAX_GENERATION_COUNT,
                    },
                },
            )
        if analyses is None:
            bounds, unknown = requested_property_bounds(query)
            include_properties = (not request_parsing.property_calculation_forbidden(query)
                                  and bool(bounds or unknown or request_parsing.requests_generated_properties(query)))
            check_lipinski = request_parsing.requests_lipinski_compliant_candidates(query)
        else:
            include_properties = 'property_calculator' in analyses
            check_lipinski = 'drug_likeness_assessment' in analyses
        return WorkflowPlan(
            workflow_name="molecular_design",
            steps=step_templates.molecular_design_steps(
                build_generation_request(query, requested_count),
                **({"include_properties": True} if include_properties else {}),
                **({"check_lipinski": True} if check_lipinski else {}),
            ),
            metadata={
                "input_type": "structured_generation_request",
                "atomic": not (include_properties or check_lipinski),
                "requested_count": requested_count,
            },
        )

    def _rejected_target_count_plan(
        self,
        target_hint: str,
        requested_count: Any,
        *,
        classification: dict[str, Any],
    ) -> WorkflowPlan:
        return WorkflowPlan(
            workflow_name="target_driven_design",
            steps=[],
            metadata={
                "target_hint": target_hint,
                "requested_count": requested_count,
                **classification,
                "supported_requested_count": {
                    "min": self.MIN_GENERATION_COUNT,
                    "max": self.MAX_GENERATION_COUNT,
                },
            },
        )

    def _lead_optimization_plan(
        self,
        query: str,
        request_metadata: dict[str, Any] | None = None,
    ) -> WorkflowPlan:
        request_metadata = request_metadata or {}
        requested_count = request_parsing.requested_count(
            query, request_metadata, default=self.DEFAULT_GENERATION_COUNT,
            extract_count=self._extract_requested_count,
        )
        return WorkflowPlan(
            workflow_name="hit_to_lead_optimization",
            steps=step_templates.lead_optimization_steps(
                query, generation_request=build_generation_request(query, requested_count),
                **({"check_lipinski": True} if request_parsing.requests_lipinski_compliant_candidates(query) else {}),
            ),
            metadata={
                "input_type": "lead_molecule",
                "requested_count": requested_count,
            },
        )

    @staticmethod
    def _target_clarification_plan(workflow_name: str, targets: tuple[str, ...]) -> WorkflowPlan:
        return WorkflowPlan(
            workflow_name=workflow_name,
            steps=[],
            metadata={
                "reason": "target_clarification_required",
                "message": TARGET_CLARIFICATION,
                "target_candidates": list(targets),
            },
        )

    @staticmethod
    def _looks_like_design(query: str) -> bool:
        return request_parsing.looks_like_design(query)

    @staticmethod
    def _extract_target_hint(query: str) -> str:
        return request_parsing.extract_target_hint(query)

    @staticmethod
    def _looks_like_unauthorized_tool_request(query: str) -> bool:
        return request_parsing.looks_like_unauthorized_tool_request(query)

    @classmethod
    def _extract_requested_count(cls, query: str, default: int) -> int:
        return request_parsing.extract_requested_count(query, default=default)

    @staticmethod
    def _extract_top_n(query: str, default: int) -> int:
        return request_parsing.extract_top_n(query, default=default)

    @staticmethod
    def _wants_admet(query: str) -> bool:
        return request_parsing.wants_admet(query)

    @staticmethod
    def _requested_ranking_evidence(query: str) -> tuple[str, ...]:
        required = ["properties"]
        if request_parsing.wants_admet(query):
            required.append("admet")
        if request_parsing.wants_activity(query):
            required.append("activity")
        # Properties are always the mandatory base evidence in CandidateRanker;
        # only add optional evidence to the step metadata when the user asked
        # for it, keeping ordinary target design backward-compatible.
        return tuple(required) if len(required) > 1 else ()
