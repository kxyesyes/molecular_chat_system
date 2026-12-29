"""Read-only, current-rank-bound authoritative identity/structure continuation.

No coordinate download, cache mutation, molecular preparation or docking grant.
Provider transports are trusted server dependencies, never browser arguments.
"""
from copy import deepcopy
from html import escape
import re

from src.agent.scientific_session.decision_bounds import validate_json
from src.target_search.authoritative_resolver import AuthoritativeTargetResolver
from src.target_search.exact_name import ExactTargetNameResolver
from src.target_search.remote_clients import (
    AlphaFoldClient, BoundedJsonClient, RcsbClient, RemoteSourceError, UniProtClient,
    _is_uniprot_accession, _resolve_organism,
)


def _failure(reason):
    return dict(status='unavailable', reason=reason, ranked_record=None, target=None,
                mapping_evidence=None, structures=[], input_ready=False, docking_started=False)


class _OneOperation:
    """All existing providers share this read's original deadline and species."""
    def __init__(self, http, organism, taxon):
        self.http, self.organism, self.taxon = http, organism, taxon
        self.deadline = http._begin_operation()
        self.accession = None

    def _begin_operation(self):
        return self.deadline

    def _remaining_time(self, source, deadline):
        return self.http._remaining_time(source, self.deadline)

    def request_json(self, source, method, url, **kwargs):
        kwargs['_deadline'] = self.deadline
        self._remaining_time(source, self.deadline)
        result = self.http.request_json(source, method, url, **kwargs)
        self._remaining_time(source, self.deadline)
        validate_json(result, max_bytes=1_000_000, reason='invalid_response')
        if source == 'RCSB_PDB' and url == RcsbClient.GRAPHQL_URL:
            self._check_structure_species(result)
        return result

    def _check_structure_species(self, payload):
        # Normalization keeps one display organism; check ALL source taxa of
        # every matching entity before that information is lost. Other complex
        # entities are not the queried target and do not replace its identity.
        for entry in payload['data']['entries']:
            for entity in entry['polymer_entities']:
                identifiers = entity.get('rcsb_polymer_entity_container_identifiers')
                references = identifiers.get('reference_sequence_identifiers') if type(identifiers) is dict else None
                if type(references) is not list:
                    # Unmapped partners are not target evidence. The existing
                    # normalizer still rejects missing mappings for requested IDs.
                    continue
                if any(type(item) is dict and item.get('database_name') == 'UniProt'
                       and item.get('database_accession') == self.accession for item in references):
                    organisms = entity['rcsb_entity_source_organism']
                    if not organisms or any(
                            item.get('ncbi_scientific_name') != self.organism
                            or type(item.get('ncbi_taxonomy_id')) is not int
                            or item['ncbi_taxonomy_id'] != self.taxon for item in organisms):
                        raise RemoteSourceError('RCSB_PDB', 'invalid_response', retryable=False)


