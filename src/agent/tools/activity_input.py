"""Activity context layered over the shared whole-structure parser."""
import re
from collections.abc import Mapping

from src.activity.family_contract import resolve_activity_family
from src.agent.contracts.activity_training_request import requests_activity_training
from src.agent.contracts.concept_request import activity_report_candidate
from src.agent.contracts.target_request import _TARGET_ROLE, UNSUPPORTED_TARGET_SPECIES, analyze_target_request
from src.system.molecular_input_parser import (
    assay_input_fields, expand_labeled_comparison, molecular_question_text, prose_sentence_periods, _wrapped_smiles_field,
)
from src.target_identifiers import TARGET_PATTERN, canonical_target_identifier, target_mentions
from .molecular_input import (
    _FIELD_END, _MARKER, _looks_like_structure, _unquote, parse_molecular_smiles,
)


_TOKENS = re.compile(r"[A-Za-z0-9_-]+|丁酰胆碱酯酶")
_METRICS = frozenset({"ic50", "pic50", "ec50", "pec50", "ki", "pki", "kd", "pkd"})
_ACTIVITY_ENDPOINTS = re.compile(
    r"(?<![A-Za-z0-9])(?:p?ic50|p?ec50|p?ki|p?kd)(?![A-Za-z0-9])",
    re.I,
)
_ACTIVITY_TERMS = re.compile(
    r"活性(?:预测)?|抑制(?:活性)?|potency|inhibition|activity(?:\s+prediction)?",
    re.I,
)
_ACTIVITY_NEGATION = re.compile(
    r"(?:不要|无需|不需要|不必|禁止|请勿|勿|do\s+not|don't|no)"
    r"[^\r\n，,。；;:：]{0,32}$",
    re.I,
)
_GENERIC_SUBJECTS = frozenset({"分子", "这个分子", "该分子", "它们"})
_CONTEXT_WORDS = frozenset({"target", "activity", "potency", "inhibition", "assess"})
_BACKGROUND = re.compile(r"\s*(?:研究背景|背景|background\b)", re.I)
# An English target field cannot start or end inside another word.
# The Chinese preposition 对 may directly precede a target, except in 对接.
_TARGET_LABEL = r"(针对|靶点\s*[:：]?|对(?!接)|(?<![A-Za-z])(?:target|for|against)(?![A-Za-z])\s*[:=：]?)\s*"
_TARGET_JOIN = r"\s*(?:和|及|与|、|[,，/]|\band\b|\bor\b)\s*"
# Include unrecognized values so explicit intent cannot vanish before validation.
_TARGET_VALUE = (
    # Only a recognized target introduces a parenthesized alias. Otherwise
    # keep the complete token so 'for CC(C)O' retains its SMILES branch.
    rf"({TARGET_PATTERN.pattern}(?=[（(]|\.(?:\s|$))"
    r"|(?:丁酰胆碱酯酶|[A-Za-z][A-Za-z0-9_-]*)(?=$|[\s；，,/和及与、]|(?:的)?(?:抑制活性|活性|p?IC50|p?EC50|p?Ki|p?Kd))"
    r"|[^\s；，,/和及与、]+)"
)
_LABELLED_TARGET = re.compile(
    r"(?:预测|评估)\s*([^\s；，,对]+?)\s*(?:的)?活性|"
    # An article can precede either an identifier or the endpoint noun itself.
    # Keep unknown identifiers visible even after the optional article.
    r"\b(?:predict|assess|evaluate)\s+(?:the\s+)?(?!the\s)([^\s；，,]+)\s+(?:activity|potency)\b",
    re.I,
)
_MOLECULE_LIST_TOKEN = r"[^\s\u4e00-\u9fff，！？：、；。;,]"
_CHINESE_COMPOUND_LABEL = re.compile(r"对[\u4e00-\u9fff]+[酚胺酸醚醇醛酮酯烷烯炔苯腈]")
_TARGET_LIKE_LABEL = re.compile(r"酶|蛋白|受体|通道|靶点|抗体|核酸|基因")
_NAMED_MOLECULE_IN_LIST = re.compile(
    rf"(?:(?<!{_MOLECULE_LIST_TOKEN})(?P<previous>{_MOLECULE_LIST_TOKEN}+)[ \t]*[、，,和及与]"
    r"|(?:^|[；;]|预测|评估|比较))[ \t]*"
    r"(?P<name>对[\u4e00-\u9fff]+)[ \t]+"
    # Leave this structure unconsumed so it can anchor the next list member.
    rf"(?=(?P<smiles>{_MOLECULE_LIST_TOKEN}+)(?=[ \t]*(?:$|[\u4e00-\u9fff，！？：、；。;,])))"
)
_INVALID = "SMILES 无效或缺失；请提供完整结构，并用换行或分号分隔，不会提取片段替代。"
_SPECIES_DECLARATION = re.compile(
    r'(?:靶点)?物种\s*(?:为|是|[:：=])\s*([^，,。；;!?！？\n]+)', re.I,
)


