"""Mardi 专用连接的边界、队列、参考确认与文件一致性测试。"""

import asyncio
import csv
import json
import uuid
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from PIL import Image

from src.dify_mardi.analysis import ANALYSIS_SCHEMA, Analyzer, aggregate, validate
from src.dify_mardi.common import TASK_ID, TEMP_ROOT, Store, authorize
from src.dify_mardi.engine import Engine
from src.dify_mardi.graphs import DEFINITIONS
from src.dify_mardi.reports import counts, export, signature, verify_download
from src.dify_mardi.server import create_app
from src.dify_mardi.source import Source


@pytest.fixture(autouse=True)
def report_image_download(monkeypatch):
    # 仅替换报表的下载器；阶段图片下载测试仍走自己的真实边界检查。
    class FixtureResolver:
        def __init__(self, **kwargs):
            pass

        def _download_image(self, url, directory, index):
            path = directory / f"fixture-{index}.png"
            with Image.new("RGB", (240, 320), "#307650") as picture:
                picture.save(path)
            return str(path)

    monkeypatch.setattr("src.dify_mardi.report_images.ImageResolver", FixtureResolver)


@pytest.fixture
def tmp_path():
    # 普通测试产物继承项目权限，不使用 Python 3.13 的 Windows 仅创建者临时 ACL。
    path = TEMP_ROOT.parent / "tests" / uuid.uuid4().hex
    path.mkdir(parents=True)
    return path


def stage(status="pass", **extra):
    return {"status": status, "grade": "全新", "summary": "可见证据", "evidence": ["P1：衣物可见"],
            "missing": [], "conflict": False, "applicable": "yes", "checks": [], **extra}


class FakeSource:
    def __init__(self):
        self.items = [{"item_id": str(i), "title": "卫衣" + str(i), "description": "描述", "price": 150,
                       "link": "https://example.test/item/" + str(i), "images": ["https://img.alicdn.com/test.jpg"],
                       "crawled_at": "2026-11-04T00:00:00+00:00"} for i in range(1, 4)]

    def snapshot(self, limit, item_ids, date_from, date_to):
        if item_ids and any(item not in {x["item_id"] for x in self.items} for item in item_ids):
            raise ValueError("指定商品不属于任务")
        return [dict(item) for item in self.items if not item_ids or item["item_id"] in item_ids][:limit]

    def model(self):
        return {"model": "frozen-model", "service_tier": "", "provider": "codex", "config_id": "fixture"}


class FakeAnalyzer:
    def __init__(self):
        self.calls = []

    async def analyze(self, phase, item, prompt, model, reference, paths, check_cancel, authenticity_mode="reference"):
        check_cancel()
        self.calls.append((phase, item["item_id"], prompt, model["model"]))
        if phase == "condition":
            return stage({"1": "pass", "2": "fail", "3": "unknown"}[item["item_id"]])
        return stage("pass" if reference or authenticity_mode == "visual_rules" else "unknown", summary="满足图片条件" if authenticity_mode == "visual_rules" else "参考一致" if reference else "缺少正品参考")

    async def reference_rules(self, paths, metadata, model, check_cancel):
        return {"summary": "规则草稿", "rules": [{"id": "R1", "criterion": "可见字样", "required": True, "image_labels": ["R1"]}]}


def build(tmp_path):
    settings = {"owner_id": str(uuid.uuid4()), "task_id": TASK_ID, "token": "t" * 48, "state_root": str(tmp_path / "state")}
    engine = Engine(settings, FakeSource(), FakeAnalyzer())
    async def run_item(arguments):
        b, item = arguments["batch_id"], arguments["item_id"]
        engine.start_phase(b, item, "condition", engine.batch(b)["condition_prompt"])
        await wait_phase(engine, b, item, "condition")
        if engine.context(b, item)["proceed"] == "yes":
            engine.start_phase(b, item, "authenticity", engine.context(b, item)["authenticity_prompt"])
            await wait_phase(engine, b, item, "authenticity")
        engine.finish(b, item)
    engine.call_mcp = run_item
    return engine


async def wait_phase(engine, batch_id, item_id, phase):
    job = engine.phase_jobs(batch_id, item_id, phase)[-1]
    while (await engine.job_status(job["id"], 0))["done"] is False:
        await asyncio.sleep(.002)


async def wait_batch(engine, batch_id):
    for _ in range(1000):
        saved = engine.batch(batch_id)
        if saved["status"] not in {"queued", "running"} and (saved["status"] != "completed" or saved.get("auto_excel") or saved.get("report_error")):
            return
        await asyncio.sleep(.002)
    raise AssertionError("批次未完成")


def test_blank_prompt_and_scope(tmp_path):
    async def run():
        engine = build(tmp_path)
        with pytest.raises(ValueError, match="提示词"):
            engine.create_batch({"condition_prompt": "  "})
        with pytest.raises(ValueError):
            engine.create_batch({"condition_prompt": "自定义", "item_ids": "other"})
        duplicate = engine.create_batch({"condition_prompt": "自定义", "item_ids": "1,1", "limit": 3})
        assert len(duplicate["items"]) == 1
        original_items = engine.source.items
        engine.source.items = []
        with pytest.raises(ValueError, match="1至20"):
            engine.create_batch({"condition_prompt": "自定义"})
        engine.source.items = original_items
        batch = engine.create_batch({"condition_prompt": "自定义", "limit": 3})
        with pytest.raises(PermissionError):
            engine.item(batch["id"], "foreign")
        other = Store(tmp_path / "state", "other-owner")
        with pytest.raises(FileNotFoundError):
            other.get("batches", batch["id"])
        with pytest.raises(ValueError):
            engine.store.get("batches", "../outside")
        engine.store.update("batches", batch["id"], lambda row: row.update(task_id="other-task"))
        with pytest.raises(PermissionError):
            engine.cancel(batch["id"])
        assert engine.store.get("batches", batch["id"])["status"] == "queued"
        await engine.close()
    asyncio.run(run())


