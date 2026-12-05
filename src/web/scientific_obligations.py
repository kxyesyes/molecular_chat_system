"""Server-owned, typed compilation of small scientific web obligations.

This module only validates and describes work.  It never selects values from
model output and never executes a workflow tool.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import replace
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    ValidationError,
    field_validator,
    model_validator,
)

from src.agent.orchestrators.base import WorkflowStep
from src.agent.contracts.descriptor_request import (
    DRUG_LIKENESS_REQUEST as _DRUG_LIKENESS_REQUEST, PREDICT_ACTION as _PREDICT_ACTION,
    PROFILE_ACTION as _PROFILE_ACTION, PROPERTY_REQUEST as _PROPERTY_REQUEST, descriptor_topic_without_action,
)
from src.agent.planning.request_parsing import SCIENTIFIC_EXECUTION_ACTION, positive_intent_text, without_past_result_actions
from src.agent.tools.base_tool import BaseMolecularTool
from src.agent.tools.molecular_input import (
    MolecularInputMissing,
    MolecularInputUnavailable,
)
from src.system.molecular_input_parser import MolecularInputInvalid, expand_labeled_comparison, parse_molecular_inputs


MAX_QUERY_CHARS = 8192
# Keep the original public name available for callers that used the first
# compiler draft; all validation uses the character-bound constant above.
MAX_QUERY_LENGTH = MAX_QUERY_CHARS
WORKFLOW_VERSION = "web-property-v1"
ADMET_WORKFLOW_VERSION = "web-admet-v1"
BATCH_PROPERTY_WORKFLOW_VERSION = "web-property-batch-v1"
BATCH_ADMET_WORKFLOW_VERSION = "web-admet-batch-v1"
BATCH_PROPERTY_ADMET_WORKFLOW_VERSION = "web-property-admet-batch-v1"
WorkflowVersion = Literal["web-property-v1", "web-admet-v1", "web-property-batch-v1", "web-admet-batch-v1", "web-property-admet-batch-v1"]
Metric = Literal[
    "logp",
    "tpsa",
    "mw",
    "qed",
    "hba",
    "hbd",
    "rotatable_bonds",
    "formula",
]
_STANDARD_METRICS: tuple[Metric, ...] = (
    "logp",
    "tpsa",
    "mw",
    "qed",
    "hba",
    "hbd",
    "rotatable_bonds",
)
_REVIEWED_TOOL_NAMES = frozenset(
    {"property_calculator", "drug_likeness_assessment", "admet_predictor"}
)
_REVIEWED_STEP_SEMANTICS: dict[str, dict[str, Any]] = {
    "property_calculator": {
        "name": "properties",
        "output_key": "properties",
        "capability": "molecular_properties",
    },
    "drug_likeness_assessment": {
        "name": "drug_likeness",
        "output_key": "drug_likeness",
        "capability": "drug_likeness",
    },
    "admet_predictor": {
        "name": "admet",
        "output_key": "admet",
        "capability": "molecule.admet",
    },
}
_COMPILED_CANONICAL: ContextVar[str | None] = ContextVar(
    "scientific_obligation_compiled_canonical",
    default=None,
)


class ScientificObligationError(ValueError):
    """Raised when a caller attempts to provide server-owned obligations."""


class _ImmutableMetadata(dict[str, Any]):
    """Dict-compatible metadata that cannot be mutated through the plan."""

    def __setitem__(self, key: str, value: Any) -> None:
        raise TypeError("ScientificPlan step metadata is immutable")

    def __delitem__(self, key: str) -> None:
        raise TypeError("ScientificPlan step metadata is immutable")

    def clear(self) -> None:
        raise TypeError("ScientificPlan step metadata is immutable")

    def pop(self, key: str, default: Any = None) -> Any:
        raise TypeError("ScientificPlan step metadata is immutable")

    def popitem(self) -> tuple[str, Any]:
        raise TypeError("ScientificPlan step metadata is immutable")

    def setdefault(self, key: str, default: Any = None) -> Any:
        raise TypeError("ScientificPlan step metadata is immutable")

    def update(self, *args: Any, **kwargs: Any) -> None:
        raise TypeError("ScientificPlan step metadata is immutable")

    def __ior__(self, other: Mapping[str, Any]) -> "_ImmutableMetadata":
        raise TypeError("ScientificPlan step metadata is immutable")


class ScientificPlan(BaseModel):
    """Immutable result of the server-owned scientific obligation compiler."""

    model_config = ConfigDict(
        strict=True,
        frozen=True,
        extra="forbid",
    )

    status: Literal["ready", "clarification", "rejected"]
    original_query: str
    smiles: str | None = None
    canonical_smiles: str | None = None
    metrics: tuple[Metric, ...] = ()
    required_tools: tuple[str, ...] = ()
    missing_fields: tuple[str, ...] = ()
    missing_capabilities: tuple[str, ...] = ()
    message: str = ""
    steps: tuple[WorkflowStep, ...] = ()
    workflow_version: WorkflowVersion = WORKFLOW_VERSION

    @field_validator("original_query")
    @classmethod
    def _validate_query_length(cls, value: str) -> str:
        if len(value) > MAX_QUERY_CHARS:
            raise ValueError(
                f"original_query exceeds the maximum length of {MAX_QUERY_CHARS} characters"
            )
        return value

    @model_validator(mode="before")
    @classmethod
    def _accept_json_tuple_round_trip(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        payload = dict(value)
        for field_name in (
            "metrics",
            "required_tools",
            "missing_fields",
            "missing_capabilities",
            "steps",
        ):
            field_value = payload.get(field_name)
            if isinstance(field_value, list):
                payload[field_name] = tuple(field_value)
        return payload

    @field_validator("steps", mode="before")
    @classmethod
    def _freeze_step_metadata(cls, value: Any) -> Any:
        if value is None:
            return value
        frozen_steps: list[WorkflowStep] = []
        for step in value:
            if isinstance(step, Mapping):
                step_values = dict(step)
                preconditions = step_values.get("preconditions")
                if isinstance(preconditions, list):
                    step_values["preconditions"] = tuple(preconditions)
                try:
                    step = WorkflowStep(**step_values)
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        "steps must contain valid WorkflowStep values"
                    ) from exc
            if not isinstance(step, WorkflowStep):
                raise TypeError("steps must contain WorkflowStep instances")
            if step.metadata:
                raise ValueError("ScientificPlan step metadata must be empty")
            frozen_steps.append(
                replace(step, metadata=_ImmutableMetadata())
            )
        return tuple(frozen_steps)

    @staticmethod
    def _canonicalize_direct_smiles(smiles: str) -> str:
        if type(smiles) is not str or not smiles or smiles.strip() != smiles:
            raise ValueError("ready ScientificPlan smiles must be a non-empty SMILES string")
        if any(character.isspace() for character in smiles):
            raise ValueError("ready ScientificPlan smiles must not contain whitespace")
        try:
            from rdkit import Chem, rdBase

            params = Chem.SmilesParserParams()
            params.parseName = False
            params.allowCXSMILES = False
            with rdBase.BlockLogs():
                molecule = Chem.MolFromSmiles(smiles, params)
            if molecule is None or not molecule.GetNumAtoms():
                raise ValueError("ready ScientificPlan smiles is not a valid molecule")
            canonical = Chem.MolToSmiles(molecule, canonical=True)
        except ImportError as exc:
            raise ValueError(
                "ready ScientificPlan molecule validation requires RDKit"
            ) from exc
        except ValueError:
            raise ValueError(
                "ready ScientificPlan smiles is not a valid molecule"
            ) from None
        except Exception as exc:
            raise ValueError("ready ScientificPlan smiles is not a valid molecule") from exc
        if not canonical:
            raise ValueError("ready ScientificPlan smiles is not a valid molecule")
        return canonical

    @staticmethod
    def _step_field_is_unset(value: Any) -> bool:
        return value is None or value == ""

    @classmethod
    def _validate_reviewed_step(cls, step: WorkflowStep, smiles: str) -> None:
        semantics = _REVIEWED_STEP_SEMANTICS.get(step.tool_name)
        if semantics is None:
            raise ValueError("ScientificPlan steps must use only reviewed tools")
        if step.name != semantics["name"]:
            raise ValueError("ScientificPlan step name does not match reviewed semantics")
        if type(step.input_data) is not str or step.input_data != smiles:
            raise ValueError(
                "ScientificPlan step input_data must equal the exact plan smiles"
            )
        for field_name in ("input_from", "input_binding", "input_template"):
            if not cls._step_field_is_unset(getattr(step, field_name)):
                raise ValueError(
                    f"ScientificPlan step {field_name} must be empty for reviewed tools"
                )
        if type(step.required) is not bool or step.required is not True:
            raise ValueError("ScientificPlan reviewed steps must be required")
        expected = {
            "output_key": semantics["output_key"],
            "capability": semantics["capability"],
            "continue_on_error": None,
            "timeout_seconds": None,
            "input_transform": "identity",
            "output_contract": None,
            "preconditions": (),
        }
        for field_name, expected_value in expected.items():
            if getattr(step, field_name) != expected_value:
                raise ValueError(
                    f"ScientificPlan step {field_name} does not match reviewed semantics"
                )
        if dict(step.metadata) != {}:
            raise ValueError("ScientificPlan step metadata must be empty")

    @model_validator(mode="after")
    def _validate_step_input_boundary(self) -> "ScientificPlan":
        if self.status != "ready":
            if self.steps:
                raise ValueError(
                    "clarification and rejected ScientificPlan values cannot contain steps"
                )
            if self.required_tools:
                raise ValueError(
                    "clarification and rejected ScientificPlan values cannot contain tools"
                )
            if self.smiles is not None or self.canonical_smiles is not None or self.metrics:
                raise ValueError(
                    "clarification and rejected ScientificPlan values cannot contain ready fields"
                )
            if self.status == "clarification" and self.missing_capabilities:
                raise ValueError(
                    "clarification ScientificPlan values may only contain missing_fields"
                )
            if self.status == "rejected" and self.missing_fields:
                raise ValueError(
                    "rejected ScientificPlan values may only contain missing_capabilities"
                )
            return self

        if self.status == "ready":
            if not self.smiles:
                raise ValueError("ready ScientificPlan requires non-empty smiles")
            if not self.canonical_smiles:
                raise ValueError(
                    "ready ScientificPlan requires non-empty canonical_smiles"
                )
            if not self.metrics and tuple(self.required_tools) != ("admet_predictor",):
                raise ValueError("ready ScientificPlan requires non-empty metrics")
            if not self.required_tools:
                raise ValueError(
                    "ready ScientificPlan requires non-empty required_tools"
                )
            if not self.steps:
                raise ValueError("ready ScientificPlan requires non-empty steps")
            if self.missing_fields or self.missing_capabilities:
                raise ValueError(
                    "ready ScientificPlan cannot contain missing fields or capabilities"
                )
            has_admet = "admet_predictor" in self.required_tools
            batch = self.workflow_version in (BATCH_PROPERTY_WORKFLOW_VERSION, BATCH_ADMET_WORKFLOW_VERSION, BATCH_PROPERTY_ADMET_WORKFLOW_VERSION)
            combined_batch = batch and tuple(self.required_tools) == ('property_calculator', 'admet_predictor')
            expected_workflow = (BATCH_PROPERTY_ADMET_WORKFLOW_VERSION if combined_batch else
                                 BATCH_ADMET_WORKFLOW_VERSION if batch and has_admet else
                                 BATCH_PROPERTY_WORKFLOW_VERSION if batch else
                                 ADMET_WORKFLOW_VERSION if has_admet else WORKFLOW_VERSION)
            if batch and tuple(self.required_tools) not in (('property_calculator',), ('drug_likeness_assessment',), ('property_calculator', 'drug_likeness_assessment'), ('admet_predictor',), ('property_calculator', 'admet_predictor')):
                raise ValueError('batch ScientificPlan supports reviewed property and ADMET tools')
            if self.workflow_version != expected_workflow:
                raise ValueError(
                    "ready ScientificPlan workflow_version does not match reviewed tools"
                )

            compiled_canonical = _COMPILED_CANONICAL.get()
            if batch:
                inputs = self.smiles.split('\n')
                if not 2 <= len(inputs) <= 16:
                    raise ValueError('batch ScientificPlan requires 2 to 16 structures')
                computed_canonical = '\n'.join(self._canonicalize_direct_smiles(value) for value in inputs)
            elif compiled_canonical is None:
                computed_canonical = self._canonicalize_direct_smiles(self.smiles)
            else:
                if type(compiled_canonical) is not str or not compiled_canonical:
                    raise ValueError("compiled ScientificPlan canonical identity is invalid")
                computed_canonical = compiled_canonical
            if computed_canonical != self.canonical_smiles:
                raise ValueError(
                    "ready ScientificPlan canonical_smiles does not match smiles"
                )

        if any(tool_name not in _REVIEWED_TOOL_NAMES for tool_name in self.required_tools):
            raise ValueError(
                "ScientificPlan required_tools must use only reviewed tools"
            )
        if len(set(self.required_tools)) != len(self.required_tools):
            raise ValueError("ScientificPlan required_tools must not contain duplicates")

        step_tool_names = tuple(step.tool_name for step in self.steps)
        if any(tool_name not in _REVIEWED_TOOL_NAMES for tool_name in step_tool_names):
            raise ValueError("ScientificPlan steps must use only reviewed tools")
        if len(set(step_tool_names)) != len(step_tool_names):
            raise ValueError("ScientificPlan steps must not contain duplicate tools")
        if tuple(self.required_tools) != step_tool_names:
            raise ValueError(
                "ScientificPlan required_tools and steps must use reviewed order"
            )

        required_tools = set(self.required_tools)
        for step in self.steps:
            if step.tool_name not in required_tools:
                raise ValueError(
                    "ScientificPlan step tool_name must be present in required_tools"
                )
            self._validate_reviewed_step(step, self.smiles)
        return self


ScientificPlan.model_rebuild(_types_namespace={"Any": Any, "WorkflowStep": WorkflowStep})


_METRIC_PATTERNS: tuple[tuple[Metric, tuple[re.Pattern[str], ...]], ...] = (
    (
        "logp",
        (re.compile(r"(?<![A-Za-z0-9_])c?log\s*p(?![A-Za-z0-9_])", re.I),),
    ),
    (
        "tpsa",
        (re.compile(r"(?<![A-Za-z0-9_])(?:tpsa|topological\s+polar\s+surface\s+area)(?![A-Za-z0-9_])", re.I),
         re.compile(r"拓扑极性表面积")),
    ),
    (
        "mw",
        (
            re.compile(r"(?<![A-Za-z0-9_])mw(?![A-Za-z0-9_])", re.I),
            re.compile(r"molecular\s+weight", re.I),
            re.compile(r"分子量"),
        ),
    ),
    (
        "qed",
        (re.compile(r"(?<![A-Za-z0-9_])qed(?![A-Za-z0-9_])", re.I),),
    ),
    (
        "hba",
        (re.compile(r"(?<![A-Za-z0-9_])hba(?![A-Za-z0-9_])", re.I),
         re.compile(r"氢键(?:供受体|受体)(?:数量|数)?"),
         re.compile(r"氢键供体(?:数量|数)?(?:和|与|、)受体(?:数量|数)?")),
    ),
    (
        "hbd",
        (re.compile(r"(?<![A-Za-z0-9_])hbd(?![A-Za-z0-9_])", re.I),
         re.compile(r"氢键(?:供受体|供体)(?:数量|数)?")),
    ),
    (
        "rotatable_bonds",
        (
            re.compile(r"rotatable[_\s-]+bonds?", re.I),
            re.compile(r"可旋转(?:的)?键(?:数)?"),
        ),
    ),
    (
        "formula",
        (
            re.compile(r"molecular\s+formula", re.I),
            re.compile(r"分子式"),
        ),
    ),
)
_NAMED_MOLECULE_HINT = re.compile(
    r"[\u4e00-\u9fff]{2,32}的(?:分子|理化|类药|成药|LogP|TPSA|QED|分子量)|"
    r"\b(?:of|for)\s+[A-Za-z][A-Za-z0-9 -]{1,40}(?=$|[,.!?;，。；])",
    re.I,
)
_UNREVIEWED_METRICS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ionization_fraction", re.compile(r"电离(?:比例|分数|百分比|率)|离子化(?:比例|分数|百分比|率)|\bioniz(?:ed|ation)\s+(?:fraction|percentage)\b", re.I)),
    ("logd", re.compile(r"(?<![A-Za-z0-9_])log\s*d(?![A-Za-z0-9_])", re.I)),
    ("pic50", re.compile(r"(?<![A-Za-z0-9_])p\s*ic50(?![A-Za-z0-9_])", re.I)),
    ("pki", re.compile(r"(?<![A-Za-z0-9_])p\s*ki(?![A-Za-z0-9_])", re.I)),
    ("pkd", re.compile(r"(?<![A-Za-z0-9_])p\s*kd(?![A-Za-z0-9_])", re.I)),
    ("pec50", re.compile(r"(?<![A-Za-z0-9_])p\s*ec50(?![A-Za-z0-9_])", re.I)),
    ("ic50", re.compile(r"(?<![A-Za-z0-9_])ic50(?![A-Za-z0-9_])", re.I)),
    ("activity", re.compile(r"(?<![A-Za-z0-9_])activity(?![A-Za-z0-9_])|活性", re.I)),
    ("potency", re.compile(r"(?<![A-Za-z0-9_])potency(?![A-Za-z0-9_])|效力", re.I)),
    ("solubility", re.compile(r"(?<![A-Za-z0-9_])solubility(?![A-Za-z0-9_])|溶解度", re.I)),
    ("permeability", re.compile(r"(?<![A-Za-z0-9_])permeability(?![A-Za-z0-9_])|渗透性", re.I)),
    ("affinity", re.compile(r"(?<![A-Za-z0-9_])(?:binding\s+)?affinity(?![A-Za-z0-9_])|亲和力|结合亲和力", re.I)),
    ("logs", re.compile(r"(?<![A-Za-z0-9_])log\s*s(?![A-Za-z0-9_])", re.I)),
)
_METRIC_LIST_INTRODUCER = re.compile(
    r"\b(?:including|include|report|reports|return|returns|calculate|compute|"
    r"measure|predict|evaluate|and|contains?|with|plus)\b|"
    r"包括|包含|返回|(?<!写进|写入|放进|纳入|用于)报告|计算(?:\s*一下)?|测量|"
    rf"{_PREDICT_ACTION}|评估|给出|列出|并|以及|和",
    re.I,
)
_METRIC_LIST_END = re.compile(
    r"\b(?:for|from|of|on|with|by|using|based\s+on)\b|的|用于|针对|[。.!?；;\n]",
    re.I,
)
_METRIC_LIST_FILLER = frozenset(
    {
        "and",
        "or",
        "this",
        "molecule",
        "s",
        "as",
        "also",
        "assess",
        "assessment",
        "calculate",
        "compute",
        "contains",
        "contain",
        "evaluate",
        "include",
        "including",
        "measure",
        "predict",
        "report",
        "reports",
        "return",
        "returns",
        "explain",
        "explains",
        "explanation",
        "why",
        "matters",
        "show",
        "me",
        "tell",
        "describe",
        "result",
        "results",
        "rdkit",
        "with",
        "plus",
        "the",
        "a",
        "an",
        "properties",
        "property",
        "descriptors",
        "descriptor",
        "metrics",
        "metric",
        "指标",
        "分子性质",
        "分子属性",
        "这个分子",
        "类药性",
        "成药性",
        "药物相似性",
        "drug",
        "likeness",
        "druglike",
        "lipinski",
        "rule",
        "of",
        "five",
        "和",
        "与",
        "及",
        "或",
        "以及",
        "并",
        "评估",
        "解释",
        "说明",
        "展示",
        "显示",
        "结果",
        "解释结果",
        "包括",
        "包含",
        "返回",
        "报告",
        "计算",
        "测量",
        "预测",
        "给出",
        "请",
    }
)
_METRIC_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_-]*|[\u4e00-\u9fff]+")
OPTIMIZATION_INTERPRETATION = re.compile(
    r'[，,]\s*并(?:指出|解释)结果对后续优化的意义(?=[。.!！?？]\s*$|\s*$)'
)
_BBB_REQUEST = re.compile(r'(?:血脑屏障|(?<![A-Za-z0-9_])BBB(?![A-Za-z0-9_]))\s*(?:通透性|渗透性|透过性|permeability|penetration)', re.I)
_COLLOQUIAL_BBB = re.compile(
    r'(?:'
    r'(?:穿过|穿越|跨越|透过|通过)\s*(?:血脑屏障|BBB\b)|(?:能否|能|可以|会不会)\s*(?:进脑|入脑)|'
    r'\b(?:cross|penetrate)\s+(?:the\s+)?(?:blood[ -]brain barrier|BBB)\b)', re.I)
_CYP3A4_INHIBITION = re.compile(r'(?<![A-Za-z0-9_])CYP3A4\s*(?:抑制(?:风险|端点|预测)?|inhibition)(?![A-Za-z0-9_])', re.I)
_CYP3A4_SUBSTRATE = re.compile(r'(?<![A-Za-z0-9_])CYP3A4\s*(?:的\s*)?(?:底物|substrate)(?![A-Za-z0-9_])', re.I)
_SOLUBILITY_ENDPOINT = re.compile(r'水?溶解度|\baqueous\s+solubility\b|\bsolubility\b', re.I)
_ADMET_ENDPOINT_PREDICTION = re.compile(
    r'(?<![A-Za-z0-9_])(?:hERG|DILI|BBB)'
    r'(?:\s*(?:和|与|及|、|,|，|and)\s*(?:hERG|DILI|BBB))*'
    r'\s*(?:的\s*)?预测(?:结果|值)?(?![A-Za-z0-9_])', re.I)
_PREDICT_SUBJECT_ENDPOINT = re.compile(
    r'预测\s*([^，,。；;！？!?\n]{1,500}?)\s*的\s*'
    r'((?:DILI|hERG|BBB)(?:\s*(?:和|与|及|、|，|,|and)\s*(?:DILI|hERG|BBB))*)'
    r'(?=\s*(?:[，,。；;！？!?]|$))', re.I)
_MOLECULE_COUNT = re.compile(r'这\s*([两一二三四五六七八九十\d]+)\s*个分子')


def endpoint_prediction_text(query: str) -> str:
    """Keep endpoint separators out of the molecular input parser's batch fields."""
    def normalize(match):
        endpoints = re.sub(r'[，,]', '和', match[2])
        return f'预测 {match[1]} 的 {endpoints}预测值'
    return _PREDICT_SUBJECT_ENDPOINT.sub(normalize, query)


