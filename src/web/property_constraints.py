"""Visible threshold checks from accepted, identity-aligned descriptor evidence."""
import re

from src.agent.property_constraints import requested_property_bounds, check_reported_property_bounds, display_descriptor

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


def _accepted(item, name):
    quality, provenance = item.get("quality"), item.get("provenance")
    return (item.get("tool_name") == name and item.get("status") == "succeeded"
            and item.get("success") is True and item.get("error") is None
            and type(quality) is dict and quality.get("validated") is True
            and isinstance(quality.get("evidence_id"), str) and _ID.fullmatch(quality["evidence_id"])
            and type(provenance) is dict and provenance.get("tool_name") == name
            and provenance.get("demo_mode") is False and provenance.get("fallback_used") is False
            and isinstance(provenance.get("input_digest"), str)
            and 0 < len(provenance["input_digest"]) <= 256)


def _canonical(value):
    from rdkit import Chem
    if not isinstance(value, str) or not 0 < len(value) <= 512:
        return None
    molecule = Chem.MolFromSmiles(value)
    return Chem.MolToSmiles(molecule) if molecule is not None else None


def generation_scope_matches(result, evidence):
    """Confirm the detached property records cover exactly the generated set."""
    if not isinstance(evidence, dict):
        return False
    sequence = result.get('tool_result_sequence', [])
    generators = [item for item in sequence if _accepted(item, 'llm_molecular_generator')]
    properties = [item for item in sequence if _accepted(item, 'property_calculator')]
    if len(generators) != 1 or len(properties) != 1:
        return False
    generated = generators[0].get('data', {}).get('candidates')
    rows = properties[0].get('data')
    candidates = evidence.get('candidates')
    if not isinstance(generated, list) or not 1 <= len(generated) <= 32 or not isinstance(rows, list) or not isinstance(candidates, list):
        return False
    identities = {}
    for candidate in generated:
        if not isinstance(candidate, dict):
            return False
        key, smiles = candidate.get('candidate_id'), _canonical(candidate.get('canonical_smiles'))
        if not isinstance(key, str) or not _ID.fullmatch(key) or not smiles or key in identities or smiles in identities.values():
            return False
        identities[key] = smiles
    if len(rows) != len(identities) or len(candidates) != len(identities):
        return False
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            return False
        key = row.get('candidate_id')
        if (key not in identities or key in seen or _canonical(row.get('smiles')) != identities[key]
                or row.get('status', 'succeeded') != 'succeeded' or row.get('success', True) is not True
                or row.get('error') is not None or row.get('error_code')):
            return False
        seen.add(key)
    return {row.get('canonical_smiles') for row in candidates if isinstance(row, dict)} == set(identities.values())


DESCRIPTOR_LABELS = {'molecular_weight': '分子量', 'logp': 'logP', 'tpsa': 'TPSA',
                     'qed': 'QED', 'hba': 'HBA', 'hbd': 'HBD'}


def property_constraint_report(query, rows):
    """Evaluate explicit bounds only as precisely as the published descriptors allow."""
    bounds, unknown = requested_property_bounds(query)
    if not bounds and not unknown:
        return None
    lines = ['## 约束检查']
    if bounds and rows:
        lines.extend(['', '| SMILES | 约束 | 结果 |', '|---|---|---|'])
    incomplete = bool(unknown) or not rows
    for row in rows:
        for check in check_reported_property_bounds(bounds, row):
            value = check['value']
            uncertain = check['satisfied'] is None
            incomplete |= uncertain
            state = '未验证（舍入精度不足）' if value is not None and uncertain else (
                '未验证（数值不可用）' if value is None else '满足' if check['satisfied'] else '不满足')
            unit = '' if check['unit'] in ('dimensionless', 'count') else ' ' + check['unit']
            lines.append(f"| `{row['smiles']}` | {DESCRIPTOR_LABELS[check['metric']]} {check['operator']} {check['threshold']}{unit} | {state} |")
    if unknown:
        names = '、'.join(DESCRIPTOR_LABELS.get(code.removesuffix('_bound'), code) for code in unknown)
        lines.extend(['', f'部分约束无法识别或存在歧义，未验证：{names}。'])
    if not rows:
        lines.append('未取得可验证的性质结果，约束未验证。')
    return '\n'.join(lines), incomplete


