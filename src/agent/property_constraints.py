"""Small descriptor-bound checks. No inference, calculations or unit conversion.

Only explicit MW, logP, TPSA, QED, HBA and HBD comparisons are supported here.
Ambiguous forms are unverified rather than treated as a satisfied constraint.
"""
import math
import re

# A condition on the sample is not a descriptor threshold or a predicted score.
_PH_PREFIX = re.compile(r'(?<![a-z0-9_])pH\s*(?:[=：:为是≤≥]|[<>]=?)?\s*', re.I)
_METRIC = re.compile(r"(?<![A-Za-z0-9_])(?:molecular\s+weight|MW|分子量|logP|TPSA|QED|HBA|HBD)(?![A-Za-z0-9_])", re.I)
_UNITS = {"molecular_weight": "Da", "logp": "dimensionless", "tpsa": "Å²",
          "qed": "dimensionless", "hba": "count", "hbd": "count"}
LIPINSKI_LIMITS = {"molecular_weight": 500, "logp": 5, "hba": 10, "hbd": 5}
_DISPLAY_DIGITS = {'molecular_weight': 2, 'logp': 3, 'tpsa': 2, 'qed': 3}
_EXPLICIT_UNITS = {
    "molecular_weight": re.compile(r"\s*(?:Da|g/mol|g·mol-1)(?![A-Za-z0-9_/])", re.I),
    "tpsa": re.compile(r"\s*(?:Å²|A²|A2)(?![A-Za-z0-9_/])", re.I),
}
_OP = re.compile(r"\s*(不超过|不大于|不低于|不小于|小于|低于|大于|高于|<=|>=|≤|≥|<|>)\s*")
_OPS = {"不超过": "<=", "不大于": "<=", "不低于": ">=", "不小于": ">=",
        "小于": "<", "低于": "<", "大于": ">", "高于": ">", "≤": "<=", "≥": ">="}
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?")
# These indicate an explicit numeric condition, but do not authorize evaluating
# an unsupported operator as equality or rounding it to a supported bound.
_NUMERIC_PREFIX = re.compile(
    r"\s*(?:约为|约等于|等于|接近|介于|约|为|"
    r"\b(?:equals?|approximately|approx|about|around|between|is|"
    r"(?:less|greater|more|lower|higher)\s*than|below|above|at\s*(?:most|least)|"
    r"no\s*more\s*than|not\s*greater\s*than)(?![A-Za-z_]))\s*", re.I)
_UNSUPPORTED_NUMERIC = re.compile(
    r"\s*(?:[=~≈≃≅]|" + _OP.pattern
    + r"|[+-]?(?:\d|\.\d|NaN\b|inf(?:inity)?\b))", re.I)


def ph_value_offsets(query):
    return {m.end() for m in _PH_PREFIX.finditer(query)}


def normalize_property_bound_questions(query):
    """Normalize a bounded two-subject question without removing its tail."""
    pattern = (r'(判断(?:两者|它们)是否都)\s*'
               r'(?P<op>不超过|不大于|不低于|不小于|小于|低于|大于|高于)\s*'
               r'(?P<metric>分子量|MW|logP|TPSA|QED|HBA|HBD)'
               r'(?=\s*[+-]?(?:\d|\.\d))')
    return re.sub(pattern, r'\1满足\g<metric>\g<op>', query, flags=re.I)


def bounded_calculation(query):
    """Return the calculation before a single, independently verifiable bound."""
    match = re.fullmatch(
        r'(.+?)[，,]\s*(?:并|并且)?\s*判断\s*(?:其|该分子的|这个分子的)?\s*'
        + _METRIC.pattern + r'\s*(?:是否)?' + _OP.pattern + _NUMBER.pattern
        + r'\s*(?:Da|g/mol|g·mol-1|Å²|A²|A2)?\s*[。.!！?？]?\s*', query, re.I)
    if match:
        bounds, unknown = requested_property_bounds(query)
        if len(bounds) == 1 and not unknown:
            return match.group(1)
    return None


def finite_number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def requested_property_bounds(query):
    if not isinstance(query, str):
        return [], []
    return _parse_property_bounds(normalize_property_bound_questions(query))


def without_verified_property_bounds(query):
    """Keep prediction controls visible while excluding parsed descriptor comparisons."""
    query = normalize_property_bound_questions(query)
    spans = []
    _parse_property_bounds(query, spans=spans)
    parts, start = [], 0
    for left, right in spans:
        parts.append(query[start:left])
        start = right
    return ' '.join([*parts, query[start:]])