def solubility_prediction_requested(query: str) -> bool:
    """Recognize a requested model endpoint, independent of the ADMET acronym."""
    return any(_SOLUBILITY_ENDPOINT.search(clause) and re.search(r'预测|\bpredict(?:ion|ed|ions)?\b', clause, re.I)
               for clause in re.split(r'[。；;\n]', positive_intent_text(query)))


_ADMET_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])admet?(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])(?:hERG\s*(?:和|与|、|,)\s*DILI|DILI\s*(?:和|与|、|,)\s*hERG)(?![A-Za-z0-9_])|"
    r"absorption|distribution|metabolism|excretion|toxicity|toxic|"
    r"吸收|分布|代谢|排泄|毒性|" + _BBB_REQUEST.pattern + '|' + _CYP3A4_INHIBITION.pattern + '|' + _CYP3A4_SUBSTRATE.pattern
    + '|' + _ADMET_ENDPOINT_PREDICTION.pattern + '|' + _PREDICT_SUBJECT_ENDPOINT.pattern,
    re.I,
)
_FOCUSED_ADMET_ENDPOINTS = re.compile(
    r'重点(?:关注|查看|给出|列出)\s*(?P<names>(?:水?溶解度|肝毒性|hERG(?:\s*风险)?)'
    r'(?:\s*(?:、|，|,|和|与|及)\s*(?:水?溶解度|肝毒性|hERG(?:\s*风险)?))*)'
    r'(?:\s*(?:的)?(?:预测结果|预测值|数值|结果))?'
    r'(?=\s*[；;。.!！？?]|\s*[，,]\s*并说明哪些是预测值|\s*$)', re.I)
