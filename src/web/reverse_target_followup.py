"""Server-only ranked receipt references; never recover authority from prose.

Every read checks an owned persisted checkpoint and the current attached producer.
Pointers are socket-local bookkeeping, not HTTP capabilities. This module neither
resolves target names nor executes tools; provider/chat wiring is a separate gate.
"""
from contextlib import closing
from copy import deepcopy
from html import escape
import json
import re

from src.agent.contracts import ObservationStatus, ToolProvenance, ToolResult
from src.agent.evidence.ledger import EvidenceLedger
from src.agent.scientific_session.decision_bounds import validate_json
from src.agent.persistence.scientific_references import _source
from src.reverse_target.receipt import validate_prediction_observation


_TOOL = 'reverse_target_predictor'
_POINTER = {'schema_version', 'session_id', 'trace_id', 'observation_id', 'step_id',
            'source_version', 'evidence_id', 'result_digest', 'current_source'}
_PAYLOAD = {'success', 'message', 'data', 'formatted', 'error', 'elapsed_ms',
            'warnings', 'evidence', 'artifacts', 'quality', 'status', 'provenance'}


def _identity(value):
    return type(value) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', value) is not None


def _bounded(value):
    validate_json(value, max_bytes=128 * 1024, reason='rank_source_unavailable')