def without_descriptor_quantities(query):
    """Exclude descriptor values when looking for counts, not when checking constraints."""
    # A measurement with an explicit unit is not a number of molecules,
    # even when we cannot verify the comparison operator. Leave the original
    # question untouched for reporting supported and unsupported bounds.
    text = without_verified_property_bounds(query)

    def mask(match):
        if any(unit.match(text, match.end()) for unit in _EXPLICIT_UNITS.values()):
            return ' '
        return match[0]

    return _NUMBER.sub(mask, text)


def _parse_property_bounds(query, *, spans=None):
    bounds, unknown = [], []
    for match in _METRIC.finditer(query):
        name = match[0].casefold()
        metric = name if name in _UNITS else "molecular_weight"
        question = re.match(r"\s*是否\s*", query[match.end():])
        op = _OP.match(query, match.end() + (question.end() if question else 0))
        if op is None:
            # Consume prefixes iteratively: "is approximately" must not drop
            # a numeric goal, but "is lower" remains a relative objective.
            end = match.end()
            while prefix := _NUMERIC_PREFIX.match(query, end):
                end = prefix.end()
            if _UNSUPPORTED_NUMERIC.match(query, end):
                unknown.append(metric + "_bound")
            continue  # relative optimization objectives are handled elsewhere
        number = _NUMBER.match(query, op.end())
        prefix = re.split(r"[，,。;；\n]", query[:match.start()])[-1]
        ambiguous = bool(re.search(r"不要|无需|禁止|勿|\b(?:not|no|don't)\b|[<>≤≥]\s*$", prefix, re.I))
        value = float(number[0]) if number else None
        tail = query[number.end():] if number else ""
        unit_pattern = _EXPLICIT_UNITS.get(metric)
        unit = unit_pattern.match(tail) if unit_pattern else None
        if unit:
            tail = tail[unit.end():]
        # A threshold must end at a known clause boundary. Unknown units and
        # arithmetic suffixes must not silently become a different constraint.
        bounded_tail = re.match(
            r"\s*(?:$|[，,。;；\n、？?!！]|的(?:约束|要求|限制)(?:$|[，,。;；\n、])|并|且|和|同时"
            + r"|\band\b(?=\s*" + _METRIC.pattern + _OP.pattern + r"))", tail, re.I)
        continuation = re.match(r"\s*(?:[，,。;；、]\s*)*(?:(?:并且|同时|并|且|和|and)\s*)?", tail, re.I)
        implicit_bound = continuation and (
            _OP.match(tail, continuation.end()) or tail[continuation.end():].startswith("="))
        if (ambiguous or not finite_number(value) or (metric == "molecular_weight" and value <= 0)
                or not bounded_tail or implicit_bound):
            unknown.append(metric + "_bound")
            continue
        if spans is not None:
            spans.append((op.start(), number.end()))
        bounds.append({"metric": metric, "operator": _OPS.get(op[1], op[1]),
                       "threshold": value, "unit": _UNITS[metric]})
    return bounds, list(dict.fromkeys(unknown))


def display_descriptor(metric, value):
    """Round a reported descriptor only when preparing its visible value."""
    digits = _DISPLAY_DIGITS.get(metric)
    return round(value, digits) if digits is not None and value is not None else value


def check_reported_property_bounds(bounds, row):
    """Old records contain only rounded descriptors. New records retain RDKit precision."""
    row = row or {}
    return check_property_bounds(bounds, row.get('properties'), rounded=True, raw_properties=row.get('raw_properties'))


def lipinski_checks(properties, *, rounded=False, raw_properties=None):
    """Apply the four fixed rule-of-five bounds with the precision of the source."""
    bounds = (dict(metric=metric, operator='<=', threshold=limit, unit=_UNITS[metric])
              for metric, limit in LIPINSKI_LIMITS.items())
    return check_property_bounds(bounds, properties, rounded=rounded, raw_properties=raw_properties)


def check_property_bounds(bounds, properties, *, rounded=False, raw_properties=None):
    properties = properties if isinstance(properties, dict) else {}
    checks = []
    half_steps = {"molecular_weight": .005, "logp": .0005, "tpsa": .005, "qed": .0005}
    for bound in bounds:
        metric = bound["metric"]
        raw = raw_properties.get(metric) if isinstance(raw_properties, dict) else None
        value = properties.get(metric) if raw is None else raw
        passed = None
        uncertain = (rounded and raw is None and finite_number(value) and metric in half_steps
                     and abs(value - bound['threshold']) <= half_steps[bound['metric']] + 1e-12)
        if finite_number(value) and not uncertain:
            threshold = bound["threshold"]
            passed = {"<": value < threshold, "<=": value <= threshold,
                      ">": value > threshold, ">=": value >= threshold}[bound["operator"]]
        checks.append({**bound, "value": value if finite_number(value) else None, "satisfied": passed})
    return checks
