"""Evidence a user may want to verify beyond the selected calculation or prediction."""

CHECKS = {
    'objective': '这次的优化目标是什么，哪个指标优先，有目标范围吗？',
    'activity': '目标靶点的实测活性和选择性',
    'solubility': '注明 pH、温度和固态形式的实测溶解度',
    'permeability': '渗透性测定',
    'stability': '代谢稳定性',
    'exposure': '体内暴露数据',
    'safety': '相应剂量下的安全性证据',
}

CHECK_INSTRUCTION = (
    'When asked what else would support the outcome, checks may list relevant evidence categories from '
    + ', '.join(CHECKS) + '. Include objective when the user asks which candidate to advance without giving '
    'a criterion. If a measurable criterion is supplied, use the appropriate table comparison. '
    'These are suggestions for verification, never measurements or requests to run tools. ')


def valid_checks(checks):
    return (isinstance(checks, list) and len(checks) <= len(CHECKS)
            and all(isinstance(key, str) and key in CHECKS for key in checks)
            and len(checks) == len(set(checks)))


def suggested_checks(checks):
    evidence = [CHECKS[key] for key in checks if key != 'objective']
    suggestion = '可进一步核对：' + '、'.join(evidence) + '。' if evidence else ''
    if 'objective' in checks:
        suggestion += CHECKS['objective']
    return suggestion
