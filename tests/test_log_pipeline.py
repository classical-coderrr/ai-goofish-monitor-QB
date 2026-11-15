"""使用合成数据验收单写入队列、子进程排空和连续读取。"""

import asyncio
import ast
import __future__
import json
import logging
import os
import shutil
import sys
import subprocess
import uuid
import zipfile
from pathlib import Path
from logging.handlers import RotatingFileHandler

import pytest

from src import log_pipeline as pipeline
from src.log_context import log_context
from src.log_formatters import JSONLinesFormatter, ColoredConsoleFormatter
from src.log_reader import read_logs


@pytest.fixture
def log_root():
    root = Path(__file__).resolve().parents[1] / ".tmp" / "development" / "logs-20261018" / uuid.uuid4().hex
    root.mkdir(parents=True)
    try:
        yield root
    finally:
        # 仅清理当前测试创建的、已关闭的合成夹具。
        shutil.rmtree(root)


@pytest.fixture
def writer(log_root):
    handlers = []
    for filename, diagnostic in (("fetcher.log", False), ("dewu_diagnostic.log", True), ("detail.log", "detail")):
        handler = RotatingFileHandler(log_root / filename, maxBytes=10_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(JSONLinesFormatter())
        handler.diagnostic = diagnostic
        handlers.append(handler)
    (log_root / "tasks").mkdir()
    queue_handler = pipeline.start_writer(handlers, log_root / "tasks", 10_000_000, 3)
    root = logging.getLogger()
    previous_level = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(queue_handler)
    try:
        yield log_root
    finally:
        pipeline.shutdown_logging()
        root.setLevel(previous_level)


def test_next_100_then_remaining_50_and_filters(log_root):
    path = log_root / "fetcher.log"
    lines = [f"[任务A] [INFO] 商品{i}" for i in range(150)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    first = read_logs(path, "fetcher", limit=100)
    assert first["new_content"].splitlines() == lines[:100]
    assert first["has_more"]
    second = read_logs(path, "fetcher", cursor=first["next_cursor"])
    assert second["new_content"].splitlines() == lines[100:]
    assert not second["has_more"]
    assert read_logs(path, "fetcher", cursor=second["next_cursor"])["new_content"] == ""
    path.write_text("[其他] [ERROR] 排除\n" + "\n".join(lines) + "\n", encoding="utf-8")
    filtered = read_logs(path, "fetcher", task_name="任务A", level="INFO")
    assert filtered["new_content"].splitlines() == lines[:100]
    rest = read_logs(path, "fetcher", task_name="任务A", level="INFO", cursor=filtered["next_cursor"])
    assert rest["new_content"].splitlines() == lines[100:]


def test_tail_and_utf8_partial_line(log_root):
    path = log_root / "fetcher.log"
    path.write_bytes("".join(f"商品{i}\n" for i in range(150)).encode("utf-8") + "半行中文".encode("utf-8")[:-1])
    first = read_logs(path, "fetcher", tail=True)
    assert first["new_content"].splitlines() == [f"商品{i}" for i in range(50, 150)]
    assert not first["has_more"]
    assert read_logs(path, "fetcher", cursor=first["next_cursor"])["new_content"] == ""
    with path.open("ab") as stream:
        stream.write("半行中文".encode("utf-8")[-1:] + b"\n")
    second = read_logs(path, "fetcher", cursor=first["next_cursor"])
    assert second["new_content"] == "半行中文"


def test_multiple_rotations_preserve_unread_lines_and_final_fragment(log_root):
    path = log_root / "fetcher.log"
    path.write_text("甲\n乙\n尾段", encoding="utf-8")
    first = read_logs(path, "fetcher", limit=1)
    path.rename(log_root / "fetcher.log.1")
    path.write_text("丙\n丁\n", encoding="utf-8")
    (log_root / "fetcher.log.1").rename(log_root / "fetcher.log.2")
    path.rename(log_root / "fetcher.log.1")
    path.write_text("戊\n", encoding="utf-8")
    lines = []
    cursor = first["next_cursor"]
    while True:
        page = read_logs(path, "fetcher", cursor=cursor, limit=2)
        assert page["reset_reason"] is None
        lines.extend(page["new_content"].splitlines())
        cursor = page["next_cursor"]
        if not page["has_more"]:
            break
    assert lines == ["乙", "尾段", "丙", "丁", "戊"]


def test_truncate_regrow_clear_eviction_and_invalid_cursor(log_root):
    path = log_root / "fetcher.log"
    path.write_text("旧内容\n", encoding="utf-8")
    first = read_logs(path, "fetcher")
    path.write_text("完全不同并且更长的新内容\n", encoding="utf-8")
    changed = read_logs(path, "fetcher", cursor=first["next_cursor"])
    assert changed["reset_reason"] == "truncated"
    pipeline.clear_log(path)
    cleared = read_logs(path, "fetcher", cursor=changed["next_cursor"])
    assert cleared["reset_reason"] == "cleared"
    path.rename(log_root / "unmanaged-old")
    path.write_text("新文件\n", encoding="utf-8")
    assert read_logs(path, "fetcher", cursor=cleared["next_cursor"])["reset_reason"] == "history_unavailable"
    with pytest.raises(ValueError):
        read_logs(path, "fetcher", cursor="../anything")
    with pytest.raises(ValueError):
        read_logs(path, "system", cursor=first["next_cursor"])


def test_concurrent_processes_long_lines_and_exit_traceback(writer):
    code = '''
import logging, os, sys
from src.logging_config import setup_logging
from src.log_context import log_context
setup_logging(log_dir=sys.argv[1])
with log_context(task_name="子任务", item_id=sys.argv[2], stage="采集"):
    for i in range(150):
        logging.getLogger("child").info("记录-%s-%s", sys.argv[2], i)
    logging.getLogger("child").info("长行-" + "中" * 70000)
    logging.getLogger("child").debug("时间详细记录", extra={"diagnostic": "detail"})
    try:
        raise ValueError("受管异常")
    except ValueError:
        logging.getLogger("child").exception("结构化异常")
word = "分块中文\\n".encode("utf-8")
for part in (word[:1], word[1:4], word[4:]):
    os.write(1, part)
sys.stdout.write("没有换行的结尾")
sys.stdout.flush()
raise RuntimeError("synthetic-boom")
'''
    async def scenario():
        async def child(number):
            env = {**os.environ, "GOOFISH_MANAGED_LOGGING": "1", "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-B", "-u", "-c", code, str(writer / "禁止子进程写入"), str(number),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
            )
            pipeline.start_output_receiver(process, f"任务{number}")
            await process.wait()
            await pipeline.drain_output(process)
            logging.getLogger("parent").error("退出码=%s", process.returncode, extra={"task_name": f"任务{number}"})
        await asyncio.gather(*(child(number) for number in range(3)))
    asyncio.run(scenario())
    pipeline.flush_logs()
    rows = [json.loads(line) for line in (writer / "fetcher.log").read_text(encoding="utf-8").splitlines()]
    for number in range(3):
        own = [row for row in rows if row.get("task_name") == f"任务{number}"]
        messages = [row["message"] for row in own]
        assert {f"记录-{number}-{index}" for index in range(150)} <= set(messages)
        assert len([message for message in messages if message.startswith("记录-")]) == 150
        assert "长行-" + "中" * 70000 in messages
        assert "分块中文" in messages
        assert "没有换行的结尾" in messages
        assert messages[-1] == "退出码=1"
        assert any("RuntimeError: synthetic-boom" in message for message in messages[:-1])
        structured = next(row for row in own if row["message"] == "结构化异常")
        assert structured["item_id"] == str(number)
        assert structured["stage"] == "采集"
        assert "ValueError: 受管异常" in structured["error"]
    assert not (writer / "禁止子进程写入").exists()
    details = list(map(json.loads, (writer / "detail.log").read_text(encoding="utf-8").splitlines()))
    assert len(details) == 3
    assert {row["task_name"] for row in details} == {f"任务{i}" for i in range(3)}
    assert all(row["message"] == "时间详细记录" for row in details)
    assert "时间详细记录" not in (writer / "dewu_diagnostic.log").read_text(encoding="utf-8")


def test_queue_exception_context_diagnostics_and_redaction(writer):
    async def item(number):
        with log_context(task_name=f"任务{number}", item_id=str(number), stage="得物比较"):
            await asyncio.sleep(0)
            await asyncio.to_thread(logging.getLogger("business").info, "业务进度")
            logging.getLogger("business").debug("步骤=trend HTTP=200 sign=private-sign token=private-token", extra={"diagnostic": True})
            logging.getLogger("business").debug("时间排除详情 sign=private-sign", extra={"diagnostic": "detail"})
            logging.getLogger("httpx").info('HTTP Request: GET https://appgw.mendaoapp.com/x?sign=private-sign')
            with log_context(dewu_request=True):
                logging.getLogger("httpcore.connection").debug("request headers Cookie: private-cookie")
            try:
                raise ValueError("https://example.test/?sign=private-sign&token=private-token")
            except ValueError:
                logging.getLogger("business").exception("业务异常")
    async def scenario():
        await asyncio.gather(item(1), item(2))
    asyncio.run(scenario())
    pipeline.flush_logs()
    normal = (writer / "fetcher.log").read_text(encoding="utf-8")
    diagnostic = (writer / "dewu_diagnostic.log").read_text(encoding="utf-8")
    detail = (writer / "detail.log").read_text(encoding="utf-8")
    assert "步骤=trend" not in normal
    assert "步骤=trend" in diagnostic
    assert "时间排除详情" in detail
    assert "时间排除详情" not in normal + diagnostic
    assert "步骤=trend" not in detail
    for secret in ("private-sign", "private-token", "private-cookie"):
        assert secret not in normal + diagnostic + detail
    for row in map(json.loads, normal.splitlines()):
        if row["module"] != "business":
            continue
        assert row["task_name"] == "任务" + row["item_id"]
        if row["message"] == "业务异常":
            assert "ValueError" in row["error"]
    record = logging.makeLogRecord({"msg": "商品已保存", "task_name": "任务", "item_id": "123", "stage": "采集"})
    assert "[任务] [商品123] [采集]" in ColoredConsoleFormatter(use_color=False).format(record)


def test_listener_rotation_and_queued_clear(writer):
    logger = logging.getLogger("rotation")
    logger.info("最初记录")
    pipeline.flush_logs()
    path = writer / "fetcher.log"
    initial = read_logs(path, "fetcher")
    logger.info("轮转前的未读记录")
    pipeline.writer_command(lambda: pipeline.file_handlers()[0].doRollover())
    logger.info("第一次轮转后的记录")
    pipeline.writer_command(lambda: pipeline.file_handlers()[0].doRollover())
    logger.info("第二次轮转后的记录")
    pipeline.flush_logs()
    page = read_logs(path, "fetcher", cursor=initial["next_cursor"])
    assert [row["message"] for row in map(json.loads, page["new_content"].splitlines())] == [
        "轮转前的未读记录", "第一次轮转后的记录", "第二次轮转后的记录"
    ]
    logger.info("清空之前")
    pipeline.clear_log(path)
    logger.info("清空之后")
    pipeline.flush_logs()
    cleared = read_logs(path, "fetcher", cursor=page["next_cursor"])
    assert cleared["reset_reason"] == "cleared"
    assert [row["message"] for row in map(json.loads, cleared["new_content"].splitlines())] == ["清空之后"]
    pipeline.FILE_GENERATIONS[str(path.resolve())] = 0
    restarted = read_logs(path, "fetcher", cursor=cleared["next_cursor"])
    assert restarted["new_content"] == "" and restarted["reset_reason"] is None


@pytest.mark.parametrize("category,attribute,filename", [
    ("dewu_diagnostic", "DEWU_LOG_FILE", "dewu_diagnostic.log"),
    ("detail", "DETAIL_LOG_FILE", "detail.log"),
])
def test_log_api_reads_and_clears_diagnostic_log(log_root, monkeypatch, category, attribute, filename):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.web import log_manager
    diagnostic = log_root / filename
    diagnostic.write_text("".join(f"步骤{i}\n" for i in range(150)), encoding="utf-8")
    monkeypatch.setattr(log_manager, attribute, str(diagnostic))
    application = FastAPI()
    application.include_router(log_manager.router)
    with TestClient(application) as client:
        first = client.get("/api/logs", params={"file": category}).json()
        assert first["new_content"].splitlines() == [f"步骤{i}" for i in range(100)]
        second = client.get("/api/logs", params={"file": category, "cursor": first["next_cursor"]}).json()
        assert second["new_content"].splitlines() == [f"步骤{i}" for i in range(100, 150)]
        assert client.get("/api/logs", params={"file": category, "cursor": "invalid"}).status_code == 400
        assert category in {entry["name"] for entry in client.get("/api/logs/files").json()["files"]}
        assert client.delete("/api/logs", params={"file": category}).status_code == 200
        cleared = client.get("/api/logs", params={"file": category, "cursor": second["next_cursor"]}).json()
        assert cleared["reset_reason"] == "cleared"
    from src.log_exporter import export_logs_package
    exported = export_logs_package(output_dir=str(log_root / "exports"), log_dir=str(log_root))
    with zipfile.ZipFile(exported) as archive:
        assert f"logs/{filename}" in archive.namelist()


def test_mendao_real_httpx_logging_is_replaced_by_safe_diagnostic(writer, monkeypatch):
    import httpx
    from src.web import mendao_query
    original_client = httpx.AsyncClient
    actual_urls = []

    def respond(request):
        actual_urls.append(str(request.url))
        assert request.headers["Cookie"] == "session=private-cookie"
        return httpx.Response(200, json={"status": 200, "data": {}})

    async def collect(article, request, **kwargs):
        await request("trend", {"skuId": 123, "day": 1, "secret": "private-secret"})
        return {"status": "complete"}

    async def headers():
        return {"Cookie": "session=private-cookie", "Authorization": "Bearer private-token"}

    monkeypatch.setattr(mendao_query, "_load_signing_suffix", lambda: "private-signing-suffix")
    monkeypatch.setattr(mendao_query, "_load_headers", headers)
    monkeypatch.setattr(mendao_query, "collect_report", collect)
    monkeypatch.setattr(mendao_query.httpx, "AsyncClient", lambda **kwargs: original_client(
        **kwargs, transport=httpx.MockTransport(respond)))
    asyncio.run(mendao_query.query_live("AB-123"))
    pipeline.flush_logs()
    normal = (writer / "fetcher.log").read_text(encoding="utf-8")
    diagnostic = (writer / "dewu_diagnostic.log").read_text(encoding="utf-8")
    assert len(actual_urls) == 1 and "sign=" in actual_urls[0]
    assert "步骤=trend" in diagnostic and "skuId" in diagnostic and "123" in diagnostic
    assert "HTTP=200" in diagnostic
    assert "HTTP Request:" not in normal + diagnostic
    assert "步骤=trend" not in normal
    for secret in ("private-cookie", "private-token", "private-secret", "private-signing-suffix"):
        assert secret not in normal + diagnostic


def test_standalone_collector_saves_files_and_shutdown_closes_them(log_root):
    code = '''
import logging, sys
from pathlib import Path
from src.logging_config import setup_logging, get_task_logger
from src.log_pipeline import flush_logs, shutdown_logging
root = Path(sys.argv[1])
setup_logging(log_dir=str(root))
get_task_logger("独立任务", 1, log_dir=str(root)).info("独立采集记录")
try:
    raise RuntimeError("独立异常")
except RuntimeError:
    logging.getLogger("standalone").exception("独立异常记录")
flush_logs()
shutdown_logging()
for file in root.glob("*.log"):
    file.rename(file.with_suffix(".closed"))
'''
    result = subprocess.run([sys.executable, "-B", "-c", code, str(log_root)],
                            capture_output=True, env={**os.environ, "GOOFISH_MANAGED_LOGGING": "0", "PYTHONIOENCODING": "utf-8"}, timeout=20)
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert "独立采集记录" in (log_root / "fetcher.closed").read_text(encoding="utf-8")
    assert "独立采集记录" in (log_root / "tasks" / "task_1.log").read_text(encoding="utf-8")
    assert "RuntimeError: 独立异常" in (log_root / "error.closed").read_text(encoding="utf-8")
    assert (log_root / "detail.closed").exists()


@pytest.mark.parametrize("scheduled", [False, True])
@pytest.mark.parametrize("status_write_fails", [False, True])
def test_launch_paths_drain_before_exit_even_if_start_status_fails(writer, scheduled, status_write_fails):
    """运行真实启动函数和真实子进程，仅替换存储及采集业务入口。"""
    from fastapi import HTTPException
    source = Path("src/web/scheduler.py" if scheduled else "src/web/task_manager.py")
    function_name = "run_single_task" if scheduled else "start_task_process"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    function = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == function_name)
    statuses = []

    async def status(task_id, running, *args, **kwargs):
        statuses.append(running)
        if running and status_write_fails:
            raise OSError("合成状态写入失败")

    child = "import os; assert os.environ['GOOFISH_MANAGED_LOGGING']=='1'; print('启动输出'); raise RuntimeError('末尾报错')"
    namespace = {
        "asyncio": asyncio, "os": os, "sys": sys, "HTTPException": HTTPException,
        "serialize_start": lambda callback: callback,
        "_portable_runtime_paths": None, "logger": logging.getLogger("launch-test"),
        "_make_process_key": lambda task_id, task_name, owner: task_id,
        "portable_worker_command": lambda *args: [sys.executable, "-B", "-u", "-c", child],
        "portable_worker_environment": lambda env: None,
        "update_task_running_status": status,
        "start_output_receiver": pipeline.start_output_receiver, "drain_output": pipeline.drain_output,
        "track_monitor": pipeline.track_monitor,
    }
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec",
                 flags=__future__.annotations.compiler_flag), namespace)
    processes = {}

    async def scenario():
        args = [1, "启动验收", processes]
        if scheduled:
            args.append(status)
        if status_write_fails and not scheduled:
            with pytest.raises(HTTPException):
                await namespace[function_name](*args)
        else:
            await namespace[function_name](*args)
        await pipeline.drain_monitors()
    asyncio.run(scenario())
    pipeline.flush_logs()
    rows = list(map(json.loads, (writer / "fetcher.log").read_text(encoding="utf-8").splitlines()))
    traceback_index = next(index for index, row in enumerate(rows) if "RuntimeError: 末尾报错" in row["message"])
    exit_index = next(index for index, row in enumerate(rows) if row.get("event") in {"task_ended", "task_failed"})
    assert traceback_index < exit_index
    assert "returncode=1" in rows[exit_index]["message"]
    assert statuses[0] is True and statuses[-1] is False
    assert not processes