def activity_intent_requested(text):
    """Return whether text explicitly requests activity work.

    Endpoint words are activity intent too, but an explicit negation immediately
    governing the endpoint/activity phrase must prevent tool admission.
    """
    if not isinstance(text, str):
        return False
    matches = list(_ACTIVITY_TERMS.finditer(text)) + list(_ACTIVITY_ENDPOINTS.finditer(text))
    for match in matches:
        prefix = text[max(0, match.start() - 40):match.start()]
        if not _ACTIVITY_NEGATION.search(prefix):
            return True
    return False


def _canonical_endpoint(value):
    if not isinstance(value, str):
        raise ValueError("Invalid activity endpoint")
    normalized = value.strip().casefold()
    aliases = {
        "ic50": "IC50", "pic50": "pIC50",
        "ec50": "EC50", "pec50": "pEC50",
        "ki": "Ki", "pki": "pKi",
        "kd": "Kd", "pkd": "pKd",
    }
    try:
        return aliases[normalized]
    except KeyError:
        raise ValueError("不支持的活性端点") from None


def activity_prediction_query(text):
    """Scope only the parameters of an independently supplied activity input."""
    parts = activity_report_candidate(text)
    if parts and target_mentions(parts[1]):
        return parts[1]
    return text


def requested_activity_endpoint(payload):
    """Extract one exact endpoint without silently converting units."""
    data = payload if isinstance(payload, Mapping) else {}
    text = data.get("query", "") if isinstance(payload, Mapping) else payload
    if not isinstance(text, str):
        return None
    text = activity_prediction_query(text)
    detected = [_canonical_endpoint(match.group()) for match in _ACTIVITY_ENDPOINTS.finditer(text)]
    structured = _canonical_endpoint(data["endpoint"]) if "endpoint" in data and data["endpoint"] is not None else None
    unique = list(dict.fromkeys(detected))
    if structured is not None and unique and unique != [structured]:
        raise ValueError("结构化活性端点与请求文本不一致")
    if len(unique) > 1:
        raise ValueError("一次请求包含多个不一致的活性端点")
    return structured or (unique[0] if unique else None)