def resolve_ranked_structures(boundary, context, *, session_id, http=None):
    """Resolve rank one from owned evidence; never accept a client target string.

    A supplied transport is borrowed. The default is request-owned and always
    closed. Source revalidation brackets the complete provider read. Unmapped
    source identifiers are not silently replaced by a name search.
    """
    owned = http is None
    try:
        ranked = boundary.resolve(context, session_id=session_id, rank=1)
        if ranked is None:
            return _failure('rank_source_unavailable')
        row = ranked['record']
        organism, taxon = _resolve_organism(row['organism'])
        # The normalized legacy record may retain a name key even when the
        # raw producer supplied target_uniprot_id. Never discard that identity.
        supplied = [row[key] for key in ('target_chembl_id', 'target_uniprot_id')
                    if row.get(key) not in (None, '')]
        identifier = supplied[0] if supplied else row['target_identifier']
        is_name = not supplied and re.fullmatch(r'name-sha256:[0-9a-f]{64}', identifier) is not None
        if (len(supplied) > 1 or not is_name and not (type(identifier) is str
                and identifier.isascii() and _is_uniprot_accession(identifier.upper()))):
            return _failure('identifier_mapping_required')
        if http is None:
            http = BoundedJsonClient()
        operation = _OneOperation(http, organism, taxon)
        mapping = None
        if is_name:
            mapped = ExactTargetNameResolver(operation).resolve(row['target_name'], organism)
            if mapped['status'] != 'resolved':
                return _failure('exact_mapping_unavailable')
            accession = mapped['target']['uniprot_id']
            mapping = mapped['mapping_evidence']
        else:
            accession = identifier.upper()
        operation.accession = accession
        # Reuse the existing authoritative target-search path with explicit
        # species, not a shared Human-default service's mutable configuration.
        resolver = AuthoritativeTargetResolver(UniProtClient(operation),
            RcsbClient(operation), AlphaFoldClient(operation))
        resolved = resolver.resolve(accession, organism).to_dict()
        operation._remaining_time('UniProt', operation.deadline)
        if resolved['status'] != 'resolved':
            return _failure('structure_provider_unavailable')
        target, structures = resolved['target'], resolved['structures']
        if (target['uniprot_id'] != accession or target['organism'] != organism
                or any(item.get('organism') != organism for item in structures)):
            return _failure('identity_mismatch')
        if boundary.resolve(context, session_id=session_id, rank=1) != ranked:
            return _failure('rank_source_unavailable')
        output = dict(status='resolved', reason='authoritative', ranked_record=ranked,
            target=target, mapping_evidence=mapping, structures=structures,
            input_ready=False, docking_started=False)
        validate_json(output, max_bytes=128 * 1024, reason='invalid_response')
        operation._remaining_time('UniProt', operation.deadline)
        return deepcopy(output)
    except Exception:
        return _failure('ranked_structure_unavailable')
    finally:
        if owned and http is not None:
            try:
                http.close()
            except Exception:
                # Cleanup is part of this read's success boundary. Never let a
                # transport exception escape to the legacy socket/log handler,
                # or publish an otherwise successful rank context after it.
                return _failure('ranked_structure_unavailable')


def references_rank(message):
    """Recognize references needing a guard without authorizing a lookup."""
    ranked_row = re.search(r'排名第|排行第|第[一二三四五六七八九十0-9]+(?:名|个)[^，,；;。.!！?？\n]*?靶点|'
                           r'\brank(?:ed)?\s*(?:one|first|1)\b|\btop\s*1\b', message, re.I)
    if (re.search(r'反向寻靶|反向靶点预测|reverse.target', message, re.I)
            and not ranked_row):
        # A fresh ranking request still goes through the normal molecular-input
        # and negation/routing checks. Merely saying "排名" is not a reference.
        return False
    ranked_structure = (re.search(r'排名|排行|第(?:一|1)名|\brank(?:ed)?\b|\btop\s*1\b', message, re.I)
                        and re.search(r'结构|受体|对接|structure|receptor|dock', message, re.I))
    return bool(ranked_structure or ranked_row and re.search(r'靶点|target', message, re.I))


def _text(value):
    value = escape(str(value))
    return ''.join(f'&#{ord(c)};' if c in '|`*_[\\]#' else ' ' if c in '\r\n' else c for c in value)


