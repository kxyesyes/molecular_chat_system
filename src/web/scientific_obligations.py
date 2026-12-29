"""Server-owned, typed compilation of small scientific web obligations.

This module only validates and describes work.  It never selects values from
model output and never executes a workflow tool.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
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
    ADMET_PATTERN as _ADMET_PATTERN, ADMET_ENDPOINT_PREDICTION as _ADMET_ENDPOINT_PREDICTION,
    BBB_REQUEST as _BBB_REQUEST, CYP3A4_INHIBITION as _CYP3A4_INHIBITION, CYP3A4_SUBSTRATE as _CYP3A4_SUBSTRATE,
    PREDICT_SUBJECT_ENDPOINT as _PREDICT_SUBJECT_ENDPOINT, SOLUBILITY_ENDPOINT as _SOLUBILITY_ENDPOINT,
    mentions_admet_field,
    DRUG_LIKENESS_REQUEST as _DRUG_LIKENESS_REQUEST, PREDICT_ACTION as _PREDICT_ACTION,
    PROPERTY_REQUEST as _PROPERTY_REQUEST, PROPERTY_TOPIC,
    Metric, METRIC_PATTERNS as _METRIC_PATTERNS, SELECTED_SUBJECT, explicit_descriptor_metrics,
    UNREVIEWED_METRICS as _UNREVIEWED_METRICS,
)
from src.agent.planning.request_parsing import positive_intent_text, without_past_result_actions
from src.agent.tools.base_tool import BaseMolecularTool
from src.agent.tools.molecular_input import (
    MolecularInputMissing,
    MolecularInputUnavailable,
)
from src.system.molecular_input_parser import (
    MolecularInputInvalid, expand_labeled_comparison, molecular_question_text, parse_molecular_inputs,
    leading_question_list, measurement_input_text, ParsedMolecularInput,
)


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
        "值",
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
_COLLOQUIAL_BBB = re.compile(
    r'(?:'
    r'(?:穿过|穿越|跨越|透过|通过)\s*(?:血脑屏障|BBB\b)|(?:能否|能|可以|会不会)\s*(?:进脑|入脑)|'
    r'\b(?:cross|penetrate)\s+(?:the\s+)?(?:blood[ -]brain barrier|BBB)\b)', re.I)
_MOLECULE_COUNT = re.compile(r'这\s*([两一二三四五六七八九十\d]+)\s*个分子')


def matches_molecule_count(query, size):
    from src.agent.contracts.displayed_row import ordinal_number
    return all(ordinal_number(match[1].replace('两', '二')) == size for match in _MOLECULE_COUNT.finditer(query))


_ADMET_COLUMNS = re.compile(
    r'(?:重点(?:给出|关注|查看)|给出|显示|列出|查看)\s*(?:各自的)?\s*'
    r'([A-Za-z][A-Za-z0-9_-]{0,63}(?:\s*(?:、|，|,|和|与|及|and)\s*'
    r'[A-Za-z][A-Za-z0-9_-]{0,63})*)\s*'
    r'(?:端点|(?:的)?(?:预测结果|预测值|数值|结果))|'
    r'的\s*([A-Za-z][A-Za-z0-9_-]{0,63}(?:\s*(?:、|，|,|和|与|及|and)\s*'
    r'[A-Za-z][A-Za-z0-9_-]{0,63})*)\s*(?:的\s*)?(?:毒性|风险|端点|预测)', re.I)


def admet_column_lists(text):
    """Share column spans between structure admission and result projection."""
    for match in _ADMET_COLUMNS.finditer(text):
        start, end = match.span(1 if match[1] else 2)
        yield start, end, [name for name in re.findall(r'[A-Za-z][A-Za-z0-9_-]{0,63}', text[start:end])
                           if name.casefold() != 'and']


def _without_admet_columns(text):
    # A registered output identifier may also look like a malformed SMILES.
    # Never suppress names outside the requested column span or partial lists.
    from src.admet.backend import prediction_endpoint_ids
    known = None
    for start, end, names in admet_column_lists(text):
        if known is None:
            known = {key.casefold() for key in prediction_endpoint_ids(None)}
        if names and all(name.casefold() in known for name in names):
            text = text[:start] + ' ' * (end - start) + text[end:]
    return text


def endpoint_prediction_text(query: str) -> str:
    """Keep endpoint separators out of the molecular input parser's batch fields."""
    def normalize(match):
        endpoints = re.sub(r'[，,]', '和', match[2])
        return f'预测 {match[1]} 的 {endpoints}预测值'
    return _PREDICT_SUBJECT_ENDPOINT.sub(normalize, query)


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


