"""仅使用本任务合成日志，验收环节归属、失败保护与原子压缩。"""

import asyncio
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pytest

from src import log_pipeline as pipeline
from src.log_context import log_context
from src.log_formatters import JSONLinesFormatter, ColoredConsoleFormatter
from src.log_operations import begin_operation, finish_operation, job_operation, finish_job_operation
from src.log_reader import read_logs


@pytest.fixture
def environment():
    root = Path('.tmp/development/log-pruning-20261018') / uuid.uuid4().hex
    root.mkdir(parents=True)
    log_root = root / 'logs'
    log_root.mkdir()
    (log_root / 'tasks').mkdir()
    handlers = []
    for name, diagnostic, formatter in (
        ('fetcher.log', False, ColoredConsoleFormatter(use_color=False)),
        ('system.log', False, JSONLinesFormatter()),
        ('detail.log', 'detail', JSONLinesFormatter()),
        ('dewu_diagnostic.log', True, JSONLinesFormatter()),
        ('error.log', False, JSONLinesFormatter()),
    ):
        handler = RotatingFileHandler(log_root / name, maxBytes=1000000, backupCount=10, encoding='utf-8')
        handler.setFormatter(formatter)
        handler.diagnostic = diagnostic
        if name == 'error.log':
            handler.setLevel(logging.ERROR)
        handlers.append(handler)
    root_logger = logging.getLogger()
    old_level = root_logger.level
    root_logger.setLevel(logging.DEBUG)
    queue_handler = pipeline.start_writer(handlers, log_root / 'tasks', 1000000, 10)
    root_logger.addHandler(queue_handler)
    try:
        yield log_root, handlers, logging.getLogger('synthetic'), pipeline._listener.handlers[0]
    finally:
        pipeline.shutdown_logging()
        root_logger.setLevel(old_level)
        shutil.rmtree(root)


def flush():
    pipeline.flush_logs(wait_for_pruning=True)


def text(root, filename='fetcher.log'):
    return '\n'.join(path.read_text(encoding='utf-8') for path in sorted(root.glob(filename + '*')) if path.suffix != '.json')


def test_clean_operation_keeps_only_summary_and_unowned_history(environment):
    root, _, logger, writer = environment
    logger.info('旧记录不可删除')
    op = begin_operation('耐克', '货号识别', owner_id='甲', item_id='101')
    with log_context(operation_id=op, task_name='耐克', item_id='101', stage='货号识别'):
        logger.info('普通过程待清理')
        logger.debug('详细过程待清理', extra={'diagnostic': 'detail'})
        logger.debug('得物过程待清理', extra={'diagnostic': True})
        logger.info('独立任务文件待清理', extra={'task_log': True, 'task_id': '101'})
    finish_operation(op, success=True, result='识别完成：AB-101')
    flush()
    assert not writer.archive.disabled
    assert '普通过程待清理' not in text(root)
    assert '详细过程待清理' not in text(root, 'detail.log')
    assert '得物过程待清理' not in text(root, 'dewu_diagnostic.log')
    assert '独立任务文件待清理' not in text(root / 'tasks', 'task_101.log')
    assert '环节摘要' in text(root / 'tasks', 'task_101.log')
    assert '旧记录不可删除' in text(root)
    assert '环节摘要' in text(root) and 'AB-101' in text(root)
    assert '[商品101]' in text(root)
    sidecar = json.loads((root / '.log_index.json').read_text(encoding='utf-8'))
    assert sidecar['version'] == 1 and sidecar['pruned_ids']


@pytest.mark.parametrize('kind', ['warning', 'error', 'stack', 'failed', 'pending'])
def test_unclean_operation_retains_entire_history(environment, kind):
    root, _, logger, _ = environment
    op = begin_operation('保留任务', '货号识别')
    with log_context(operation_id=op):
        logger.info('需要保留的前文')
        if kind == 'warning':
            logger.warning('合成警告后恢复')
        elif kind == 'error':
            logger.error('合成错误')
        elif kind == 'stack':
            record = logging.LogRecord('synthetic', logging.INFO, '', 0, '附带异常文本', (), None)
            record.exc_text = '合成异常堆栈'
            logger.handle(record)
    finish_operation(op, success=kind != 'failed', pending=kind == 'pending', result='结束')
    flush()
    assert '需要保留的前文' in text(root)