def requested_activity_species(payload):
    """Preserve explicit species qualifiers for model selection."""
    text = payload.get('query', '') if isinstance(payload, Mapping) else payload
    if not isinstance(text, str):
        return None
    text = activity_prediction_query(text)
    human_target = rf'人(?:的)?[ \t]*{TARGET_PATTERN.pattern}'
    if re.search(rf'(?<!小)(?<!大)鼠源|非人源|非{human_target}', text, re.I):
        raise ValueError('物种限定不明确，请明确指定物种。')
    for match in re.finditer(r'的([\u4e00-\u9fff]{1,8})源(?:活性|抑制)', text):
        if match[1] not in {'人', '小鼠', '大鼠', '犬', '狗', '猪'}:
            raise ValueError('暂不支持识别该物种名称，未进行预测。')
    patterns = {
        'human': rf'人源|人类|{human_target}|\bhuman\b|\bHomo\s+sapiens\b',
        'mouse': r'小鼠|\bmouse\b|\bMus\s+musculus\b',
        'rat': r'大鼠源?|\brat\b|\bRattus\s+norvegicus\b',
        'dog': r'犬源|狗源|\bdog\b|\bcanine\b|\bCanis\s+lupus\s+familiaris\b',
        'pig': r'猪源|\bpig\b|\bporcine\b|\bSus\s+scrofa\b',
    }
    # The target vocabulary also names species without an activity model.
    # A recognized unsupported organism must not become an unscoped request.
    for mention in re.finditer(rf'(?<![A-Za-z])(?:{UNSUPPORTED_TARGET_SPECIES})(?![A-Za-z])', text, re.I):
        if len(mention[0]) == 1 and not re.match(r'中|的|模型|\s*[A-Za-z]', text[mention.end():]):
            continue
        if not any(re.fullmatch(pattern, mention[0], re.I) for pattern in patterns.values()):
            raise ValueError('暂不支持识别该物种名称，未进行预测。')
    found = {species for species, pattern in patterns.items() if re.search(pattern, text, re.I)}
    aliases = {'人': 'human', '人类': 'human', '人源': 'human',
               '小鼠': 'mouse', '大鼠': 'rat', '犬': 'dog', '狗': 'dog', '猪': 'pig'}
    for match in _SPECIES_DECLARATION.finditer(text):
        value = match[1].strip()
        species = aliases.get(value)
        if species is None:
            species = next((name for name, pattern in patterns.items()
                            if re.fullmatch(pattern, value, re.I)), None)
        if species is None:
            raise ValueError('暂不支持识别该物种名称，未进行预测。')
        found.add(species)
    if len(found) > 1:
        raise ValueError('活性预测请求包含多个物种，请明确选择一个物种。')
    return next(iter(found)) if found else None


def reviewed_target_species(query, accessions, scope, *, subject_roles=None):
    """Rebind reviewed species roles without removing operands or unassigned clauses."""
    from src.agent.planning.request_parsing import request_clause_parts
    from src.target_identifiers import ACCESSION_TOKEN

    error = '请明确所有靶点共同适用的物种，当前仅支持人源和小鼠。本次未检索。'
    if not isinstance(scope, dict) or scope.keys() - {'species_ref', 'species_context'}:
        raise ValueError(error)
    ref, context = scope.get('species_ref', ''), scope.get('species_context', [])
    if not isinstance(ref, str) or not isinstance(context, list) or (context and not ref):
        raise ValueError(error)
    clauses = [body.strip() for body, _ in request_clause_parts(query)]
    ignored = set()
    for item in context:
        if (not isinstance(item, dict) or set(item) != {'quote', 'role'}
                or item['role'] not in ('background', 'excluded')):
            raise ValueError(error)
        quote = item['quote']
        if (not isinstance(quote, str) or not quote or clauses.count(quote) != 1
                or quote in ignored or not requested_activity_species(quote)):
            raise ValueError(error)
        if subject_roles is None:
            if target_mentions(quote) or any(m[1].upper() in accessions for m in ACCESSION_TOKEN.finditer(quote)):
                raise ValueError(error)
        else:
            # Only an independently bound, non-lookup operand with exactly
            # this role may occur in an excluded species clause.
            from src.agent.contracts.target_lookup import _identifiers
            refs, structures = _identifiers(quote)
            if structures or any(subject_roles.get(ref) != item['role'] for ref in refs):
                raise ValueError(error)
        ignored.add(quote)
    active = ''.join(body + end for body, end in request_clause_parts(query) if body.strip() not in ignored)
    if ref not in active:
        raise ValueError(error)
    # A bound identifier's label is part of that operand. Preserve the value
    # so an unknown modifier before it cannot disappear.
    active = ACCESSION_TOKEN.sub(lambda m: m[1] if m[1].upper() in accessions else m[0], active)
    species = requested_target_species(active, reviewed_accessions=accessions)
    cited = 'human' if ref == '人' else requested_target_species(ref) if ref else None
    if (ref and not cited) or cited != species:
        raise ValueError(error)
    return species, active