def test_queue_freeze_cache_and_exports(tmp_path):
    async def run():
        engine = build(tmp_path)
        request_id = str(uuid.uuid4())
        payload = {"condition_prompt": "用户原文标准", "authenticity_prompt": "用户正品比对标准", "limit": 3, "request_id": request_id}
        batch = engine.create_batch(payload)
        engine.source.items[0]["description"] = "后来变更"
        engine.source.model = lambda: {"model": "later", "service_tier": ""}
        assert engine.create_batch(payload)["id"] == batch["id"]
        with pytest.raises(ValueError, match="不同"):
            engine.create_batch({**payload, "condition_prompt": "不同标准"})
        with pytest.raises(ValueError, match="不同"):
            engine.create_batch({**payload, "authenticity_prompt": "不同正品标准"})
        await wait_batch(engine, batch["id"])
        finished = engine.batch(batch["id"])
        assert finished["items"][0]["description"] == "描述"
        assert counts(finished) == {"total": 3, "processed": 3, "pass": 1, "exclude": 1, "review": 1}
        assert finished["authenticity_mode"] == "visual_rules"
        assert "不代表正品鉴定" in finished["results"]["1"]["reason"]
        assert finished["results"]["1"]["condition"]["result"] == "PASS"
        assert finished["results"]["2"]["condition"]["is_new"] is False
        assert finished["results"]["3"]["condition"]["is_new"] is None
        assert [call[0:2] for call in engine.analyzer.calls] == [("condition", "1"), ("authenticity", "1"), ("condition", "2"), ("condition", "3")]
        assert all(call[2] == "用户原文标准" for call in engine.analyzer.calls if call[0] == "condition")
        assert all(call[2] == "用户正品比对标准" for call in engine.analyzer.calls if call[0] == "authenticity")
        assert all(call[3] == "frozen-model" for call in engine.analyzer.calls)
        before = len(engine.analyzer.calls)
        engine.resume(batch["id"])
        await wait_batch(engine, batch["id"])
        assert len(engine.analyzer.calls) == before
        ids = {ext: export(engine.store, engine.batch(batch["id"]), ext) for ext in ("xlsx", "csv", "json")}
        workbook = load_workbook(engine.store.path("exports", ids["xlsx"], ".data.xlsx"))
        try:
            assert workbook.sheetnames == ["全部结果", "通过", "排除", "待复核"]
            assert workbook.active.title == "全部结果"
            excel_results = {row[0]: row[6] for row in workbook["全部结果"].iter_rows(min_row=2, values_only=True)}
            classified = [row for sheet in list(workbook)[1:] for row in sheet.iter_rows(min_row=2, values_only=True)]
            assert len(classified) == 3
            assert excel_results == {row[0]: row[6] for row in classified}
            excel_ids = set(excel_results)
        finally:
            workbook.close()
        with engine.store.path("exports", ids["csv"], ".data.csv").open(encoding="utf-8", newline="") as stream:
            csv_ids = {row[0] for row in list(csv.reader(stream))[1:]}
        data = json.loads(engine.store.path("exports", ids["json"], ".data.json").read_text(encoding="utf-8"))
        assert excel_ids == csv_ids == {row[0] for row in data["rows"]} == {"1", "2", "3"}
        assert excel_results == {row[0]: row[6] for row in data["rows"]}
        await engine.close()
    asyncio.run(run())


def test_excel_embeds_gallery_without_image_links(tmp_path, monkeypatch):
    from src.dify_mardi import report_images
    from zipfile import ZipFile
    calls = []
    original = report_images.ImageResolver._download_image

    def download(self, url, directory, index):
        calls.append(url)
        return original(self, url, directory, index)

    monkeypatch.setattr(report_images.ImageResolver, "_download_image", download)

    async def run():
        engine = build(tmp_path)
        engine.source.items[0]["images"] *= 2
        batch = engine.create_batch({"condition_prompt": "标准", "limit": 3})
        await wait_batch(engine, batch["id"])
        report = engine.batch(batch["id"])["auto_excel"]
        file = engine.store.path("exports", report["export_id"], ".data.xlsx")
        with ZipFile(file) as archive:
            assert len([name for name in archive.namelist() if name.startswith("xl/media/")]) == 6
            assert b"img.alicdn.com" not in b"".join(archive.read(name) for name in archive.namelist() if name.startswith("xl/worksheets/"))
        book = load_workbook(file)
        try:
            assert book.active["F1"].value == "商品图片"
            assert book.active["F2"].value == "2 张图片"
            assert len(book.active._images) == 3
            for sheet in book:
                assert len(sheet._images) == sheet.max_row - 1
                for picture in sheet._images:
                    anchor = picture.anchor
                    assert anchor._from.col == 5
                    assert anchor.ext.cx / 9525 + 6 < sheet.column_dimensions["F"].width * 7 + 5
                    assert anchor.ext.cy / 9525 + 44 <= sheet.row_dimensions[anchor._from.row + 1].height / .75
            assert engine.ensure_excel(batch["id"]) == report
            assert len(calls) == 1
        finally:
            book.close()
        await engine.close()
    asyncio.run(run())


def test_excel_missing_failed_and_many_images_are_visible(tmp_path, monkeypatch):
    from src.dify_mardi import report_images
    from src.image_resolver import ImageDownloadError
    original = report_images.ImageResolver._download_image

    def download(self, url, directory, index):
        if "bad" in url:
            raise ImageDownloadError("network_error")
        return original(self, url, directory, index)

    monkeypatch.setattr(report_images.ImageResolver, "_download_image", download)

    async def run():
        engine = build(tmp_path)
        engine.source.items[0]["images"] = []
        engine.source.items[1]["images"] = ["https://img.alicdn.com/bad.jpg"]
        engine.source.items[2]["images"] = ["https://img.alicdn.com/test.jpg"] * 31 + ["https://img.alicdn.com/bad.jpg"]
        batch = engine.create_batch({"condition_prompt": "标准", "limit": 3})
        await wait_batch(engine, batch["id"])
        saved = engine.batch(batch["id"])
        book = load_workbook(engine.store.path("exports", saved["auto_excel"]["export_id"], ".data.xlsx"))
        try:
            sheet = book.active
            assert sheet["F2"].value == "暂无商品图片"
            assert "图片加载失败" in sheet["F3"].value
            assert "网络失败" in sheet["F3"].value
            assert "30 张图片" in sheet["F4"].value and "仅展示前 30 张" in sheet["F4"].value
            assert len(sheet._images) == 1 and sheet.row_dimensions[4].height <= 409
            # 缺图商品原本就需复核，导出失败不新增或改变筛选结果。
            assert counts(saved) == {"total": 3, "processed": 3, "pass": 0, "exclude": 1, "review": 2}
        finally:
            book.close()
        await engine.close()
    asyncio.run(run())


