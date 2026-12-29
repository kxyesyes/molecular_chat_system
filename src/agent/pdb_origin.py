"""Read-only PDB polymer-source consultation."""
import re


# Only identify possible inputs here. A four-character token alone says
# nothing about whether the user wants a polymer source lookup.
_ENTRY = re.compile(r'(?<![A-Za-z0-9_./-])(?:(PDB(?:\s+ID)?\s*[:：=]?\s*))?'
                    r'([0-9][A-Za-z0-9]{3})(?![A-Za-z0-9_/-])', re.I | re.ASCII)


def entry_references(text):
    """A PDB label disambiguates entries that resemble years, masses or concentrations."""
    return [m for m in _ENTRY.finditer(text)
            if m[1] or not re.fullmatch(r'\d+(?:Da|[fpnum]?M)?', m[2], re.I)]


def origin_candidate(question, history, session_id):
    """Bind one supplied entry or the last owned record, never a model-supplied ID."""
    from src.agent.planning.request_parsing import positive_intent_text
    matches = entry_references(question)
    evidence = history[-1].get('pdb_origin_evidence') if history else None
    if not isinstance(evidence, dict) or not session_id or evidence.get('session_id') != session_id:
        evidence = None
    if not matches:
        if not evidence:
            return None
        # This only offers a local record. Pi reviews the whole question,
        # including whether a score is being discussed or work requested.
        if re.search(r'\bPDB(?:\s+ID)?\s*[:：=]?\s*[0-9]', question, re.I | re.ASCII):
            return None
        return evidence['pdb_id'], evidence
    ids = {m[2].upper() for m in matches}
    if len(ids) != 1 or matches[0][0] not in positive_intent_text(question):
        return None
    pdb_id = ids.pop()
    return pdb_id, evidence if evidence and evidence['pdb_id'] == pdb_id else None


def _human_origin_statement(entities):
    taxa = {taxid for entity in entities for _, taxid in entity['organisms']}
    if all(entity['organisms'] for entity in entities) and taxa == {9606}:
        return '已返回聚合物的来源均为人。'
    if all(entity['organisms'] for entity in entities) and 9606 not in taxa:
        return '已返回聚合物的来源均不是人。'
    return '结构包含不同或未确认的聚合物来源；需要结合具体链确认目标蛋白的物种。'


def answer_pdb_origin(pdb_id, view, *, evidence, session_id, fetch):
    """Resolve only the proposed read. This path cannot create a docking task."""
    incomplete = view == 'missing_docking_inputs'
    if evidence:
        entities = evidence['entities']
    elif not fetch:
        message = '当前未启用外部检索，本次未查询结构来源。'
        if incomplete:
            message += '本次未执行对接。'
        return {'content': message, 'status': 'not_calculated'}
    else:
        from src.target_search.remote_clients import BoundedJsonClient, RcsbClient, RemoteSourceError
        try:
            with BoundedJsonClient(operation_timeout=15, timeout=(3, 5), max_attempts=2) as http:
                entities = RcsbClient(http).lookup_entry_origins(pdb_id)
        except RemoteSourceError:
            message = f'暂时无法核实 PDB {pdb_id} 的结构来源，请稍后重试。'
            if incomplete:
                message += '本次未执行对接。'
            return {'content': message, 'status': 'partial'}
    lines = [f'[{pdb_id} 的 RCSB PDB 记录](https://www.rcsb.org/structure/{pdb_id})中的聚合物来源：']
    for entity in entities:
        names = '、'.join(f'{name}（分类号 {taxid}）' for name, taxid in entity['organisms'])
        lines.append(f"- {entity['entity_id']}：{names or '未提供物种信息'}。")
    if view in ('human', 'score_limits'):
        lines.append(_human_origin_statement(entities))
    if view == 'score_limits':
        lines.append('不能仅凭对接评分直接确定人源靶点活性；还需核对具体蛋白和物种，并进行相应实验验证。本次未执行对接。')
    if incomplete:
        lines.append('请在分子对接页面提供受体结构文件、配体结构，以及对接盒中心和大小。'
                     'PDB 编号本身不是已准备的受体文件；本次未执行对接。')
    return {'content': '\n'.join(lines), 'status': 'partial',
            'evidence': {'session_id': session_id, 'pdb_id': pdb_id, 'entities': entities}}