def requested_target_species(query: str, *, reviewed_accessions=()) -> str | None:
    """Validate the lookup constraint independently of the requested output fields."""
    from src.agent.contracts.target_request import unrecognized_lookup_qualifier

    unsupported = re.search(rf'(?<![A-Za-z])(?:{UNSUPPORTED_TARGET_SPECIES})\s*'
                            r'(?=[A-Za-z][A-Za-z0-9_-]*)', query, re.I)
    qualifier = unrecognized_lookup_qualifier(query, reviewed_accessions=reviewed_accessions)
    source = next((value for value in re.findall(r'([\u4e00-\u9fff]{1,12}源)\s*(?=[A-Za-z][A-Za-z0-9_-]*)', query)
                   if not value.endswith(('人源', '小鼠源', '大鼠源', '犬源', '狗源', '猪源'))), None)
    if unsupported or source or qualifier:
        label = unsupported[0].strip() if unsupported else qualifier or source
        if qualifier and not (unsupported or source):
            raise ValueError(f'请核对靶点和物种限定“{label}”。当前仅支持人源和小鼠，本次未检索。')
    else:
        try:
            species = requested_activity_species(query)
        except ValueError:
            species = 'unknown'
        if species in (None, 'human', 'mouse'):
            return species
        declarations = _SPECIES_DECLARATION.findall(query)
        label = declarations[0].strip() if len(declarations) == 1 else ''
        if not re.fullmatch(r'[\u4e00-\u9fffA-Za-z -]{1,48}', label):
            label = ''
    reason = f'不支持或无法确认物种“{label}”' if label else '无法确认唯一的受支持物种'
    raise ValueError(f'当前靶点检索仅支持人源和小鼠，{reason}。请核对物种，本次未检索。')


def _strict_family(value):
    # The registry resolver deliberately permits surrounding text. At this input
    # boundary every explicit identifier must be recognized, not only one alias.
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing target")
    tokens = re.findall(r"[\w-]+", value)
    if not tokens:
        raise ValueError("Missing target")
    families = {resolve_activity_family(token) for token in tokens}
    if len(families) != 1:
        raise ValueError("Conflicting targets")
    return families.pop()


def _target_context_start(text):
    matches = (re.search(_TARGET_LABEL, text, re.I), _LABELLED_TARGET.search(text))
    return min((match.start() for match in matches if match), default=None)


def _context_clauses(text):
    for clause in _FIELD_END.split(text):
        marker = _MARKER.search(clause)
        context = clause[:marker.start()] if marker else clause
        if marker:
            # A structure field must not hide a later explicit target, especially
            # when generated SMILES arrive separately in a structured payload.
            tail = clause[marker.end():]
            start = _target_context_start(tail)
            if start is not None:
                context += "；" + tail[start:]
        if _BACKGROUND.match(context):
            start = _target_context_start(context)
            if start is None:
                continue
            context = context[start:]
        yield context


def requested_activity_targets(text):
    """Return distinct target identities in the same scope as the predictor."""
    return target_mentions('；'.join(_context_clauses(text)))


def activity_target_families(text, validate_smiles):
    """Preserve source order and subtype identity. Only the family contract establishes support."""
    from src.agent.contracts.target_request import target_identifier_lists

    labels = {}
    for clause in _context_clauses(text):
        listed = {name for _, names in target_identifier_lists(clause, include_unverified=True)
                  for name in names}
        for value in _TOKENS.findall(clause):
            key = canonical_target_identifier(value)
            if key:
                labels.setdefault(key, value)
            elif (value in listed and value.casefold() not in _METRICS | _CONTEXT_WORDS
                  and not validate_smiles(value)):
                labels.setdefault(value.casefold(), value)
    families = {}
    for label in labels.values():
        try:
            families[label] = resolve_activity_family(label)
        except ValueError:
            families[label] = None
    return families