def test_report_download_rejects_local_urls_and_corrupt_images(tmp_path, monkeypatch):
    from src.dify_mardi import report_images
    from src.image_resolver import ImageResolver

    monkeypatch.setattr("src.image_resolver.requests.get", lambda *args, **kwargs: pytest.fail("不可信地址不得访问网络"))
    resolver = ImageResolver(max_images=30, max_bytes=10 * 1024**2, timeout_seconds=8)
    for url in ["file:///C:/private.png", "http://127.0.0.1/private", "https://img.alicdn.com.evil.test/a.png"]:
        picture, reason = report_images._thumbnail(resolver, url, tmp_path, 0)
        assert picture is None and reason

    def corrupt(url, directory, index):
        path = directory / "corrupt.png"
        path.write_bytes(b"not an image")
        return str(path)

    resolver._download_image = corrupt
    assert report_images._thumbnail(resolver, "https://img.alicdn.com/a.png", tmp_path, 0) == (None, "图片损坏或尺寸过大")
    assert not (tmp_path / "corrupt.png").exists()


def test_excel_download_does_not_block_health_or_state(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import src.dify_mardi.engine as module

    async def completed():
        engine = build(tmp_path)
        batch = engine.create_batch({"condition_prompt": "标准", "limit": 1})
        await wait_batch(engine, batch["id"])
        await engine.close()
        return engine, batch["id"]

    engine, batch_id = asyncio.run(completed())
    old_report = engine.batch(batch_id)["auto_excel"]
    engine.store.update("batches", batch_id, lambda value: value["auto_excel"].update(fingerprint="旧版无图片报表"))
    calls_before = list(engine.analyzer.calls)
    started, release = Event(), Event()
    original = module.export

    def delayed(*args):
        started.set()
        assert release.wait(5), "等待测试释放图片下载"
        return original(*args)

    monkeypatch.setattr(module, "export", delayed)
    with TestClient(create_app(engine.settings, engine)) as client, ThreadPoolExecutor(max_workers=2) as pool:
        request = pool.submit(client.get, "/v1/mardi/batches/" + batch_id + "/result", headers={"Authorization": "Bearer " + engine.settings["token"]})
        try:
            assert started.wait(2)
            health = pool.submit(client.get, "/health")
            assert health.result(timeout=2).status_code == 200
            assert engine.batch(batch_id)["status"] == "completed"
        finally:
            release.set()
        result = request.result(timeout=5).json()
        assert result["export_id"] != old_report["export_id"]
        assert result["counts"]["processed"] == 1
        assert engine.analyzer.calls == calls_before


def test_automatic_excel_cache_and_report_failure(tmp_path, monkeypatch):
    import src.dify_mardi.engine as module
    async def run():
        engine = build(tmp_path)
        # 没有通过的商品也必须默认展示全部结果。
        batch = engine.create_batch({"condition_prompt": "标准", "item_ids": "2,3", "limit": 3})
        await wait_batch(engine, batch["id"])
        report = engine.batch(batch["id"])["auto_excel"]
        assert engine.ensure_excel(batch["id"]) == report
        assert not engine.batch(batch["id"])["report_error"]
        workbook = load_workbook(engine.store.path("exports", report["export_id"], ".data.xlsx"))
        try:
            assert workbook.active.title == "全部结果" and workbook.active.max_row == 3
            assert workbook["通过"].max_row == 1
        finally:
            workbook.close()
        before = len(engine.analyzer.calls)
        assert (await engine.batch_wait(batch["id"], 20))["status"] == "completed"
        assert len(engine.analyzer.calls) == before
        real_export = module.export
        def fail(*args):
            raise OSError("模拟磁盘写入失败")
        monkeypatch.setattr(module, "export", fail)
        broken = engine.create_batch({"condition_prompt": "标准", "limit": 1})
        await wait_batch(engine, broken["id"])
        saved = engine.batch(broken["id"])
        assert saved["status"] == "completed" and saved["results"] and saved["report_error"]
        monkeypatch.setattr(module, "export", real_export)
        assert engine.ensure_excel(broken["id"])
        assert not engine.batch(broken["id"])["report_error"]
        await engine.close()
    asyncio.run(run())


def test_cancel_recovery_and_errors(tmp_path):
    async def run():
        engine = build(tmp_path)
        gate = asyncio.Event()
        original = engine.call_mcp
        async def blocked(arguments):
            await gate.wait()
            await original(arguments)
        engine.call_mcp = blocked
        batch = engine.create_batch({"condition_prompt": "标准", "limit": 3})
        await asyncio.sleep(.01)
        engine.cancel(batch["id"])
        assert engine.status(batch["id"])["status"] == "cancelled"
        await asyncio.sleep(.01)
        assert not engine.analyzer.calls
        gate.set()
        engine.resume(batch["id"])
        await wait_batch(engine, batch["id"])
        assert engine.status(batch["id"])["counts"]["processed"] == 3
        # 服务重启不自动消耗模型用量。
        engine.store.update("batches", batch["id"], lambda row: row.update(status="running"))
        engine.recover()
        assert engine.batch(batch["id"])["status"] == "paused"
        await engine.close()
    asyncio.run(run())


def test_failed_stage_retries_only_explicitly(tmp_path):
    async def run():
        engine = build(tmp_path)
        original = engine.analyzer.analyze
        async def fail(*args, **kwargs):
            raise TimeoutError("fixture timeout")
        engine.analyzer.analyze = fail
        batch = engine.create_batch({"condition_prompt": "标准", "item_ids": ["1"], "limit": 1})
        await wait_batch(engine, batch["id"])
        result = engine.batch(batch["id"])["results"]["1"]
        assert result["decision"] == "review" and result["error"]
        engine.analyzer.analyze = original
        engine.resume(batch["id"])
        await wait_batch(engine, batch["id"])
        assert not engine.batch(batch["id"])["results"]["1"]["error"]
        await engine.close()
    asyncio.run(run())


def test_reference_draft_requires_confirmation(tmp_path):
    async def run():
        engine = build(tmp_path)
        async def ingest(files):
            return [str(uuid.uuid4())]
        engine.ingest_files = ingest
        engine.assets.resolve_model = lambda *args: Path("fixture.jpg")
        payload = {"operation": "生成参考草稿", "style": "款式A", "source": "用户购买凭证", "known_genuine": True, "files": [{}]}
        job = await engine.reference_action(payload)
        while not (await engine.job_status(job["id"]))["done"]:
            await asyncio.sleep(.002)
        draft_id = engine.store.get("jobs", job["id"])["result"]["draft_id"]
        with pytest.raises(ValueError, match="草稿"):
            engine.reference(draft_id)
        with pytest.raises(ValueError, match="明确"):
            await engine.reference_action({"operation": "确认规则入库", "reference_id": draft_id})
        approved = await engine.reference_action({"operation": "确认规则入库", "reference_id": draft_id, "confirm": True})
        ref_id = approved["result"]["reference_id"]
        assert engine.reference(ref_id)["rules"][0]["criterion"] == "可见字样"
        assert engine.store.get("references", draft_id)["status"] == "draft_ready"
        with pytest.raises(ValueError, match="正品判定提示词"):
            engine.create_batch({"condition_prompt": "标准", "item_ids": ["1"], "limit": 1, "reference_id": ref_id})
        batch = engine.create_batch({"condition_prompt": "标准", "authenticity_prompt": "用户自行编写的正品标准", "item_ids": ["1"], "limit": 1, "reference_id": ref_id})
        await wait_batch(engine, batch["id"])
        assert engine.batch(batch["id"])["results"]["1"]["decision"] == "pass"
        await engine.close()
    asyncio.run(run())


def test_reference_fetch_boundary(tmp_path):
    async def run():
        engine = build(tmp_path)
        for url in ["file:///C:/secret", "http://127.0.0.1:8000/.env", "http://evil.test/files/x", "http://127.0.0.1:18080/console/api/apps"]:
            with pytest.raises(ValueError, match="本机 Dify"):
                await engine.ingest_files([{"url": url}])
        await engine.close()
    asyncio.run(run())


def test_reference_relative_upload_url(tmp_path, monkeypatch):
    engine = build(tmp_path)
    requested = []
    def respond(request):
        requested.append(str(request.url))
        return httpx.Response(200, content=b"fixture", headers={"content-type": "image/png"})
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs))
    engine.assets.create = MagicMock(return_value={"id": "fixture-asset"})
    path = "/files/" + str(uuid.uuid4()) + "/file-preview"
    result = asyncio.run(engine.ingest_files([{"url": path + "?timestamp=1&sign=test", "filename": "fixture.png"}]))
    assert result == ["fixture-asset"]
    assert requested == ["http://127.0.0.1:18080" + path + "?timestamp=1&sign=test"]


