from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections import defaultdict
from types import MappingProxyType
from typing import Any

from src.agent.persistence.base import AgentStateStore
from src.agent.contracts.generation_request import has_generation_intent, requests_structural_modification
from src.agent.contracts.target_request import analyze_target_request, TARGET_CLARIFICATION
from src.agent.planning.request_parsing import (
    positive_intent_text, property_calculation_forbidden, requests_generated_properties,
    requests_lipinski_compliant_candidates, target_lookup_text,
)
from src.agent.property_constraints import requested_property_bounds
from src.target_identifiers import TARGET_PATTERN
from src.agent.tooling import ToolRegistry
from src.agent.tools.activity_input import activity_intent_requested
from src.agent.evidence_followup import comparison_tools
from src.agent.utils.validators import InputValidator, MolecularInputAnalysis
from src.agent.runtime.allocation import (
    AllocationStopped, await_routing_model, routing_model_call,
)
from src.agent.workflows import WorkflowCatalog

from .models import RouteCandidate, RouteDecision


WORKFLOW_TOOLS = MappingProxyType(
    {
        policy.name: policy.allowed_tools
        for policy in WorkflowCatalog().policies
    }
)

SMILES_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?:[BCNOPSFIK]|Cl|Br)[A-Za-z0-9@+\-\[\]\(\)=#./\\]{2,}(?![A-Za-z])"
)
MOLECULAR_INPUT_SKILLS = frozenset(
    {
        "activity_prediction",
        "admet_assessment",
        "comprehensive_evaluation",
        "docking_simulation",
        "hit_to_lead_optimization",
        "molecular_design",
        "reverse_target_prediction",
        "target_driven_design",
    }
)
REQUIRED_SMILES_SKILLS = frozenset(
    {
        "activity_prediction",
        "admet_assessment",
        "comprehensive_evaluation",
        "hit_to_lead_optimization",
        "reverse_target_prediction",
    }
)