def evaluation_activity_query(query, smiles):
    """Keep the target parser from claiming a comparison or the sole bound input.

    Only the overlapping label is masked. Explicit fields, aliases, joined
    identifiers and multiple occurrences still go through target validation.
    """
    from src.agent.contracts.descriptor_request import PROFILE_COMPARISON

    unique = smiles and query.count(smiles) == 1 and not target_mentions(smiles)

    def disambiguate(match):
        if match[1] != '对':
            return match[0]
        if PROFILE_COMPARISON.match(query, match.start()):
            return ' '
        if not unique or not query.startswith(smiles, match.end()):
            return match[0]
        tail = query[match.end() + len(smiles):]
        if tail and not tail[0].isspace() and tail[0] not in '。！？；;!?':
            return match[0]
        if re.match(_TARGET_JOIN, tail, re.I) or tail.lstrip().startswith(('（', '(')):
            return match[0]
        return ' ' + match[0][1:]

    return re.sub(_TARGET_LABEL, disambiguate, query, flags=re.I)


def activity_target(text, validate_smiles):
    """Resolve bounded target positions; never infer arbitrary biomedical intent."""
    text = activity_prediction_query(text)
    if _SPECIES_DECLARATION.search(text):
        requested_activity_species(text)
        text = _SPECIES_DECLARATION.sub('', text)
    text = re.sub(
        r'(对|\b(?:for|against)\s+)(?:人源|人类|人|小鼠|大鼠|犬源|狗源|猪源|human|mouse|rat|dog|canine|pig|porcine)\s*'
        r'(?=丁酰胆碱酯酶|BuChE|BChE|PDE\d)',
        r'\1', text, flags=re.I,
    )
    text = prose_sentence_periods(text, validate_smiles)
    text = re.sub(r'对(?=[\u4e00-\u9fff]{2,12}做(?:综合|全面)评价)|'
                  r'(?:潜在靶点(?=和|[、，。])|靶点结构证据)', '语境', text)
    if _TARGET_ROLE.search(text):
        request = analyze_target_request(text)
        if request.needs_clarification:
            raise ValueError("Ambiguous design target")
        _strict_family(request.targets[0])
        # Only a fully validated role/design/tail may treat 靶点 as a role noun,
        # not a forward target label. Keep all identifiers and other declarations
        # for the activity-specific checks below; never bypass them wholesale.
        text = _TARGET_ROLE.sub(
            lambda match: match[0].removesuffix(match[2]) + "语境", text,
        )
    text = "；".join(_context_clauses(text))
    explicit = re.findall(r"(?:靶点|\btarget)\s*(?:[:：=]|\s)\s*([^；，,]*)", text, re.I)
    for value in explicit:
        _strict_family(value)
    molecule_name_positions = set()
    for match in _NAMED_MOLECULE_IN_LIST.finditer(text):
        # A following structure alone cannot turn an unknown target into a
        # molecule label. Require chemical naming syntax, never protein-like text.
        if (not _CHINESE_COMPOUND_LABEL.fullmatch(match["name"])
                or _TARGET_LIKE_LABEL.search(match["name"])):
            continue
        # 对 may be the positional prefix of a compound name. Accept the first
        # item or a delimited list item only with its own complete structure;
        # a preceding item, when present, must be a complete structure too.
        try:
            _strict_family(match["name"][1:])
        except ValueError:
            if ((match["previous"] is None or validate_smiles(match["previous"]))
                    and validate_smiles(match["smiles"])):
                molecule_name_positions.add(match.start("name"))
    positions = re.finditer(_TARGET_LABEL, text, re.I)
    named_targets = target_mentions(text)
    # Preserve the legacy 'predict activity for CCO' molecule position. Explicit
    # target labels above are still authoritative, including target: CCO.
    positioned = []
    for match in positions:
        if match.start() in molecule_name_positions:
            continue
        # An anaphoric noun can refer to a single known target. It cannot
        # consume a new assignment, an identifier or an alias.
        if (len(named_targets) == 1 and match[1] == '靶点'
                and text[:match.start()].endswith(('该', '这个'))
                and not re.match(r'(?:[是为]\s*)?(?:[a-zA-Z0-9_=:：（(]|丁酰胆碱酯酶)', text[match.end():])):
            continue
        # A numbered molecule can occupy the same grammatical slot as a
        # target. Bound the noun, not the verb that happens to follow it.
        # A possessive, an attached identifier or a protein label still
        # requires target validation, as do all other declarations below.
        if match[1] == "对":
            ordinal = re.match(
                r"第\s*(?:[1-9]\d?|[一二三四五六七八九十]+)\s*个\s*(?:候选(?:分子)?|分子)",
                text[match.end():])
            if ordinal:
                suffix = text[match.end() + ordinal.end():].lstrip()
                token = re.match(_TARGET_VALUE, suffix, re.I)
                if not suffix or suffix.startswith(('，', ',')):
                    continue
                if not (token and _TARGET_LIKE_LABEL.search(token[1])
                        or re.match(r"[的A-Za-z0-9_:=：/（(]", suffix)
                        or re.match(_TARGET_JOIN, suffix, re.I)):
                    continue
        label = match[1]
        if match.start() == 0 and label.strip().casefold() == 'for' and len(named_targets) == 1:
            # An introductory phrase can precede a separately specified target.
            # Keep single identifiers, lists, assignments and aliases authoritative.
            from src.agent.planning.request_parsing import request_clause_parts
            phrase, boundary = next(request_clause_parts(text))
            words = phrase[match.end():].split()
            if (boundary and len(words) > 1 and not target_mentions(phrase)
                    and all(w.isascii() and w.isalpha() and w.islower() for w in words)
                    and not re.search(_TARGET_JOIN, phrase, re.I)):
                continue
        value_match = re.match(_TARGET_VALUE, text[match.end():], re.I)
        if value_match is None:
            raise ValueError("Missing explicit target")
        value = value_match[1]
        if (label == '对' and len(named_targets) == 1
                and not canonical_target_identifier(value) and validate_smiles(value)):
            # A preposition may introduce the molecule. The independent target
            # identifier is still checked below, and the molecule parser must
            # validate the original, complete structure before execution.
            continue
        values = [value]
        tail = text[match.end() + value_match.end():]
        alias = re.match(r'\s*(?:（([^（）]+)）|\(([^()]+)\))', tail)
        if alias:
            values.append(alias[1] or alias[2])
            tail = tail[alias.end():]
            if re.match(r'[A-Za-z0-9_-]', tail):
                raise ValueError('Invalid target suffix')
        while following := re.match(_TARGET_JOIN + _TARGET_VALUE, tail, re.I):
            values.append(following[1])
            tail = tail[following.end():]
        positioned.extend(value for value in values
                          if not (label.strip().casefold() == "for" and validate_smiles(value)))
    labelled = [match[1] or match[2] for match in _LABELLED_TARGET.finditer(text)]
    positioned.extend(value for value in labelled
                      if value.casefold() not in _METRICS | _GENERIC_SUBJECTS and not validate_smiles(value))
    for value in positioned:
        _strict_family(value)
    matches = []
    for token in _TOKENS.findall(text):
        try:
            _strict_family(token)
        except ValueError:
            if canonical_target_identifier(token) is not None:
                raise
            continue
        matches.append(token)
    if matches:
        _strict_family(" ".join(matches))
        return positioned[0] if positioned else matches[0]
    return None