def test_same_name_owners_items_and_stages_never_share_cleanup(environment):
    root, _, logger, _ = environment
    good = begin_operation('同名', '采集', owner_id='甲')
    bad = begin_operation('同名', '采集', owner_id='乙')
    active = begin_operation('同名', '得物比较', owner_id='甲', item_id='102')
    for op, message in [(good, '仅清理甲'), (bad, '必须保留乙'), (active, '后台仍在运行')]:
        with log_context(operation_id=op):
            logger.info(message)
    with log_context(operation_id=bad):
        logger.warning('乙有警告')
    for op in (good, bad):
        with log_context(operation_id=op):
            logger.info('采集完成', extra={'event': 'task_complete', 'end_reason': '完成了全部设置商品分析'})
        finish_operation(op, success=True)
    flush()
    assert '仅清理甲' not in text(root)
    assert '必须保留乙' in text(root) and '后台仍在运行' in text(root)


def test_retries_keep_same_operation_and_warning_history(environment):
    root, _, logger, _ = environment
    job = {'owner_id': '甲', 'source': '合成', 'item_id': '10', 'task_name': '重试', 'attempts': 1}
    op = job_operation(job, '得物比较')
    with log_context(operation_id=op):
        logger.info('重试前上下文')
        logger.warning('第一次失败')
    finish_job_operation(job, '得物比较', pending=True, result='等待重试')
    flush()
    job['attempts'] = 2
    assert job_operation(job, '得物比较') == op
    with log_context(operation_id=op):
        logger.info('第二次恢复成功')
    finish_job_operation(job, '得物比较', success=True, result='完成')
    flush()
    assert '重试前上下文' in text(root) and '第二次恢复成功' in text(root)


@pytest.mark.parametrize('complete_reason', [None, 'XIANYU_LOGIN_REQUIRED:未登录', '操作终止-结束原因：翻页超时'])
def test_exit_zero_without_confirmed_business_success_is_not_clean(environment, complete_reason):
    root, _, logger, _ = environment
    op = begin_operation('假成功', '采集')
    with log_context(operation_id=op):
        logger.info('需要保留的采集过程')
        if complete_reason:
            logger.info('任务正常结束', extra={'event': 'task_complete', 'end_reason': complete_reason})
    finish_operation(op, success=True)
    flush()
    assert '需要保留的采集过程' in text(root)