def test_schema_and_evidence_rules():
    with pytest.raises(ValueError):
        validate({**stage(), "conflict": "false"}, ANALYSIS_SCHEMA)
    item = {"images": ["https://img.alicdn.com/a"]}
    assert aggregate("condition", [stage(conflict=True)], None, item)["status"] == "unknown"
    assert aggregate("condition", [stage(evidence=[])], None, item)["status"] == "unknown"
    assert aggregate("condition", [stage("fail", evidence=[])], None, item)["status"] == "unknown"
    assert aggregate("condition", [stage("fail", conflict=True)], None, item)["status"] == "fail"
    reference = {"rules": [{"id": "R1", "required": True}]}
    assert aggregate("authenticity", [stage(applicable="no")], reference, item)["status"] == "unknown"
    assert aggregate("authenticity", [stage(checks=[{"rule_id": "R1", "status": "fail", "evidence": ["P1/R1：特征不一致"]}])], reference, item)["status"] == "fail"
    assert aggregate("authenticity", [stage(checks=[{"rule_id": "R1", "status": "pass", "evidence": ["P1/R1"]}])], reference, item)["status"] == "pass"
    assert aggregate("authenticity", [stage(missing=["图片模糊"], checks=[{"rule_id": "R1", "status": "pass", "evidence": ["P1/R1"]}])], reference, item)["status"] == "unknown"
    assert aggregate("authenticity", [stage(checks=[{"rule_id": "R1", "status": "fail", "evidence": ["P1/R1"]}]), stage(applicable="no")], reference, item)["status"] == "unknown"