def _molecular_context(clause, tool):
    if not clause.strip() or _BACKGROUND.match(clause):
        return ""
    if assay_input_fields(clause, tool):
        # A field in a bare list is authoritative, even when it resembles an assay label.
        return clause
    first = clause.strip().split()[0]
    if first.casefold() not in _METRICS and _looks_like_structure(_unquote(first), tool):
        # Names/invalid suffixes following a leading structure remain authoritative.
        return clause

    def replace_context(match):
        token = match.group()
        if token.casefold() in _METRICS | _CONTEXT_WORDS:
            return "语境"
        try:
            _strict_family(token)
        except ValueError:
            return token
        return "语境"

    clause = _TOKENS.sub(replace_context, clause)
    if first.casefold() in tool.exclude_words | _CONTEXT_WORDS | {"please", "assess"}:
        clause = "语境 " + clause
    return clause


class ActivityTargetError(ValueError):
    """The requested prediction target cannot be bound to one supported family."""


def parse_activity_input(payload, tool):
    data = payload if isinstance(payload, Mapping) else {}
    text = data.get("query", "") if isinstance(payload, Mapping) else payload
    if not isinstance(text, str) or len(text) > 65536:
        raise ValueError(_INVALID)
    text = activity_prediction_query(text)
    try:
        query_target = activity_target(text, tool.validate_smiles)
        target = data["target"] if "target" in data else query_target
        if target is not None or "target" in data:
            _strict_family(target)
        if query_target is not None and _strict_family(query_target) != _strict_family(target):
            raise ValueError("Conflicting structured and query targets")
    except ValueError:
        raise ActivityTargetError("靶点未知或存在歧义，请明确选择 PDE 或 BuChE 靶点。") from None

    if "smiles" in data:
        values = data["smiles"]
        values = [values] if isinstance(values, str) else values
        if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= 100:
            raise ValueError(_INVALID)
        for value in values:
            if (not isinstance(value, str) or not value or not value.isascii() or len(value) > 8192
                    or re.search(r"\s", value)
                    or parse_molecular_smiles("SMILES: " + value, tool) != [value]):
                raise ValueError(_INVALID)
        return text, list(values), target

    return text, activity_structure_values(text, tool, target_present=bool(target)), target