def test_real_process_drains_stderr_fragment_before_cleanup_decision(environment):
    root, _, _, _ = environment
    async def scenario():
        op = begin_operation('退出排空', '采集')
        payload = {'message': '采集完成', 'event': 'task_complete', 'levelno': 20, 'end_reason': '完成了全部设置商品分析'}
        code = ("import sys;print('普通过程');print(" + repr(pipeline.FRAME_PREFIX + json.dumps(payload, ensure_ascii=False))
                + ");sys.stderr.write('最后中文异常，没有换行')")
        process = await asyncio.create_subprocess_exec(sys.executable, '-B', '-c', code,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
        process._log_operation_id = op
        pipeline.start_output_receiver(process, '退出排空')
        await process.wait()
        await pipeline.drain_output(process)
        finish_operation(op, success=process.returncode == 0)
    asyncio.run(scenario())
    flush()
    assert '普通过程' in text(root) and '最后中文异常，没有换行' in text(root)


def test_rotation_and_auto_pruned_cursor_reset(environment):
    root, handlers, logger, writer = environment
    for handler in handlers:
        handler.maxBytes = 750
        handler.backupCount = 20
    op = begin_operation('轮转任务', '货号识别')
    with log_context(operation_id=op):
        for i in range(18):
            logger.info('轮转待清理-%d-%s', i, '中文' * 8)
    pipeline.flush_logs()
    first = read_logs(root / 'fetcher.log', 'fetcher', tail=True, limit=2)
    finish_operation(op, success=True, result='识别完成')
    flush()
    assert not writer.archive.disabled
    assert '轮转待清理-' not in text(root)
    result = read_logs(root / 'fetcher.log', 'fetcher', cursor=first['next_cursor'])
    assert result['reset_reason'] == 'auto_pruned'
    assert '环节摘要' in read_logs(root / 'fetcher.log', 'fetcher', tail=True)['new_content']


@pytest.mark.parametrize('change', ['missing', 'corrupt', 'external_log'])
def test_invalid_index_or_external_changes_preserve_original(environment, change):
    root, _, logger, writer = environment
    op = begin_operation('保护', '货号识别')
    with log_context(operation_id=op):
        logger.info('不可误删的原文')
    pipeline.flush_logs()
    if change == 'missing':
        (root / '.log_index.json').unlink()
    elif change == 'corrupt':
        (root / '.log_index.json').write_text('{}', encoding='utf-8')
    else:
        with (root / 'fetcher.log').open('a', encoding='utf-8') as stream:
            stream.write('外部追加\n')
    finish_operation(op, success=True, result='完成')
    flush()
    assert '不可误删的原文' in text(root)
    assert writer.archive.disabled


def test_interrupted_operation_survives_writer_restart(environment):
    root, handlers, logger, _ = environment
    op = begin_operation('重启中断', '货号识别')
    with log_context(operation_id=op):
        logger.info('重启前活动环节')
    # 检查点保存当前索引，但没有完成事件。
    pipeline.writer_command(lambda: pipeline._listener.handlers[0].archive.checkpoint())
    pipeline.shutdown_logging()
    restarted_handlers = []
    for old in handlers:
        new = RotatingFileHandler(old.baseFilename, maxBytes=1000000, backupCount=10, encoding='utf-8')
        new.setFormatter(old.formatter)
        new.diagnostic = old.diagnostic
        new.setLevel(old.level)
        restarted_handlers.append(new)
    logging.getLogger().addHandler(pipeline.start_writer(restarted_handlers, root / 'tasks', 1000000, 10))
    other = begin_operation('新任务', '货号识别')
    with log_context(operation_id=other):
        logger.info('重启后正常过程')
    finish_operation(other, success=True, result='完成')
    flush()
    assert '重启前活动环节' in text(root)
    assert '重启后正常过程' not in text(root)


@pytest.mark.parametrize('failure', ['replace', 'reopen', 'checkpoint', 'write'])
def test_prune_failures_restore_original_records(environment, monkeypatch, failure):
    from src import log_archive
    root, handlers, logger, writer = environment
    op = begin_operation('故障注入', '货号识别')
    with log_context(operation_id=op):
        logger.info('清理失败必须保留的原文')
    pipeline.flush_logs()
    original_replace = log_archive.os.replace
    failed = False

    def replace(source, destination):
        nonlocal failed
        if failure == 'replace' and Path(destination).name == 'fetcher.log' and not failed:
            failed = True
            raise OSError('合成替换失败')
        return original_replace(source, destination)

    def injection():
        archive = writer.archive
        archive.operations[op].update(status='complete', unsafe=False)
        archive.checkpoint()
        archive.pending = {key for key, meta in archive.files.items() if meta['base'] == 'fetcher.log'}
        if failure == 'checkpoint':
            original_checkpoint = archive.checkpoint
            def checkpoint():
                # 第一次登记事务通过，替换后的提交失败。
                return original_checkpoint() if archive.transaction else False
            monkeypatch.setattr(archive, 'checkpoint', checkpoint)
        elif failure == 'reopen':
            handler = handlers[0]
            original_open = handler._open
            def reopen():
                nonlocal failed
                if not failed:
                    failed = True
                    raise OSError('合成重新打开失败')
                return original_open()
            monkeypatch.setattr(handler, '_open', reopen)
        elif failure == 'write':
            def failed_write(*args):
                raise OSError('合成暂存写入失败')
            monkeypatch.setattr(archive, '_copy', failed_write)
        archive.prune_one(handlers)

    monkeypatch.setattr(log_archive.os, 'replace', replace)
    pipeline.writer_command(injection)
    flush()
    assert writer.archive.disabled
    assert '清理失败必须保留的原文' in text(root)
    logger.info('失败后仍可继续写入')
    flush()
    assert '失败后仍可继续写入' in text(root)


def test_file_handler_write_failure_prevents_any_cleanup(environment, monkeypatch):
    root, handlers, logger, writer = environment
    op = begin_operation('写入失败', '货号识别')
    with log_context(operation_id=op):
        logger.info('写入失败前必须保留')
    pipeline.flush_logs()
    monkeypatch.setattr(handlers[0], 'emit', lambda record: None)
    with log_context(operation_id=op):
        logger.info('模拟未写入')
    finish_operation(op, success=True, result='完成')
    flush()
    assert writer.archive.disabled
    assert '写入失败前必须保留' in text(root)


def test_thread_context_and_concurrent_read_export_clear(environment):
    from src.log_exporter import export_logs_package
    root, _, logger, writer = environment
    barrier = threading.Barrier(4)
    def stage(number):
        op = begin_operation('同名并行', '货号识别', owner_id=str(number % 2), item_id=str(number))
        with log_context(operation_id=op, item_id=str(number), owner_id=str(number % 2)):
            logger.info('商品%d-第一条', number)
            barrier.wait(timeout=5)
            for i in range(80):
                logger.info('商品%d-过程%d', number, i)
            if number % 2:
                logger.warning('商品%d-警告', number)
        finish_operation(op, success=True, result=f'商品{number}-已保存')
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(stage, range(4)))
    flush()
    assert not writer.archive.disabled
    content = text(root)
    for number in range(4):
        assert (f'商品{number}-第一条' in content) == bool(number % 2)
        assert f'商品{number}-已保存' in content
    assert '商品1-警告' in text(root, 'system.log')

    stop = threading.Event()
    observed = []
    def reader():
        while not stop.is_set():
            observed.append(read_logs(root / 'fetcher.log', 'fetcher', tail=True, limit=100))
            stop.wait(.001)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reading = pool.submit(reader)
        try:
            exported = pool.submit(export_logs_package, str(root / 'exports'), str(root))
            op = begin_operation('导出交错', '得物比较')
            with log_context(operation_id=op):
                logger.info('导出中的正常过程')
            finish_operation(op, success=True, result='比较已保存')
            pipeline.clear_log(root / 'detail.log')
            flush()
            export_path = exported.result(timeout=10)
        finally:
            stop.set()
        reading.result(timeout=10)
    with zipfile.ZipFile(export_path) as package:
        assert package.testzip() is None
        assert not any('.log_index.json' in name for name in package.namelist())
    assert observed and not writer.archive.disabled
    assert '商品1-警告' in text(root) and '导出中的正常过程' not in text(root)