def without_descriptor_metrics(clause: str, *, replacement: str = " ") -> str:
    """Preserve unknown tokens for review, including any adjacent to known fields."""
    for _, patterns in _METRIC_PATTERNS:
        for pattern in patterns:
            clause = pattern.sub(replacement, clause)
    return clause


def has_unbound_metric_token(clause, *, allow_descriptors):
    # Unclassified prose can be reviewed by Pi. Preserve unknown field names
    # and numeric conditions for the compiler instead of dropping a measurement.
    tokens = without_descriptor_metrics(clause) if allow_descriptors else clause
    return (_unreviewed_metric_capabilities(clause) not in ((), ('metric:unreviewed',))
            or bool(re.search(r'[a-z][A-Z]|[A-Z]{2,}|[A-Za-z]\d|[<>=≤≥]', tokens)))


def table_input_text(query):
    """A leading list separated from prose by a colon must contain only complete molecular fields."""
    from src.system.molecular_input_parser import _MARKER
    head, separator, tail = query.partition(': ')
    if not separator or _MARKER.search(query) or not tail.strip():
        return query
    members = re.split(r'\s*(?:[,，、]|\band\b)\s*', head.strip(), flags=re.I)
    if not 2 <= len(members) <= 16:
        return query
    parser = BaseMolecularTool('table_inputs', '')
    if not all(re.fullmatch(r'\S+', member) and parser.validate_smiles(member) for member in members):
        return query
    # Keep internal bonds, atom maps and malformed suffixes intact for the ordinary field parser.
    return '\n'.join([*members, tail])


def is_descriptor_label(text: str) -> bool:
    return any(pattern.fullmatch(text) for _, patterns in _METRIC_PATTERNS for pattern in patterns)


def requested_descriptor_metrics(query: str) -> tuple[Metric, ...]:
    requested = explicit_descriptor_metrics(query)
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


_LIST_CONNECTOR = r'并且?|以及|再|也|和|及|与'