def rank_identity_problem(query, ranked):
    from src.target_search.remote_clients import _is_uniprot_accession
    from src.agent.contracts.target_request import UNSUPPORTED_TARGET_SPECIES
    identifiers = {token.upper() for token in re.findall(r'[A-Za-z0-9]+', query) if _is_uniprot_accession(token.upper())}
    taxa = {organism for organism, pattern in (
        ('homo sapiens', r'人源|人类|\bhuman\b|\bhomo sapiens\b|\b9606\b'),
        ('mus musculus', r'小鼠|鼠源|\bmouse\b|\bmus musculus\b|\b10090\b')) if re.search(pattern, query, re.I)}
    if re.search(r'(?<![a-z])(?:' + UNSUPPORTED_TARGET_SPECIES + r')(?![a-z])', query, re.I):
        return {'content': '请核对排名记录中的原始物种。', 'status': 'partial'}
    if identifiers or taxa:
        row = ranked['record'] if ranked else {}
        if ((taxa and taxa != {str(row.get('organism')).casefold()})
                or identifiers - {row.get('target_uniprot_id'), row.get('target_identifier')}):
            return {'content': '指定的物种或 UniProt 编号与排名记录不一致，请明确要看的靶点。', 'status': 'partial'}
    return None


def read_first_rank_structures(history, *, session_id, enable_tools, boundary, refresh=False):
    unavailable = dict(status='partial', content='排名证据不可用：需要本会话中仍有效的反向寻靶排名。', context=None)
    if boundary is None or type(history) is not list or not history or type(history[-1]) is not dict:
        return unavailable
    context = history[-1].get('reverse_target_evidence')
    cached = history[-1].get('ranked_structure_record')
    if (not refresh and isinstance(cached, dict) and cached.get('version') == 1 and context
            and isinstance(cached.get('ranked_record'), dict)
            and boundary.resolve(context, session_id=session_id, rank=1) == cached['ranked_record']):
        result = cached
    elif not enable_tools:
        return dict(status='partial', content='工具已关闭，未查询排名靶点结构，也未启动对接。', context=None)
    else:
        result = resolve_ranked_structures(boundary, context, session_id=session_id)
    if result['status'] != 'resolved':
        if result['reason'] == 'rank_source_unavailable':
            return unavailable
        return dict(status='partial', content='排名证据对应的靶点/物种尚不能唯一核实，或权威结构来源暂不可用。请明确靶点标识并核对物种；未启动对接。', context=None)
    target, ranked = result['target'], result['ranked_record']
    accession = target['uniprot_id']
    lines = [f"原排名第 1：{_text(ranked['record']['target_name'])}；物种：{_text(target['organism'])}。",
        f'已核实标识：[UniProt {accession}](https://www.uniprot.org/uniprotkb/{accession}/entry)。',
        '这只是原二维结构相似度排名的结构检索续接，不是实验靶点确认或活性结论。', '']
    mapping = result['mapping_evidence']
    if mapping is not None:
        lines.extend([f"名称映射来源：UniProt，entry version {_text(mapping['entry_version'])}；精确匹配 {_text(mapping['matched_name'])}。",
                      '映射响应摘要：' + _text(mapping['response_digest']), ''])
    if result['structures']:
        lines.extend(['| 结构 | 来源/类型 | 方法 | 分辨率 Å |', '|---|---|---|---|'])
        for structure in result['structures']:
            label = _text(structure['structure_id'])
            source_label = 'RCSB PDB' if structure['source'] == 'RCSB_PDB' else structure['source']
            lines.append(f"| [{label}]({structure['source_url']}) | {_text(source_label)} / {_text(structure['structure_type'])} | "
                         f"{_text(structure.get('method') or '未提供')} | {_text(structure.get('resolution') if structure.get('resolution') is not None else '未提供')} |")
    else:
        lines.append('权威来源此次未返回可用结构；不能据此宣称已获得受体。')
    lines.extend(['', '对接状态：未启动。结构条目不等于已准备的受体或口袋；仍需核实链/构象与化学完整性、参考配体和口袋、配体三维结构及当前任务审批。',
                  '原始 trace：' + _text(ranked['context']['trace_id']),
                  '原始证据摘要：' + _text(ranked['context']['result_digest'])])
    content = '\n'.join(lines)
    if boundary.resolve(context, session_id=session_id, rank=1) != ranked:
        return unavailable
    record = dict(result, version=1)
    return dict(status='succeeded', content=content, context=deepcopy(context), record=record)
