"""删除始终限于当前用户、当前快照来源，覆盖跨页与失败不重试。"""

import copy
import hashlib
import json
import uuid

import pytest

from src import product_organize as organize
from src import product_organize_deletion as deletion
from src import duplicate_review_jobs as jobs
from src import duplicate_review as review
from src import duplicate_review_exports as exports
from src import result_cleaning as cleaning
from src import article_recognition as recognition
from tests.test_product_organize import complete, data, save_words
from tests.test_duplicate_review import local, product, OWNER, api_client


def selection(job, kind='singles', ids=None, all_filtered=False, exclude_ids=None, status='all'):
    return {'kind': kind, 'ids': ids or [], 'all_filtered': all_filtered, 'exclude_ids': exclude_ids or [], 'status': status,
            'expected_version': organize.job_info(OWNER, job['id'])['summary']['version']}


def preview(job, **kwargs):
    return deletion.preview(OWNER, '删除员', job['id'], str(uuid.uuid4()), selection(job, **kwargs))


def execute(job, prepared):
    return deletion.execute(OWNER, job['id'], prepared['id'], '删除员')


def test_selected_single_deletes_raw_result_and_new_export_keeps_old_file(local):
    _, path, save = local
    save(*data())
    job = complete()
    save_words(job)
    old = organize.export(OWNER, job['id'])
    prepared = preview(job, ids=['3'])
    assert prepared['product_count'] == 1 and prepared['record_count'] == 1 and prepared['tasks'] == ['任务一']
    result = execute(job, prepared)
    assert result['deleted_products'] == 1 and not result['errors']
    assert {row['item_id'] for row in review.catalog(OWNER)} == {'1', '2', '4', '5'}
    assert '独立球鞋' not in path.read_text(encoding='utf-8')
    assert organize.job_info(OWNER, job['id'])['summary']['single_count'] == 2
    current = organize.export(OWNER, job['id'])
    assert old['id'] != current['id'] and exports.download(OWNER, old['id'])[0].exists()
    assert not any(row[2] == '3' for row in organize.export_rows(job['id'], organize.load(OWNER, job['id']), organize.batch_state(OWNER, job['id'])))
    with pytest.raises(FileNotFoundError):
        organize.save_single(OWNER, '甲', job['id'], '3', 'extracted', ['独立球鞋'],
                             organize.text_fingerprint(next(row for row in organize.load(OWNER, job['id'])['documents'] if row['item_id'] == '3')), '')
    assert not jobs.state(OWNER).get('organize_manual')


def test_group_selection_removes_all_members_and_originals(local):
    _, _, save = local
    save(*data())
    job = complete()
    group = organize.group_page(OWNER, job['id'], 1, 10)['items'][0]
    result = execute(job, preview(job, kind='groups', ids=[group['id']]))
    assert (result['deleted_units'], result['deleted_products'], result['deleted_records']) == (1, 2, 2)
    assert organize.group_page(OWNER, job['id'], 1, 10)['total_items'] == 0
    assert organize.job_info(OWNER, job['id'])['summary']['keyword_count'] == 0
    assert len(review.catalog(OWNER)) == 3
    with pytest.raises(FileNotFoundError):
        organize.group_detail(OWNER, job['id'], group['id'], 'items', 1, 20)


def test_all_singles_cross_pages_excludes_exceptions_and_respects_status(local):
    _, _, save = local
    rows = [product(str(i), hashlib.sha256(str(i).encode()).hexdigest()) for i in range(43)]
    save(*rows)
    job = complete()
    single = organize.single_page(OWNER, job['id'], 'all', 3, 20)['items'][-1]
    organize.save_single(OWNER, '甲', job['id'], single['item_id'], 'skipped', [], single['text_fingerprint'], '')
    result = execute(job, preview(job, all_filtered=True, status='pending', exclude_ids=['0']))
    assert result['deleted_products'] == 41
    remaining = {row['item_id'] for row in review.catalog(OWNER)}
    assert remaining == {'0', single['item_id']}
    assert organize.single_page(OWNER, job['id'], 'all', 1, 20)['total_items'] == 2


def test_all_groups_across_pages_and_task_scope_preserves_other_tasks(local):
    _, _, save = local
    save(*[product(f'{i}-{j}', hashlib.sha256(str(i).encode()).hexdigest() + '工厂直销') for i in range(23) for j in range(2)])
    job = complete()
    groups = organize.load(OWNER, job['id'])['groups']
    assert len(groups) == 23
    result = execute(job, preview(job, kind='groups', all_filtered=True, exclude_ids=[groups[-1]['id']]))
    assert result['deleted_units'] == 22 and result['deleted_records'] == 44
    assert len(review.catalog(OWNER)) == 2
    # 同一文件也可能保存不同任务，不能按商品 ID 误删未选择任务的记录。
    save(product('a', '共同商品标题', task='任务一'), product('b', '共同商品标题', task='任务一'), product('a', '共同商品标题', task='任务二'))
    selected = complete(options=review.AnalysisOptions(tasks=['任务一']))
    execute(selected, preview(selected, kind='groups', all_filtered=True))
    assert [(row['item_id'], row['tasks']) for row in review.catalog(OWNER)] == [('a', ['任务二'])]


