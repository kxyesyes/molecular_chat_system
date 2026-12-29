"""Reverse-target input and display constraints; never grant scientific execution."""
import re


def has_reverse_input(message):
    """Recognize complete short structures without treating ordinary prose as input."""
    from src.agent.utils.validators import InputValidator
    if InputValidator().analyze_molecular_input(message).potential_smiles:
        return True  # Invalid explicit candidates still require input validation.
    try:
        return bool(reverse_subjects(message))
    except ValueError:
        return False


def reverse_prediction_candidate(message):
    """A molecule and reverse analysis may need Pi review, never authorize a run."""
    from src.agent.scientific_session.web_requirements import named_analysis_tools
    return 'reverse_target_predictor' in named_analysis_tools(message) and has_reverse_input(message)


def reverse_molecular_input_query(message):
    """Recognize reverse-action and display boundaries, not molecular suffixes.

    The complete structure before this boundary still passes the strict
    parser. A bare structure and a labelled field keep their suffixes.
    """
    from src.agent.tools.molecular_input import _MARKER
    if len(message.split(maxsplit=1)) == 2 and not _MARKER.search(message):
        # Match the Web subject selector's sentence boundary in free prose.
        message = message.rstrip().rstrip('?!')
    message = re.sub(r'(SMILES\s*[:：=][ \t]*[^\s\u4e00-\u9fff，。；！？]+)[ \t]+'
                     r'(?=(?:做|进行|运行)\s*(?:反向寻靶|反向靶点预测|反向预测靶点)'
                     r'(?=[，,。;；!?！？\s]|$))', r'\1;', message, flags=re.I)
    return re.sub(r'，(?=(?:列出|展示|显示)\s*(?:排名第[一1]|第[一1]名)的'
                  r'(?:候选)?靶点(?:[，,;；。]|$))', ';', message)


def reverse_subjects(message):
    """Use the tool's whole-input parser for admission and ranking readback."""
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.agent.tools.molecular_input import MolecularInputMissing, parse_molecular_smiles

    try:
        return parse_molecular_smiles(reverse_molecular_input_query(message), BaseMolecularTool('web-input', ''))
    except MolecularInputMissing:
        return []


def requested_reverse_count(message, *, targets_only=False):
    """Parse an explicit display limit. Never infer permission to start a new ranking."""
    counts = list(re.finditer(
        r'前\s*([0-9一二三四五六七八九十百]+)'
        r'(?=\s*(?:个\s*)?(?:的\s*)?(?:(?:最相似的?)?(?:候选)?靶点|候选(?=及其|以及|和|[，,。！？;；]|$)|目标|排名|结果|行|名|$|[，,。！？;；]))|'
        r'\btop\s*(one|two|three|four|five|six|seven|eight|nine|ten|[0-9]+)\b'
        r'(?=\s*(?:targets?|candidates?|results?|ranks?|$|[,;.!?]))', message, re.I))
    def forbidden(match):
        prefix = re.split(r'[，,;；。.!?！？\n]|\b(?:and|but|then)\b|并且|然后|但是?',
                          message[:match.start()], flags=re.I)[-1]
        negated = re.search(r"不要|不用|不是|不只|不仅|别|勿|无需|\binstead\s+of\b|\b(?:not|never|don['’]t)\b", prefix, re.I)
        postfix_negated = re.match(
            r'\s*(?:个)?\s*(?:的\s*)?(?:最相似的?)?(?:候选)?(?:靶点)?\s*(?:不要|不用|无需|别|勿)\s*(?:列出|展示|显示)|'
            r'\s*(?:targets?\s*)?(?:(?:are|is|should|must)\s*)?not\s+(?:be\s+)?(?:requested|wanted|shown|displayed)\b',
            message[match.end():], re.I)
        return bool(negated or postfix_negated)
    counts = [match for match in counts if not forbidden(match)]
    target_counts = [match for match in counts if re.match(
        r'\s*(?:个\s*)?(?:的\s*)?(?:(?:最相似的?)?(?:候选)?靶点|目标|targets?)',
        message[match.end():], re.I)]
    if target_counts or targets_only:
        counts = target_counts
    if len(counts) != 1:
        return None
    word = ''.join(value or '' for value in counts[0].groups()).casefold()
    names = ('一', '二', '三', '四', '五', '六', '七', '八', '九', '十')
    english = ('one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten')
    number = int(word) if word.isascii() and word.isdigit() else (
        names.index(word) + 1 if word in names else english.index(word) + 1 if word in english else 0)
    if not 1 <= number <= 10:
        return None
    return number
