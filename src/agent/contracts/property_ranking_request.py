"""Which analyses of generated candidates can the target-design workflow deliver?"""
import re

from src.agent.contracts.target_request import analyze_target_request


# Consume complete operations. Unknown metrics, conditions, ranking criteria or
# extra tasks remain in the text and cannot be silently dropped.
_SUBJECT = r'(?:(?:每个|各个?|这些|所有)(?:候选)?(?:分子)?的?|其)?\s*'
_PROPERTY = (r'(?:(?:分子|理化)?(?:性质|属性)|分子量|分子式|可旋转键数|氢键(?:供|受)体数|'
             r'(?:molecular\s+)?(?:properties|descriptors|weight|formula)|MW|logP|TPSA|QED|HBA|HBD)')
_JOIN = r'\s*(?:以及|和|与|及|、|[,，]|\band\b)\s*'
_PREDICTION = r'(?:ADMET|活性|activity|potency)'
_TARGET = r'[A-Za-z][A-Za-z0-9_-]{0,63}'
_ANALYSIS = re.compile(
    r'(?P<generate>(?:针对|基于)\s*(?:人源\s*)?' + _TARGET
    + r'\s*(?:生成|设计)\s*(?:[1-9][0-9]?|[一二两三四五六七八九十]+)\s*个候选(?:小)?分子'
    r'|(?:generate|design)\s+[1-9][0-9]?\s+(?:candidate\s+)?(?:molecules|compounds)\s+'
    r'(?:for|targeting)\s+' + _TARGET + r')'
    r'|(?P<property>(?:计算|评估|列出|给出|算(?:一下)?|compute|calculate|assess)\s*' + _SUBJECT + _PROPERTY
    + r'(?:' + _JOIN + _PROPERTY + r')*)'
    r'|(?P<predict>(?:评估|预测|predict|assess)\s*' + _SUBJECT + _PREDICTION
    + r'(?:' + _JOIN + _PREDICTION + r')*)'
    r'|(?P<rank>(?:根据|按照?|依据)\s*(?P<basis>(?:理化|分子)?性质|'
    r'(?:这些|上述|以上|各项)(?:证据|结果|指标))\s*(?:进行)?(?:排序|排名)'
    r'|rank\s+(?:them\s+)?by\s+(?:these|the above)\s+(?:results|metrics|findings))'
    r'|(?P<output>(?:给出|列出|返回)\s*SMILES)'
    r'|(?P<qualifier>(?:(?:请\s*)?不要将(?:预测结果当作实验事实|生成结果当作已验证的抑制剂)'
    r'|(?:注明|说明)预测不是实验结果))', re.I)
_SEPARATOR = re.compile(r'[\s，,；;、。.!！]*(?:(?:请|然后|随后|最后|接着|并且|同时|并|再|先|please\b|and\b|then\b)\s*)*', re.I)


def design_analysis_tools(query: object) -> frozenset[str]:
    if not isinstance(query, str) or not re.search(r'设计|生成|\b(?:design|generate)\b', query, re.I):
        return frozenset()
    roles = set()
    basis = None
    position = _SEPARATOR.match(query).end()
    while position < len(query):
        item = _ANALYSIS.match(query, position)
        if not item:
            return frozenset()
        if item['generate']:
            if 'generate' in roles or analyze_target_request(item[0]).needs_clarification:
                return frozenset()
            roles.add('generate')
        elif item['property']:
            roles.add('property_calculator')
        elif item['predict']:
            if 'admet' in item[0].lower():
                roles.add('admet_predictor')
            if re.search(r'活性|activity|potency', item[0], re.I):
                roles.add('activity_predictor')
        elif item['rank']:
            roles.add('candidate_ranker')
            basis = item['basis']
        position = _SEPARATOR.match(query, item.end()).end()
    if not {'generate', 'property_calculator'} <= roles:
        return frozenset()
    roles.remove('generate')
    if basis and basis.endswith('性质') and roles != {'property_calculator', 'candidate_ranker'}:
        return frozenset()
    return frozenset(roles)
