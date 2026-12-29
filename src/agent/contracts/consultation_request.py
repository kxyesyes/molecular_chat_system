"""Select requests for read-only intent classification."""
import re


def unbound_molecular_question(query, *, profile_tools=()):
    """Offer interpretation when a molecular analysis family was inferred without a molecular input."""
    from src.agent.contracts.activity_training_request import requests_activity_training
    from src.agent.scientific_session.decision_inputs import has_explicit_molecule
    from src.agent.scientific_session.web_requirements import external_operation_requested, named_analysis_tools
    from src.target_identifiers import target_mentions
    # The profile compiler also recognizes individual endpoints. Preserve
    # other requested work, but do not require a second vocabulary match.
    families = set(named_analysis_tools(query)).union(profile_tools)
    return (bool(families) and families <= {'activity_predictor', 'admet_predictor', 'property_calculator',
                                            'drug_likeness_assessment'}
            and not has_explicit_molecule(query)
            and (families == {'activity_predictor'} or not target_mentions(query))
            and not (external_operation_requested(query) or requests_activity_training(query)))


def mentions_assay_concentration(query):
    """An endpoint and a concentration justify reviewing a rejected activity request."""
    return (re.search(r'(?<![a-z0-9_])(?:[IE]C(?:50|₅₀)|K[di])(?![a-z0-9_])', query, re.I | re.ASCII) is not None
            and re.search(r'\d\s*[fpnumμµ]?M\b', query, re.I | re.ASCII) is not None)


_TOOL_USE_ZH = r'(?:运行|使用|执行|调用)(?:任何|所有)?(?:科学|科研)?工具'
_TOOL_USE_EN = r'(?:run|use|execute|call)\s+(?:any\s+)?(?:scientific\s+)?tools(?:\s+or\s+predictions)?'
TOOL_USE = re.compile(rf'{_TOOL_USE_ZH}|{_TOOL_USE_EN}', re.I)
_NO_TOOLS = re.compile(
    rf'(?:请)?(?:不要|不|禁止|无需){_TOOL_USE_ZH}|'
    rf'(?:please\s+)?(?:do\s+not|don[’\x27]t|never)\s+{_TOOL_USE_EN}', re.I)


_QUOTED = re.compile(r'''"[^"]*"|“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|«[^»]*»|(?<!\w)'[^']*'(?!\w)|`[^`]*`''')


def quoted_passages(query):
    return (match[0][1:-1] for match in _QUOTED.finditer(query))


def unquoted_text(query):
    """Text outside quoted examples, without joining words across a quote."""
    return _QUOTED.sub(' ', query)


def tool_free_consultation_requested(query):
    if not isinstance(query, str):
        return False
    # Quoted examples are objects of the request, including their punctuation.
    query = _QUOTED.sub('_', query)
    return any(
        _NO_TOOLS.fullmatch(clause.strip()) for clause in re.split(
            r'[，,；;。!?！？\n]|\.(?=\s|$)', query))
