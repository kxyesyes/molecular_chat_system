"""Shared whole-structure parsing for scientific tools and optimization seeds."""
from dataclasses import dataclass
import re
from typing import Any


_MARKER = re.compile(r'(?<![A-Za-z0-9_])SMILES\s*(?:[:：=]|是|为)[ \t]*', re.I)
_FIELD_END = re.compile(r'[\r\n；。;]')
ASSAY_ENDPOINT = re.compile(r'(?<![a-zA-Z0-9_])p?IC(?:50|₅₀)(?![a-zA-Z0-9_])|半数抑制浓度', re.I)
_ENDPOINT_UNITS = re.compile(r'(?:\([pnuµμm]?M\)|（[pnuµμm]?M）)\Z')
_PDB_REFERENCE = re.compile(
    r'(?:\bPDB\s*(?:ID\s*[:：]?\s*)?|\bRCSB\b[^，。；\r\n]{0,80}?结构\s*)'
    r'(?P<id>[0-9][A-Za-z0-9]{3})(?![A-Za-z0-9])', re.I)
_INVALID = 'SMILES 无效或缺失；请提供完整结构，使用换行或分号分隔，不会提取片段替代。'
# English subject–auxiliary inversion can put a standalone first-person
# pronoun in an otherwise unlabeled structure list. Only disambiguate the
# pronoun in prose. Explicit fields, standalone I and iodine in a list stay intact.
_FIRST_PERSON = re.compile(r'\b(?i:can|could|may|might|should|would|will|shall|do|did)[ \t]+I(?=[ \t]+[a-z]{2,}\b)')
_INLINE_PROSE_WRAPPERS = (('(', ')'), ('（', '）'))
_PROSE_WORDS = frozenset({
    'please', 'for', 'and', 'the', 'of', 'in', 'on', 'with', 'from', 'this', 'that',
    'smiles', 'qed', 'logp', 'tpsa', 'hbd', 'hba', 'admet', 'pic50', 'ic50',
})


_LIST_JOIN = re.compile(r'[ \t]*(?:和|与|、|\band\b)[ \t]*', re.I)
_LIST_VALUE = re.compile(r'[\x21-\x7e]+')
_LIST_END = re.compile(r'[ \t]*(的|对|\b(?:for|against)\b)', re.I)


def expand_labeled_comparison(text):
    """Expose full labelled list members to the same parser as separate fields.

    Only the field boundaries change. Retain the surrounding request for
    independent validation of targets, operations and additional structures.
    """
    marker = _MARKER.search(text)
    if not marker or text[:marker.start()].rstrip().endswith('（'):
        return text
    pos = marker.end()
    members = []
    while value := _LIST_VALUE.match(text, pos):
        members.append(value[0])
        pos = value.end()
        join = _LIST_JOIN.match(text, pos)
        if not join:
            break
        pos = join.end()
    else:
        return text
    boundary = _LIST_END.match(text, pos)
    if len(members) < 2 or not boundary:
        return text
    separator = ' ' if boundary[1] == '的' else '；'
    return text[:marker.end()] + '；SMILES: '.join(members) + separator + text[boundary.start(1):]


class MolecularInputUnavailable(ValueError):
    """Validation could not run; not a diagnosis of the supplied structure."""


class MolecularInputMissing(ValueError):
    """Nonempty supported text contains no molecular candidates."""


class MolecularInputInvalid(ValueError):
    """A complete candidate failed validation, without exposing its content."""

    def __init__(self, position, count):
        super().__init__(_INVALID)
        self.position = position
        self.count = count


@dataclass(frozen=True)
class ParsedMolecularInput:
    """One validated input and the RDKit results produced at that boundary."""

    smiles: str
    molecule: Any
    canonical_smiles: str


def _is_prose_word(value, tool):
    # SMILES is case-sensitive: ON/IN/OF are structures, on/in/of are prose.
    return (value.casefold() in tool.exclude_words | _PROSE_WORDS
            and not (value.isupper() and tool._is_plausible_smiles_lexeme(value)))