def _unreviewed_metric_capabilities(query: str, *, property_names=_PROPERTY_REQUEST) -> tuple[str, ...]:
    from src.agent.contracts.comparison_presentation import without_comparison_presentation
    query = without_comparison_presentation(positive_intent_text(query))
    # A separate, reviewed assessment action is not another descriptor name.
    # Keep surrounding words so unknown metrics remain subject to validation.
    query = re.sub(r'(?:' + _LIST_CONNECTOR + r')?\s*(?:评估|评价|分析|检查|核对|判断是否符合)\s*'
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
    # An ADMET column is not a missing molecular descriptor. Leave the rest
    # of the request intact so unsupported measurements are still reported.
    if mentions_admet_field(query):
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
    if _metric_list_has_unknown_token(query, property_names=property_names):
        capabilities.append("metric:unreviewed")
    return tuple(dict.fromkeys(capabilities))


def _metric_list_is_explicit(query: str) -> bool:
    # A conjunction before a separate opt-out must not turn a forbidden
    # endpoint into an explicit metric list. Keep the full text for both
    # Pi reviews, unsupported-field checks and permission enforcement.
    from src.agent.scientific_session.web_requirements import profile_exclusions
    if profile_exclusions(query):
        query = positive_intent_text(query)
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


def _metric_list_has_unknown_token(query: str, *, property_names=_PROPERTY_REQUEST) -> bool:
    """Reject explicit metric lists instead of treating unknown terms as prose."""
    from src.agent.contracts.displayed_row import _PREDICTION_ROW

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
    from src.agent.planning.comparison_request import _whole_structure, _whole_subject_list
    # A conjunction joining complete inputs cannot introduce a metric list.
    members, tail = leading_question_list(query, BaseMolecularTool('metric_inputs', ''))
    if members and all(_whole_structure(member) for member in members):
        query = tail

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
    for property_request in property_names.finditer(query):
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
        if _unknown_metric_in_clause(clause, property_context=True):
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
        if property_names.search(query, introducer.end()):
            continue
        clause = query[introducer.end():]
        # In "计算乙醇 CCO 的分子量", the text before 的 is the
        # molecular subject. Keep scanning the metrics after it, including
        # unknown metrics, instead of classifying the name as a metric.
        subject = re.match(r"\s*([\u4e00-\u9fff]{2,32})(?:\s+[^\s，,；;]+|（SMILES\s*[:：=][^）]+）)?\s*的\s*", clause, re.I)
        if subject is not None and ('分子' not in subject[1]
                                    or _PREDICTION_ROW.fullmatch(subject[1].removeprefix('刚才'))):
            clause = clause[subject.end():]
        # The bare subject in "计算分子的分子量" is not a metric. Consume
        # only this complete leading qualifier, so metrics after 的 (including
        # unknown ones) are still scanned rather than hidden by that boundary.
        clause = re.sub(rf"^\s*(?:(?:这[两一二三四五六七八九十\d]+个|这个|该)?分子|它|{SELECTED_SUBJECT.pattern})\s*的\s*",
                        "", clause, count=1)
        end = _METRIC_LIST_END.search(clause)
        if end:
            clause = clause[:end.start()]
        clause = re.split(
            r"\b(?:and|or)\s+(?:explain|show|tell|describe)\b|"
            r"(?:并且?|以及)?\s*(?:简要|简短)?\s*(?:解释|说明|展示|显示)",
            clause, maxsplit=1, flags=re.I,
        )[0]
        if _unknown_metric_in_clause(clause):
            return True
    return False


def _unknown_metric_in_clause(clause: str, *, property_context=False) -> bool:
    """Check the list vocabulary only. Pi still sees the complete question."""
    # Only sentence-final particles are punctuation here. Never discard a
    # preceding unknown field or infer an operation from the question ending.
    clause = re.sub(r"[呢吗吧](?=\s*[。.!?！？]?\s*\Z)", "", clause)
    clause = _DRUG_LIKENESS_REQUEST.sub(" ", without_descriptor_metrics(clause))
    if property_context:
        clause = _METRIC_LIST_INTRODUCER.sub(" ", clause)
    for match in _METRIC_TOKEN.finditer(clause):
        token = match.group()
        normalized = token.casefold()
        if normalized in _METRIC_LIST_FILLER or property_context and normalized in {
            "analyze", "analyse", "please", "display", "list", "output", "for",
            "from", "on", "by", "using", "based", "根据", "针对", "用于",
        }:
            continue
        if any(pattern.search(token) for _, pattern in _UNREVIEWED_METRICS):
            continue
        # Short uppercase tokens may be adjacent molecular inputs.
        if token.isupper() and len(token) <= 8:
            continue
        return True
    return False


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
    if _DRUG_LIKENESS_REQUEST.search(positive_intent_text(query)):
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


@dataclass(frozen=True)
class ProfileInputs:
    """Validated operands before any tool-to-row assignment. Never executable."""
    original_query: str
    molecules: tuple[ParsedMolecularInput, ...]
    metrics: tuple[Metric, ...]
    required_tools: tuple[str, ...]
    pending_capabilities: tuple[str, ...] = ()

    @property
    def shared_batch_supported(self):
        """Whether the flat executor can apply this combination to a single batch."""
        return self.required_tools in (
            ('property_calculator',), ('drug_likeness_assessment',),
            ('property_calculator', 'drug_likeness_assessment'),
            ('admet_predictor',), ('property_calculator', 'admet_predictor'),
        )


class ScientificObligationCompiler:
    """Compile a bounded user query into a non-executable scientific plan."""

    MAX_QUERY_CHARS = MAX_QUERY_CHARS
    MAX_QUERY_LENGTH = MAX_QUERY_CHARS

    @staticmethod
    def conflicting_subject(query: str) -> bool:
        """Reject explicit assignments and incompatible counts, never infer names from prose."""
        from src.agent.contracts.displayed_row import ordinal_number
        from src.agent.contracts.generation_request import GenerationRequestError, molecular_batch_operand
        from src.agent.planning.request_parsing import request_clauses

        clauses = request_clauses(query)
        try:
            batch = molecular_batch_operand(clauses)
        except GenerationRequestError:
            return True
        if batch and batch[1] != 1:
            return True
        if any(ordinal_number(m[1].replace('两', '二')) != 1 for m in _MOLECULE_COUNT.finditer(query)):
            return True
        # Explicit field assignments can accompany a separate calculation.
        # A subject embedded in a question is for Pi to identify.
        return any(re.search(r'(?:分子|结构|对象)\s*[=:：]', clause)
                   or (re.match(r'\s*(?:分子|结构|对象)(?:是|为|叫)', clause)
                       and not ScientificObligationCompiler.profile_tools(clause))
                   for clause in clauses)

    @staticmethod
    def profile_tools(query: str) -> tuple[str, ...]:
        """The profile vocabulary is shared by an offer and its later admission check."""
        return _requested_tools(query, requested_descriptor_metrics(query),
                                admet_requested=mentions_admet_field(positive_intent_text(query)))

    def missing_profile(self, query: str) -> tuple[ScientificPlan, str]:
        """Reproduce the same missing-input proposal at review and restore time."""
        plan = self.compile_profile_offer(query)
        if plan.missing_capabilities == ('metric:unreviewed',):
            candidate = self.profile_fragment_offer(plan, ())
            if candidate:
                return candidate
        return plan, ''

    def clarification_tools(self, query: str, *, reviewed=False) -> tuple[str, ...]:
        """Freeze the same reviewed obligations before the subject is supplied."""
        plan = self.missing_profile(query)[0] if reviewed else self.compile(query)
        if (plan.status != 'clarification' or plan.message or plan.missing_fields != ('smiles',)
                or reviewed and self.conflicting_subject(query)):
            raise ScientificObligationError('Molecular clarification is not applicable.')
        return self.profile_tools(query)

    @staticmethod
    def is_profile_candidate(query: str, *, within_consultation=False) -> bool:
        """Identify a possible profile. Pi reviews the operation before dispatch."""
        if not isinstance(query, str):
            return False
        # An attributive reference to a past result is not a new operation.
        # Keep the endpoint/object and all independent current imperatives;
        # callers still retain and execute against the original request.
        from src.agent.scientific_session.web_requirements import profile_exclusions
        query = without_past_result_actions(query)
        if profile_exclusions(query, include_tool_bans=False):
            # Keep tool restrictions visible to the full planner. The local
            # compiler may still reject unsupported affirmative fields below.
            query = positive_intent_text(query)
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
        positive = positive_intent_text(query)
        # A descriptor-only plan cannot meet cross-domain obligations.
        # The report selector owns these inputs regardless of the report title.
        from src.agent.contracts.descriptor_request import PROFILE_TOOLS
        from src.agent.contracts.web_requirements import WEB_TOOLS
        from src.agent.planning.evaluation_request import evaluation_offer, evaluation_topics
        topics = evaluation_topics(positive)
        if (topics.intersection({'reverse_target_predictor', 'activity_predictor'})
                and topics.intersection(PROFILE_TOOLS)
                and not (set(_unreviewed_metric_capabilities(positive)) - {'metric:activity', 'metric:pic50'})
                and evaluation_offer(query, WEB_TOOLS)):
            return False
        from src.agent.utils.validators import InputValidator
        admet = mentions_admet_field(positive)
        if (looks_like_design(query)
                and not admet
                and not _unreviewed_metric_capabilities(query)):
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
            # Exclusions and restarts belong to the full Web planner's shared
            # positive/forbidden contract. This small profile must not count a
            # prohibited endpoint as a requested capability or bypass that gate.
            unsupported = _unreviewed_metric_capabilities(positive) + tuple(
                capability for capability in _unsupported_capabilities(positive)
                if capability != 'admet' or not admet)
            if not unsupported or not InputValidator().extract_potential_smiles_candidates(positive):
                return False
            # Keep this profile's rejection gate for unsupported *positive*
            # obligations; the broader planner cannot silently drop LogD, etc.
            # Candidate selection uses positive intent, never prohibited names.
            query = positive
        from src.agent.scientific_session.web_requirements import single_descriptor_topic
        if _PROPERTY_REQUEST.search(query) or _DRUG_LIKENESS_REQUEST.search(query):
            from src.agent.scientific_session.decision_inputs import has_explicit_molecule
            # An interpretation may depend on a generic property table.
            # A rule-only clause cannot supply that table. Pi reviews its
            # role alongside the other topics in the single-tool selector.
            if within_consultation and _PROPERTY_REQUEST.search(query):
                return True
            if has_explicit_molecule(query):
                return not single_descriptor_topic(query)
            # No molecular input. Pi reviews the whole question before a
            # clarification can be issued, regardless of the action wording.
            return bool(_unreviewed_metric_capabilities(query) or _unsupported_capabilities(positive))
        if _activity_agent_request(query) and not admet:
            # Activity/pIC50 requests are owned by the full-Web activity
            # workflow.  Keep this profile scoped to property/ADMET work so
            # it cannot reject an otherwise valid activity tool request.
            return False
        # An English pronoun can parse as a literal iodine atom. Only the
        # selector can validate Pi's reading against the original input.
        from src.agent.scientific_session.web_requirements import speaker_input_rows
        if speaker_input_rows(query):
            return False
        # A literal input, even a malformed one, must reach the same field
        # checks regardless of how the user describes the desired outcome.
        if requested_descriptor_metrics(query):
            from .compound_descriptor_goal import _extra_fields
            if not admet and _extra_fields(query):
                from src.agent.planning.request_parsing import request_clauses
                # A measurement in its own clause can still be reviewed when
                # the preceding report mentions conditions such as pH.
                return any(requested_descriptor_metrics(c) and not _extra_fields(c)
                           and InputValidator().extract_potential_smiles_candidates(c)
                           for c in request_clauses(query))
            return not single_descriptor_topic(query)
        unknown = _unreviewed_metric_capabilities(query)
        if not admet and unknown == ('metric:solubility',) and _SOLUBILITY_ENDPOINT.search(query):
            # Pi may propose an aqueous endpoint, never a raw RDKit column.
            return False
        if admet:
            # Domain labels such as BBB are not input molecules. Unbound
            # questions go to Pi unless a required field is unsupported.
            return bool(unknown or InputValidator().extract_potential_smiles_candidates(query))
        if unknown == ('metric:unreviewed',):
            # Unassigned prose alone is not a molecular field. A validated
            # request for an unnamed measurement can go to Pi's selector.
            from src.agent.scientific_session.web_requirements import implicit_measurement_rows
            return bool(InputValidator().extract_potential_smiles_candidates(query)) and not implicit_measurement_rows(query)
        return bool(unknown)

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
        return self._compile(original_query, offer=False)

    def profile_fragment_offer(self, rejected, rows, *, card_smiles=None):
        """Isolate one unresolved modifier for review. Keep lists and unsupported fields rejected."""
        from src.agent.contracts.property_ranking_request import supported_columns
        from src.agent.planning.request_parsing import request_clauses

        query = rejected.original_query
        if (rejected.missing_capabilities != ('metric:unreviewed',)
                or explicit_descriptor_metrics(query) or len(request_clauses(query)) != 1
                or not supported_columns(query, structures=rows)):
            return None
        nouns = list(PROPERTY_TOPIC.finditer(query))
        if len(nouns) != 1:
            return None
        end = nouns[0].end()
        fragment = query[end:].strip().rstrip('。！？.?!').strip()
        if (not fragment.isalpha() or _METRIC_LIST_INTRODUCER.search(fragment)
                or re.search(_LIST_CONNECTOR, fragment)):
            return None
        proposed = self.compile_profile_offer(query[:end], card_smiles=card_smiles)
        if not rows:
            # The modifier cannot supply an input or change the tool or columns.
            if (proposed.status != 'clarification' or proposed.message or proposed.missing_fields != ('smiles',)
                    or any(self.profile_tools(text) != ('property_calculator',)
                           or requested_descriptor_metrics(text) != _STANDARD_METRICS for text in (query[:end], query))):
                return None
        elif (proposed.status != 'ready' or proposed.required_tools != ('property_calculator',)
                or proposed.metrics != _STANDARD_METRICS or proposed.smiles.splitlines() != list(rows)):
            return None
        return proposed.model_copy(update={'original_query': query}), fragment

    def compile_profile_offer(self, query: str, *, card_smiles=None) -> ScientificPlan:
        """Bind possible operations for Pi review. This alone never authorizes dispatch."""
        return self._compile(query, offer=True, card_smiles=card_smiles)

    def profile_inputs(self, original_query: str, *, offer=True, card_smiles=None) -> ProfileInputs | ScientificPlan:
        """Read the complete structures and fields before imposing a shared input list."""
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

        # Endpoint coverage describes a possible plan, never permission to run it.
        # Both discovery and admission validate the same fields and structures.
        positive = positive_intent_text(original_query)
        admet_requested = mentions_admet_field(positive)
        if admet_requested:
            if rejection := self.unsupported_admet_settings(original_query):
                return rejection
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
        # A reviewed offer has the same vocabulary for typed structures and cards.
        # Its standard columns are defaults until Pi establishes the requested scope.
        from src.agent.scientific_session.web_requirements import profile_topics
        property_offer = offer and profile_topics(original_query) == ('property_calculator',)
        unreviewed_metrics = _unreviewed_metric_capabilities(
            original_query, property_names=PROPERTY_TOPIC if property_offer else _PROPERTY_REQUEST)
        if "metric:ic50" in unreviewed_metrics:
            # IC50 is an unsupported endpoint, not a candidate SMILES. Reject
            # the whole obligation before the molecular parser can mistake the
            # uppercase endpoint token for an invalid structure.
            return self._plan(
                status="rejected",
                original_query=original_query,
                missing_capabilities=unsupported + unreviewed_metrics,
                message=('当前组合分析无法直接给出 IC50，本次未执行计算。'
                         + ('如需单独评估 ADMET，请提供有效 SMILES 并单独提交该请求。'
                            if admet_requested else '请将其他性质分析单独提交。')),
            )
        metrics = requested_descriptor_metrics(original_query)
        if property_offer and not metrics and not _metric_list_is_explicit(original_query):
            metrics = _STANDARD_METRICS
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
        if required_tools in (('admet_predictor',), ('property_calculator',)) and input_query.rstrip().endswith('.'):
            input_query = measurement_input_text(input_query, parser)
        elif required_tools:
            input_query = molecular_question_text(input_query)
        for match in _PREDICT_SUBJECT_ENDPOINT.finditer(input_query):
            subjects = match[1]
            if re.search(r'和|与|及|、|\band\b', subjects, re.I):
                from src.agent.planning.comparison_request import _whole_subject_list
                subjects = re.sub(r'(?:分子\s*)?SMILES\s*[:：=]\s*', '', subjects, flags=re.I)
                if not _whole_subject_list(subjects):
                    return self._plan(status='clarification', original_query=original_query,
                                      missing_fields=('smiles',), message='请为每个待预测分子提供有效 SMILES。')
        if admet_requested and '_' in input_query:
            input_query = _without_admet_columns(input_query)
        input_query = endpoint_prediction_text(input_query)
        from src.agent.utils.validators import question_subjects
        try:
            parsed_values = parse_molecular_inputs(
                input_query, parser, prose_pattern=_ADMET_ENDPOINT_PREDICTION, question=True)
            parsed_values = question_subjects(input_query, parsed_values)
        except MolecularInputMissing:
            if required_tools and not (unsupported or unreviewed_metrics):
                # The reference resolver has already matched the ordinal to the
                # original display. It is not an index into a new one-row list.
                if offer and card_smiles and required_tools and not _MOLECULE_COUNT.search(positive):
                    canonical = ScientificPlan._canonicalize_direct_smiles(card_smiles)
                    return self._ready_plan(original_query, card_smiles, canonical, metrics, required_tools, False)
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
            message = (f'第 {exc.position} 个 SMILES 无效。请检查后重新提交，本次未进行计算。'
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

        # Mentions of other capabilities are unresolved until the user's goal
        # is reviewed. Retain the complete rows, but never issue a flat plan
        # for a pending capability. Unavailable metrics remain binding.
        if unreviewed_metrics:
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
        return ProfileInputs(original_query, tuple(parsed_values), metrics, required_tools, unsupported)

    def _compile(self, original_query: str, *, offer: bool, card_smiles=None) -> ScientificPlan:
        inputs = self.profile_inputs(original_query, offer=offer, card_smiles=card_smiles)
        if isinstance(inputs, ScientificPlan):
            return inputs
        if inputs.pending_capabilities:
            return self._plan(status='rejected', original_query=original_query,
                              missing_capabilities=inputs.pending_capabilities)
        parsed_values, metrics, required_tools = inputs.molecules, inputs.metrics, inputs.required_tools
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
        if batch and (len(parsed_values) > 16 or not inputs.shared_batch_supported):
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

    def unsupported_admet_settings(self, original_query, endpoints=()):
        """Check the actual measurement even when Pi resolved a paraphrased label."""
        if 'Solubility_AqSolDB' not in endpoints and not _SOLUBILITY_ENDPOINT.search(positive_intent_text(original_query)):
            return None
        if re.search(
                r'(?<![a-z])pH(?![a-z])|温度|\btemperature\b|\d\s*(?:℃|°C)|实验(?:测定)?值', original_query, re.I):
            return self._plan(status='rejected', original_query=original_query,
                              missing_capabilities=('condition_specific_solubility',),
                              message='当前水溶解度模型不能提供指定 pH、温度下的溶解度或实验测定值。'
                                      '可请求不限定这些条件的模型预测；本次未执行计算。')

    def compile_batch_prediction(self, query, rows, endpoints):
        """Only a reviewed ADMET request can bind a previously published batch."""
        if not endpoints or not 2 <= len(rows) <= 16:
            raise ScientificObligationError('Invalid batch prediction scope.')
        return self.compile_bound_admet(query, rows, endpoints=endpoints)

    def compile_bound_admet(self, query, rows, *, endpoints=()):
        """Build a single prediction from a verified, ordered set of literal or displayed rows."""
        if rejection := self.unsupported_admet_settings(query, endpoints):
            return rejection
        if not 1 <= len(rows) <= 16 or not matches_molecule_count(query, len(rows)):
            raise ScientificObligationError('Molecule count does not match the displayed table.')
        canonical = [ScientificPlan._canonicalize_direct_smiles(row) for row in rows]
        if len(set(canonical)) != len(rows):
            raise ScientificObligationError('Ambiguous batch identities.')
        return self._ready_plan(query, '\n'.join(rows), '\n'.join(canonical), (), ('admet_predictor',), len(rows) > 1)

    def shared_profile_operand(self, plan):
        """Rebuild a confirmed single-input plan after per-operation positions have been checked."""
        if plan.status != 'ready' or len(plan.required_tools) < 2:
            raise ScientificObligationError('Expected an independently assigned profile.')
        rows = plan.smiles.splitlines()
        if len(rows) != len(plan.required_tools) or len(set(rows)) != 1:
            raise ScientificObligationError('Expected a single shared operand.')
        canonical = ScientificPlan._canonicalize_direct_smiles(rows[0])
        return self._ready_plan(plan.original_query, rows[0], canonical, plan.metrics, plan.required_tools, False)

    def retain_profile_tool(self, plan, tool):
        """Keep the original receipt and verified input when Pi excludes a background topic."""
        if plan.status != 'ready' or tool not in plan.required_tools:
            raise ScientificObligationError('Invalid profile selection.')
        metrics = () if tool == 'admet_predictor' else plan.metrics
        return self._ready_plan(plan.original_query, plan.smiles, plan.canonical_smiles, metrics, (tool,),
                                '\n' in plan.smiles)

    def compile_bound_descriptors(self, query, tool, rows, *, metrics=()):
        """Build the reviewed step from already bound structures and retain the user's question."""
        from src.agent.contracts.descriptor_request import DESCRIPTOR_TOOLS
        tools = (tool,) if isinstance(tool, str) else tool
        if not 1 <= len(rows) <= 16 or tools != DESCRIPTOR_TOOLS and not (isinstance(tools, tuple)
                and len(tools) == 1 and tools[0] in DESCRIPTOR_TOOLS):
            raise ScientificObligationError('Unsupported descriptor tool or batch size.')
        canonical = '\n'.join(ScientificPlan._canonicalize_direct_smiles(row) for row in rows)
        metrics = tuple(metrics) or requested_descriptor_metrics(query) or _STANDARD_METRICS
        return self._ready_plan(query, '\n'.join(rows), canonical, metrics, tools, len(rows) > 1)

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