class HybridSkillRouter:
    def __init__(
        self,
        catalog: WorkflowCatalog | None = None,
        tool_registry: ToolRegistry | None = None,
        state_store: AgentStateStore | None = None,
        llm: Any = None,
        llm_margin_threshold: float = 0.12,
        minimum_confidence: float = 0.3,
    ):
        self.catalog = catalog or WorkflowCatalog()
        self.tool_registry = tool_registry
        self.state_store = state_store
        self.llm = llm
        self.llm_margin_threshold = llm_margin_threshold
        self.minimum_confidence = minimum_confidence

    def decide(
        self,
        query: str,
        memory: list[dict[str, Any]] | None = None,
        llm: Any = None,
    ) -> RouteDecision:
        text = query.strip()
        positive = positive_intent_text(text)
        lower = positive.lower()
        if self._is_general_chat(lower):
            return RouteDecision(
                selected_skill=None,
                confidence=1.0,
                source="fallback",
                reasons=["No supported scientific task intent was detected"],
            )

        scores: dict[str, float] = defaultdict(float)
        reasons: dict[str, list[str]] = defaultdict(list)

        def add(skill: str, value: float, reason: str) -> None:
            scores[skill] += value
            reasons[skill].append(reason)

        target_request = analyze_target_request(text)
        has_target = bool(target_request.targets)
        # A generic protein/nutrition list is not a target-database request.
        # Require a positive identifier or a domain-specific lookup object;
        # unresolved target references still reach the clarification gate.
        # Prediction methods are knowledge objects, not structures. Mask only
        # that noun phrase (including its target qualifier), so an independent
        # explicit structure lookup survives even when methods are also asked.
        lookup_text = target_lookup_text(lower)
        lookup_has_target = bool(TARGET_PATTERN.search(lookup_text))
        lookup_subject = bool(lookup_has_target or re.search(
            r"靶点|\b(?:targets?|uniprot|pdb|alphafold)\b|蛋白(?:质)?结构|"
            r"(?:实验|晶体|冷冻电镜)结构|"
            r"\b(?:protein|experimental|crystal|cryo[- ]?em)\s+structures?\b", lookup_text
        ))
        target_lookup = bool(lookup_subject and (
            re.search(r"(?:查找|搜索|检索)(?!结果)|找一下|列出|查(?=\s)|"
                      r"\b(?:find|search|list|look\s+up)\b", lookup_text)
            or re.search(r"(?:^|[，,;；。.!?！？])\s*"
                         r"(?:(?:请(?:你)?|帮我|为我|我想)\s*)*查询(?!结果)", lookup_text)
            or re.search(r"(?:^|[;；。.!?！？])\s*"
                         r"(?:(?:can|could)\s+you\s+)?(?:please\s+)?lookup\b", lookup_text)
        ))
        if (self._contains(lookup_text, "反向寻靶", "反向预测靶点", "reverse target")
                and not re.search(r"排名第|排行第|第[一二三四五六七八九十0-9]+(?:名|个)|previous|ranked|top\s*1\b", lookup_text)
                and not re.search(r"结构|蛋白|uniprot|pdb|structures?|protein", lookup_text)):
            # Listing a fresh molecular ranking is not looking up an earlier
            # target. Keep normal molecular/negation checks below intact.
            target_lookup = False
        if target_lookup and not lookup_has_target and re.search(r"排名|上述|那个|第[一二三]|previous|ranked|top", lookup_text):
            return RouteDecision(selected_skill=None, confidence=0.0, source="fallback",
                requires_confirmation=True, reasons=["target_reference_required"])
        if (target_lookup and re.search(r"亚型|subtype|isoform", lookup_text)
                and re.search(r"澄清|clarif", lookup_text)):
            return RouteDecision(selected_skill=None, confidence=0.0, source="fallback",
                requires_confirmation=True, reasons=["target_subtype_clarification_required"])
        input_validator = InputValidator()
        molecular_input = input_validator.analyze_molecular_input(text)
        has_smiles = bool(molecular_input.valid_smiles)
        requested_tools = comparison_tools(text)
        if requested_tools:
            # Explicit endpoint coverage must not lose activity to ADMET scoring,
            # memory feedback, tool availability discounts or LLM arbitration.
            confirmation = self._confirmation_reasons("comprehensive_evaluation", lower, molecular_input)
            return RouteDecision(selected_skill="comprehensive_evaluation", confidence=1.0,
                source="rule", reasons=["explicit bounded endpoint comparison", *confirmation],
                requires_confirmation=bool(confirmation), allowed_tools=list(requested_tools))
        generation = self._has_generation_intent(text)
        if (
            generation
            and (has_target or target_request.explicit)
            and target_request.needs_clarification
        ):
            return RouteDecision(
                selected_skill=None, confidence=0.0, source="fallback",
                requires_confirmation=True,
                reasons=["target_clarification_required", TARGET_CLARIFICATION],
            )

        if self._contains(lower, "全面", "综合", "成药性", "comprehensive", "full analysis"):
            add("comprehensive_evaluation", 0.95, "comprehensive workflow phrase")
        modify_molecule = requests_structural_modification(positive) and (
            has_smiles or self._contains(lower, "候选", "分子", "化合物", "smiles"))
        if modify_molecule or self._contains(lower, "优化", "降低", "提高", "改善", "hit-to-lead", "lead optimization"):
            add("hit_to_lead_optimization", 0.95, "lead optimization intent")
        # Referring to values already in the conversation is ordinary chat.
        # Remove only that object of “引用”, retaining independent source requests.
        knowledge_text = lower
        if re.search(r'刚才|上文|前面|上一轮|上述', lower):
            knowledge_text = re.sub(
                r'引用\s*(?:(?:这|那)?(?:两|[一二三四五六七八九十\d]+)个?组的)?'
                r'(?:数值|数字)(?=[\s。！？?！,，；;、]|$)', '', lower)
        knowledge_intent = self._contains(
            knowledge_text,
            "知识库",
            "本地知识库",
            "引用",
            "来源",
            "检索 medchat",
            "hinge binder",
            "常识解释",
            "模型推断",
            "autodock vina docking box",
            "rag",
            "knowledge base",
            "citation",
            "source",
        )
        knowledge_intent = knowledge_intent or bool(re.search(
            r'(?:检索|搜索|查找|查询)[^;；。]{0,12}数据库[^;；。]{0,12}(?:分子|化合物)|'
            r'(?:search|find|look up)[^.;]{0,20}database[^.;]{0,20}(?:molecules?|compounds?)',
            lower, re.I))
        tool_provenance_request = bool(re.search(
            r'(?:真实|实际|所用|使用的)?\s*'
            r'(?:工具|模型|模块|计算器|预测器)(?:的)?\s*'
            r'(?:来源|出处|版本|信息|provenance)|'
            r'(?:real|actual|used)?\s*'
            r'(?:tool|model|module|calculator|predictor)\s*'
            r'(?:source|provenance|version)',
            lower, re.I))
        generation_model_provenance = generation and tool_provenance_request
        explicit_knowledge_lookup = bool(re.search(
            r'(?:检索|搜索|查找|查询|文献|知识库|'
            r'\b(?:retrieve|search|find|look\s+up|literature|knowledge\s+base)\b)',
            lower, re.I))

        explicit_lead_optimization = has_smiles and (modify_molecule or self._contains(
            lower, "优化", "hit-to-lead", "lead optimization", "optimize", "optimise"))
        if has_target and generation and not explicit_lead_optimization:
            add("target_driven_design", 1.0, "target plus design workflow intent")
        if generation:
            add("molecular_design", 0.78, "molecular generation intent")
        workflow_provenance = tool_provenance_request and not explicit_knowledge_lookup
        if knowledge_intent and not workflow_provenance:
            add("rag_search", 1.0, "local knowledge or sourced explanation intent")
        if self._contains(lower, "完整工作流", "完整流程", "全流程", "full workflow"):
            add("comprehensive_evaluation", 1.0, "explicit full workflow intent")
        if (target_lookup and not generation) or (
            lookup_subject and self._contains(lookup_text, "pdb", "蛋白结构", "可用于 docking 的")
        ):
            add("target_database_search", 0.92, "target structure search intent")
        if self._contains(lower, "哪些靶点", "作用于哪些", "潜在靶点", "可能作用", "反向寻靶", "反向预测靶点", "reverse target"):
            add("reverse_target_prediction", 0.95, "reverse target intent")
        if activity_intent_requested(lower) and not modify_molecule:
            add("activity_prediction", 0.9, "activity endpoint requested")
        bounds, unknown_bounds = requested_property_bounds(lower)
        generated_properties = generation and (bounds or unknown_bounds or
            (not has_smiles and (requests_generated_properties(text) or requests_lipinski_compliant_candidates(text))))
        molecular_subject = has_smiles or bool(re.search(r"分子|化合物|候选|\bmolecules?\b|\bcompounds?\b|\bcandidates?\b", lower))
        if (not generated_properties or "admet" in lower) and (self._contains(
            lower,
            "admet",
            "分子量",
            "logp",
            "qed",
            "tpsa",
            "lipinski",
            "基础性质",
            "分子性质",
            "理化性质",
            "性质计算",
            "性质评估",
            "属性",
        ) or (molecular_subject and "的性质" in lower)):
            add("admet_assessment", 0.88, "property or ADMET endpoint requested")
        from src.agent.contracts.docking_intent import explicit_docking_action
        if explicit_docking_action(lower) or self._contains(lower, "结合能", "binding affinity"):
            add("docking_simulation", 0.82, "docking intent")
        # Files may survive in a later clause after an explicitly negated
        # docking operation. They must not restore that removed authorization.
        docking_terms = r"对接|结合能|\bdocking\b|\bbinding\s+affinity\b"
        negated_docking = (len(re.findall(docking_terms, text, re.I))
                           > len(re.findall(docking_terms, lower, re.I)))
        if not negated_docking and self._contains(lower, ".pdb", ".pdbqt") and self._contains(
            lower,
            ".sdf",
            ".mol2",
            "ligand_path",
            "配体",
        ) and self._contains(lower, "center", "size", "box"):
            add("docking_simulation", 1.0, "structured docking files and box intent")
        # Comparing labelled molecules need not compare protein records.
        # Keep independent lookup evidence even when the batch is well formed.
        compares_molecules = ('activity_prediction' in scores and len(molecular_input.labeled_candidates) > 1
                              and not molecular_input.blocks_execution)
        if (lookup_has_target and not modify_molecule
                and (self._contains(lookup_text, "准备", "结构信息", "靶点数据库", "structure information")
                     or not compares_molecules and self._contains(lookup_text, "比较", "差异", "compare"))):
            add("target_database_search", 0.95, "target structure comparison intent")
        if lookup_has_target:
            add("target_database_search", 0.12, "recognized target entity")
        if has_smiles:
            for skill in (
                "admet_assessment",
                "activity_prediction",
                "reverse_target_prediction",
                "comprehensive_evaluation",
            ):
                if skill in scores:
                    add(skill, 0.05, "recognized molecular structure input")

        if generation and self._contains(lower, "并告诉", "同时告诉", "and tell"):
            scores["molecular_design"] = max(scores["molecular_design"], 0.98)
            reasons["molecular_design"].append(
                "generation request remains bounded to the generation skill"
            )
        if (
            "admet" in lower
            and self._contains(lower, "并告诉", "同时告诉", "and tell")
            and self._contains(lower, "靶点", "target")
        ):
            scores["admet_assessment"] = 1.0
            scores["reverse_target_prediction"] = min(
                scores["reverse_target_prediction"], 0.85
            )
            reasons["admet_assessment"].append(
                "ADMET request remains primary; target prediction is a follow-up task"
            )
        if (
            self._contains(lower, "admet", "类药性", "类药规则")
            and not generation
            and not self._contains(
                lower,
                "全面",
                "综合",
                "成药性",
                "comprehensive",
                "full analysis",
            )
            and not self._contains(
                lower,
                "优化这个",
                "优化分子",
                "结构优化",
                "先导",
                "hit-to-lead",
                "lead optimization",
            )
        ):
            scores["admet_assessment"] = 1.0
            scores["hit_to_lead_optimization"] = min(
                scores["hit_to_lead_optimization"],
                0.75,
            )
            reasons["admet_assessment"].append(
                "Explicit ADMET and drug-likeness evaluation remains primary"
            )

        self._apply_feedback(text, scores, reasons)
        self._apply_memory(memory or [], scores, reasons)
        self._apply_tool_availability(scores, reasons, text)

        candidates = self._rank(scores, reasons)
        if not candidates or candidates[0].score < self.minimum_confidence:
            return RouteDecision(
                selected_skill=None,
                confidence=candidates[0].score if candidates else 0.0,
                candidates=candidates,
                reasons=["Routing confidence is below the execution threshold"],
                source="fallback",
                requires_confirmation=True,
            )

        top = candidates[0]
        margin = top.score - (candidates[1].score if len(candidates) > 1 else 0.0)
        selected = top.skill_name
        source = "rule" if top.score >= 0.9 and margin >= 0.2 else "scoring"
        decision_reasons = list(top.reasons)

        effective_llm = llm if llm is not None else self.llm
        if (
            effective_llm
            and not molecular_input.blocks_execution
            and len(candidates) > 1
            and margin < self.llm_margin_threshold
        ):
            arbitration = self._llm_arbitrate(
                text,
                candidates[:3],
                effective_llm,
            )
            allowed = {candidate.skill_name for candidate in candidates[:3]}
            if arbitration and arbitration.get("selected_skill") in allowed:
                selected = arbitration["selected_skill"]
                source = "llm"
                decision_reasons = arbitration.get("reasons", [])
                top = next(item for item in candidates if item.skill_name == selected)
                top.score = max(
                    top.score,
                    min(1.0, float(arbitration.get("confidence", top.score))),
                )
            elif arbitration is None:
                decision_reasons.append("llm_arbitration_unavailable")

        if molecular_input.blocks_execution:
            if molecular_input.validation_available:
                decision_reasons.append("invalid SMILES input detected")
            else:
                decision_reasons.append("SMILES validation is unavailable")
        confirmation_reasons = self._confirmation_reasons(
            selected, lower, molecular_input
        )
        return RouteDecision(
            selected_skill=selected,
            confidence=top.score,
            candidates=candidates,
            reasons=decision_reasons + confirmation_reasons,
            source=source,
            requires_confirmation=bool(confirmation_reasons),
            allowed_tools=self._allowed_tools_for(selected, text),
        )

    @staticmethod
    def _contains(text: str, *needles: str) -> bool:
        return any(needle in text for needle in needles)

    @staticmethod
    def _has_generation_intent(text: str) -> bool:
        return has_generation_intent(text)

    @staticmethod
    def _is_general_chat(text: str) -> bool:
        greetings = ("你好", "您好", "心情", "早上好", "晚上好", "hello", "hi ")
        scientific = (
            "smiles",
            "分子",
            "靶点",
            "admet",
            "logp",
            "qed",
            "docking",
            "pdb",
            "活性",
        )
        return (
            any(item in text for item in greetings)
            and not any(item in text for item in scientific)
            and not TARGET_PATTERN.search(text)
        )

    def _apply_feedback(
        self,
        query: str,
        scores: dict[str, float],
        reasons: dict[str, list[str]],
    ) -> None:
        if not self.state_store:
            return
        for item in self.state_store.get_routing_feedback(query):
            if item.get("accepted") and item.get("corrected_skill"):
                skill = item["corrected_skill"]
                scores[skill] = max(scores[skill], 1.0)
                reasons[skill].append("accepted routing feedback")

    @staticmethod
    def _apply_memory(
        memory: list[dict[str, Any]],
        scores: dict[str, float],
        reasons: dict[str, list[str]],
    ) -> None:
        for item in memory:
            preferred = item.get("content", {}).get("preferred_skill")
            if preferred:
                scores[preferred] += 0.05
                reasons[preferred].append("confirmed memory preference")

    def _apply_tool_availability(
        self,
        scores: dict[str, float],
        reasons: dict[str, list[str]],
        query: str,
    ) -> None:
        if not self.tool_registry:
            return
        for skill, score in list(scores.items()):
            unavailable = []
            for tool_name in self._allowed_tools_for(skill, query):
                try:
                    self.tool_registry.resolve(tool_name)
                except (KeyError, RuntimeError):
                    unavailable.append(tool_name)
            if unavailable:
                scores[skill] = max(0.0, score - min(0.4, 0.1 * len(unavailable)))
                reasons[skill].append(
                    f"unavailable tools: {', '.join(sorted(unavailable))}"
                )

    def _allowed_tools_for(self, workflow_name: str, query: str) -> list[str]:
        policy = self.catalog.get(workflow_name)
        tools = list(policy.allowed_tools) if policy else []
        if workflow_name == "molecular_design":
            bounds, unknown = requested_property_bounds(query)
            if not (bounds or unknown or requests_generated_properties(query)) or property_calculation_forbidden(query):
                tools = [tool for tool in tools if tool != "property_calculator"]
            if not requests_lipinski_compliant_candidates(query):
                tools = [tool for tool in tools if tool != "drug_likeness_assessment"]
        return tools

    @staticmethod
    def _rank(
        scores: dict[str, float],
        reasons: dict[str, list[str]],
    ) -> list[RouteCandidate]:
        return [
            RouteCandidate(
                skill_name=skill,
                score=min(1.0, max(0.0, score)),
                reasons=reasons[skill],
            )
            for skill, score in sorted(
                scores.items(), key=lambda item: (-item[1], item[0])
            )
            if score > 0
        ]

    @staticmethod
    def _confirmation_reasons(
        skill: str,
        lower: str,
        molecular_input: MolecularInputAnalysis,
    ) -> list[str]:
        reasons = []
        if molecular_input.blocks_execution:
            if molecular_input.validation_available:
                reasons.append(
                    "The provided SMILES is invalid and must be corrected before execution"
                )
            else:
                reasons.append(
                    "SMILES validation is unavailable; scientific execution cannot proceed"
                )
        elif skill in REQUIRED_SMILES_SKILLS and not molecular_input.valid_smiles:
            reasons.append("A valid SMILES input is required before execution")
        if skill == "docking_simulation":
            has_receptor = any(
                marker in lower
                for marker in (".pdb", ".pdbqt", "receptor file", "受体文件")
            )
            has_box = any(
                marker in lower
                for marker in ("box", "center_", "size_", "口袋坐标")
            )
            if not (has_receptor and has_box):
                reasons.append(
                    "Docking requires receptor input and docking-box parameters"
                )
        if skill == "molecular_design" and any(
            marker in lower
            for marker in ("pic50", "admet", "docking", "结合能")
        ):
            reasons.append(
                "Generation can produce SMILES only; scientific evaluations require follow-up tools"
            )
        if skill == "admet_assessment" and any(
            marker in lower for marker in ("靶点", "target")
        ):
            reasons.append(
                "Target prediction requires a separate reverse-target tool call"
            )
        return reasons

    def _llm_arbitrate(
        self,
        query: str,
        candidates: list[RouteCandidate],
        llm: Any,
    ) -> dict[str, Any] | None:
        prompt = json.dumps(
            {
                "task": "Select exactly one skill from candidate_skills",
                "query": query,
                "candidate_skills": [item.model_dump() for item in candidates],
                "output_schema": {
                    "selected_skill": "string",
                    "confidence": "number 0..1",
                    "reasons": ["string"],
                },
            },
            ensure_ascii=False,
        )
        def generate():
            response = llm.generate(prompt, temperature=0.0, max_tokens=200)
            if inspect.isawaitable(response):
                response = asyncio.run(await_routing_model(response))
            return response

        try:
            response = routing_model_call(generate)
            data = json.loads(str(response).strip().strip("`"))
            return data if isinstance(data, dict) else None
        except AllocationStopped:
            raise
        except Exception:
            return None