def prose_sentence_periods(text, validate_smiles, *, terminal_only=False):
    """Recognize a sentence boundary without choosing an operation or dropping later text."""
    clauses = re.split(r"([\r\n；。;])", text)
    start = len(clauses) - 1 if terminal_only else 0
    boundary = r"(?=\s*\Z)" if terminal_only else r"(?=\s|$)"
    for index in range(start, len(clauses), 2):
        clause = clauses[index]
        # Explicit fields and structure-leading batch entries remain authoritative.
        if '.' not in clause:
            continue
        first = re.match(r"\s*([A-Za-z]{2,})\s", clause)
        if not first or _MARKER.search(clause) or validate_smiles(first[1]):
            continue
        # Only remove a single separated period after a complete molecule.
        # Internal dots, invalid suffixes and additional sentences stay visible.
        clauses[index] = re.sub(r"(?<=\s)(\S+)\." + boundary,
            lambda m: m[1] if validate_smiles(m[1]) else m[0], clause)
    return "".join(clauses)


def measurement_input_text(text, parser=None):
    """Disambiguate a terminal sentence period without changing the original request or a labelled field."""
    if not text.rstrip().endswith('.'):
        return text
    from src.system.molecular_input import BaseMolecularTool
    parser = parser or BaseMolecularTool('measurement_inputs', '')
    return prose_sentence_periods(text, parser.validate_smiles, terminal_only=True)


def molecular_question_text(text):
    """Ignore terminal prose punctuation, never repair a labeled or standalone field."""
    end = text.rstrip()
    if _MARKER.search(text) or not end.endswith(('?', '!')):
        return text
    # A single sentence mark can delimit prose. Repeated parsing must
    # never peel a malformed suffix off a molecular token one mark at a time.
    if end[:-1].rstrip().endswith(('?', '!', '.')):
        return text
    last_field = _FIELD_END.split(end)[-1].strip()
    if not re.search(r'[\s\u4e00-\u9fff]', last_field):
        return text
    return end[:-1]


def molecular_message_text(text):
    """Apply the same field boundaries to each sentence in a free-form message."""
    if _MARKER.search(text):
        return text
    parts = re.split(r'(?<=[?!])(?=\s+[^\s?!])', text)
    return ''.join(molecular_question_text(part) for part in parts)


def _looks_like_structure(value, tool):
    # English copula inside a sentence only. IS and standalone fields stay intact.
    if value in ('Is', 'is') or _is_prose_word(value, tool):
        return False
    if not re.search(r'[A-Za-z]', value):
        return False
    # Keep an entire malformed candidate, not just its valid prefix. A capital
    # first letter alone (Please/Calculate) is not evidence of molecular input.
    return (tool._is_plausible_smiles_lexeme(value)
            or bool(re.match(
                r'^(?:[BCNOPSFI]{2}|(?:Cl|Br)(?=[BCNOPSFIbcnops0-9()[\]])'
                r'|[BCNOPSFIbcnops][0-9()[\]=#@+\-]|\[)', value)))


def _unwrap_inline_prose_structure(value, tool):
    """Remove one prose-only wrapper around an inline SMILES candidate.

    A user commonly writes ``乙醇(CCO)`` or ``乙醇（CCO）``.  The wrappers
    are not part of the SMILES field; only remove them when the complete
    inner value already looks like a plausible structure.  This deliberately
    leaves malformed suffixes such as ``(CCO)broken`` untouched so the whole
    input contract still rejects them instead of repairing a fragment.
    """
    candidate = _unquote(value)
    for opening, closing in _INLINE_PROSE_WRAPPERS:
        if (candidate.startswith(opening) and candidate.endswith(closing)
                and len(candidate) > len(opening) + len(closing)):
            inner = candidate[len(opening):-len(closing)]
            if _looks_like_structure(inner, tool):
                return inner
    return candidate


def parse_molecular_smiles(text, tool, *, prose_pattern=None):
    """Return every validated input SMILES as text for legacy callers."""
    return [
        parsed.smiles
        for parsed in parse_molecular_inputs(
            text, tool, prose_pattern=prose_pattern
        )
    ]


def _wrapped_smiles_field(prefix, tail):
    """Return the entire explicitly labelled value and the prose outside its full-width wrapper."""
    if not prefix.rstrip().endswith('（'):
        return None
    value, closing, prose = tail.partition('）')
    if not closing:
        return None
    if re.match(r'[A-Za-z0-9_]', prose):
        raise ValueError(_INVALID)
    return _unquote(value.strip()), prose