_UNSUPPORTED_CAPABILITIES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "admet",
        _ADMET_PATTERN,
    ),
    ("docking", re.compile(r"docking|molecular\s+docking|对接", re.I)),
    (
        "generation",
        re.compile(
            r"molecule\s+generation|molecular\s+generation|"
            r"molecule[_\s-]+generation|molecular[_\s-]+design|"
            r"create[_\s-]+molecules?|creating[_\s-]+molecules?|"
            r"(?<![A-Za-z0-9_])(?:design|generate|generation|synthesize|synthesis)(?![A-Za-z0-9_])|"
            r"生成|设计|创建分子|创建设计|分子设计|合成",
            re.I,
        ),
    ),
    (
        "ranking",
        re.compile(
            r"candidate\s+ranking|(?<![A-Za-z0-9_])(?:rank|ranking|screen|candidate)(?![A-Za-z0-9_])|"
            r"候选(?:排序|排名)|筛选|排序|排名",
            re.I,
        ),
    ),
    (
        "target_search",
        re.compile(
            r"target[-_\s]+(?:search|database)|(?:find|search)\s+targets?|"
            r"(?:discover|discovery|identify|identification|finding|find)\s+targets?|"
            r"target\s+(?:discovery|identification|finding)|"
            r"靶点(?:检索|搜索|数据库|查找|发现|识别|鉴定)|寻找靶点|发现靶点|靶点识别|靶点鉴定",
            re.I,
        ),
    ),
    (
        "reverse_target",
        re.compile(r"reverse[-_\s]?target|target\s+deconvolution|反向寻靶|反向靶点|寻靶", re.I),
    ),
)