def _canonical(value):
    _bounded(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _checkpoint_value(checkpoint, run, trace):
    if (checkpoint['tool_name'] != _TOOL or checkpoint['status'] != 'succeeded'
            or checkpoint['workflow_version'] != run['workflow_version']
            or checkpoint['error_json'] is not None):
        raise ValueError('rank_source_unavailable')
    raw = checkpoint['output_json']
    if type(raw) is not str or len(raw.encode('utf-8')) > 128 * 1024:
        raise ValueError('rank_source_unavailable')
    value = json.loads(raw)
    _bounded(value)
    if (type(value) is not dict or set(value) != _PAYLOAD
            or value['success'] is not True or value['status'] != 'succeeded'
            or value['error'] is not None or value['artifacts'] != []
            or type(value['quality']) is not dict or value['quality'].get('validated') is not True
            or value['quality'].get('step_id') != checkpoint['step_id']
            or type(value['warnings']) is not list
            or any(type(w) is not str for w in value['warnings'])):
        raise ValueError('rank_source_unavailable')
    provenance = ToolProvenance.from_dict(value['provenance'])
    if (provenance.tool_name != _TOOL or provenance.tool_version != checkpoint['tool_version']
            or provenance.input_digest != checkpoint['input_hash']
            or provenance.demo_mode or provenance.fallback_used
            or value['quality'].get('demo_mode') or value['quality'].get('fallback_used')
            or (provenance.output_digest is not None
                and provenance.output_digest != EvidenceLedger.output_digest(value['data']))):
        raise ValueError('rank_source_unavailable')
    result = ToolResult(tool_name=_TOOL, success=True, message=value['message'], data=value['data'],
        formatted=value['formatted'], elapsed_ms=value['elapsed_ms'], warnings=value['warnings'],
        evidence=value['evidence'], quality=value['quality'], status=ObservationStatus.SUCCEEDED,
        provenance=provenance)
    evidence_id = EvidenceLedger(trace).register_tool_result(checkpoint['step_id'],
        checkpoint['input_hash'], result, binding_proof=value['quality'].get('binding_proof'))
    if evidence_id != value['quality'].get('evidence_id'):
        raise ValueError('rank_source_unavailable')
    # The complete raw/normalized receipt codec rejects edits before rank reuse.
    digest = validate_prediction_observation(value['data'], value['evidence'])
    if digest is None:
        raise ValueError('rank_source_unavailable')
    receipt_entry = next(v for v in value['evidence'] if 'prediction_receipt' in v)
    return value, digest, receipt_entry['input_smiles']


def source_progress(boundary):
    """Read the existing producer's snapshot without starting prediction or initialization."""
    tool = getattr(boundary, 'reverse_tool', None)
    if not callable(getattr(tool, 'source_status', None)):
        return {'content': '反向寻靶数据源状态暂不可用，无法估计剩余时间。', 'status': 'partial'}
    status = tool.source_status()
    if status['state'] == 'loading':
        verified, total = status['verified_rows'], status['total_rows']
        progress = f'已校验 {verified}/{total} 条。' if total else '正在准备校验。'
        return {'content': f'反向寻靶数据源仍在校验。{progress}无法预计剩余时间；校验完成后可重新发起预测。',
                'status': 'partial'}
    if status['state'] == 'ready':
        return {'content': '反向寻靶数据源校验已完成，可以重新发起预测；本次未运行预测。',
                'status': 'completed'}
    return {'content': '反向寻靶数据源暂不可用，无法预计恢复时间；本次未运行预测。',
            'status': 'partial'}


class RankedReverseEvidence:
    def __init__(self, store, reverse_tool):
        self.store, self.reverse_tool = store, reverse_tool

    def _read(self, trace, session):
        if not _identity(trace) or not _identity(session):
            raise ValueError('rank_source_unavailable')
        with closing(self.store._connect()) as connection, connection:
            connection.execute('BEGIN')
            run, _, _, latest, version = _source(connection, trace, session)
            checkpoints = [item for item in latest.values() if item['tool_name'] == _TOOL]
            if len(checkpoints) != 1:
                raise ValueError('rank_source_unavailable')
            checkpoint = checkpoints[0]
            value, digest, smiles = _checkpoint_value(checkpoint, run, trace)
            current = self.reverse_tool.validate_current_observation(
                value['data'], value['evidence'], input_data=smiles)
            pointer = dict(schema_version=1, session_id=session, trace_id=trace,
                observation_id=checkpoint['id'], step_id=checkpoint['step_id'], source_version=version,
                evidence_id=value['quality']['evidence_id'], result_digest=digest, current_source=current)
            _bounded(pointer)
            return pointer, value

    def capture(self, result, *, session_id):
        try:
            if (type(result) is not dict or result.get('status') not in {'completed', 'partial'}
                    or type(result.get('success')) is not bool
                    or (result['status'] == 'completed' and result['success'] is not True)):
                return None
            sequence = result.get('tool_result_sequence')
            if type(sequence) is not list or len(sequence) > 32:
                return None
            observations = [v for v in sequence if type(v) is dict and v.get('tool_name') == _TOOL]
            if len(observations) != 1:
                return None
            live = observations[0]
            _bounded(live)
            pointer, stored = self._read(result.get('trace_id'), session_id)
            expected = dict(step_id=pointer['step_id'], tool_name=_TOOL, **stored)
            if _canonical(live) != _canonical(expected):
                return None
            # Reject source/owner changes while validating the live projection.
            if self._read(pointer['trace_id'], session_id)[0] != pointer:
                return None
            return deepcopy(pointer)
        except Exception:
            return None

    def _current(self, context, session_id, *, subject=None):
        _bounded(context)
        if (type(context) is not dict or set(context) != _POINTER
                or type(context['schema_version']) is not int or context['schema_version'] != 1
                or not _identity(session_id) or context['session_id'] != session_id):
            raise ValueError('rank_source_unavailable')
        pointer, value = self._read(context['trace_id'], session_id)
        if _canonical(pointer) != _canonical(context):
            raise ValueError('rank_source_unavailable')
        if subject is not None:
            from src.agent.candidate_evidence_followup import _canonical as canonical_smiles
            # Only the verified query structure owns the ranking, never a hit ligand.
            original = next(v['input_smiles'] for v in value['evidence'] if 'prediction_receipt' in v)
            identity = canonical_smiles(subject)
            if not identity or identity != canonical_smiles(original):
                raise ValueError('rank_subject_mismatch')
        return pointer, value

    def matches_input(self, context, *, session_id, subject):
        """Check the original input without rendering or exposing any ranking rows."""
        if not subject:
            return False
        try:
            self._current(context, session_id, subject=subject)
            return True
        except Exception:
            return False

    def resolve(self, context, *, session_id, rank=1):
        try:
            if type(rank) is not int or not 1 <= rank <= 10:
                return None
            pointer, value = self._current(context, session_id)
            if rank > len(value['data']):
                return None
            record = value['data'][rank - 1]
            resolved = deepcopy(dict(context=pointer, rank=rank, record_count=len(value['data']),
                                     source_row_index=record['row_index'], record=record))
            if self._current(context, session_id)[0] != pointer:
                return None
            return resolved
        except Exception:
            return None

    def render_prefix(self, context, *, session_id, count, concise=False, include_sources=False, subject=None):
        try:
            if type(count) is not int or not 1 <= count <= 10:
                return None
            pointer, value = self._current(context, session_id, subject=subject)
            rows = value['data']
            if not rows:
                lines = [
                    '反向寻靶：未找到满足阈值的靶点匹配。',
                    '',
                    '来源：ChEMBL 本地完整指纹来源，Morgan/MACCS 二维结构相似度。',
                    '这表示本次检索没有命中当前阈值，不代表分子没有生物学靶点；可尝试调整相似度阈值或补充其他证据。',
                ]
                if not concise:
                    lines.extend(['', '来源 trace：' + escape(pointer['trace_id']),
                                  '证据摘要：' + escape(pointer['result_digest'])])
                rendered = '\n'.join(lines)
                if self._current(context, session_id)[0] != pointer:
                    return None
                return rendered
            shown = min(count, len(rows))
            def cell(item):
                # Escape HTML and Markdown controls before a chat Markdown sink.
                text = escape(str(item))
                return ''.join(f'&#{ord(c)};' if c in '|`*_[\\]' else ' ' if c in '\r\n' else c
                               for c in text)
            lines = [f'反向寻靶：展示前 {shown} 行；完整证据保留 {len(rows)} 行，顺序与原始评分未改变。', '',
                '来源：ChEMBL 本地完整指纹来源，Morgan/MACCS 二维结构相似度；非实验靶点确认、非结合能、非活性预测。',
                '局限：相似化合物可能具有不同作用谱；物种、测定条件及覆盖度限制仍需核验。', '',
                '| 排名 | 靶点 | 物种 | 综合相似度 | Morgan | MACCS | 匹配分子数 |',
                '|---|---|---|---|---|---|---|']
            if include_sources:
                lines[-2] += ' 支持来源 |'
                lines[-1] += '---|'
            for rank, row in enumerate(rows[:shown], 1):
                fields = [rank, row['target_name'], row['organism'], row['final_similarity'],
                          row['morgan_similarity'], row['maccs_similarity'], row['similar_count']]
                if include_sources:
                    source = row['evidence'].get('source')
                    identifiers = [row[key] for key in ('molecule_chembl_id', 'document_chembl_id')
                                   if row.get(key)]
                    fields.append(' · '.join(filter(None, (source, *identifiers))) or '未记录来源')
                lines.append('| ' + ' | '.join(cell(v) for v in fields) + ' |')
            if shown < len(rows) and rows[shown - 1]['final_similarity'] == rows[shown]['final_similarity']:
                lines.extend(['', '截断处还有综合相似度相同的候选；行序不代表同分候选之间有可靠的优先级。'])
            if concise:
                lines[0] = (f'本次排名只返回 {shown} 个候选靶点。' if count > shown
                            else f'反向寻靶：前 {shown} 个候选靶点')
                lines[2] = '结果是结构相似性线索，不能视为已确认靶点、结合能或活性预测；仍需实验验证。'
            else:
                lines.extend(['', '来源 trace：' + cell(pointer['trace_id']),
                              '证据摘要：' + cell(pointer['result_digest'])])
            rendered = '\n'.join(lines)
            if self._current(context, session_id)[0] != pointer:
                return None
            return rendered
        except Exception:
            return None