def parse_molecular_inputs(text, tool, *, prose_pattern=None, question=False):
    """Return every full input SMILES or reject the batch; never repair/drop one.

    Labels establish authoritative fields. Otherwise conservative whole tokens
    support legacy analysis prompts and newline-joined evidence bindings.
    Whitespace/name/CXSMILES extensions within a field are deliberately unsupported.
    An optional domain phrase pattern applies only to prose, not explicit fields.
    A chat question may start with a delimited list followed by prose. Raw
    tool payloads and labelled fields always keep their original boundaries.
    """
    values = _input_fields(text, tool, prose_pattern, question=question)
    return _validate_fields(values)


def contiguous_input_list(text, count):
    """A failed batch can be corrected only when the fields form one literal list."""
    from src.system.molecular_input import BaseMolecularTool
    try:
        values = _input_fields(text, BaseMolecularTool('input_list', ''), None, question=True)
    except ValueError:
        return False
    if len(values) != count or count < 2:
        return False
    end = 0
    for value in values:
        start = text.find(value, end)
        if start < 0 or not value:
            return False
        if end and not _LIST_JOIN.fullmatch(text[end:start].replace(',', '、').replace('，', '、')):
            return False
        end = start + len(value)
    return True


def identifier_alternative(text, issue, identifiers):
    """Recheck all bare fields when one failed field may have another role.

    The caller still needs an independent role decision and must agree on
    every remaining structure. A labelled field is never an identifier.
    """
    from src.system.molecular_input import BaseMolecularTool

    if _MARKER.search(text) or issue.count < 2 or not identifiers:
        return None
    parser = BaseMolecularTool('identifier_review', '')
    try:
        fields = _input_fields(molecular_message_text(text), parser, None, question=True)
        if len(fields) != issue.count or fields[issue.position - 1] not in identifiers:
            return None
        identifier = fields.pop(issue.position - 1)
        if parser.validate_smiles(identifier):
            return None
        _validate_fields(fields)
    except ValueError:
        return None
    return identifier, tuple(fields)


def replace_invalid_input(text, tool, replacement):
    """Replace one rejected field, preserving all other inputs in their original order."""
    values = _input_fields(text, tool, None)
    try:
        _validate_fields(values)
    except MolecularInputInvalid as exc:
        index = exc.position - 1
    else:
        return None
    # A malformed ring can be a substring of an earlier valid molecule. Walk
    # the fields in source order, then verify the entire edited input again.
    end = 0
    for value in values[:index + 1]:
        start = text.index(value, end)
        end = start + len(value)
    if not values[index]:
        return None
    revised = text[:start] + replacement + text[end:]
    values[index] = replacement
    if [item.smiles for item in parse_molecular_inputs(revised, tool)] != values:
        return None
    return revised, index + 1, values


def leading_question_list(text, tool):
    """Split complete input slots from prose without choosing the requested operation."""
    head = _FIELD_END.split(text, maxsplit=1)[0]
    members = []
    start = 0
    for delimiter in re.finditer(r'[、，]|,[ \t]+', head):
        part = head[start:delimiter.start()].strip()
        fields = _LIST_JOIN.split(part)
        if any(field and not _LIST_VALUE.fullmatch(field) for field in fields):
            break
        if len(members) >= 2 and _is_prose_word(part, tool):
            break
        members.extend(fields)
        start = delimiter.end()
    # Require a separate prose clause, never a name or CXSMILES extension.
    # Retain empty and malformed slots, even before the first valid structure.
    tail = head[start:].lstrip()
    if (len(members) < 2 or not re.match(r'[\u4e00-\u9fff]|[^\W_]+,?[ \t]+\S', tail)
            or not any(_looks_like_structure(value, tool) for value in members)):
        return [], text
    # A plain introductory word belongs to the existing prose parser. Tokens
    # with structural punctuation remain complete fields even if malformed.
    if members[0].isalpha() and not _looks_like_structure(members[0], tool):
        return [], text
    return members, text[start:]