def generation_constraint_report(result, query):
    bounds, unknown = requested_property_bounds(query)
    if not bounds and not unknown:
        return None
    sequence = result.get("tool_result_sequence", [])
    if type(sequence) is not list:
        return None
    generators = [item for item in sequence if type(item) is dict and item.get("tool_name") == "llm_molecular_generator"]
    properties = [item for item in sequence if type(item) is dict and item.get("tool_name") == "property_calculator"]
    # Optimization has its own baseline/candidate verifier and comparison table.
    if len(generators) != 1 or len(properties) > 1 or not _accepted(generators[0], "llm_molecular_generator"):
        return None
    data = generators[0].get("data")
    candidates = data.get("candidates") if type(data) is dict else None
    if type(candidates) is not list or not 1 <= len(candidates) <= 32:
        return None
    expected = {}
    for row in candidates:
        if type(row) is not dict or not isinstance(row.get("candidate_id"), str) or not _ID.fullmatch(row["candidate_id"]):
            return None
        identity = _canonical(row.get("canonical_smiles"))
        if identity is None or row["candidate_id"] in expected or identity in expected.values():
            return None
        expected[row["candidate_id"]] = identity
    item = properties[0] if properties else {}
    rows = item.get("data")
    trace = result.get("trace_id")
    valid = bool(isinstance(trace, str) and _ID.fullmatch(trace)
                 and _accepted(item, "property_calculator") and type(rows) is list and len(rows) == len(expected))
    by_id = {}
    if valid:
        for row in rows:
            if (type(row) is not dict or row.get("candidate_id") not in expected
                    or row["candidate_id"] in by_id
                    or row.get("success", True) is not True
                    or row.get("status", "succeeded") != "succeeded"
                    or row.get("error") is not None or row.get("error_code")
                    or _canonical(row.get("smiles")) != expected[row["candidate_id"]]
                    or type(row.get("properties")) is not dict):
                valid = False
                break
            by_id[row["candidate_id"]] = row
    lines = ["## 用户约束逐项检查", "", "| 候选 | 约束 | 计算值 | 结果 |", "|---|---|---|---|"]
    rounded_at_threshold = False
    for index, identity in enumerate(expected, 1):
        for check in check_reported_property_bounds(bounds, by_id.get(identity) if valid else None):
            state = ("未验证（舍入精度不足）" if check["satisfied"] is None and check["value"] is not None
                     else "未验证" if check["satisfied"] is None else "满足" if check["satisfied"] else "不满足")
            value = display_descriptor(check['metric'], check['value'])
            if value == check['threshold'] and value != check['value']:
                rounded_at_threshold = True
            if value is None:
                value = "不可用"
            unit = '' if check['unit'] in ('dimensionless', 'count') else ' ' + check['unit']
            lines.append(f"| 候选 {index} `{expected[identity]}` | {DESCRIPTOR_LABELS[check['metric']]} {check['operator']} {check['threshold']}{unit} | {value} | {state} |")
    if rounded_at_threshold:
        lines.append("显示值舍入后与阈值相同，检查采用未舍入的计算值。")
    if unknown:
        lines.append("未验证的约束语法：" + ", ".join(unknown))
    if valid:
        lines.append("数值为计算描述符。")
    else:
        lines.append("独立性质证据缺失或身份/来源检查未通过；未宣称约束已满足。")
    return "\n".join(lines)


def candidate_screen_options(evidence, question):
    """Only the server can supply cutoffs, from this request or the owned candidate record."""
    def complete(bounds):
        return {bound['metric'] for bound in bounds} == {'molecular_weight', 'logp'}

    current, unknown = requested_property_bounds(question)
    if current or unknown:
        return {'current': current} if not unknown and complete(current) else {}
    options = {}
    original, unknown = requested_property_bounds(evidence.get('query'))
    if not unknown and complete(original):
        options['original'] = original
    if evidence.get('screen_bounds'):
        options['last'] = evidence['screen_bounds']
    return options


def candidate_screen_report(bounds, rows):
    """Keep original candidate numbers and the precision of the producer's records."""
    labels = [f"{DESCRIPTOR_LABELS[b['metric']]} {b['operator']} {b['threshold']}"
              + (' Da' if b['metric'] == 'molecular_weight' else '') for b in bounds]
    lines = ['筛选条件为' + '、'.join(labels) + '。']
    incomplete = matched = False
    for number, row in enumerate(rows, 1):
        states = [item['satisfied'] for item in check_reported_property_bounds(bounds, row)]
        status = '不满足' if False in states else '未验证' if None in states else '满足'
        incomplete |= status == '未验证'
        matched |= status == '满足'
        values = row['properties']
        lines.append(f"第 {number} 项 `{row['canonical_smiles']}` 的分子量为 "
                     f"{values.get('molecular_weight', '未返回')} Da，logP 为 {values.get('logp', '未返回')}，{status}。")
    if not matched and not incomplete:
        lines.append('没有候选同时满足这些条件。')
    return {'content': '\n'.join(lines), 'status': 'partial' if incomplete else 'completed'}