def test_preview_does_not_delete_invalid_selection_and_changed_version(local):
    _, path, save = local
    save(*data())
    job = complete()
    before = path.read_bytes()
    preview(job, ids=['3'])
    assert path.read_bytes() == before
    for kwargs in ({}, {'ids': ['unknown']}, {'ids': ['3'], 'all_filtered': True}, {'ids': ['3'], 'exclude_ids': ['4']}):
        with pytest.raises((ValueError, cleaning.CleaningConflict)):
            preview(job, **kwargs)
    prepared = preview(job, ids=['3'])
    save_words(job)
    with pytest.raises(cleaning.CleaningConflict, match='变化'):
        execute(job, prepared)
    assert path.read_bytes() == before


def test_changed_original_kept_unrelated_new_records_preserved_and_no_retry(local):
    _, _, save = local
    rows = data()
    save(*rows)
    job = complete()
    prepared = preview(job, ids=['3'])
    rows[2]['商品信息']['商品描述'] += '更新后的原文'
    save(*rows)
    outcome = execute(job, prepared)
    assert outcome['errors'] and outcome['deleted_records'] == 0 and outcome['requires_reanalysis']
    assert execute(job, prepared) == outcome
    assert any(row['item_id'] == '3' for row in review.catalog(OWNER))
    with pytest.raises(cleaning.CleaningConflict, match='重新分析'):
        organize.export(OWNER, job['id'])
    refreshed = complete()
    prepared = preview(refreshed, ids=['3'])
    save(*rows, product('new-item', '后来新增商品'))
    assert execute(refreshed, prepared)['deleted_products'] == 1
    assert any(row['item_id'] == 'new-item' for row in review.catalog(OWNER))


def test_new_duplicate_row_after_preview_is_not_silently_deleted(local):
    _, path, save = local
    rows = data()
    save(*rows)
    job = complete()
    prepared = preview(job, ids=['3'])
    save(*rows, copy.deepcopy(rows[2]))
    before = path.read_bytes()
    assert execute(job, prepared)['errors']
    assert path.read_bytes() == before


def test_local_io_failure_and_partial_group_block_new_export(local, monkeypatch):
    _, path, save = local
    save(product('one', '完全一样的商品文案'))
    other = path.with_name('任务二_full_data.jsonl')
    other.write_text(json.dumps(product('two', '完全一样的商品文案', task='任务二'), ensure_ascii=False)+'\n', encoding='utf-8')
    job = complete()
    prepared = preview(job, kind='groups', all_filtered=True)
    original = recognition._rewrite_lines
    calls = []
    def write(path, lines):
        calls.append(path.name)
        if path.name == other.name:
            raise OSError('隔离模拟文件占用')
        original(path, lines)
    monkeypatch.setattr(recognition, '_rewrite_lines', write)
    outcome = execute(job, prepared)
    assert outcome['errors'] and outcome['requires_reanalysis'] and outcome['deleted_records'] == 1
    assert len(review.catalog(OWNER)) == 1
    assert execute(job, prepared) == outcome and len(calls) == 2
    with pytest.raises(cleaning.CleaningConflict):
        organize.export(OWNER, job['id'])
    # 文件恢复后必须由用户重新预览、重新确认；完成后允许导出空表。
    monkeypatch.setattr(recognition, '_rewrite_lines', original)
    retry = execute(job, preview(job, kind='groups', all_filtered=True))
    assert not retry['errors'] and retry['deleted_records'] == 1
    assert not organize.job_info(OWNER, job['id'])['summary']['requires_reanalysis']
    assert organize.export(OWNER, job['id'])['filename']


def test_previews_are_idempotent_execute_requires_owned_preview_and_unknown_interruption_blocks(local):
    _, path, save = local
    save(*data())
    job = complete()
    token, wanted = str(uuid.uuid4()), selection(job, ids=['3'])
    first = deletion.preview(OWNER, '甲', job['id'], token, wanted)
    assert deletion.preview(OWNER, '甲', job['id'], token, wanted) == first
    with pytest.raises(FileNotFoundError):
        deletion.execute(OWNER, job['id'], str(uuid.uuid4()), '甲')
    before = path.read_bytes()
    def unknown(state):
        state['organize_deletions'][token]['status'] = 'executing'
        state['organize_batches'][job['id']]['delete_active'] = token
    jobs.mutate(OWNER, unknown)
    with pytest.raises(cleaning.CleaningConflict, match='不会自动重复删除'):
        execute(job, first)
    with pytest.raises(cleaning.CleaningConflict):
        organize.export(OWNER, job['id'])
    assert path.read_bytes() == before


def test_api_permissions_confirmed_deletion_and_repeated_request(local, monkeypatch):
    _, _, save = local
    save(*data())
    job = complete()
    base = f"/api/result-cleaning/duplicates/organize/jobs/{job['id']}"
    payload = {'request_id': str(uuid.uuid4()), 'selection': selection(job, ids=['3'])}
    reader = api_client(monkeypatch, {'results'})
    assert reader.post(base+'/delete-preview', json=payload).status_code == 403
    allowed = api_client(monkeypatch)
    prepared = allowed.post(base+'/delete-preview', json=payload)
    assert prepared.status_code == 200
    result = allowed.post(base+'/delete', json={'preview_id': prepared.json()['id']})
    assert result.status_code == 200 and result.json()['deleted_products'] == 1
    assert allowed.post(base+'/delete', json={'preview_id': prepared.json()['id']}).json() == result.json()
    assert len(review.catalog(OWNER)) == 4