def activity_structure_values(text, tool, *, target_present):
    """Read structural operands only. A tool call must still bind the exact target."""
    # Only context is adapted. Labelled SMILES fields (including quoted suffixes)
    # go byte-for-byte to the stronger shared parser; no lexical truncation.
    expanded = expand_labeled_comparison(text)
    context = prose_sentence_periods(molecular_question_text(expanded), tool.validate_smiles)
    clauses = re.split(r"([\r\n；。;])", context)
    for index in range(0, len(clauses), 2):
        clause = clauses[index]
        marker = _MARKER.search(clause)
        if marker and _wrapped_smiles_field(clause[:marker.start()], clause[marker.end():]) is None:
            tail = clause[marker.end():]
            fields = tail.split(maxsplit=1)
            if (target_present and len(fields) == 2 and fields[0].isascii()
                    and re.match(_TARGET_LABEL, fields[1], re.I)):
                # A separately validated target field bounds the preceding value.
                # Preserve its full token and scan the remaining prose for other inputs.
                clauses[index] = (_molecular_context(clause[:marker.start()], tool)
                    + marker[0] + fields[0] + '；' + _molecular_context(fields[1], tool))
                continue
            if not tail.isascii():
                raise ValueError(_INVALID)
        clauses[index] = (
            _molecular_context(clause[:marker.start()], tool) + clause[marker.start():]
            if marker else _molecular_context(clause, tool)
        )
    values = parse_molecular_smiles("".join(clauses), tool)
    if expanded != text:
        # A structure list establishes the operands only. Do not silently
        # discard an unsupported field requested alongside the prediction.
        from src.agent.contracts.property_ranking_request import supported_columns
        if not supported_columns(_ACTIVITY_ENDPOINTS.sub(' ', expanded), structures=values):
            raise ValueError("请核对该批次要求的预测字段。")
    return values