def test_auth_download_and_api(tmp_path):
    engine = build(tmp_path)
    with TestClient(create_app(engine.settings, engine)) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/v1/mardi/items/context", params={"batch_id": str(uuid.uuid4()), "item_id": "foreign"}).status_code == 403
        headers = {"Authorization": "Bearer " + engine.settings["token"]}
        assert client.post("/v1/mardi/batches/action", headers=headers, json={"operation": "开始分析", "condition_prompt": ""}).status_code == 400
        assert client.get("/v1/mardi/jobs/../outside", headers=headers).status_code in {400, 404}
        batch = client.post("/v1/mardi/batches/action", headers=headers, json={"operation": "开始分析", "condition_prompt": "标准", "limit": 1}).json()
        batch_id = batch["batch_id"]
        assert client.get(f"/v1/mardi/batches/{batch_id}/wait").status_code == 403
        assert client.get(f"/v1/mardi/batches/{batch_id}/wait?wait=20", headers=headers).json()["done"] is True
        result = client.get(f"/v1/mardi/batches/{batch_id}/result", headers=headers).json()
        assert result["download_url"] and result["done"]
        assert client.get(result["download_url"]).status_code == 200
        assert client.get(result["report_url"]).status_code == 200
        from urllib.parse import urlsplit
        page = urlsplit(result["report_url"])
        assert client.get(page.path + "/status?" + page.query).json()["counts"]["processed"] == 1
        assert client.get(page.path + "/status?expires=0&signature=bad").status_code == 403
        # 报表签名不能替代下载签名，也不能换成其他用户、任务或批次。
        assert client.get("/download/" + result["export_id"] + "?" + page.query).status_code == 403
        other_id = str(uuid.uuid4())
        assert client.get(page.path.replace(batch_id, other_id) + "?" + page.query).status_code == 403
        engine.store.update("batches", batch_id, lambda row: row.update(task_id="other-task"))
        assert client.get(result["report_url"]).status_code == 403
        assert client.get(f"/v1/mardi/batches/{batch_id}/result", headers=headers).status_code == 403
    with pytest.raises(PermissionError):
        authorize("Bearer wrong", engine.settings["token"])
    with pytest.raises(PermissionError):
        verify_download(engine.settings["token"], str(uuid.uuid4()), 0, "bad")


def test_readonly_source_binding():
    source = Source.__new__(Source)
    source.owner = str(uuid.uuid4())
    source.task = lambda: None
    connection = MagicMock()
    connection.execute.return_value.mappings.return_value.all.return_value = []
    class Connection:
        def __enter__(self): return connection
        def __exit__(self, *args): pass
    source.connection = lambda: Connection()
    with pytest.raises(ValueError, match="没有"):
        source.snapshot(5)
    sql, params = connection.execute.call_args.args
    assert "task_id=:task AND owner_id=:owner" in str(sql)
    assert params["task"] == TASK_ID and params["owner"] == source.owner
    with pytest.raises(ValueError):
        source.snapshot(21)
    with pytest.raises(ValueError):
        source.snapshot(5, date_from="2026-11-05", date_to="2026-11-01")
    from datetime import datetime, timezone
    connection.execute.return_value.mappings.return_value.all.return_value = [{
        "item_id": "1", "product_info": {"当前售价": "¥199", "商品图片列表": ["https://img.alicdn.com/a"]},
        "crawled_at": datetime.now(timezone.utc)}]
    assert source.snapshot(1)[0]["price"] == "¥199"


def test_missing_product_evidence():
    async def run():
        analyzer = Analyzer()
        for item in ({"images": [], "description": ""}, {"images": [], "description": "有描述但没有图片"}):
            result = await analyzer.analyze("authenticity", item, "标准", {}, None, [], lambda: None, authenticity_mode="visual_rules")
            assert result["status"] == "unknown" and result["missing"]
    asyncio.run(run())


def test_mcp_initializes_before_call(tmp_path, monkeypatch):
    engine = build(tmp_path)
    engine.settings["item_mcp_url"] = "http://127.0.0.1:18080/mcp/server/private-token/mcp"
    methods = []
    def respond(request):
        payload = json.loads(request.content)
        methods.append(payload["method"])
        result = {"tools": [{"name": "item"}]} if payload["method"] == "tools/list" else {}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs))
    asyncio.run(engine._call_mcp({"batch_id": "test", "item_id": "1"}))
    assert methods == ["initialize", "tools/list", "tools/call"]


def test_local_broker_reuses_password(tmp_path, monkeypatch):
    from src.dify_mardi.deploy import repair_local_broker
    directory = tmp_path / "docker"
    directory.mkdir()
    env = directory / ".env"
    env.write_text("REDIS_PASSWORD=existing-value\nCELERY_BROKER_URL=redis://:old@redis:6379/1\n", encoding="utf-8")
    run = MagicMock(return_value=MagicMock(returncode=0))
    monkeypatch.setattr("src.dify_mardi.deploy.subprocess.run", run)
    assert repair_local_broker(tmp_path) is True
    assert "redis://:existing-value@redis:6379/1" in env.read_text(encoding="utf-8")
    assert run.call_count == 2
    assert repair_local_broker(tmp_path) is False


def test_graph_references_and_no_embedded_secret():
    for _, _, factory in DEFINITIONS.values():
        graph = factory()
        ids = {node["id"] for node in graph["nodes"]}
        assert len(ids) == len(graph["nodes"])
        assert all(edge["source"] in ids and edge["target"] in ids for edge in graph["edges"])
        assert "{{#env.MARDI_TOKEN#}}" in json.dumps(graph)
        assert all(node["type"] == "custom-loop-start" for node in graph["nodes"] if node["data"]["type"] == "loop-start")


def test_one_click_patch_preserves_prompts_and_routes():
    from src.dify_mardi.graphs import batch_graph, add_batch_automation
    graph = batch_graph()
    assert add_batch_automation(graph) == graph
    nodes = {node["id"]: node for node in graph["nodes"]}
    assert nodes["batch_wait_loop"]["data"]["loop_count"] == 100
    edges = {(edge["source"], edge["sourceHandle"], edge["target"]) for edge in graph["edges"]}
    assert ("batch_wait_decision", "true", "batch_wait_loop") in edges
    assert ("batch_wait_decision", "false", "render") in edges
    assert ("batch_result", "source", "auto_render") in edges
    # 模拟已部署旧画布，增量升级不得覆盖用户修改的提示词。
    old = {**graph, "nodes": [node for node in graph["nodes"] if not node["id"].startswith(("batch_wait", "batch_result", "auto_"))],
           "edges": [edge for edge in graph["edges"] if edge["source"] in {"start", "payload", "render"}]}
    old["edges"].append({"source": "submit", "target": "render"})
    fields = old["nodes"][0]["data"]["variables"]
    next(value for value in fields if value["variable"] == "condition_prompt")["default"] = "我自己写的提示词"
    updated = add_batch_automation(old)
    assert next(value for value in updated["nodes"][0]["data"]["variables"] if value["variable"] == "condition_prompt")["default"] == "我自己写的提示词"
    assert not any(node["id"] == "batch_wait_route" for node in old["nodes"])