def test_clear_queued_cleanup_and_new_records_remain_consistent(environment):
    root, _, logger, writer = environment
    op = begin_operation('清空交错', '货号识别')
    with log_context(operation_id=op):
        logger.info('手动清空前')
    finish_operation(op, success=True, result='清空前完成')
    pipeline.clear_log(root / 'fetcher.log')
    logger.info('手动清空后公共记录')
    flush()
    assert not writer.archive.disabled
    assert '手动清空后公共记录' in text(root)


@pytest.mark.parametrize('warning', [False, True])
def test_standalone_collector_lifecycle_and_legacy_failures(environment, monkeypatch, warning):
    from src.log_context import product_scope, contextual_print
    root, _, logger, writer = environment
    monkeypatch.delenv('GOOFISH_MANAGED_LOGGING', raising=False)
    @product_scope('采集')
    async def collect(task_name):
        logger.info('独立采集过程')
        if warning:
            contextual_print('[错误] 商品保存失败: 合成错误')
        return 2, 1, '完成了全部设置商品分析'
    assert asyncio.run(collect('独立采集')) == (2, 1, '完成了全部设置商品分析')
    flush()
    assert not writer.archive.disabled
    assert ('独立采集过程' in text(root)) == warning
    assert '处理=2，推荐=1' in text(root)


