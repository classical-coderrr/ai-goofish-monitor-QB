"""最近日志从末尾读取，兼容中文跨块、筛选、半行与轮转尾段。"""

import io
from pathlib import Path
import shutil
import uuid

import pytest

from src.log_reader import _recent_lines, read_logs


class CountingStream(io.BytesIO):
    def __init__(self, value):
        super().__init__(value)
        self.bytes_read = 0

    def read(self, size=-1):
        value = super().read(size)
        self.bytes_read += len(value)
        return value


@pytest.fixture
def root():
    base = Path('.tmp/development/log-view-resume-20261018').absolute()
    folder = base / uuid.uuid4().hex
    folder.mkdir(parents=True)
    try:
        yield folder
    finally:
        assert folder.resolve().is_relative_to(base.resolve())
        shutil.rmtree(folder)


def test_recent_100_of_100000_reads_only_end_blocks():
    stream = CountingStream(''.join(f'[INFO] 商品{i:06d} 已保存\n' for i in range(100000)).encode('utf-8'))
    lines, position = _recent_lines(stream, 100, None, None)
    assert lines == [f'[INFO] 商品{i:06d} 已保存' for i in range(99900, 100000)]
    assert position == len(stream.getvalue())
    assert stream.bytes_read <= 2 * 65536 + 1


@pytest.mark.parametrize('value,active,expected', [
    ('', True, []), ('\n', True, []), ('半行', True, []),
    ('完整\n半行', True, ['完整']), ('轮转末尾', False, ['轮转末尾']),
    ('完整\r\n\r\n结尾\r\n', True, ['完整', '结尾']),
    ('\x1b[31m错误\x1b[0m\n', True, ['错误']),
])
def test_tail_empty_partial_and_rotated_fragments(value, active, expected):
    stream = io.BytesIO(value.encode('utf-8'))
    lines, _ = _recent_lines(stream, 100, None, None, active=active)
    assert lines == expected


def test_tail_matches_legacy_forward_scan_with_filters_and_long_lines():
    values = [f'[任务{i % 3}] [{"ERROR" if i % 7 == 0 else "INFO"}] 商品{i}-' + '中文' * (14000 if i == 700 else 7)
              for i in range(1200)]
    raw = ('\r\n'.join(values) + '\r\n').encode('utf-8')
    for task, level in [(None, None), ('任务1', None), (None, 'ERROR'), ('任务1', 'ERROR'), ('不存在', 'INFO')]:
        expected = [value for value in values if (not task or f'[{task}]' in value) and (not level or f'[{level}]' in value)][-100:]
        lines, position = _recent_lines(io.BytesIO(raw), 100, task, level)
        assert lines == expected
        assert position == len(raw)


def test_tail_partial_line_then_sequential_100_plus_50(root):
    path = root / 'fetcher.log'
    path.write_bytes(''.join(f'旧商品{i}\n' for i in range(1000)).encode('utf-8') + '半行中文'.encode('utf-8')[:-1])
    tail = read_logs(path, 'fetcher', tail=True)
    assert tail['new_content'].splitlines() == [f'旧商品{i}' for i in range(900, 1000)]
    assert not tail['has_more']
    with path.open('ab') as stream:
        stream.write('半行中文'.encode('utf-8')[-1:] + b'\n')
        stream.write(''.join(f'新增{i}\n' for i in range(149)).encode('utf-8'))
    first = read_logs(path, 'fetcher', cursor=tail['next_cursor'])
    second = read_logs(path, 'fetcher', cursor=first['next_cursor'])
    assert first['has_more'] and not second['has_more']
    assert first['new_content'].splitlines() + second['new_content'].splitlines() == ['半行中文'] + [f'新增{i}' for i in range(149)]


def test_tail_uses_final_fragment_when_only_backup_remains(root):
    path = root / 'fetcher.log'
    (root / 'fetcher.log.1').write_text('轮转记录\n末尾没有换行', encoding='utf-8')
    tail = read_logs(path, 'fetcher', tail=True)
    assert tail['new_content'].splitlines() == ['轮转记录', '末尾没有换行']
    assert read_logs(path, 'fetcher', cursor=tail['next_cursor'])['new_content'] == ''