def requested_descriptor_metrics(query: str) -> tuple[Metric, ...]:
    requested = tuple(
        metric
        for metric, patterns in _METRIC_PATTERNS
        if any(pattern.search(query) for pattern in patterns)
    )
    if requested:
        return requested
    if _metric_list_is_explicit(query):
        return ()
    if (_PROPERTY_REQUEST.search(query) or re.search(
            r'(?:\bSMILES\s*[:：=]?\s*[^\s,，；;。]+|[A-Za-z0-9)@\]]\s*)的\s*(?:性质|属性)'
            r'|(?:计算|评估)\s*(?:性质|属性)', re.sub(r'\bADMET?\s*的\s*(?:性质|属性)', 'ADMET', query, flags=re.I), re.I)):
        return _STANDARD_METRICS
    return ()


DESCRIPTOR_COMPARATIVE = re.compile(r'(?:更|较|最)(轻|重|高|低|大|小|亲脂|亲油|疏水)'
                                    r'|\b(heavier|heaviest|lighter|lightest|higher|highest|lower|lowest)\b', re.I)


def descriptor_rank_read(query: str) -> tuple[str, Metric] | None:
    """Bind a presentation clause to a descriptor independently requested in the preceding calculation."""
    parts = re.split(r'[，,；;。！？!?\n]', query.rstrip(' \t\r\n。.!！?？'))
    if len(parts) < 2 or not parts[-1].strip():
        return None
    clause = parts[-1].strip()
    direction = DESCRIPTOR_COMPARATIVE.search(clause)
    if not direction:
        return None
    order = direction[0].casefold()
    previous = query[:query.rfind(clause)].rstrip(' \t\r\n，,；;。！？!?')
    present = requested_descriptor_metrics(previous)
    clause = clause[:direction.start()] + ' ' + clause[direction.end():]
    # Bind the field and comparison separately. Only grammatical words may remain;
    # an extra endpoint, condition, unit or action stays in the scientific request.
    fields = set()
    for metric, aliases in _METRIC_PATTERNS:
        for alias in aliases:
            if alias.search(clause):
                fields.add(metric)
                clause = alias.sub(' ', clause)
    if re.search(r'轻|重|heav|light', order):
        fields.add('mw')
    elif re.search(r'亲脂|亲油|疏水', order):
        fields.add('logp')
    fields = fields or set(present)
    if len(fields) != 1 or not fields.issubset(present) or 'formula' in fields:
        return None
    if not re.search(r'谁|哪|\bwhich\b', clause, re.I):
        return None
    rest = re.sub(r'告诉我|指出|说明|判断|看看|比较|并且|以及|分子|结构|候选|哪一个|哪个|'
                  r'哪一项|哪项|哪一种|哪种|哪|谁|请|并|再|的|是|一些|一点|些|吗|呢|'
                  r'\b(?:and|please|tell|me|show|say|which|one|is|the|molecule|compound|has|value)\b', '', clause, flags=re.I)
    if rest.strip():
        return None
    return previous, fields.pop()


def _unreviewed_metric_capabilities(query: str) -> tuple[str, ...]:
    from src.agent.contracts.comparison_presentation import without_comparison_presentation
    query = without_comparison_presentation(positive_intent_text(query))
    if rank_read := descriptor_rank_read(query):
        query = rank_read[0]
    # A separate, reviewed assessment action is not another descriptor name.
    # Keep surrounding words so unknown metrics remain subject to validation.
    query = re.sub(r'(?:并且?|以及)?\s*(?:评估|评价|分析|检查|核对|判断是否符合)\s*'
                   r'(?:(?:它|该分子|这个分子)的|其)?\s*(?:' + _DRUG_LIKENESS_REQUEST.pattern
                   + r')(?:\s*(?:五规则|规则))?',
                   ' ', query, flags=re.I)
    # The original query still reaches whole-field SMILES validation.  Remove
    # labeled structure text only from this metric-name scan so atom and
    # stereochemistry tokens cannot be mistaken for requested descriptors.
    query = re.sub(r'[\u4e00-\u9fff]{2,32}（\s*SMILES\s*[:：=]\s*[^）\s]+）', ' ', query, flags=re.I)
    query = re.sub(r'(?:分子\s*)?SMILES\s*[:：=]\s*[^\s,，;；。]+', ' ', query, flags=re.I)
    query = _ADMET_ENDPOINT_PREDICTION.sub(' ', query)
    if re.search(r'\bPDB\s*[:：]?\s*[0-9][A-Za-z0-9]{3}\b', query, re.I):
        query = re.sub(r'分辨率|(?:哪些|什么)?配体', ' ', query)
    if _CYP3A4_INHIBITION.search(query) or _CYP3A4_SUBSTRATE.search(query):
        query = _CYP3A4_INHIBITION.sub(' ', query)
        query = _CYP3A4_SUBSTRATE.sub(' ', query)
        query = re.sub(r'是否为|给出模型结果', ' ', query)
        query = re.sub(r'给出预测结果', ' ', query)
    query = re.sub(r'(?:并\s*(?:预测|评估)\s*)?(?:其\s*)?' + _BBB_REQUEST.pattern,
                   ' ', query, flags=re.I)
    if _COLLOQUIAL_BBB.search(query):
        from src.agent.contracts.displayed_row import _PREDICTION_ROW
        # This question can reach the default selector. Its ordinal and BBB
        # phrasing do not request an unsupported descriptor named “第二个”.
        query = _PREDICTION_ROW.sub(' ', query)
        query = re.sub(r'(?:(?:预测|评估)\s*)?' + _COLLOQUIAL_BBB.pattern,
                       ' ', query, flags=re.I)
    # A focused ADMET list is interpreted by the ADMET endpoint renderer,
    # not as a request for an unimplemented RDKit property. Only remove a
    # complete list of known endpoints; other clauses remain subject to review.
    if _explicit_admet_request(query):
        query = _FOCUSED_ADMET_ENDPOINTS.sub(' ', query)
    if solubility_prediction_requested(query):
        query = _SOLUBILITY_ENDPOINT.sub(' ', query)
    capabilities = [
        f"metric:{metric}"
        for metric, pattern in _UNREVIEWED_METRICS
        if pattern.search(query)
    ]
    # Unsupported obligations own their capability error. Do not reinterpret
    # their domain nouns as generic metric names while scanning mixed requests.
    if _unsupported_capabilities(query):
        return tuple(dict.fromkeys(capabilities))
    if _metric_list_has_unknown_token(query):
        capabilities.append("metric:unreviewed")
    return tuple(dict.fromkeys(capabilities))


