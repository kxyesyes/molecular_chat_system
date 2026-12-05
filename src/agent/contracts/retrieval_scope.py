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
_PUBLIC_PROVIDER = r'(?<![A-Za-z0-9_])(?:PubMed|Europe\s+PMC)(?![A-Za-z0-9_])'
_PUBLICATION_SOURCE = re.compile(r'文献|论文|期刊|同行评审|一手证据|原始研究|'
                                 r'\b(?:literature|papers?|publications?|peer[ -]reviewed|primary studies)\b|' + _PUBLIC_PROVIDER, re.I)


# The generic molecule-index lookup is a supported local alias. A qualifier
# naming another database cannot bind that alias, even when a second clause names it.
_LOCAL_MOLECULAR_INDEX = (
    r'(?:检索|搜索|查找|查询)\s*(?:本地\s*)?数据库'
    r'(?=\s*(?:中|里|内|的|类似|相似|分子|化合物))(?=[^;；。]{0,16}(?:分子|化合物))|'
    r'\b(?:search|find|look up)\s+(?:in\s+)?(?:the\s+)?(?:local\s+)?database\b'
    r'(?=\s+(?:for\s+[^.;]{0,24}|(?:similar\s+)?)(?:molecules?|compounds?)\b)'
)
_DATABASE_REFERENCE = re.compile(
    rf'(?P<local>{_LOCAL_CORPUS.pattern}|{_LOCAL_MOLECULAR_INDEX})|'
    rf'(?P<public>{_PUBLIC_PROVIDER}(?:\s*(?:数据库|databases?\b))?)|'
    r'(?P<unbound>数据库|\bdatabases?\b)', re.I)


def database_sources(positive):
    """Bind named sources, keeping every unrecognized database distinct from an available connector."""
    return {mention.lastgroup for mention in _DATABASE_REFERENCE.finditer(positive)}


def unresolved_database_scope(positive):
    sources = database_sources(positive)
    return 'unbound' in sources or len(sources) > 1


def publication_source_named(query):
    return bool(_PUBLICATION_SOURCE.search(positive_intent_text(query))) and publication_search_in_scope(query)


def existing_only_requested(question):
    return bool(_EXISTING.search(question))


def _retrieval_restrictions_allow(question, other_corpus):
    """A prohibition can name the other corpus without blocking the requested one."""
    for clause in request_clauses(question):
        for prohibition in _EXISTING.finditer(clause):
            excluded = clause[prohibition.end():].strip(' \t\n\r。.!！?？,，;；')
            if '联网' in prohibition[0] or not other_corpus.fullmatch(excluded):
                return False
    return True


def local_retrieval_in_scope(question):
    return (database_sources(positive_intent_text(question)) == {'local'}
            and _retrieval_restrictions_allow(question, re.compile(_PUBLIC_PROVIDER, re.I)))


def independent_read_clause(question):
    """Separate two explicit imperatives before presenting the read subject to Pi."""
    match = NEXT_READ_ACTION.search(question)
    if match and not READ_CONDITION.search(question[:match.start()]):
        return question[:match.start()], match['new']
    return question, ''


def retrieval_operations_in_scope(question, *, topic_reply=False):
    """Check for independent operations without treating a scientific topic as an action."""
    positive = positive_intent_text(question)
    if external_operation_requested(question) or independent_read_clause(question)[1]:
        return False
    if sum(bool(re.search(LOOKUP_ACTION, clause, re.I)) for clause in web_action_clauses(positive)) > 1:
        return False
    # Pi decides whether a standalone reply fills the pending topic. A title
    # may start with a scientific verb; a later independent command still matters.
    boundary = r'[。；;，,？?\n]|并且?|再|然后|同时|\b(?:and|then|also)\b'
    if not topic_reply:
        boundary = '^|' + boundary
    return not re.search(r'(?:' + boundary + r')\s*'
                         r'(?:(?:请|再|并|然后|帮我|帮忙|给我|继续|please\b)\s*)*'
                         + '(?:' + SCIENTIFIC_EXECUTION_ACTION + '|' + CONTROLLED_ACTION.pattern + ')', positive, re.I)


def publication_search_in_scope(question, *, topic_reply=False):
    positive = positive_intent_text(question)
    if database_sources(positive) - {'public'}:
        return False
    if existing_only_requested(question):
        if not _PUBLICATION_SOURCE.search(positive):
            return False
        if not _retrieval_restrictions_allow(question, _LOCAL_CORPUS):
            return False
    return retrieval_operations_in_scope(question, topic_reply=topic_reply)