def test_prompt_input_patch_preserves_edits():
    from src.dify_mardi.deploy import add_prompt_input
    from src.dify_mardi.graphs import batch_graph
    graph = batch_graph()
    nodes = {node["id"]: node for node in graph["nodes"]}
    fields = nodes["start"]["data"]["variables"]
    fields[:] = [value for value in fields if value["variable"] != "authenticity_prompt"]
    nodes["payload"]["data"]["variables"][:] = [value for value in nodes["payload"]["data"]["variables"] if value["variable"] != "authenticity_prompt"]
    next(value for value in fields if value["variable"] == "condition_prompt")["default"] = "用户已保存的成色标准"
    nodes["payload"]["position"]["y"] = 500
    patched = add_prompt_input(graph)
    assert add_prompt_input(patched) == patched
    patched_nodes = {node["id"]: node for node in patched["nodes"]}
    patched_fields = {value["variable"]: value for value in patched_nodes["start"]["data"]["variables"]}
    assert patched_fields["condition_prompt"]["default"] == "用户已保存的成色标准"
    assert patched_fields["authenticity_prompt"]["type"] == "paragraph"
    assert not patched_fields["authenticity_prompt"].get("default")
    assert patched_nodes["payload"]["position"]["y"] == 500
    assert "authenticity_prompt" not in {value["variable"] for value in fields}


def test_visual_rule_groups():
    item = {"images": ["https://img.alicdn.com/a"]}
    assert aggregate("authenticity", [stage(), stage("unknown", missing=["此角度未拍领口"])], None, item, "visual_rules")["status"] == "pass"
    assert aggregate("authenticity", [stage("fail"), stage("unknown")], None, item, "visual_rules")["status"] == "fail"
    assert aggregate("authenticity", [stage(), stage("fail")], None, item, "visual_rules")["status"] == "unknown"
    assert aggregate("authenticity", [stage("unknown", evidence=[])], None, item, "visual_rules")["status"] == "unknown"


def test_visual_analysis_without_reference_and_missing_condition_evidence(tmp_path, monkeypatch):
    async def run():
        monkeypatch.setattr("src.dify_mardi.analysis.TEMP_ROOT", tmp_path / "calls")
        async def resolve(self, urls, directory):
            return SimpleNamespace(local_paths=[str(Path(directory) / str(i)) for i, _ in enumerate(urls)], failed_count=0)
        monkeypatch.setattr("src.dify_mardi.analysis.ImageResolver.resolve", resolve)
        analyzer = Analyzer()
        prompts = []
        async def invoke(prompt, paths, model, schema, work, check_cancel):
            prompts.append((prompt, len(paths)))
            return stage()
        analyzer.invoke = invoke
        item = {"title": "全新衣服", "images": ["image"], "description": "全新未穿未试穿未洗涤", "price": 10}
        result = await analyzer.analyze("authenticity", item, "用户红色吊绳或红色吊牌标准", {}, None, [], lambda: None, authenticity_mode="visual_rules")
        assert result["status"] == "pass"
        assert "用户红色吊绳或红色吊牌标准" in prompts[-1][0]
        for missing in ({**item, "images": []}, {**item, "description": ""}):
            result = await analyzer.analyze("condition", missing, "用户全新标准", {}, None, [], lambda: None)
            assert result["status"] == "unknown" and result["missing"]
        async def reject(*args, **kwargs):
            return stage("fail", conflict=True, evidence=["描述原文：只试穿一次"])
        analyzer.invoke = reject
        result = await analyzer.analyze("condition", {**item, "images": []}, "排除试穿", {}, None, [], lambda: None)
        assert result["status"] == "fail"
    asyncio.run(run())


def test_user_default_prompts_preserve_other_fields():
    from src.dify_mardi.deploy import apply_prompt_defaults
    from src.dify_mardi.graphs import batch_graph
    from src.dify_mardi.prompts import AUTHENTICITY_PROMPT, CONDITION_PROMPT
    graph = batch_graph()
    fields = graph["nodes"][0]["data"]["variables"]
    next(v for v in fields if v["variable"] == "limit")["default"] = 7
    patched = apply_prompt_defaults(graph)
    values = {v["variable"]: v for v in patched["nodes"][0]["data"]["variables"]}
    assert values["condition_prompt"]["default"] == CONDITION_PROMPT
    assert values["authenticity_prompt"]["default"] == AUTHENTICITY_PROMPT
    assert values["limit"]["default"] == 7
    assert "不要求卖家额外写" in CONDITION_PROMPT


def test_database_start_only_existing_local_cluster(tmp_path, monkeypatch):
    import src.dify_mardi.database as module
    data = tmp_path / "postgres"
    data.mkdir()
    (data / "PG_VERSION").write_text("17", encoding="utf-8")
    runtime = tmp_path / ".tmp/dependencies/portable-pg/postgresql-17.11-3-windows-x64/bin"
    runtime.mkdir(parents=True)
    (runtime / "pg_ctl.exe").write_text("fixture", encoding="utf-8")
    source = SimpleNamespace(values={"DATABASE_URL": "postgresql://127.0.0.1:5432/test", "POSTGRES_DATA_DIR": str(data)},
                             engine=MagicMock(), task=MagicMock())
    monkeypatch.setattr(module, "PROJECT", tmp_path)
    monkeypatch.setattr(module, "load_settings", lambda: {"owner_id": "fixture"})
    monkeypatch.setattr(module, "Source", lambda owner: source)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    probe = MagicMock()
    probe.__enter__.return_value.connect_ex.return_value = 1
    monkeypatch.setattr(module.socket, "socket", lambda: probe)
    invoke = MagicMock(side_effect=[SimpleNamespace(returncode=3), SimpleNamespace(returncode=0)])
    monkeypatch.setattr(module.subprocess, "run", invoke)
    module.ensure_database()
    assert [call.args[0][1] for call in invoke.call_args_list] == ["status", "start"]
    assert "capture_output" not in invoke.call_args_list[-1].kwargs
    source.task.assert_called_once()
    (data / "PG_VERSION").write_text("16", encoding="utf-8")
    invoke.reset_mock()
    with pytest.raises(RuntimeError, match="数据目录"):
        module.ensure_database()
    invoke.assert_not_called()
    source.values["DATABASE_URL"] = "postgresql://example.test:5432/test"
    with pytest.raises(RuntimeError, match="数据库服务"):
        module.ensure_database()
    invoke.assert_not_called()