def _input_fields(text, tool, prose_pattern, *, question=False):
    if not isinstance(text, str) or not text.strip() or len(text) > 65536:
        raise ValueError(_INVALID)
    text = expand_labeled_comparison(text)
    # A single-letter candidate label before an explicit field is not an atom.
    text = re.sub(r'(?<![A-Za-z0-9_])[A-Z](?=\s*的\s*SMILES\s*(?:[:：=]|是|为))', '', text)
    markers = list(_MARKER.finditer(text))
    if markers:
        def prose_values(part):
            return _bare_values(part, tool, prose_pattern, question=question)

        values = prose_values(text[:markers[0].start()])
        for index, marker in enumerate(markers):
            end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
            field_text = text[marker.end():end]
            if index + 1 < len(markers):
                field_text = re.sub(r'\s+(?:和|与|and)\s*$', '', field_text, flags=re.I)
            # A full-width parenthesis can wrap the labelled field in Chinese
            # prose; SMILES itself uses ASCII parentheses, so this delimiter
            # cannot terminate an internal branch.
            wrapped = _wrapped_smiles_field(text[:marker.start()], field_text)
            if wrapped is not None:
                value, prose = wrapped
                values.append(value)
                values.extend(prose_values(prose))
                continue
            # A Chinese comma separates the labeled field from the following
            # clause; inspect that clause for further structures as usual.
            fields = re.split(r'[\r\n；。，;]|\.[ \t]+(?=[\u4e00-\u9fff])',
                              field_text, maxsplit=1)
            value, remainder = _labeled_field_value(fields[0].strip(), tool)
            values.append(value)
            if remainder:
                values.extend(prose_values(remainder))
            if len(fields) > 1:
                values.extend(prose_values(fields[1]))
    else:
        members, prose = leading_question_list(text, tool) if question else ([], text)
        if members:
            prose = prose_sentence_periods(prose, tool.validate_smiles, terminal_only=True)
        values = [_unquote(field) for field in members]
        values.extend(_bare_values(prose, tool, prose_pattern, question=question))
    if not values:
        raise MolecularInputMissing(_INVALID)
    if len(values) > 100:
        raise ValueError(_INVALID)
    return values


def _validate_fields(values):
    # No heuristic fallback: these tools must have real structure validation.
    try:
        from rdkit import Chem, rdBase
    except ImportError:
        raise MolecularInputUnavailable('RDKit 不可用，无法验证 SMILES。') from None
    try:
        params = Chem.SmilesParserParams()
        params.parseName = False
        params.allowCXSMILES = False
    except Exception:
        raise MolecularInputUnavailable('SMILES 校验暂不可用。') from None
    parsed_values = []
    for position, value in enumerate(values, 1):
        # SMILES is printable ASCII. Some RDKit builds accept a valid prefix
        # before a Unicode suffix, so RDKit success alone cannot prove complete
        # consumption of an authoritative field. Never calculate that prefix.
        if not value or len(value) > 8192 or re.search(r'[^\x21-\x7e]', value):
            raise MolecularInputInvalid(position, len(values))
        try:
            with rdBase.BlockLogs():
                mol = Chem.MolFromSmiles(value, params)
            valid = mol is not None and bool(mol.GetNumAtoms())
        except Exception:
            raise MolecularInputUnavailable('SMILES 校验暂不可用。') from None
        if not valid:
            raise MolecularInputInvalid(position, len(values))
        try:
            canonical = Chem.MolToSmiles(mol, canonical=True)
        except Exception:
            raise MolecularInputUnavailable('SMILES 校验暂不可用。') from None
        if not canonical:
            raise MolecularInputInvalid(position, len(values))
        parsed_values.append(
            ParsedMolecularInput(
                smiles=value,
                molecule=mol,
                canonical_smiles=canonical,
            )
        )
    return tuple(parsed_values)


def _labeled_field_value(value, tool):
    """Read a labeled SMILES followed by a Chinese request clause.

    Users commonly write ``SMILES: CCO 的 ADMET 风险``.  The Chinese ``的``
    clause is prose outside the labeled structure field, but arbitrary ASCII
    suffixes such as ``SMILES: CCO invalid_suffix`` must remain strict and be
    rejected by the full-field validator below.
    """
    candidate = _unquote(value.strip())
    separator = re.search(r'\s+(?:(?:的|是否为|是否符合)(?=\s|[\u4e00-\u9fff]|Lipinski\b)|做(?=\s*ADMET\s*预测(?:\s|$)))', candidate, re.I)
    if separator:
        prefix = candidate[:separator.start()].strip()
        suffix = candidate[separator.end():].strip()
        if suffix and _looks_like_structure(prefix, tool):
            # A boundary ends this field, not the user's list of structures.
            return prefix, candidate[separator.start():]
    return candidate, ''


# In unlabelled prose Han, kana and Hangul can abut an ASCII identifier.
# These letters are delimiters only here, never inside a labelled SMILES.
_PROSE_LETTERS = r'\u3041-\u3096\u30a1-\u30fa\u4e00-\u9fff\uac00-\ud7a3'
_PROSE_TOKEN = re.compile(rf'[^\s{_PROSE_LETTERS}，！？：、]+')


