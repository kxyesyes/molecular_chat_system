"""Bind a read-only row identity to the numbered table the user is viewing."""
import re
from html import escape

from src.agent.contracts.displayed_row import ORDINAL, descriptor_positions, has_prediction_row, ordinal_number
from .property_comparison import descriptor_context


TABLES = {'properties': '性质表', 'cards': '生成卡片', 'preflight': '对接预检清单'}
_SOURCE = {'properties': r'性质表|性质清单|性质那份|property table',
           'cards': r'(?:生成)?卡片|生成|cards?', 'preflight': r'(?:对接)?预检(?:清单)?|preflight'}
_ORDINAL = re.compile(r'第\s*(' + ORDINAL + r')')
_ACTION = re.compile(r'计算|预测|运行|执行|提交|开始|保存|重算|对接(?!预检)|calculate|predict|submit', re.I)
_CANCEL = re.compile(r'\s*(?:取消|算了|不用了|cancel)[。.!！]?\s*', re.I)


def row_read_requested(question, pending=None):
    if pending and _CANCEL.fullmatch(question):
        return True
    if table_action_requested(question):
        return False
    if pending and any(re.fullmatch(r'\s*(?:我指的是|我是说|就看|用)?(?:' + pattern +
                                    r')(?:那份|那一份|里的|的)?[。.!！]?\s*', question, re.I)
                       for pattern in _SOURCE.values()):
        return True
    if not (_ORDINAL.search(question) and re.search(r'SMILES|结构式|哪个分子|哪种分子', question, re.I)):
        return False
    # A complete identity answer cannot deliver a second clause. Preserve the original
    # request for semantic resolution even if its next operation has no known verb.
    body = question.strip().rstrip('。.!！?？')
    if re.search(r'[。!?！？；;\n]|—{1,2}', body):
        return False
    from src.agent.scientific_session.web_requirements import external_operation_requested
    return not external_operation_requested(question)


def table_action_requested(question):
    return _ACTION.search(question) is not None


def has_row_reference(question):
    return bool(_ORDINAL.search(question) or has_prediction_row(question))


def named_row_tables(question):
    return [key for key, pattern in _SOURCE.items() if re.search(pattern, question, re.I)]


def pending_table_catalog(question, pending, owner):
    """Offer only the row and table names awaiting clarification, never new actions."""
    from src.agent.scientific_session.web_requirements import external_operation_requested
    if (not isinstance(pending, dict) or pending.get('session_id') != owner or _CANCEL.fullmatch(question)
            or re.search(r'换批|新的一批|(?:生成|设计)(?:一个|一份|一批|一些)?新|\b(?:generate|design) new\b', question, re.I)
            or _ACTION.search(question) or external_operation_requested(question)):
        return {}
    return {key: {'field': 'identity', 'positions': pending['position'],
                  'pending_position': pending['position'], 'table_name': TABLES[key]}
            for key in pending['identities']}


def owned_tables(projection, preflight, references, pointer):
    owner = projection.session_id
    rows, batches = {}, {}
    batch = descriptor_context(projection.history, owner).get('batch_property_evidence')
    if batch:
        from .property_rows import table_identity
        rows['properties'] = {i: (row['smiles'], True) for i, row in enumerate(batch['rows'], 1)}
        batches['properties'] = table_identity(batch)
    if pointer and references:
        view = references.get(pointer, session_id=owner)
        if view:
            rows['cards'] = {i: (r['candidate']['canonical_smiles'], True)
                             for i, r in enumerate(view['ordered_candidates'], 1)}
            batches['cards'] = pointer['revision']
    if preflight and preflight.owner == owner and preflight.rows:
        rows['preflight'] = {ordinal: (item.get('canonical_smiles') or raw, item['ok'])
                             for ordinal, raw, item in preflight.rows}
        batches['preflight'] = (preflight.pdb, tuple(preflight.inputs))
    return rows, batches


def read_molecular_row(projection, preflight, references, pointer, *, selected_table=None,
                       selected_position=None, read_question=None):
    question, owner = read_question or projection.query, projection.session_id
    previous = projection.history[-1] if projection.history else {}
    pending = previous.get('row_read_pending')
    if not isinstance(pending, dict) or pending.get('session_id') != owner:
        pending = None
    if (selected_position is None and not (pending and selected_table in pending['identities'])
            and not row_read_requested(question, pending)):
        return None
    if pending and _CANCEL.fullmatch(question):
        projection._retain_acknowledged_results()
        return {'status': 'completed', 'content': '已取消这次序号选择。'}
    pointer = pointer or (pending and pending['pointer'])
    rows, batches = owned_tables(projection, preflight, references, pointer)
    named = named_row_tables(question)
    ordinal = _ORDINAL.search(question)
    if len(_ORDINAL.findall(question)) > 1:
        return {'status': 'partial', 'content': '请指定一个要读取的原表编号。'}
    if selected_position is not None:
        ordinals = list(rows.get(selected_table, ()))
        try:
            asked = descriptor_positions(question, len(ordinals), ordinals=ordinals) or (
                [ordinal_number(ordinal[1])] if ordinal else [])
        except ValueError:
            asked = []
        if (asked != [selected_position] or named and named != [selected_table]
                or not named and len(rows) > 1 and not pending):
            return {'status': 'partial', 'content': '请核对原表名称和显示序号。', 'awaiting_read_clarification': True}
        position = selected_position
    elif ordinal and question[:ordinal.start()].rstrip().endswith('倒数'):
        tables = [rows[key] for key in named if key in rows] if named else rows.values()
        offset = ordinal_number(ordinal[1])
        numbers = {list(table)[-offset] for table in tables if 0 < offset <= len(table)}
        if len(numbers) > 1:
            return {'status': 'partial', 'content': '请指定要按显示顺序读取的清单。'}
        position = next(iter(numbers), 0)
    else:
        position = ordinal_number(ordinal[1]) if ordinal else pending['position']
    sources = [selected_table] if selected_table else named
    if not pending and len(rows) < 2 and not (sources and sources[0] in rows):
        return None
    projection._retain_acknowledged_results()
    identities = {key: values[position] for key, values in rows.items() if position in values}
    if pending and not ordinal and (batches != pending['batches'] or identities != pending['identities']):
        return {'status': 'partial', 'content': '清单已经变化，请按当前列表重新指定序号。'}
    if not sources and len(identities) == 1:
        sources = list(identities)
    if not identities or len(sources) == 1 and sources[0] not in identities:
        return {'status': 'partial', 'content': '清单里没有对应的序号，请核对原编号。'}
    if len(sources) != 1:
        projection.entry['row_read_pending'] = dict(session_id=owner, position=position,
            identities=identities, batches=batches, pointer=pointer)
        return {'status': 'partial', 'content': f'第 {position} 项是指' + '、'.join(TABLES[k] for k in identities) + '中的哪一份？'}
    smiles, valid = identities[sources[0]]
    smiles = escape(smiles).replace('`', r'\`')
    label = 'SMILES' if valid else '未通过预检的原始输入'
    return {'status': 'completed' if valid else 'partial',
            'content': f'{TABLES[sources[0]]}第 {position} 项的{label}：{smiles}。'}
