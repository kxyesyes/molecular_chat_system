import pytest

from src.agent.tools.target_database_tool import TargetDatabaseTool


QUERY = '查询 UniProt: P02768 和 UniProt: P01308 的蛋白功能和实验结构。'


def target(accession, function):
    return dict(uniprot_id=accession, source='UniProt', source_record_id=accession,
                source_url=f'https://www.uniprot.org/uniprotkb/{accession}/entry',
                gene_symbol={'P02768': 'ALB', 'P01308': 'INS'}[accession],
                function=function, organism='Homo sapiens', recommended_structures=[dict(
                    structure_id='1AO6' if accession == 'P02768' else '4INS',
                    source='RCSB_PDB', structure_type='experimental', method='X-RAY DIFFRACTION')])


@pytest.mark.parametrize('first,second,status,first_text,second_text', [
    ('resolved', 'resolved', 'completed', 'Function A.', 'Function B.'),
    ('resolved', 'missing_annotation', 'partial', 'Function A.', '未返回功能注释'),
    ('resolved', 'not_found', 'partial', 'Function A.', '未找到匹配记录'),
    ('resolved', 'unavailable', 'partial', 'Function A.', '暂时不可用'),
    ('resolved', 'exception', 'partial', 'Function A.', '暂时不可用'),
    ('resolved', 'wrong_accession', 'partial', 'Function A.', '无法核对'),
    ('not_found', 'resolved', 'partial', '未找到匹配记录', 'Function B.'),
    ('not_found', 'unavailable', 'partial', '未找到匹配记录', '暂时不可用'),
    ('wrong_accession', 'wrong_accession', 'partial', '无法核对', '无法核对'),
    ('resolved', 'structures_unavailable', 'partial', 'Function A.', 'Function B.'),
])
def test_web_shows_each_requested_accession_with_its_own_outcome(
        monkeypatch, tmp_path, first, second, status, first_text, second_text):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from pi_web_support import make_web_handler, run_web_turn

    calls = []
    class Service:
        def search_targets(self, accession, *, include_function):
            calls.append((accession, include_function))
            response = first if accession == 'P02768' else second
            if response == 'exception':
                raise OSError('fixture unavailable')
            if response == 'wrong_accession':
                other = 'P01308' if accession == 'P02768' else 'P02768'
                return dict(status='resolved', results=[target(other, 'Wrong assignment.')])
            if response in {'not_found', 'unavailable'}:
                return dict(status=response, results=[])
            function = 'Function A.' if accession == 'P02768' else 'Function B.'
            row = target(accession, '' if response == 'missing_annotation' else function)
            if response == 'structures_unavailable':
                row.update(recommended_structures=[], structure_evidence_status='unavailable')
                return dict(status='partial', results=[row])
            return dict(status='resolved', results=[row])

    tool = TargetDatabaseTool()
    monkeypatch.setattr(tool, '_get_service', lambda organism=None: Service())
    handler = make_web_handler([tool], SQLiteAgentStateStore(tmp_path / 'batch.sqlite'))
    history = []
    complete, _ = run_web_turn(handler, QUERY, session='batch-functions', history=history,
                               result_format='summary_details_v1')
    assert calls == [('P02768', True), ('P01308', True)]
    assert len(handler.web_results[-1].tool_results) == 1
    content = complete['content']
    first_at = content.index('P02768')
    second_at = content.index('P01308')
    assert first_text in content[first_at:second_at] and second_text in content[second_at:], content
    assert content.count('Function A.') <= 1 and 'Wrong assignment.' not in content
    assert complete['status'] == status
    assert '单一靶点' not in content and 'internal_error' not in content
    if second == 'structures_unavailable':
        assert 'P01308 的实验结构查询暂时不可用' in content
    assert all('target_function_evidence' not in item for item in history)
