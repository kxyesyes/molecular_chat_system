"""Separate a descriptor topic from an explicit calculation or rules assessment."""
import re
from typing import Literal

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
METRIC_PATTERNS: tuple[tuple[Metric, tuple[re.Pattern[str], ...]], ...] = (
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

DESCRIPTOR_FIELD = re.compile("|".join(pattern.pattern for _, group in METRIC_PATTERNS for pattern in group), re.I)


UNREVIEWED_METRICS: tuple[tuple[str, re.Pattern[str]], ...] = (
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


def explicit_descriptor_metrics(query: str) -> tuple[Metric, ...]:
    return tuple(
        metric
        for metric, patterns in METRIC_PATTERNS
        if any(pattern.search(query) for pattern in patterns)
    )


# A named topic can be shorthand when the user has already selected a structure.
PROPERTY_TOPIC = re.compile(
    r"理化(?:性质|属性)?|性质|属性|描述符|(?<![A-Za-z0-9_])(?:propert(?:y|ies)|descriptors?)(?![A-Za-z0-9_])", re.I)
PROPERTY_REQUEST = re.compile(
    r"分子(?:的)?(?:理化)?(?:性质|属性)|理化性质|描述符|molecular\s+(?:properties?|descriptors?)|"
    r"\b(?:properties?|descriptors?|property_calculator)\b", re.I)
DRUG_LIKENESS_REQUEST = re.compile(
    r"类药(?:性|规则)|成药性|药物相似性|drug[-\s]?likeness|druglike|lipinski|veber|rule\s+of\s+five|五规则", re.I)
PREDICT_ACTION = r"预测(?!\s*(?:值|数值|结果|分数|概率\s*分(?:组|箱)))"
PROFILE_COMPARISON = re.compile(r"比较|对比|\bcompare\b", re.I)
_ANALYSIS = (
    rf"计算|算一下|分析|评估|{PREDICT_ACTION}|返回|(?<!写进|写入|放进|纳入|用于)报告|给出|展示|显示|"
    r"\b(?:calculate|compute|evaluate|predict|analy[sz]e|report|return|show)\b")
PROFILE_ACTION = re.compile(_ANALYSIS + '|' + PROFILE_COMPARISON.pattern, re.I)
SINGLE_PROFILE_ACTION = re.compile(_ANALYSIS + r'|列出|\blist\b', re.I)


# A reference names a possible input, never an instruction to calculate.
SELECTED_SUBJECT = re.compile(r'(?:所选|选中|已确认)的?\s*(?:候选|分子)(?!量|式)')

DESCRIPTOR_TOOLS = ('property_calculator', 'drug_likeness_assessment')
PROFILE_TOOLS = (*DESCRIPTOR_TOOLS, 'admet_predictor')


# Shared field labels for the scientific compiler and reviewed profile scope.
BBB_REQUEST = re.compile(r'(?:血脑屏障|(?<![A-Za-z0-9_])BBB(?![A-Za-z0-9_]))\s*(?:通透性|渗透性|透过性|permeability|penetration)', re.I)
CYP3A4_INHIBITION = re.compile(r'(?<![A-Za-z0-9_])CYP3A4\s*(?:抑制(?:风险|端点|预测)?|inhibition)(?![A-Za-z0-9_])', re.I)
CYP3A4_SUBSTRATE = re.compile(r'(?<![A-Za-z0-9_])CYP3A4\s*(?:的\s*)?(?:底物|substrate)(?![A-Za-z0-9_])', re.I)
ENDPOINT_ALIASES = {'herg': 'hERG', 'dili': 'DILI', 'bbb': 'BBB_Martins', '水溶解度': 'Solubility_AqSolDB',
                    '溶解度': 'Solubility_AqSolDB', '水溶性': 'Solubility_AqSolDB',
                    'solubility': 'Solubility_AqSolDB', 'aqueous solubility': 'Solubility_AqSolDB',
                    '肝毒性': 'DILI', '肝损伤': 'DILI', '半衰期': 'Half_Life_Obach'}
SOLUBILITY_ENDPOINT = re.compile(
    r'(?<![A-Za-z0-9_])(?:Solubility_AqSolDB|' +
    '|'.join(re.escape(label).replace(r'\ ', r'\s+') for label, key in ENDPOINT_ALIASES.items()
             if key == 'Solubility_AqSolDB') + r')(?![A-Za-z0-9_])', re.I)
ADMET_ENDPOINT_PREDICTION = re.compile(
    r'(?<![A-Za-z0-9_])(?:hERG|DILI|BBB)'
    r'(?:\s*(?:和|与|及|、|,|，|and)\s*(?:hERG|DILI|BBB))*'
    r'\s*(?:的\s*)?预测(?:结果|值)?(?![A-Za-z0-9_])', re.I)
PREDICT_SUBJECT_ENDPOINT = re.compile(
    r'预测\s*([^，,。；;！？!?\n]{1,500}?)\s*的\s*'
    r'((?:DILI|hERG|BBB)(?:\s*(?:和|与|及|、|，|,|and)\s*(?:DILI|hERG|BBB))*)'
    r'(?=\s*(?:[，,。；;！？!?]|$))', re.I)


def solubility_prediction_requested(query: str) -> bool:
    """Recognize a requested model endpoint, independent of the ADMET acronym."""
    from src.agent.planning.request_parsing import positive_intent_text
    return any(SOLUBILITY_ENDPOINT.search(clause) and re.search(r'预测|\bpredict(?:ion|ed|ions)?\b', clause, re.I)
               for clause in re.split(r'[。；;\n]', positive_intent_text(query)))


ADMET_TOPIC = r'(?<![A-Za-z0-9_])admet?(?![A-Za-z0-9_])|吸收|分布|代谢|排泄|毒性'
# These endpoint IDs are unambiguous on their own. BBB may also be a SMILES.
ADMET_ENDPOINT_ID = re.compile(r'(?<![A-Za-z0-9_])(?:hERG|DILI)(?![A-Za-z0-9_])', re.I)
ADMET_PATTERN = re.compile('|'.join((
    ADMET_TOPIC, ADMET_ENDPOINT_ID.pattern, r'absorption|distribution|metabolism|excretion|toxicity|toxic',
    BBB_REQUEST.pattern, CYP3A4_INHIBITION.pattern, CYP3A4_SUBSTRATE.pattern,
    ADMET_ENDPOINT_PREDICTION.pattern, PREDICT_SUBJECT_ENDPOINT.pattern,
)), re.I)


def mentions_admet_field(query):
    """Field coverage only. This does not authorize a prediction."""
    return bool(ADMET_PATTERN.search(query) or solubility_prediction_requested(query))


def descriptor_tool_hint(tool, query):
    """Legacy capability hint only. Pi selects tools and Web admission authorizes them."""
    from src.agent.scientific_session.web_requirements import named_analysis_tools, readonly_operation_text
    from src.agent.tools.molecular_input import parse_molecular_smiles

    operation = readonly_operation_text(query)
    if not operation or operation != query.strip():
        return False
    requested = named_analysis_tools(operation)
    # QED is available from both tools. This compatibility hint does not
    # add a second calculation to the user's plan.
    if tool.name not in requested and not (
            tool.name == 'drug_likeness_assessment' and 'property_calculator' in requested
            and re.search(r'\bQED\b', operation, re.I | re.ASCII)):
        return False
    try:
        return bool(parse_molecular_smiles(query, tool))
    except ValueError:
        return False
