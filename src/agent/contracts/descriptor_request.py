"""Separate a descriptor topic from an explicit calculation or rules assessment."""
import re

PROPERTY_REQUEST = re.compile(
    r"分子(?:的)?(?:理化)?(?:性质|属性)|理化性质|描述符|molecular\s+(?:properties?|descriptors?)|"
    r"\b(?:properties?|descriptors?|property_calculator)\b", re.I)
DRUG_LIKENESS_REQUEST = re.compile(
    r"类药性|成药性|药物相似性|drug[-\s]?likeness|druglike|lipinski|rule\s+of\s+five|五规则", re.I)
PREDICT_ACTION = r"预测(?!\s*(?:值|数值|结果|分数|概率\s*分(?:组|箱)))"
PROFILE_ACTION = re.compile(
    rf"计算|算一下|分析|评估|{PREDICT_ACTION}|返回|(?<!写进|写入|放进|纳入|用于)报告|给出|展示|显示|比较|对比|"
    r"\b(?:calculate|compute|evaluate|predict|analy[sz]e|report|return|show|compare)\b", re.I)


def descriptor_topic_without_action(query):
    return bool((PROPERTY_REQUEST.search(query) or DRUG_LIKENESS_REQUEST.search(query))
                and not PROFILE_ACTION.search(query) and not re.search(r'判断|检查|核对|列出|\b(?:check|assess|list)\b', query, re.I))