def assay_input_fields(fragment, tool):
    """Preserve every slot in a bare list, including endpoint-shaped invalid input."""
    if not ASSAY_ENDPOINT.search(fragment):
        return ()
    fields = _LIST_JOIN.split(fragment.strip())
    if not all(_PROSE_TOKEN.fullmatch(field) for field in fields):
        return ()
    labels = [ASSAY_ENDPOINT.fullmatch(_ENDPOINT_UNITS.sub('', field)) for field in fields]
    if (any(labels) and (len(fields) == 1 or any(
            not label and _looks_like_structure(field, tool) for field, label in zip(fields, labels)))):
        return fields
    return ()


def _bare_values(text, tool, prose_pattern=None, *, question=False):
    values = []
    # Only suppress identifiers explicitly associated with a PDB source;
    # labeled SMILES fields are parsed separately and remain authoritative.
    text = _PDB_REFERENCE.sub(lambda match: match.group()[:match.start('id') - match.start()]
                              + ' ' * len(match.group('id')), text)
    text = _FIRST_PERSON.sub(lambda m: m[0][:-1], text)
    for fragment in _FIELD_END.split(text):
        fragment = fragment.strip()
        if not fragment:
            continue
        if slots := assay_input_fields(fragment, tool):
            values.extend(slots)
            continue
        first = fragment.split()[0]
        if _is_prose_word(fragment, tool):
            continue
        phrases = list(prose_pattern.finditer(fragment)) if prose_pattern else []
        for phrase in phrases:
            # Inspect the raw boundary so an attached malformed suffix
            # cannot disappear during tokenization.
            suffix = _PROSE_TOKEN.match(fragment, phrase.end())
            if suffix and suffix.group() not in ('.', '!', '?'):
                raise ValueError(_INVALID)
        if phrases and phrases[0].start() == 0:
            # A domain phrase can lead a supported request, but must not hide
            # arbitrary suffixes or borrow context across authoritative fields.
            rest = fragment[phrases[0].end():].strip()
            if not rest or rest in ('.', '!', '?'):
                continue
            if re.match(r'^for[ \t]+', rest, re.I):
                values.append(_unquote(re.sub(r'^for[ \t]+', '', rest, flags=re.I)))
            else:
                values.append(fragment)
            continue
        structure_leading = _looks_like_structure(_unquote(first), tool)
        # Standalone batch fields are authoritative even with illegal suffixes.
        # A structure-leading ASCII field with spaces is not a molecule name.
        if (not re.search(rf'[{_PROSE_LETTERS}]', fragment)
                and (len(fragment.split()) == 1
                     or structure_leading)):
            values.append(_unquote(fragment))
            continue
        for token in _PROSE_TOKEN.finditer(fragment):
            if any(phrase.start() <= token.start() < phrase.end()
                   and (token.end() <= phrase.end()
                        or fragment[phrase.end():token.end()] in ('.', '!', '?'))
                   for phrase in phrases):
                continue
            if any(token.start() < phrase.end() and token.end() > phrase.start() for phrase in phrases):
                raise ValueError(_INVALID)
            # Only a comma between prose tokens is punctuation. Keep labelled
            # fields, trailing delimiters and attached suffixes authoritative.
            raw = token.group()
            if raw.endswith(',') and fragment[token.end():token.end() + 1].isspace():
                raw = raw[:-1]
            # IC50 can resemble an unclosed iodine-carbon ring. Distinguish
            # the assay label in prose only. Never drop a field or list member.
            if question and raw != fragment and ASSAY_ENDPOINT.fullmatch(_ENDPOINT_UNITS.sub('', raw)):
                continue
            value = _unwrap_inline_prose_structure(raw, tool)
            if _looks_like_structure(value, tool):
                values.append(value)
    return values


def _unquote(value):
    if len(value) >= 2 and (value[0], value[-1]) in (
            ('“', '”'), ('‘', '’'), ('「', '」'), ('『', '』'), ('«', '»')):
        return value[1:-1]
    if value.startswith(('"', "'", '`')):
        if len(value) < 2 or value[-1] != value[0]:
            raise ValueError('SMILES 引号未闭合；请提供完整结构。')
        return value[1:-1]
    return value
