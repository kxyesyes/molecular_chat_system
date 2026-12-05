"""Source and operation boundaries for local retrieval and publication discovery."""
import re

from src.agent.planning.request_parsing import (
    CONTROLLED_ACTION, LOOKUP_ACTION, SCIENTIFIC_EXECUTION_ACTION, external_operation_requested, positive_intent_text,
    request_clauses, web_action_clauses,
)


NEXT_READ_ACTION = re.compile(r'[？?。!！；;，,]\s*(?:然后|接着|另外|同时|再|并且?|and then|then|also)\s*'
                          r'(?P<new>(?:请)?\s*(?:计算|预测|评估|检查|查询|检索|查找|生成|保存|训练|对接|'
                          r'提交|运行|启动|calculate|predict|evaluate|check|search|generate|run|submit).*)$',
                          re.I | re.S)
READ_CONDITION = re.compile(r'条件|如果|假设|假如|只有|若|\b(?:if|unless|assuming)\b', re.I)
_EXISTING = re.compile(r'(?:只|仅)(?:根据|用|使用|看|读|基于|依据)?(?:已有|现有|缓存|记录|刚才|刚刚|上面|本次清单)|'
                       r'(?:请勿|不要|别|不必|不用|无需|禁止|不得|不)(?:再|重新|额外)?(?:联网|查|刷新|搜|检索|请求)|'
                       r'\b(?:only (?:use |using )?(?:existing|cached)|without (?:fetching|refreshing|searching)|'
                       r"(?:do not|don't|no) (?:fetch|refresh|search|look up|retriev))", re.I)


_LOCAL_CORPUS = re.compile(r'(?:本地)?知识库|(?<![a-z0-9_])(?:(?:the\s+)?local\s+)?'
                           r'(?:RAG|knowledge\s+base)(?![a-z0-9_])', re.I)
_PUBLICATION_SOURCE = re.compile(r'文献|论文|期刊|同行评审|一手证据|原始研究|'
                                 r'\b(?:literature|papers?|publications?|peer[ -]reviewed|primary studies|PubMed|Europe PMC)\b', re.I)


def names_local_corpus(positive):
    return bool(_LOCAL_CORPUS.search(positive))


def publication_source_named(query):
    return bool(_PUBLICATION_SOURCE.search(positive_intent_text(query))) and publication_search_in_scope(query)


def existing_only_requested(question):
    return bool(_EXISTING.search(question))


def independent_read_clause(question):
    """Separate two explicit imperatives before presenting the read subject to Pi."""
    match = NEXT_READ_ACTION.search(question)
    if match and not READ_CONDITION.search(question[:match.start()]):
        return question[:match.start()], match['new']
    return question, ''


def publication_search_in_scope(question):
    positive = positive_intent_text(question)
    if names_local_corpus(positive) or external_operation_requested(question) or independent_read_clause(question)[1]:
        return False
    if sum(bool(re.search(LOOKUP_ACTION, clause, re.I)) for clause in web_action_clauses(positive)) > 1:
        return False
    if existing_only_requested(question):
        if not _PUBLICATION_SOURCE.search(positive):
            return False
        for clause in request_clauses(question):
            prohibition = _EXISTING.search(clause)
            if prohibition:
                # Only the exact excluded corpus can narrow this prohibition. Any other
                # restriction, including an additional offline clause, still applies.
                excluded = clause[prohibition.end():].strip(' \t\n\r。.!！?？,，;；')
                if '联网' in prohibition[0] or not _LOCAL_CORPUS.fullmatch(excluded):
                    return False
    return not re.search(r'(?:^|[。；;，,？?\n]|并且?|再|然后|同时|\b(?:and|then|also)\b)\s*'
                         r'(?:(?:请|再|并|然后|帮我|帮忙|给我|继续|please\b)\s*)*'
                         + '(?:' + SCIENTIFIC_EXECUTION_ACTION + '|' + CONTROLLED_ACTION.pattern + ')', positive, re.I)