def test_unknown_retry_and_plain_stdout_traceback_are_never_clean(environment):
    root, _, logger, _ = environment
    job = {'item_id': '重启重试', 'source': '合成', 'attempts': 2}
    op = job_operation(job, '货号识别')
    with log_context(operation_id=op):
        logger.info('重启后重试过程')
    finish_job_operation(job, '货号识别', success=True, result='成功')
    other = begin_operation('标准输出异常', '货号识别')
    with log_context(operation_id=other):
        logger.info('必须保留前文')
        logger.info('Traceback (most recent call last):\n合成异常')
    finish_operation(other, success=True)
    flush()
    assert '重启后重试过程' in text(root) and '必须保留前文' in text(root)


@pytest.mark.parametrize('phase', ['before_replace', 'before_commit'])
def test_actual_process_crash_recovers_original_on_restart(environment, phase):
    root, _, _, _ = environment
    crash_root = root.parent / 'crash_logs'
    crash_root.mkdir()
    program = '''
import logging, os, sys
from pathlib import Path
from src.logging_config import setup_logging
from src.log_context import log_context
from src.log_operations import begin_operation, finish_operation
from src import log_pipeline as pipeline
from src import log_archive
root = Path(sys.argv[1])
setup_logging(log_dir=str(root))
op = begin_operation("进程崩溃验收", "货号识别")
with log_context(operation_id=op):
    logging.getLogger("crash").info("崩溃前的原始过程必须恢复")
pipeline.flush_logs()
archive = pipeline._listener.handlers[0].archive
if sys.argv[2] == "before_replace":
    original = log_archive.os.replace
    def replace(source, destination):
        if Path(destination).name == "fetcher.log":
            os._exit(71)
        return original(source, destination)
    log_archive.os.replace = replace
else:
    original = archive.checkpoint
    prepared = False
    def checkpoint():
        global prepared
        if archive.transaction:
            prepared = True
        elif prepared:
            os._exit(71)
        return original()
    archive.checkpoint = checkpoint
finish_operation(op, success=True, result="确认保存")
pipeline.flush_logs(wait_for_pruning=True)
raise RuntimeError("未触发合成崩溃")
'''
    env = {**os.environ, 'GOOFISH_MANAGED_LOGGING': '0', 'PYTHONIOENCODING': 'utf-8'}
    result = subprocess.run([sys.executable, '-B', '-c', program, str(crash_root), phase], env=env,
                            capture_output=True, timeout=20)
    assert result.returncode == 71, result.stderr.decode('utf-8', errors='replace')
    restart = '''
import sys
from src.logging_config import setup_logging
from src.log_pipeline import flush_logs, shutdown_logging
setup_logging(log_dir=sys.argv[1])
flush_logs(wait_for_pruning=True)
shutdown_logging()
'''
    result = subprocess.run([sys.executable, '-B', '-c', restart, str(crash_root)], env=env,
                            capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr.decode('utf-8', errors='replace')
    assert '崩溃前的原始过程必须恢复' in text(crash_root)
    assert '已恢复中断清理的原始日志' in text(crash_root)
    sidecar = json.loads((crash_root / '.log_index.json').read_text(encoding='utf-8'))
    assert sidecar['pending_prune'] is None
    assert all(state['unsafe'] for state in sidecar['operations'].values())


def test_startup_index_failure_warning_is_persisted(environment):
    root, _, _, _ = environment
    isolated = root.parent / 'broken_index_logs'
    isolated.mkdir()
    (isolated / '.log_index.json').write_text('{}', encoding='utf-8')
    code = '''
import sys
from src.logging_config import setup_logging
from src.log_pipeline import flush_logs, shutdown_logging
setup_logging(log_dir=sys.argv[1])
flush_logs(wait_for_pruning=True)
shutdown_logging()
'''
    result = subprocess.run([sys.executable, '-B', '-c', code, str(isolated)], capture_output=True, timeout=20,
                            env={**os.environ, 'GOOFISH_MANAGED_LOGGING': '0', 'PYTHONIOENCODING': 'utf-8'})
    assert result.returncode == 0
    assert '正常日志自动清理已停止' in text(isolated)
    assert (isolated / '.log_index.json').read_text(encoding='utf-8') == '{}'


def test_overlapping_same_item_runs_finish_their_own_operation(environment):
    root, _, logger, writer = environment
    first = {'owner_id': '甲', 'source': '同源', 'item_id': '1', 'attempts': 1}
    second = dict(first)
    op1 = job_operation(first, '货号识别')
    with log_context(operation_id=op1):
        logger.info('旧运行仍待确认')
    second.pop('_log_operations', None)
    op2 = job_operation(second, '货号识别')
    assert op1 != op2
    with log_context(operation_id=op2):
        logger.info('新运行尚未结束')
    finish_job_operation(first, '货号识别', success=True, result='旧运行返回')
    flush()
    assert writer.archive.operations[op2]['status'] == 'running'
    assert '新运行尚未结束' in text(root)
    finish_job_operation(second, '货号识别', success=True, result='新运行保存完成')
    flush()
    assert '旧运行仍待确认' in text(root)
    assert '新运行尚未结束' not in text(root)


@pytest.mark.parametrize('status,saved,warning,clean', [
    ('found', True, False, True), ('not_found', True, False, True),
    ('candidate', True, False, True), ('found', False, False, False),
    ('found', True, True, False), ('timeout', True, False, False),
    ('queued', True, False, False),
])
def test_recognition_worker_requires_confirmed_save(environment, monkeypatch, status, saved, warning, clean):
    from src import article_recognition as ar
    root, _, logger, _ = environment
    job = {'owner_id': '合成用户', 'task_name': '真实识别入口', 'source': '合成', 'item_id': '601', 'attempts': 1}
    async def scenario():
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        async def recognize(_job):
            logger.info('识别过程待判断')
            if warning:
                logger.warning('识别接口警告')
            return {'status': status, 'sku': 'AB-601' if status == 'found' else '', 'error_code': ''}
        def complete(_job, _outcome):
            loop.call_soon_threadsafe(stop.set)
            return {'status': status} if saved else None
        monkeypatch.setattr(ar, '_paused', False)
        monkeypatch.setattr(ar, 'claim_next', lambda: job)
        monkeypatch.setattr(ar, 'recognize', recognize)
        monkeypatch.setattr(ar, 'complete', complete)
        await asyncio.wait_for(ar.worker(stop), timeout=5)
    asyncio.run(scenario())
    flush()
    assert ('识别过程待判断' not in text(root)) == clean
    if clean:
        assert '环节摘要' in text(root)


@pytest.mark.parametrize('status,saved,warning,clean', [
    ('complete', True, False, True), ('manual', True, False, True),
    ('complete', False, False, False), ('complete', True, True, False),
    ('partial', True, False, False), ('queued', True, False, False),
])
def test_comparison_worker_requires_confirmed_save(environment, monkeypatch, status, saved, warning, clean):
    from src import dewu_comparison as dc
    root, _, logger, _ = environment
    job = {'owner_id': '合成用户', 'task_name': '真实比较入口', 'source': '合成', 'item_id': '602', 'attempts': 1,
           'values': {'price_cents': 10000}}
    async def scenario():
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        async def run_query(_job):
            logger.info('比较过程待判断')
            if warning:
                logger.warning('得物接口故障')
            return {'status': status, 'error': '候选需人工选择' if status == 'manual' else '',
                    'result': {'net_price_cents': 20000}}
        def finish(_job, _outcome):
            loop.call_soon_threadsafe(stop.set)
            return saved
        monkeypatch.setattr(dc, '_paused', False)
        monkeypatch.setattr(dc, '_blocked', '')
        monkeypatch.setattr(dc, '_scan_batch', lambda: [job])
        monkeypatch.setattr(dc, 'prepare', lambda ref: ref)
        monkeypatch.setattr(dc, 'run_query', run_query)
        monkeypatch.setattr(dc, 'finish', finish)
        await asyncio.wait_for(dc.worker(stop), timeout=5)
    asyncio.run(scenario())
    flush()
    assert ('比较过程待判断' not in text(root)) == clean
    if clean:
        assert '得物到手价=200.00元' in text(root) and '闲鱼标价=100.00元' in text(root)
