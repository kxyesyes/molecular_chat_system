"""Execute one validated homepage publication search and preserve its displayed records."""

from copy import deepcopy
import html
import re

from src.agent.persistence.redaction import contains_secret_material
from src.agent.scientific_session.decision_execution import settle_owned_call
from src.literature.europe_pmc import EuropePMCClient, fetch_publications
from src.literature.research import select_research_sources
from src.target_search.remote_clients import RemoteSourceError
from .web_business import publication_type_label


async def search_publications(plan, projection, *, worker_owner, check_turn, synthesize, reserve_search=None):
    check_turn()
    if plan.get('delivery') == 'list':
        query = plan['query']
        if plan['primary_only']:
            query = f'({query}) AND PUB_TYPE:research-article NOT PUB_TYPE:review'
        if len(query) > EuropePMCClient.MAX_QUERY_LENGTH:
            return {'content': f'检索式无效，请将关键词缩短到 {EuropePMCClient.MAX_QUERY_LENGTH} 个字符以内再试。',
                    'status': 'not_calculated'}
        if reserve_search is not None:
            reserve_search()
        try:
            result = await settle_owned_call(lambda: fetch_publications(query, limit=5, timeout_seconds=15),
                                             worker_owner=worker_owner)
        except RemoteSourceError as exc:
            if exc.code == 'invalid_request':
                return {'content': f'检索式无效，请将关键词缩短到 {EuropePMCClient.MAX_QUERY_LENGTH} 个字符以内再试。',
                        'status': 'not_calculated'}
            return {'content': '文献检索暂不可用，请稍后重试。', 'status': 'partial'}
        check_turn()
        return projection.paper_list(result)

    search_query = plan['query']
    attempts = []
    interpretations = []
    search_issue = ''
    type_filter = (' AND PUB_TYPE:research-article NOT PUB_TYPE:review'
                   if plan['primary_only'] else '')
    title_abstract_query = re.sub(r'(?:TITLE:)?("[^"]+")',
                                  r'TITLE_ABS:\1', search_query)
    queries = [search_query + type_filter,
               title_abstract_query + type_filter + ' sort_cited:y']
    for candidate_query in queries:
        check_turn()
        if len(candidate_query) > EuropePMCClient.MAX_QUERY_LENGTH:
            search_issue = (f'加入字段和筛选条件后的检索式超过 {EuropePMCClient.MAX_QUERY_LENGTH} 个字符，'
                            '这次检索未发送。可减少关键词后重试。')
            continue
        if reserve_search is not None:
            reserve_search()
        try:
            literature = await settle_owned_call(
                lambda: fetch_publications(candidate_query, limit=10, timeout_seconds=20),
                worker_owner=worker_owner)
        except RemoteSourceError as exc:
            search_issue = ('检索参数无效，请精简关键词后重试。' if exc.code == 'invalid_request'
                            else '文献服务暂不可用，请稍后重试。')
            break
        check_turn()
        sources = select_research_sources(literature['articles'], primary_only=plan['primary_only'])
        source_ids = {source['pmid'] for source in sources}
        candidates = [{'pmid': article['pmid'], 'title': article['title'], 'year': article.get('year'),
                       'types': publication_type_label(article)}
                      for article in literature['articles']
                      if article.get('pmid') in source_ids and isinstance(article.get('title'), str)
                      and not contains_secret_material(article['title'])]
        attempts.append({'search_query': candidate_query, 'hit_count': literature['hit_count'],
                         'sources': deepcopy(sources), 'candidates': candidates})
        if sources:
            interpretation = await synthesize(sources)
            if interpretation and interpretation not in interpretations:
                interpretations.append(interpretation)
    projection.entry['literature_research'] = {'session_id': projection.session_id,
                                                'attempts': attempts}
    heading = ''
    for index, attempt in enumerate(attempts):
        label = '检索式' if index == 0 else '题目和摘要检索并按被引排序'
        heading += (f"{label}：{attempt['search_query']}。Europe PMC 返回 {attempt['hit_count']} "
                    f"条匹配记录；本次检查其中 {len(attempt['sources'])} 篇可用摘要。")
    if plan['primary_only'] and attempts:
        heading += '依据数据库发表类型筛选；未被标记不等于不是原始研究。'
    heading += search_issue
    if interpretations:
        content = heading + '\n\n' + '\n\n'.join(interpretations)
    else:
        links = '、'.join(f"[PubMed {source['pmid']}]({source['url']})"
                          for attempt in attempts for source in attempt['sources'])
        content = (heading + (f'可供核查：{links}。' if links else '')
            + '尚无可核验的摘要解读，未生成机制结论。')
    listed = set()
    candidate_lines = []
    visible_candidates = []
    for attempt in attempts:
        for candidate in attempt['candidates']:
            pmid = candidate['pmid']
            url = f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/'
            if pmid in listed:
                continue
            listed.add(pmid)
            visible_candidates.append(deepcopy(candidate))
            title = html.escape(candidate['title']).replace('[', '［').replace(']', '］').replace('`', r'\`')
            year = candidate['year']
            year_text = f' ({year})' if isinstance(year, str) and re.fullmatch(r'[0-9]{4}', year) else ''
            candidate_lines.append(f'{len(visible_candidates)}. [{title}]({url}){year_text}；PMID {pmid}')
    if candidate_lines:
        projection.entry['literature_research']['candidates'] = visible_candidates
        content += '\n\n候选论文（未逐篇核验）：\n' + '\n'.join(candidate_lines)
    return {'content': content, 'status': 'partial'}
