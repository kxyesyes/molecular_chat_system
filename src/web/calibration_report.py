"""Audit explicitly supplied binary labels and positive-class probabilities."""
from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
import re


_NUMBER = r'[+-]?(?:\d{1,6}(?:\.\d{1,12})?|\.\d{1,12})'
_VECTOR = re.compile(rf'{_NUMBER}(?:\s*[,，、]\s*{_NUMBER})*')
_NAME = r'(?:[A-Za-z][A-Za-z0-9_-]{0,19}|[甲乙丙丁戊己庚辛壬癸])'
_LABELS = re.compile(rf'(?:(?:同一组)?(?P<count>\d{1,6}|[一二三四五六七八九十两])个(?:教学)?样本\s*[,，:：]\s*)?'
                     rf'(?:真实标签|标签|labels)\s*(?:依次)?(?:是|为|[:：=])\s*(?P<labels>.*)', re.I)
_MODEL = re.compile(rf'(?:模型|model\s+)\s*({_NAME})\s*(?:给阳性的概率|给的|的阳性概率|的预测概率)?'
                    rf'(?:是|为|[:：=])\s*(.*)', re.I)
_SCORES = re.compile(rf'({_NAME})\s*[、和与]\s*({_NAME})\s*的\s*Brier\s*分数分别(?:是|为)\s*'
                     rf'({_NUMBER})\s*(?:和|与|、)\s*({_NUMBER})', re.I)


@dataclass(frozen=True)
class ProbabilityTable:
    count: str | None
    labels: str
    models: dict[str, str]
    reported: dict[str, str]
    invalid: bool


def parse_supplied_probabilities(query):
    """Recognize explicit vectors only. Pi decides whether a comparison is wanted."""
    if not re.search(r"标签|labels", query, re.I):
        return None
    first = None
    invalid = False
    models, reported, prose = {}, {}, []
    for part in re.split(r'[。；;？?!！\n]+|\.(?=\s|$)|[,，](?=\s*(?:模型|model\s+))', query, flags=re.I):
        clause = part.strip()
        if labels := _LABELS.fullmatch(clause):
            if first:
                invalid = True
            first = labels
        elif row := _MODEL.fullmatch(clause):
            name, vector = row.groups()
            if name in models:
                invalid = True
            models[name] = vector
        elif scores := _SCORES.fullmatch(clause):
            left, right, x, y = scores.groups()
            if reported or left == right:
                invalid = True
            reported = {left: x, right: y}
        else:
            prose.append(clause)
    if not first or not models:
        return None
    from .default_tool_selection import selection_subjects
    from .result_readback import additional_operation
    if additional_operation(query) or selection_subjects('。'.join(prose), for_read=True):
        return None
    if reported.keys() - models.keys() or len(models) < 2:
        invalid = True
    return ProbabilityTable(first['count'], first['labels'], models, reported, invalid)


async def review_calibration(model, mode, question, names, **limits):
    from .result_readback import _read_decision
    prompt = (
        'Identify the measures requested for the supplied binary labels and positive-class probability '
        'vectors. Return a finish/chat decision with empty evidence_ids and only JSON in text. '
        'Use {"metrics":["brier","calibration"]} with only the requested measures. '
        'brier compares or verifies mean squared probability errors. calibration compares predicted '
        'probabilities with observed frequencies grouped by exact forecast, weighting by group size. '
        'Respect exclusions. A question about generalizing this comparison is covered. '
        'For different measures, other tasks, mere examples, or no comparison return {"route":"other"}. '
        'Do not calculate, supply values or call tools.')
    result = await _read_decision(model, mode, prompt, dict(question=question, models=names), **limits)
    if result == {'route': 'other'}:
        return result
    if not result or set(result) != {'metrics'}:
        return None
    metrics = result['metrics']
    if (not isinstance(metrics, list) or not metrics
            or any(key not in ('brier', 'calibration') for key in metrics) or len(set(metrics)) != len(metrics)):
        return None
    return result


def compare_supplied_probabilities(table, metrics):
    def values_of(vector):
        return [Fraction(v) for v in re.split('[,，、]', vector)]

    if table.invalid or not all(_VECTOR.fullmatch(v) for v in (table.labels, *table.models.values())):
        return {'status': 'partial', 'content': '请提供一组标签和至少两个名称不同的模型，每个模型提供一行完整的阳性概率。'}
    count, reported = table.count, table.reported
    labels = values_of(table.labels)
    models = {name: values_of(vector) for name, vector in table.models.items()}
    if count and not count.isdecimal():
        count = '一二三四五六七八九十'.index(count.replace('两', '二')) + 1
    if (count and int(count) != len(labels) or any(label not in (0, 1) for label in labels)
            or any(len(values) != len(labels) or any(v < 0 or v > 1 for v in values) for values in models.values())):
        return {'status': 'partial', 'content': '请核对样本数、0/1 标签和各模型的阳性概率。每个标签需要一项同序概率，范围为 0 到 1。'}

    lines = [f'按你给出的 {len(labels)} 个样本复算。']
    briers, gaps = {}, {}
    for name, values in models.items():
        if 'brier' in metrics:
            brier = sum((p - y) ** 2 for p, y in zip(values, labels)) / len(labels)
            briers[name] = brier
            lines.append(f'模型{name}的 Brier 分数为 {float(brier):.6g}。')
            if name in reported:
                stated = reported[name]
                precision = len(stated.partition('.')[2])
                if abs(Fraction(stated) - brier) > Fraction(1, 2 * 10 ** precision):
                    lines.append(f'模型{name}的给定分数 {stated} 与复算值不一致。')
        if 'calibration' not in metrics:
            continue
        groups = defaultdict(list)
        for probability, label in zip(values, labels):
            groups[probability].append(label)
        gap = sum(abs(p * len(ys) - sum(ys)) for p, ys in groups.items()) / len(labels)
        gaps[name] = gap
        lines.append(f'模型{name}按预测概率分组、按组样本数加权的绝对校准误差为 {float(gap):.6g}。')
        for p, ys in sorted(groups.items()):
            positives = int(sum(ys))
            observed = Fraction(positives, len(ys))
            direction = '与样本阳性率一致' if p == observed else '高于样本阳性率' if p > observed else '低于样本阳性率'
            lines.append(f'- 阳性概率 {float(p):.6g}，实际阳性 {positives}/{len(ys)}'
                         f'（{float(observed):.6g}），预测{direction}。')
    for metric, values in [('Brier 分数', briers), ('分组校准误差', gaps)]:
        if not values:
            continue
        best = min(values.values())
        winners = [name for name in models if values[name] == best]
        if len(winners) == len(models):
            lines.append(f'各模型的{metric}相同。')
        else:
            lines.append(f'在这些样本上，模型{"、".join(winners)}的{metric}最低。')
    lines.append('选择以后使用的模型还需在代表目标用途的独立带标签样本上验证，并检查各组样本量和不确定性。')
    return {'status': 'completed', 'content': '\n\n'.join(lines), 'supplied_calibration': True}