@pytest.mark.parametrize("description,expected", [
    ("全新", "pass"), ("吊牌", "pass"), ("试穿", "pass"), ("盲盒", "pass"),
    ("刚收全新，成色很棒", "pass"), ("全新带吊牌，放衣柜有点皱", "pass"),
    ("代购盲盒开出来的", "pass"), ("只试穿过一次", "pass"), ("只试穿 过一次", "pass"),
    ("试穿了一下", "pass"), ("全新未穿过", "pass"), ("全新没有穿过", "pass"),
    ("吊牌还在，从未穿过", "pass"), ("全新并没有穿过", "pass"),
    ("全新，穿过一次", "fail"), ("带吊牌，穿了两次", "fail"), ("盲盒出，非全新", "fail"),
    ("仅试穿过一次，后来穿了两天", "fail"), ("全新，没怎么穿过", "fail"),
    ("全新，没穿过几次", "fail"), ("全新，不是没穿过", "fail"), ("穿过一次", "fail"),
    ("全新未穿过，但姐姐穿了一次", "fail"), ("全新，洗过一次", "pass"),
    ("99新，成色很棒", "unknown"), ("", "unknown"),
])
def test_description_keyword_policy(description, expected):
    from src.dify_mardi.condition_rules import analyze_description
    result = analyze_description(description)
    assert result["status"] == expected
    assert not result["coverage"] and not result["groups"]
    if expected != "unknown":
        assert result["evidence"] and not result["missing"]


def test_keyword_condition_pipeline_and_custom_prompt(tmp_path):
    from src.dify_mardi.prompts import CONDITION_PROMPT
    from src.dify_mardi.condition_rules import KEYWORD_MODE, mode_for_prompt
    async def run():
        engine = build(tmp_path)
        for item, description in zip(engine.source.items, ["全新带吊牌", "全新，穿过一次", "成色很好"]):
            item["description"] = description
        batch = engine.create_batch({"condition_prompt": CONDITION_PROMPT, "authenticity_prompt": "红绳或红牌", "limit": 3})
        await wait_batch(engine, batch["id"])
        saved = engine.batch(batch["id"])
        assert saved["condition_mode"] == KEYWORD_MODE
        assert counts(saved) == {"total": 3, "processed": 3, "pass": 1, "exclude": 1, "review": 1}
        assert [call[:2] for call in engine.analyzer.calls] == [("authenticity", "1")]
        assert saved["results"]["1"]["condition"]["is_new"] is None
        assert saved["results"]["2"]["condition"]["result"] == "REJECT"
        assert saved["results"]["2"]["condition"]["matched_veto_words"] == ["穿过"]
        assert saved["auto_excel"]
        # 用户改过提示词时尊重自定义标准，不把固定关键词规则强加到旧/自定义批次。
        assert mode_for_prompt(CONDITION_PROMPT + "\n我要求额外审核") == "model"
        custom = engine.create_batch({"condition_prompt": "我的图文标准", "limit": 1})
        await wait_batch(engine, custom["id"])
        assert engine.batch(custom["id"])["condition_mode"] == "model"
        assert ("condition", "1") in [call[:2] for call in engine.analyzer.calls]
        await engine.close()
    asyncio.run(run())


def test_keyword_default_update_preserves_auth_and_automation():
    from src.dify_mardi.deploy import apply_condition_keywords
    from src.dify_mardi.graphs import batch_graph
    from src.dify_mardi.prompts import CONDITION_PROMPT
    graph = batch_graph()
    fields = graph["nodes"][0]["data"]["variables"]
    next(value for value in fields if value["variable"] == "condition_prompt")["default"] = "旧成色标准"
    next(value for value in fields if value["variable"] == "authenticity_prompt")["default"] = "用户另写的正品条件"
    expected = json.loads(json.dumps(graph))
    next(value for value in expected["nodes"][0]["data"]["variables"] if value["variable"] == "condition_prompt")["default"] = CONDITION_PROMPT
    assert apply_condition_keywords(graph) == expected
    assert next(value for value in fields if value["variable"] == "condition_prompt")["default"] == "旧成色标准"


def test_credentials_path_primary_and_codex_cache(tmp_path):
    from src.dify_mardi.common import credentials_path
    local = tmp_path / "user/AppData/Local"
    primary = local / "Dify/mardi-bridge.json"
    cached = local / "Packages/OpenAI.Codex_fixture/LocalCache/Local/Dify/mardi-bridge.json"
    cached.parent.mkdir(parents=True)
    cached.write_text("{}", encoding="utf-8")
    environment = {"LOCALAPPDATA": str(local), "USERPROFILE": str(tmp_path / "user")}
    assert credentials_path(environment) == cached.resolve()
    primary.parent.mkdir(parents=True)
    primary.write_text("{}", encoding="utf-8")
    assert credentials_path(environment) == primary.resolve()
    assert credentials_path({**environment, "MARDI_SETTINGS_PATH": str(cached)}) == cached.resolve()
    with pytest.raises(FileNotFoundError, match="指定"):
        credentials_path({**environment, "MARDI_SETTINGS_PATH": str(tmp_path / "missing.json")})
    with pytest.raises(ValueError, match="绝对路径"):
        credentials_path({**environment, "MARDI_SETTINGS_PATH": "relative.json"})