def _unreviewed_metrics_for_admission(query: str) -> tuple[str, ...]:
    capabilities = _unreviewed_metric_capabilities(query)
    if capabilities == ("metric:unreviewed",) and not requested_descriptor_metrics(query):
        from src.agent.scientific_session.decision_inputs import has_explicit_molecule
        # An unknown word after "report" or "and" is relevant only after a scientific
        # operation or molecular input establishes what kind of work is requested.
        if not re.search(SCIENTIFIC_EXECUTION_ACTION, query, re.I) and not has_explicit_molecule(query):
            return ()
    return capabilities


def _metric_list_is_explicit(query: str) -> bool:
    for introducer in _METRIC_LIST_INTRODUCER.finditer(query):
        # Action verbs such as "计算" often precede the property noun and
        # the named molecule ("计算阿司匹林的分子性质").  That is a request
        # introducer, not an explicit metric-list introducer; let the normal
        # property request/missing-SMILES path handle it.
        property_after_introducer = _PROPERTY_REQUEST.search(
            query, introducer.end()
        )
        if property_after_introducer is not None:
            continue
        clause = query[introducer.end():]
        end = _METRIC_LIST_END.search(clause)
        if end:
            clause = clause[:end.start()]
        for token_match in _METRIC_TOKEN.finditer(clause):
            token = token_match.group()
            if token.casefold() in _METRIC_LIST_FILLER:
                continue
            if any(
                pattern.fullmatch(token) or pattern.search(token)
                for _, patterns in _METRIC_PATTERNS
                for pattern in patterns
            ):
                return True
            if any(
                pattern.fullmatch(token) or pattern.search(token)
                for _, pattern in _UNREVIEWED_METRICS
            ):
                return True
            if (
                introducer.group().casefold()
                in {"including", "include", "包括", "包含"}
                and not (token.isupper() and len(token) <= 8)
            ):
                return True
    return False


def _metric_list_has_unknown_token(query: str) -> bool:
    """Reject explicit metric lists instead of treating unknown terms as prose."""
    query = OPTIMIZATION_INTERPRETATION.sub('', query)
    query = re.sub(r'([，,；;])\s*(?:列出|显示|给出)\s*(?:各自|分别)(?:的)?(?:结果|数值)'
                   r'(?=\s*[，,。；;！？!?]|\s*$)', r'\1', query)
    # A forward reference introduces the explicit structure list, not a metric.
    # Only strip the complete grammatical subject; keep every following metric.
    query = re.sub(r'^\s*(?:请\s*)?(?:计算|比较|对比)\s*(?:以下|下列|下面)'
                   r'(?:[一二三四五六七八九十两\d]+个)?分子\s*的', '计算 ', query)
    # An explicitly supported bound is an evaluation of the preceding
    # descriptors, not another metric name. Keep unknown trailing clauses
    # visible to this scan and let the bound parser validate the whole clause.
    from src.agent.property_constraints import (
        _METRIC, _OP, _NUMBER, normalize_property_bound_questions, requested_property_bounds,
    )
    query = normalize_property_bound_questions(query)
    bound_item = (_METRIC.pattern + _OP.pattern + _NUMBER.pattern
                  + r'\s*(?:[A-Za-z][A-Za-z0-9/·²-]*|Å²|A²)?')
    bound_clause = re.compile(
        r'[，,]\s*(?:并\s*)?判断(?:它们|两者|其|该分子|这个分子)'
        r'是否(?:都)?(?:满足|符合)\s*' + bound_item
        + r'(?:\s*(?:和|与|及|、)\s*' + bound_item + r')*'
        + r'(?:\s*的(?:约束|要求|限制))?'
        + r'(?=\s*(?:[。.!！?？；;]|$))', re.I)
    def remove_supported_bound(match):
        bounds, unknown = requested_property_bounds(match.group())
        return ' ' if bounds or unknown else match.group()
    query = bound_clause.sub(remove_supported_bound, query)
    # A colon after the property noun may introduce complete molecular
    # operands, not descriptor names. Only remove an entirely validated list;
    # other text remains visible to the unknown-metric gate.
    from src.agent.planning.comparison_request import _whole_subject_list
    def remove_structure_list(match):
        return match.group('property') if _whole_subject_list(match.group('subjects')) else match.group()
    query = re.sub(
        rf'(?P<property>{_PROPERTY_REQUEST.pattern})\s*[:：]\s*(?P<subjects>[^。;；\n]+)',
        remove_structure_list, query, flags=re.I,
    )
    query = re.sub(r'[，,]\s*(?:并|以及)\s*判断是否符合\s*(?:Lipinski\s*(?:五规则|规则)|五规则)',
                   ' ', query, flags=re.I)
    query = re.sub(r'是否符合(?=\s*Lipinski\s*(?:五规则|规则))', ' ', query, flags=re.I)
    subject = re.match(r'^\s*(?:请\s*)?(?:比较|对比)\s*(.+?)的', query)
    if subject:
        from src.agent.planning.comparison_request import _whole_subject_list
        if _whole_subject_list(subject.group(1)):
            query = '计算 ' + query[subject.end():]
    def remove_calculation_subject(calculation_subject):
        subject_text = re.sub(r'^(?:分子\s*)?(?:SMILES\s*[:：=]?\s*)?', '',
                              calculation_subject.group(1), flags=re.I)
        if not _whole_subject_list(subject_text):
            return calculation_subject.group()
        return '计算 分子' if calculation_subject.group(2) is not None else '计算 '
    # Also scan calculations appended to an explanation. Preserve “分子性质”
    # as a property phrase and expose the requested metrics after a valid subject.
    query = re.sub(r'计算\s*([^。；;！？!?\n]+?)的(\s*(?=性质|属性))?',
                   remove_calculation_subject, query)
    # The explicitly bounded comparison asks to reuse a prior molecule; its
    # words are not names of additional molecular descriptors.
    query = re.sub(r'[，,]\s*(?:并|以及)?\s*与(?:刚才|之前|上一轮)(?:的)?(?:分子|结果)(?:比较|对比)\s*[。.!！?？]?\s*$', '', query)
    # Once a property request is present, the text following that request is
    # an explicit metric context.  In particular, punctuation is not a safe
    # escape hatch: ``properties. FooMetric`` and ``properties, FooTask`` must
    # fail closed just like ``properties and FooMetric``.
    for property_request in _PROPERTY_REQUEST.finditer(query):
        clause = query[property_request.end():]
        # A named molecule commonly follows a property request ("properties
        # of aspirin" or "分子性质的阿司匹林").  The name is not a metric, so
        # stop the unknown-metric scan at that grammatical object boundary.
        # Keep punctuation boundaries active: "properties. FooMetric" must
        # remain a rejected explicit unknown metric.
        object_boundary = re.search(
            r"\b(?:for|from|of|on|by|using)\b|的|用于", clause, re.I
        )
        if object_boundary:
            clause = clause[: object_boundary.start()]
        clause = re.split(
            r"\b(?:and|or)\s+(?:explain|show|tell|describe)\b|"
            r"(?:并且?|以及)?\s*(?:简要|简短)?\s*(?:解释|说明|展示|显示)",
            clause,
            maxsplit=1,
            flags=re.I,
        )[0]
        for _, patterns in _METRIC_PATTERNS:
            for pattern in patterns:
                clause = pattern.sub(" ", clause)
        clause = _DRUG_LIKENESS_REQUEST.sub(" ", clause)
        clause = _METRIC_LIST_INTRODUCER.sub(" ", clause)
        for token_match in _METRIC_TOKEN.finditer(clause):
            token = token_match.group()
            normalized = token.casefold()
            if any(
                pattern.fullmatch(token) or pattern.search(token)
                for _, pattern in _UNREVIEWED_METRICS
            ):
                continue
            if normalized in _METRIC_LIST_FILLER or normalized in {
                "analyze",
                "analyse",
                "please",
                "show",
                "display",
                "list",
                "output",
                "result",
                "results",
                "property",
                "properties",
                "descriptor",
                "descriptors",
        "for",
                "from",
                "on",
                "by",
                "using",
        "explain",
        "explains",
        "explanation",
        "result",
        "results",
        "rdkit",
                "based",
                "根据",
                "针对",
                "用于",
            }:
                continue
            # A short all-uppercase token immediately after the property
            # context is commonly the molecule itself (for example CCO).
            if token.isupper() and len(token) <= 8:
                continue
            return True

    for introducer in _METRIC_LIST_INTRODUCER.finditer(query):
        if (introducer.group() == '和'
                and re.search(r'氢键供体(?:数量|数)?$', query[:introducer.start()])
                and re.match(r'受体(?:数量|数)?', query[introducer.end():])):
            continue
        # Do not interpret a leading action verb as a metric list when the
        # request's property noun appears later (for example, "计算阿司匹林
        # 的分子性质").  The property compiler will then issue the normal
        # missing-SMILES clarification.
        property_after_introducer = _PROPERTY_REQUEST.search(
            query, introducer.end()
        )
        if property_after_introducer is not None:
            continue
        clause = query[introducer.end():]
        if re.match(r'\s*(?:解释|说明)(?:该|这个)指标的含义(?=[，,；;。.!！?？]|$)', clause):
            # This clause asks for interpretation of the preceding metric;
            # later introducers are still scanned for independent requests.
            continue
        # In "计算乙醇 CCO 的分子量", the text before 的 is the
        # molecular subject. Keep scanning the metrics after it, including
        # unknown metrics, instead of classifying the name as a metric.
        subject = re.match(r"\s*([\u4e00-\u9fff]{2,32})(?:\s+[^\s，,；;]+|（SMILES\s*[:：=][^）]+）)?\s*的\s*", clause, re.I)
        if subject is not None and '分子' not in subject[1]:
            clause = clause[subject.end():]
        # The bare subject in "计算分子的分子量" is not a metric. Consume
        # only this complete leading qualifier, so metrics after 的 (including
        # unknown ones) are still scanned rather than hidden by that boundary.
        clause = re.sub(r"^\s*(?:(?:这[两一二三四五六七八九十\d]+个|这个|该)?分子|它)\s*的\s*", "", clause, count=1)
        end = _METRIC_LIST_END.search(clause)
        if end:
            clause = clause[:end.start()]
        clause = re.split(
            r"\b(?:and|or)\s+(?:explain|show|tell|describe)\b|"
            r"(?:并且?|以及)?\s*(?:简要|简短)?\s*(?:解释|说明|展示|显示)",
            clause, maxsplit=1, flags=re.I,
        )[0]
        # Multi-word reviewed metrics and the reviewed drug-likeness phrase
        # are atomic safe terms. Remove them before generic token inspection.
        for _, patterns in _METRIC_PATTERNS:
            for pattern in patterns:
                clause = pattern.sub(" ", clause)
        clause = _DRUG_LIKENESS_REQUEST.sub(" ", clause)
        unknown_token_found = False
        recognized_metric_found = False
        for token_match in _METRIC_TOKEN.finditer(clause):
            token = token_match.group()
            normalized = token.casefold()
            if normalized in _METRIC_LIST_FILLER:
                continue
            if any(pattern.fullmatch(token) or pattern.search(token) for _, patterns in _METRIC_PATTERNS for pattern in patterns):
                recognized_metric_found = True
                continue
            if any(pattern.fullmatch(token) or pattern.search(token) for _, pattern in _UNREVIEWED_METRICS):
                recognized_metric_found = True
                continue
            # Short all-uppercase tokens are usually the adjacent SMILES input
            # (CCO, CCN), not an unreviewed metric name.
            if token.isupper() and len(token) <= 8:
                continue
            unknown_token_found = True
        if unknown_token_found and (
            recognized_metric_found
            or introducer.group().casefold() in {
                "including",
                "include",
                "包括",
                "包含",
                "and",
                "contains",
                "contain",
                "with",
                "plus",
                "并",
                "以及",
                "和",
                "report",
                "reports",
                "return",
                "returns",
                "calculate",
                "compute",
                "measure",
                "predict",
                "evaluate",
                "返回",
                "报告",
                "计算",
                "测量",
                "预测",
                "评估",
                "给出",
                "列出",
            }
        ):
            return True
    return False