def test_credentials_path_refuses_ambiguous_or_unreadable_config(tmp_path, monkeypatch):
    from src.dify_mardi.common import credentials_path
    local = tmp_path / "local"
    for name in ("OpenAI.Codex_old", "OpenAI.Codex_new"):
        path = local / "Packages" / name / "LocalCache/Local/Dify/mardi-bridge.json"
        path.parent.mkdir(parents=True)
        path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="多份"):
        credentials_path({"LOCALAPPDATA": str(local)})
    missing = tmp_path / "first-install"
    assert credentials_path({"LOCALAPPDATA": str(missing)}) == missing / "Dify/mardi-bridge.json"
    real_stat = Path.stat
    primary = local / "Dify/mardi-bridge.json"
    def inaccessible(path, *args, **kwargs):
        if path == primary:
            raise PermissionError("模拟配置无读取权限")
        return real_stat(path, *args, **kwargs)
    monkeypatch.setattr(Path, "stat", inaccessible)
    with pytest.raises(RuntimeError, match="文件权限"):
        credentials_path({"LOCALAPPDATA": str(local)})


def test_credentials_cli_resolves_cache_from_normal_environment(tmp_path):
    import os
    import subprocess
    import sys
    from src.dify_mardi.common import PROJECT
    profile = tmp_path / "user"
    local = profile / "AppData/Local"
    cached = local / "Packages/OpenAI.Codex_fixture/LocalCache/Local/Dify/mardi-bridge.json"
    cached.parent.mkdir(parents=True)
    cached.write_text(json.dumps({"owner_id": str(uuid.uuid4()), "task_id": TASK_ID, "token": "t" * 48}), encoding="utf-8")
    environment = {**os.environ, "LOCALAPPDATA": str(local), "USERPROFILE": str(profile), "PYTHONIOENCODING": "utf-8"}
    environment.pop("MARDI_SETTINGS_PATH", None)
    result = subprocess.run([sys.executable, "-B", "-m", "src.dify_mardi.common", "--credentials-path"],
        cwd=PROJECT, env=environment, capture_output=True, encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip()) == cached.resolve()
    assert "t" * 48 not in result.stdout + result.stderr
    # 错误的显式路径阻止启动，不能悄悄创建新令牌或部署新画布。
    result = subprocess.run([sys.executable, "-B", "-m", "src.dify_mardi.common", "--credentials-path"],
        cwd=PROJECT, env={**environment, "MARDI_SETTINGS_PATH": str(tmp_path / "missing.json")},
        capture_output=True, encoding="utf-8", timeout=20)
    assert result.returncode != 0
    assert "指定的 Mardi 连接配置不存在" in result.stderr
    assert not (tmp_path / "missing.json").exists()


def test_compact_batch_output_and_failure_states():
    from src.dify_mardi.graphs import COMPACT_BATCH_RENDER_CODE, batch_graph, compact_batch_output, item_graph
    namespace = {}
    exec(COMPACT_BATCH_RENDER_CODE, namespace)
    data = {"batch_id": "private-id", "status": "completed", "counts": {"pass": 14, "exclude": 1, "review": 5, "processed": 20, "total": 20},
            "download_url": "http://127.0.0.1:18081/download/file", "items": [{"title": "不应显示的商品明细"}], "model": "private-model"}
    rendered = namespace["main"](json.dumps(data, ensure_ascii=False), 200)
    assert rendered["summary"] == "通过：14 件\n\n未通过：1 件\n\n待复核：5 件\n\n[下载 Excel](http://127.0.0.1:18081/download/file)"
    assert json.loads(rendered["result"]) == data
    graph = batch_graph()
    assert compact_batch_output(graph) == graph
    for node in graph["nodes"]:
        if node["id"] in {"end", "auto_end"}:
            assert [output["variable"] for output in node["data"]["outputs"]] == ["summary"]
    item_end = next(node for node in item_graph()["nodes"] if node["id"] == "end")
    assert {output["variable"] for output in item_end["data"]["outputs"]} == {"summary", "result"}
    running = namespace["main"](json.dumps({**data, "status": "running", "report_url": "http://127.0.0.1:18081/report/active"}), 200)["summary"]
    assert "正在分析" in running and "[下载 Excel]" not in running
    failed = namespace["main"](json.dumps({"error": "输入无效"}), 400)["summary"]
    assert failed == "操作未完成：输入无效"
    broken = namespace["main"](json.dumps({**data, "download_url": "", "report_error": "Excel生成失败"}), 200)["summary"]
    assert "Excel生成失败" in broken and "[下载 Excel]" not in broken


def test_compact_mcp_client_preserves_structured_batch_result(tmp_path, monkeypatch):
    import requests
    from src.dify_mardi.verify import call
    engine = build(tmp_path)
    export_id, batch_id = str(uuid.uuid4()), str(uuid.uuid4())
    engine.store.put("exports", {"id": export_id, "batch_id": batch_id, "extension": "xlsx"})
    settings = {**engine.settings, "apps": {"batch": {"mcp_url": "http://127.0.0.1:18080/mcp/fixture"}}}
    def response(data):
        result = requests.Response()
        result.status_code = 200
        result._content = json.dumps(data).encode("utf-8")
        return result
    session = MagicMock()
    session.post.side_effect = [response({"result": {}}), response({"result": {"tools": [{"name": "batch"}]}}),
        response({"result": {"structuredContent": {"summary": "通过：14 件\n\n[下载 Excel](http://127.0.0.1:18081/download/" + export_id + ")"}}})]
    expected = {"batch_id": batch_id, "status": "completed", "counts": {"pass": 14, "exclude": 1, "review": 5}}
    session.get.return_value = response(expected)
    monkeypatch.setattr(requests, "Session", lambda: session)
    assert call(settings, "batch", {}) == expected
    assert session.get.call_args.args[0].endswith("/batches/" + batch_id + "/result")
    assert session.get.call_args.kwargs["headers"] == {"Authorization": "Bearer " + settings["token"]}
    session.close.assert_called_once()