def _explicit_admet_request(query: str) -> bool:
    query = positive_intent_text(query)
    return bool(
        (_ADMET_PATTERN.search(query) or solubility_prediction_requested(query))
        and (
            _PROPERTY_REQUEST.search(query)
            or _DRUG_LIKENESS_REQUEST.search(query)
            or _PROFILE_ACTION.search(query)
        )
    )


def _activity_agent_request(query: str) -> bool:
    return any(
        metric in {"pic50", "ic50", "activity", "potency"}
        and pattern.search(query)
        for metric, pattern in _UNREVIEWED_METRICS
    )


def _requested_tools(
    query: str,
    metrics: tuple[Metric, ...],
    *,
    admet_requested: bool = False,
) -> tuple[str, ...]:
    tools: list[str] = []
    if metrics:
        tools.append("property_calculator")
    if _DRUG_LIKENESS_REQUEST.search(query):
        tools.append("drug_likeness_assessment")
    if admet_requested:
        tools.append("admet_predictor")
    return tuple(tools)


def _unsupported_capabilities(query: str) -> tuple[str, ...]:
    return tuple(
        capability
        for capability, pattern in _UNSUPPORTED_CAPABILITIES
        if pattern.search(query)
    )


class ScientificObligationCompiler:
    """Compile a bounded user query into a non-executable scientific plan."""

    MAX_QUERY_CHARS = MAX_QUERY_CHARS
    MAX_QUERY_LENGTH = MAX_QUERY_CHARS

    @staticmethod
    def is_bare_generic_molecule_request(query: str) -> bool:
        """A reply may fill a missing molecule only in a wholly generic request."""
        if not _explicit_admet_request(query):
            query = re.sub(r'[，,；;。]\s*(?:不要|无需|不用)(?:预测|计算|运行|做)?\s*ADMET\s*[。.!！]?\s*$',
                           '', query, flags=re.I)
        terms = [pattern.pattern + r'(?:\s*值)?' for _, patterns in _METRIC_PATTERNS for pattern in patterns]
        terms += [_PROPERTY_REQUEST.pattern, _DRUG_LIKENESS_REQUEST.pattern, _ADMET_PATTERN.pattern]
        term = '(?:' + '|'.join(terms) + r')(?:\s*(?:特征|风险))?'
        action = r'(?:计算|分析|评估|预测|返回|给出|列出)'
        subject = r'(?:(?:这个|该)?分子\s*的\s*)?'
        first = r'(?:请\s*)?(?:帮我\s*)?(?:只|仅)?' + action + r'\s*(?:一下\s*)?' + subject + term
        separator = r'\s*(?:[、，,。；;\n]\s*(?:并且?|再|也)?|以及|并且?|再|和|及|与|and)\s*'
        chinese = first + '(?:' + separator + '(?:' + action + r'\s*)?' + term + ')*'
        metrics = term + r'(?:\s*(?:,|and)\s*' + term + ')*'
        english = (r'(?:please\s+)?(?:calculate|compute|predict|evaluate|analy[sz]e|show)\s+'
                   r'(?:the\s+)?' + metrics + r'(?:\s+(?:for|of)\s+(?:this|the)\s+molecule)?')
        return re.fullmatch(r'\s*(?:' + chinese + '|' + english + r')\s*[。.!?！？]?\s*',
                            query, flags=re.I) is not None

    def clarification_tools(self, query: str) -> tuple[str, ...]:
        """Freeze the same reviewed obligations before the subject is supplied."""
        if self.compile(query).status != 'clarification':
            raise ScientificObligationError('Molecular clarification is not applicable.')
        return _requested_tools(query, requested_descriptor_metrics(query),
                                admet_requested=_explicit_admet_request(query))

    @staticmethod
    def is_profile_candidate(query: str) -> bool:
        """Return whether the bounded property profile should own this request.

        Metric words alone also occur in explanatory chat (for example,
        ``解释 LogP 是什么``).  The Web runtime must leave those requests to
        the ordinary Pi path; an action verb or an explicit property/drug-
        likeness noun is required before this compiler can become authoritative.
        """
        if not isinstance(query, str):
            return False
        # An attributive reference to a past result is not a new operation.
        # Keep the endpoint/object and all independent current imperatives;
        # callers still retain and execute against the original request.
        query = without_past_result_actions(query)
        # Declining a synthetic score is a display constraint, not a forbidden
        # scientific tool. Preserve all other exclusions for the full planner.
        query = re.sub(r'(^|[，,；;。\n])\s*不要给综合评分\s*(?=[，,；;。\n]|$)',
                       r'\1', query)
        from src.agent.contracts.concept_request import is_concept_explanation
        if is_concept_explanation(query):
            return False
        if re.fullmatch(
            r'\s*(?:请)?(?:查询|检索)(?:人源|人类|人)?\s*[A-Za-z][A-Za-z0-9-]{1,31}\s*'
            r'靶点[，,]\s*(?:给出|提供)\s*UniProt\s*编号(?:和|及|与)(?:蛋白)?功能(?:信息)?[。.!！?？]?\s*',
            query, re.I,
        ):
            return False
        from src.agent.planning.composite_request import (
            parse_target_structure_molecule_request,
        )
        if parse_target_structure_molecule_request(query) is not None:
            # The dedicated composite workflow owns this request; the
            # property-only compiler must not reject it or drop target lookup.
            return False
        from src.agent.planning.request_parsing import looks_like_design
        from src.agent.contracts.property_ranking_request import design_analysis_tools
        if design_analysis_tools(query):
            return False
        from src.agent.contracts.generation_request import requests_structural_modification
        if (looks_like_design(query)
                and (requests_structural_modification(query) or
                     re.search(r"优化|optimi[sz]e|lead\s+optimization|降低|提高|改善", query, re.I))):
            # Lead optimization already has a typed multi-step workflow. Do
            # not let the property-only compiler reject its generation bound.
            return False
        positive = positive_intent_text(query)
        from src.agent.utils.validators import InputValidator
        if (re.search(r'综合评价|全面评价', positive)
                and re.search(r'反向寻靶|潜在靶点', positive)
                and not (set(_unreviewed_metrics_for_admission(positive))
                    - {'metric:activity', 'metric:pic50'})):
            return False
        if (_explicit_admet_request(positive)
                and not _PROPERTY_REQUEST.search(positive)
                and not _DRUG_LIKENESS_REQUEST.search(positive)
                and not requested_descriptor_metrics(positive)
                and not re.search(r'分子|\bmolecule\b', positive, re.I)
                and not InputValidator().extract_potential_smiles_candidates(query)):
            # Domain prose such as BBB/PPB or CNS/PK is not a molecular
            # identity. Keep the existing full-Web missing-subject gate;
            # the strict structure parser alone can accept BBB as boron.
            return False
        if (looks_like_design(query)
                and not _explicit_admet_request(query)
                and not _unreviewed_metrics_for_admission(query)):
            # The molecular-design planner owns generated-property bindings
            # and verifies numeric bounds. A property noun must not divert
            # that multi-step request into this single-molecule compiler.
            return False
        from src.agent.evidence_followup import comparison_tools
        if comparison_tools(query):
            from src.agent.planning.comparison_request import comparison_request
            # This decision is terminal: an unsupported comparison must never
            # fall through to the generic activity-only or exclusion paths.
            return not comparison_request(query).supported
        if positive.strip() != query.strip():
            # A wholly generic request can still ask for its missing SMILES.
            # The clarification freezes only the explicitly requested tools.
            if ScientificObligationCompiler.is_bare_generic_molecule_request(query):
                return True
            # Exclusions and restarts belong to the full Web planner's shared
            # positive/forbidden contract. This small profile must not count a
            # prohibited endpoint as a requested capability or bypass that gate.
            unsupported = _unreviewed_metrics_for_admission(positive) + tuple(
                capability for capability in _unsupported_capabilities(positive)
                if capability != 'admet' or not _explicit_admet_request(positive))
            if not unsupported:
                return False
            # Keep this profile's rejection gate for unsupported *positive*
            # obligations; the broader planner cannot silently drop LogD, etc.
            # Candidate selection uses positive intent, never prohibited names.
            query = positive
        if _PROPERTY_REQUEST.search(query) or _DRUG_LIKENESS_REQUEST.search(query):
            return not descriptor_topic_without_action(query)
        if _activity_agent_request(query) and not _explicit_admet_request(query):
            # Activity/pIC50 requests are owned by the full-Web activity
            # workflow.  Keep this profile scoped to property/ADMET work so
            # it cannot reject an otherwise valid activity tool request.
            return False
        # Unsupported capabilities only make this profile authoritative when
        # they are mixed with a reviewed scientific obligation.  A generation-
        # only, docking-only, or target-search-only request belongs to its own
        # Agent profile; rejecting it here would prevent the dedicated tool
        # path from ever seeing the request.
        return bool(
            _PROFILE_ACTION.search(query)
            and (
                requested_descriptor_metrics(query)
                or _unreviewed_metrics_for_admission(query)
                or _explicit_admet_request(query)
            )
        )

    @staticmethod
    def _plan(
        *,
        status: Literal["ready", "clarification", "rejected"],
        original_query: str,
        smiles: str | None = None,
        canonical_smiles: str | None = None,
        metrics: tuple[Metric, ...] = (),
        required_tools: tuple[str, ...] = (),
        missing_fields: tuple[str, ...] = (),
        missing_capabilities: tuple[str, ...] = (),
        message: str = "",
        steps: tuple[WorkflowStep, ...] = (),
        workflow_version: WorkflowVersion = WORKFLOW_VERSION,
        _validated_canonical: str | None = None,
    ) -> ScientificPlan:
        payload = {
            "status": status,
            "original_query": original_query,
            "smiles": smiles,
            "canonical_smiles": canonical_smiles,
            "metrics": metrics,
            "required_tools": required_tools,
            "missing_fields": missing_fields,
            "missing_capabilities": missing_capabilities,
            "message": message,
            "steps": steps,
            "workflow_version": workflow_version,
        }
        if _validated_canonical is None:
            return ScientificPlan(**payload)
        token = _COMPILED_CANONICAL.set(_validated_canonical)
        try:
            return ScientificPlan.model_validate(payload)
        finally:
            _COMPILED_CANONICAL.reset(token)

    def compile(
        self,
        original_query: str,
        *,
        model_fields: Mapping[str, object] | None = None,
    ) -> ScientificPlan:
        if model_fields is not None:
            raise ScientificObligationError(
                "Scientific obligations are authoritative and must be compiled "
                "from the user query, not supplied by model_fields."
            )
        if not isinstance(original_query, str):
            raise ScientificObligationError("The scientific query must be a string.")

        if len(original_query) > self.MAX_QUERY_CHARS:
            return self._plan(
                status="rejected",
                # ScientificPlan itself refuses oversized strings.  Keep the
                # compiler's safe terminal result while retaining only the
                # bounded prefix in its public DTO.
                original_query=original_query[: self.MAX_QUERY_CHARS],
                missing_capabilities=("query_too_long",),
            )

        admet_requested = _explicit_admet_request(original_query)
        if solubility_prediction_requested(original_query) and re.search(
                r'\bpH\b|温度|\btemperature\b|\d\s*(?:℃|°C)|实验(?:测定)?值', original_query, re.I):
            return self._plan(status='rejected', original_query=original_query,
                              missing_capabilities=('condition_specific_solubility',),
                              message='当前水溶解度模型不能提供指定 pH、温度下的溶解度或实验测定值。'
                                      '可请求不限定这些条件的模型预测；本次未执行计算。')
        positive = positive_intent_text(original_query)
        if (admet_requested and re.search(
                r'(?:查询|查找|检索|搜索|\b(?:search|find|lookup)\b)'
                r'[^。；;\n]{0,100}(?:靶点|\bUniProt\b|\btarget\b)', positive, re.I)):
            return self._plan(
                status='rejected', original_query=original_query,
                missing_capabilities=('target_lookup_and_admet',),
                message='当前不能完整执行此靶点检索和 ADMET 组合；请将各项任务分别提交。本次未执行科学工具。')
        unsupported = tuple(
            capability
            for capability in _unsupported_capabilities(positive)
            if capability != "admet" or not admet_requested
        )
        unreviewed_metrics = _unreviewed_metric_capabilities(original_query)
        if "metric:ic50" in unreviewed_metrics:
            # IC50 is an unsupported endpoint, not a candidate SMILES. Reject
            # the whole obligation before the molecular parser can mistake the
            # uppercase endpoint token for an invalid structure.
            return self._plan(
                status="rejected",
                original_query=original_query,
                missing_capabilities=unsupported + unreviewed_metrics,
            )
        metrics = requested_descriptor_metrics(original_query)
        required_tools = _requested_tools(
            original_query,
            metrics,
            admet_requested=admet_requested,
        )
        if not metrics and "drug_likeness_assessment" in required_tools:
            # A ready plan always carries a non-empty reviewed metric set;
            # drug-likeness assessment uses the standard property basis even
            # when the user did not spell out a separate property request.
            metrics = _STANDARD_METRICS
        parser = BaseMolecularTool("scientific_obligation_compiler", "")
        input_query = expand_labeled_comparison(original_query)
        for match in _PREDICT_SUBJECT_ENDPOINT.finditer(input_query):
            subjects = match[1]
            if re.search(r'和|与|及|、|\band\b', subjects, re.I):
                from src.agent.planning.comparison_request import _whole_subject_list
                subjects = re.sub(r'(?:分子\s*)?SMILES\s*[:：=]\s*', '', subjects, flags=re.I)
                if not _whole_subject_list(subjects):
                    return self._plan(status='clarification', original_query=original_query,
                                      missing_fields=('smiles',), message='请为每个待预测分子提供有效 SMILES。')
        input_query = endpoint_prediction_text(input_query)
        try:
            parsed_values = parse_molecular_inputs(input_query, parser, prose_pattern=_ADMET_ENDPOINT_PREDICTION)
        except MolecularInputMissing:
            missing_input_hint = _NAMED_MOLECULE_HINT.search(original_query)
            if (
                (required_tools or missing_input_hint)
                and not (unsupported or unreviewed_metrics)
            ):
                return self._plan(
                    status="clarification",
                    original_query=original_query,
                    missing_fields=("smiles",),
                )
            if unsupported or unreviewed_metrics:
                return self._plan(
                    status="rejected",
                    original_query=original_query,
                    missing_capabilities=unsupported + unreviewed_metrics,
                )
            return self._plan(
                status="rejected",
                original_query=original_query,
                missing_capabilities=("molecular_properties",),
            )
        except MolecularInputUnavailable:
            return self._plan(
                status="rejected",
                original_query=original_query,
                missing_capabilities=("rdkit_unavailable",),
                message="分子结构验证能力暂不可用。",
            )
        except MolecularInputInvalid as exc:
            message = (f'识别到的第 {exc.position} 个 SMILES 无法验证；请检查后重新提交，本次未进行计算。'
                       if exc.count > 1 else '无法验证分子结构；请提供有效的 SMILES。')
            return self._plan(status='rejected', original_query=original_query,
                              missing_capabilities=('invalid_smiles',), message=message)
        except ValueError:
            return self._plan(
                status="rejected",
                original_query=original_query,
                missing_capabilities=("invalid_smiles",),
                message="无法验证分子结构；请提供有效的 SMILES。",
            )

        if unsupported or unreviewed_metrics:
            return self._plan(
                status="rejected",
                original_query=original_query,
                missing_capabilities=unsupported + unreviewed_metrics,
            )

        from src.agent.contracts.displayed_row import ordinal_number
        for count in _MOLECULE_COUNT.finditer(positive):
            expected = ordinal_number(count[1].replace('两', '二'))
            if expected != len(parsed_values):
                return self._plan(status='clarification', original_query=original_query,
                                  missing_fields=('smiles',),
                                  message=f'请求写的是{count[0]}，实际读到 {len(parsed_values)} 个结构。请核对清单和数量。')
        subject = re.match(r'^\s*(?:请\s*)?(?:比较|对比)\s*(.+?)的', input_query)
        if subject and re.search(r'和|与|、|\band\b', subject.group(1), re.I):
            from src.agent.planning.comparison_request import _whole_subject_list
            labeled = re.fullmatch(r'(?:SMILES\s*[:：=]\s*[^\s，。；]+\s*(?:和|与|and)\s*)+'
                                   r'SMILES\s*[:：=]\s*[^\s，。；]+\s*', subject.group(1), re.I)
            if not labeled and not _whole_subject_list(subject.group(1)):
                return self._plan(status='clarification', original_query=original_query,
                                  missing_fields=('smiles',),
                                  message='请为比较中的每个分子提供有效 SMILES，然后重新提交；本次未进行计算。')
        if parsed_values:
            from src.agent.contracts.displayed_row import has_prediction_row, prediction_list_indices, prediction_operation_text
            if has_prediction_row(original_query) and (
                    'admet_predictor' in required_tools or prediction_operation_text(original_query) != original_query):
                try:
                    indexes = prediction_list_indices(original_query, [value.smiles for value in parsed_values])
                    if len(required_tools) != 1:
                        raise ValueError('prediction_row_clarification_required')
                except ValueError:
                    return self._plan(status='rejected', original_query=original_query,
                                      message='请明确要预测的分子序号，或直接提交所选分子的 SMILES。')
                parsed_values = tuple(parsed_values[i] for i in indexes)
        batch = len(parsed_values) > 1
        if batch and (len(parsed_values) > 16 or required_tools not in (('property_calculator',), ('drug_likeness_assessment',), ('property_calculator', 'drug_likeness_assessment'), ('admet_predictor',), ('property_calculator', 'admet_predictor'))):
            return self._plan(status="rejected", original_query=original_query,
                              message='批量请求目前仅支持最多 16 个分子的性质计算和 ADMET 预测，请拆分其他计算。')
        smiles = '\n'.join(value.smiles for value in parsed_values)
        canonical_smiles = '\n'.join(value.canonical_smiles for value in parsed_values)
        if not required_tools:
            return self._plan(
                status="rejected",
                original_query=original_query,
                missing_capabilities=("molecular_properties",),
            )

        return self._ready_plan(original_query, smiles, canonical_smiles, metrics, required_tools, batch)

    def compile_bound_descriptors(self, query, tool, rows, *, metrics=()):
        """Build the reviewed step from already bound structures and retain the user's question."""
        if tool not in ('property_calculator', 'drug_likeness_assessment') or not 1 <= len(rows) <= 16:
            raise ScientificObligationError('Unsupported descriptor tool or batch size.')
        canonical = '\n'.join(ScientificPlan._canonicalize_direct_smiles(row) for row in rows)
        metrics = tuple(metrics) or requested_descriptor_metrics(query) or _STANDARD_METRICS
        return self._ready_plan(query, '\n'.join(rows), canonical, metrics, (tool,), len(rows) > 1)

    def _ready_plan(self, original_query, smiles, canonical_smiles, metrics, required_tools, batch):
        steps: list[WorkflowStep] = []
        if "property_calculator" in required_tools:
            steps.append(
                WorkflowStep(
                    "properties",
                    "property_calculator",
                    input_data=smiles,
                    output_key="properties",
                    capability="molecular_properties",
                )
            )
        if "drug_likeness_assessment" in required_tools:
            steps.append(
                WorkflowStep(
                    "drug_likeness",
                    "drug_likeness_assessment",
                    input_data=smiles,
                    output_key="drug_likeness",
                    capability="drug_likeness",
                )
            )
        if "admet_predictor" in required_tools:
            steps.append(
                WorkflowStep(
                    "admet",
                    "admet_predictor",
                    input_data=smiles,
                    output_key="admet",
                    capability="molecule.admet",
                )
            )
        workflow_version = (
            (BATCH_PROPERTY_ADMET_WORKFLOW_VERSION if 'property_calculator' in required_tools and 'admet_predictor' in required_tools else BATCH_ADMET_WORKFLOW_VERSION if 'admet_predictor' in required_tools else BATCH_PROPERTY_WORKFLOW_VERSION) if batch else ADMET_WORKFLOW_VERSION
            if "admet_predictor" in required_tools
            else WORKFLOW_VERSION
        )
        return self._plan(
            status="ready",
            original_query=original_query,
            smiles=smiles,
            canonical_smiles=canonical_smiles,
            metrics=metrics,
            required_tools=required_tools,
            steps=tuple(steps),
            workflow_version=workflow_version,
            _validated_canonical=canonical_smiles,
        )


__all__ = [
    "ScientificObligationCompiler",
    "ScientificObligationError",
    "ScientificPlan",
    "MAX_QUERY_CHARS",
    "MAX_QUERY_LENGTH",
]
