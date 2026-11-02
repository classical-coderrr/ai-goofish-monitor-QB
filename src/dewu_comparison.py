"""结果内持久化的得物比较队列；不改变采集、推荐或通知行为。"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import uuid
from itertools import islice
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from src import article_recognition as recognition
from src.config import STORAGE_BACKEND, get_bool_env_value, save_env_settings
from src.logging_config import get_logger
from src.log_context import product_scope
from src.storage import get_storage
from src.web.mendao_query import MendaoQueryError, query_live

logger = get_logger(__name__, service="web")
STATE_KEY = "_dewu_comparison"
AUTO_CALCULATE_KEY = "DEWU_AUTO_CALCULATE"
FATAL_CODES = {"AUTH_EXPIRED", "VERIFICATION_REQUIRED", "CREDENTIAL_UNAVAILABLE", "SIGNING_UNAVAILABLE"}
_paused = False
_active = False
_blocked = ""
_task = None
_stop = None
_cursor = None


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_auto_calculate(owner_id: str = "") -> bool:
    """默认保持现有开启行为，PostgreSQL 配置按所属用户读取。"""
    if STORAGE_BACKEND() == "postgres":
        if not owner_id:
            return False
        config = get_storage().get_default_api_config(owner_id) or {}
        extra = config.get("extra_config") if isinstance(config.get("extra_config"), dict) else {}
        return extra.get(AUTO_CALCULATE_KEY, True) is True
    return get_bool_env_value(AUTO_CALCULATE_KEY, True)


def set_auto_calculate(owner_id: str, enabled: bool) -> None:
    if STORAGE_BACKEND() == "postgres":
        storage = get_storage()
        config = storage.get_default_api_config_with_revision(owner_id) or {}
        storage.update_default_api_config_fields(
            owner_id, int(config.get("config_revision") or 0), str(config.get("id") or ""),
            {"extra_config": {AUTO_CALCULATE_KEY: enabled}},
        )
    else:
        save_env_settings({AUTO_CALCULATE_KEY: "true" if enabled else "false"}, [AUTO_CALCULATE_KEY])


def money_cents(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip().replace(",", "").replace("，", "")
    text = re.sub(r"^[¥￥]\s*|\s*元$", "", text)
    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", text):
        return None
    try:
        number = Decimal(text) * 100
        return int(number) if number.is_finite() else None
    except (InvalidOperation, ValueError, OverflowError):
        return None


def explicit_size(info: dict) -> str:
    """只接受单个明确欧码，范围、不同尺码和 US/UK 留给人工。"""
    direct = info.get("商品鞋码") or info.get("shoe_size") or info.get("鞋码")
    if direct:
        return normalize_size(str(direct))
    text = " ".join(str(info.get(key) or "") for key in ("商品标题", "商品描述"))[:1200]
    if re.search(r"\b(?:US|UK)\s*\d", text, re.I):
        return ""
    values = re.findall(r"(?:鞋码|尺码|码数|欧码|EU(?:R)?)\s*[:：]?\s*(\d+(?:\.\d+|[⅓⅔])?(?:\s*[-~～至到/、]\s*\d+(?:\.\d+|[⅓⅔])?)?)|(?<![A-Za-z0-9.])(\d{2}(?:\.\d+|[⅓⅔])?)\s*码", text, re.I)
    found = {normalize_size(a or b) for a, b in values}
    return found.pop() if len(found) == 1 and "" not in found else ""


def normalize_size(value: str) -> str:
    value = re.sub(r"^(?:EU(?:R)?|欧码|鞋码|尺码)\s*[:：]?\s*|\s*码$", "", value.strip(), flags=re.I).strip()
    if not re.fullmatch(r"\d{2}(?:\.\d{1,3})?|\d{2}[⅓⅔]", value):
        return ""
    numeric = re.match(r"\d+(?:\.\d+)?", value).group()
    return value if 20 <= Decimal(numeric) <= 55 else ""


def inputs(info: dict) -> dict:
    state = info.get(STATE_KEY) or {}
    manual = state.get("manual") or {}
    meta = info.get(recognition.STATE_KEY) or {}
    size = explicit_size(info)
    direct = info.get("商品鞋码") or info.get("shoe_size") or info.get("鞋码")
    text = " ".join(str(info.get(key) or "") for key in ("商品标题", "商品描述"))
    ambiguous = bool(direct) or bool(re.search(r"\b(?:US|UK)\s*\d|\d\s*[-~～至到/、]\s*\d", text, re.I))
    if not size and not ambiguous and meta.get("shoe_size"):
        size = normalize_size(meta["shoe_size"])
    return {"article_no": str(manual.get("article_no") or meta.get("sku") or "").strip().upper(),
            "size": str(manual.get("size") or size), "sku_id": manual.get("sku_id"),
            "price_cents": money_cents(info.get("当前售价"))}


def comparison(info: dict) -> dict:
    """差价始终按当前标价计算，旧结果与已修改的匹配输入不能混用。"""
    state = info.get(STATE_KEY) or {}
    result = copy.deepcopy(state.get("result") or {})
    current = inputs(info)
    if (result.get("article_no"), result.get("size")) != (current["article_no"], current["size"]):
        return {}
    if current["sku_id"] and result.get("sku_id") != current["sku_id"]:
        return {}
    if type(result.get("net_price_cents")) is not int or current["price_cents"] is None:
        return {}
    result["profit_cents"] = result["net_price_cents"] - current["price_cents"]
    return result


def matches_profit(record: dict, minimum: int | None) -> bool:
    if minimum is None:
        return True
    result = comparison(record.get("商品信息") or {})
    return bool(result) and result["profit_cents"] >= minimum


def parse_sales_minimum(value) -> int | None:
    """查询字符串只接受非负整数字面量；省略表示不限制。"""
    if value is None:
        return None
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        return int(value)
    raise ValueError("最低销量须为非负整数。")


def matches_comparison_filters(record: dict, minimum: int | None = None, sales_minimums: dict | None = None) -> bool:
    thresholds = {day: count for day, count in (sales_minimums or {}).items() if count is not None}
    if minimum is None and not thresholds:
        return True
    result = comparison(record.get("商品信息") or {})
    if not result or (minimum is not None and result["profit_cents"] < minimum):
        return False
    sales = result.get("sales") or {}
    for day, minimum_sales in thresholds.items():
        count = sales.get(str(day), sales.get(day))
        if type(count) is not int or count < 0 or count < minimum_sales:
            return False
    return True


def _ref(record: dict, source: str, owner_id: str = "") -> dict:
    return {"record": record, "source": source, "owner_id": owner_id,
            "task_name": str(record.get("任务名称") or "未知任务"),
            "item_id": recognition.build_result_dedup_item_id(record)}


def iter_rows(owner_id: str | None = None):
    if STORAGE_BACKEND() == "postgres":
        from src.storage.models import MonitoringResult, Task
        with get_storage().get_session() as session:
            query = session.query(MonitoringResult, Task).outerjoin(Task, MonitoringResult.task_id == Task.id)
            if owner_id is not None:
                query = query.filter(MonitoringResult.owner_id == owner_id)
            for row, task in query.order_by(MonitoringResult.id).yield_per(100):
                yield _ref({"商品信息": row.product_info or {}, "AI分析": row.ai_analysis or {},
                            "卖家信息": row.seller_info or {},
                            "公开信息浏览时间": row.crawled_at.isoformat() if row.crawled_at else "",
                            "任务名称": task.task_name if task else "",
                            "搜索关键字": task.keyword if task else "",
                            "AI标准": (task.filters or {}).get("ai_prompt_criteria_file", "N/A") if task else "N/A"}, str(row.id), str(row.owner_id or ""))
        return
    for path in recognition._local_files():
        try:
            with recognition.sync_jsonl_result_lock(str(path)):
                lines = path.read_text(encoding="utf-8").splitlines()
            for line in lines:
                try:
                    record = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if isinstance(record, dict) and isinstance(record.get("商品信息"), dict):
                    yield _ref(record, path.name)
        except OSError:
            logger.exception("读取差价比较结果文件失败：%s", path.name)


def find_row(source: str, item_id: str, owner_id: str) -> dict | None:
    if STORAGE_BACKEND() == "postgres":
        from src.storage.models import MonitoringResult, Task
        try:
            result_id = uuid.UUID(source)
        except ValueError:
            return None
        with get_storage().get_session() as session:
            row = session.query(MonitoringResult).filter(MonitoringResult.id == result_id, MonitoringResult.owner_id == owner_id).first()
            if row is None or row.item_id != item_id:
                return None
            task = session.get(Task, row.task_id) if row.task_id else None
            return _ref({"商品信息": row.product_info or {}, "任务名称": task.task_name if task else "未知任务"}, source, owner_id)
    return next((row for row in iter_rows() if row["source"] == source and row["item_id"] == item_id), None)


def mutate(ref: dict, update) -> bool:
    """锁内重新读取，回写时不覆盖识别或采集线程的其他字段。"""
    if STORAGE_BACKEND() == "postgres":
        from src.storage.models import MonitoringResult
        with get_storage().get_session() as session:
            row = session.query(MonitoringResult).filter(
                MonitoringResult.id == uuid.UUID(ref["source"]),
                MonitoringResult.owner_id == (ref["owner_id"] or None),
                MonitoringResult.item_id == ref["item_id"],
            ).with_for_update().first()
            if row is None:
                return False
            info = copy.deepcopy(row.product_info or {})
            if not update(info):
                return False
            row.product_info = info
            return True
    paths = {path.name: path for path in recognition._local_files()}
    path = paths.get(ref["source"])
    if path is None:
        return False
    with recognition.sync_jsonl_result_lock(str(path)):
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for index, line in enumerate(lines):
            try:
                record = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(record, dict) or recognition.build_result_dedup_item_id(record) != ref["item_id"]:
                continue
            if not update(record.setdefault("商品信息", {})):
                return False
            lines[index] = json.dumps(record, ensure_ascii=False) + "\n"
            recognition._rewrite_lines(path, lines)
            return True
    return False


def _scan_batch() -> list[dict]:
    global _cursor
    if STORAGE_BACKEND() == "postgres":
        from src.storage.models import MonitoringResult, Task
        with get_storage().get_session() as session:
            query = session.query(MonitoringResult).order_by(MonitoringResult.id)
            if _cursor:
                query = query.filter(MonitoringResult.id > uuid.UUID(_cursor))
            rows = query.limit(100).all()
            _cursor = str(rows[-1].id) if rows else None
            results = []
            for row in rows:
                task = session.get(Task, row.task_id) if row.task_id else None
                results.append(_ref({"商品信息": row.product_info or {}, "任务名称": task.task_name if task else "未知任务"},
                                    str(row.id), str(row.owner_id or "")))
            return results
    # 本地文件已有整文件锁与原子写入，扫描游标仅用于分批让出执行时间。
    batch = []
    start = (_cursor + 1) if _cursor is not None else 0
    batch = list(islice(iter_rows(), start, start + 100))
    _cursor = start + len(batch) - 1 if batch else None
    return batch


def prepare(ref: dict) -> dict | None:
    job = None
    transition = {}
    auto_calculate = get_auto_calculate(ref.get("owner_id", ""))

    def update(info):
        nonlocal job
        existing = info.get(STATE_KEY) or {}
        if not auto_calculate and not existing.get("requested_manually"):
            return False
        fresh = STATE_KEY not in info
        state = info.setdefault(STATE_KEY, {"status": "queued", "attempts": 0})
        if state.get("status") in {"complete", "partial"} and not comparison(info):
            state.update(status="manual", error="商品货号、鞋码或标价已变化，请确认后更新。", updated_at=now())
            transition.update(state)
            return True
        if state.get("status") in {"complete", "partial", "manual"}:
            return False
        if state.get("next_run_at", "") > now() or (state.get("status") == "running" and state.get("lease_until", "") > now()):
            return False
        values = inputs(info)
        meta = info.get(recognition.STATE_KEY)
        if not values["article_no"] or not values["size"]:
            if not meta:
                info[recognition.STATE_KEY] = recognition.new_recognition_state()
                return True
            if meta.get("status") in {"queued", "running"}:
                return fresh
            if not values["size"] and not state.get("size_retry_requested") and not meta.get("shoe_size_checked") and not (state.get("manual") or {}):
                state["size_retry_requested"] = True
                info[recognition.STATE_KEY] = recognition.new_recognition_state()
                # 历史记录补读鞋码时保留已确认的货号、UPC 及其证据。
                if meta.get("sku") or meta.get("upc"):
                    info[recognition.STATE_KEY]["_preserved_article"] = copy.deepcopy(meta)
                return True
            state.update(status="manual", error="缺少确认的货号或单一鞋码，请人工修正。", updated_at=now())
            transition.update(state)
            return True
        if values["price_cents"] is None:
            state.update(status="manual", error="闲鱼标价不明确，无法计算差价。", updated_at=now())
            transition.update(state)
            return True
        token = uuid.uuid4().hex
        state.update(status="running", run_token=token, attempts=int(state.get("attempts") or 0) + 1,
                     lease_until=(datetime.now(timezone.utc) + timedelta(seconds=180)).isoformat(), updated_at=now())
        job = {**ref, "values": values, "run_token": token}
        job["attempts"] = state["attempts"]
        return True

    applied = mutate(ref, update)
    if applied and transition:
        from src.log_operations import job_log_context, finish_job_operation
        with job_log_context(ref, "得物比较"):
            logger.info("%s，转人工处理", transition["error"], extra=_log_fields(ref))
            finish_job_operation(ref, "得物比较", success=True, result=transition["error"] + "，转人工处理")
    return job


def _log_fields(job):
    return {"task_name": job.get("task_name") or "未知任务", "item_id": job.get("item_id", ""), "stage": "得物比较"}


def _variants(report: dict) -> list[dict]:
    return [{"sku_id": row["skuId"], "size": row["size"], "color": row.get("color"),
             "net_price_cents": money_cents((row.get("prices") or {}).get("netPrice40"))}
            for row in report.get("variants", [])]


@product_scope("得物比较")
async def run_query(job: dict) -> dict:
    logger.info("开始比较")
    values = job["values"]
    report = await query_live(values["article_no"], size=values["size"], days=[7, 30, 60])
    if report.get("errors") or any(row.get("errors") for row in report.get("variants", [])):
        logger.warning("得物查询包含未成功的接口结果，保留本环节诊断记录。", extra=_log_fields(job))
    for error in report.get("errors", []):
        if error.get("code") in FATAL_CODES:
            raise MendaoQueryError(error["code"], error.get("message", "查询暂不可用。"))
    candidates = _variants(report)
    rows = report.get("variants", [])
    if values["sku_id"]:
        rows = [row for row in rows if row["skuId"] == values["sku_id"]]
    if len(rows) != 1:
        return {"status": "manual", "error": "存在多个规格，请人工选择。" if rows else "选定规格已不可用，请重新选择。", "candidates": candidates}
    row = rows[0]
    for error in row.get("errors", []):
        if error.get("code") in FATAL_CODES:
            raise MendaoQueryError(error["code"], error.get("message", "查询暂不可用。"))
    net = money_cents((row.get("prices") or {}).get("netPrice40"))
    if net is None:
        price_error = next((error for error in row.get("errors", []) if error.get("field") == "prices"), None)
        if price_error and price_error.get("code") in {"NETWORK_ERROR", "API_ERROR"}:
            raise MendaoQueryError(price_error["code"], price_error.get("message", "价格查询失败。"))
        return {"status": "manual", "error": "没有有效的得物 4.0 到手价。", "candidates": candidates}
    return {"status": "partial" if row.get("errors") else "complete", "error": "",
            "candidates": candidates, "result": {
                "article_no": values["article_no"], "size": values["size"], "sku_id": row["skuId"],
                "color": row.get("color"), "net_price_cents": net,
                "sales": {str(day): row.get("sales", {}).get(day, row.get("sales", {}).get(str(day))) for day in (7, 30, 60)},
                "errors": row.get("errors", []), "queried_at": report["queriedAt"],
            }}


def finish(job: dict, outcome: dict) -> bool:
    def update(info):
        state = info.get(STATE_KEY) or {}
        if state.get("run_token") != job["run_token"] or inputs(info) != job["values"]:
            return False
        state.update(outcome, updated_at=now(), run_token="", lease_until="")
        if outcome.get("status") != "queued":
            state.pop("requested_manually", None)
        return True
    applied = mutate(job, update)
    if applied:
        status = outcome.get("status")
        if status in {"complete", "partial"}:
            net_price = (outcome.get("result") or {}).get("net_price_cents")
            price = (job.get("values") or {}).get("price_cents")
            if net_price is not None and price is not None:
                logger.info("比较完成：得物到手价 %.2f 元，闲鱼标价 %.2f 元，差价 %.2f 元（%s）",
                            net_price / 100, price / 100, (net_price - price) / 100,
                            "完整结果" if status == "complete" else "部分结果", extra=_log_fields(job))
            else:
                logger.info("比较完成：%s", "完整结果" if status == "complete" else "部分结果", extra=_log_fields(job))
        elif status == "manual":
            logger.info("%s，转人工处理", outcome.get("error") or "无法自动比较", extra=_log_fields(job))
        else:
            logger.warning("比较未完成：%s", outcome.get("error") or status, extra=_log_fields(job))
    return applied


def enqueue(ref: dict, manual: dict | None = None) -> bool:
    def update(info):
        state = info.setdefault(STATE_KEY, {})
        if manual is not None:
            state["manual"] = {**manual, "updated_at": now()}
            state["candidates"] = []
        state.update(status="queued", attempts=0, run_token="", lease_until="", next_run_at="", error="", updated_at=now(),
                     requested_manually=True)
        return True
    return mutate(ref, update)


def runtime_status() -> dict:
    return {"paused": _paused, "blocked_reason": _blocked, "active": _active}


def set_admission_paused(value: bool) -> None:
    global _paused
    _paused = value


def call_active() -> bool:
    return _active


def resume() -> None:
    global _blocked
    _blocked = ""


async def _io(function, *args):
    # 线程中的短事务完成后才报告停止，避免便携版排空期间提前关闭数据库。
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


async def worker(stop: asyncio.Event) -> None:
    from src.log_operations import job_log_context, finish_job_operation
    global _active, _blocked
    while not stop.is_set():
        try:
            if not _paused and not _blocked:
                _active = True
                try:
                    batch = await _io(_scan_batch)
                finally:
                    _active = False
                for ref in batch:
                    if stop.is_set() or _paused or _blocked:
                        break
                    _active = True
                    job = None
                    try:
                        job = await _io(prepare, ref)
                        if job:
                            with job_log_context(job, "得物比较"):
                                try:
                                    clean = True
                                    try:
                                        outcome = await run_query(job)
                                    except (MendaoQueryError, TimeoutError) as exc:
                                        clean = False
                                        code = exc.code if isinstance(exc, MendaoQueryError) else "TIMEOUT"
                                        logger.warning("得物自动比较失败：%s", code, extra=_log_fields(job))
                                        if code in FATAL_CODES:
                                            _blocked = str(exc)
                                            outcome = {"status": "queued", "error": str(exc), "next_run_at": ""}
                                        elif code in {"NETWORK_ERROR", "API_ERROR", "TIMEOUT"} and job["attempts"] < 3:
                                            outcome = {"status": "queued", "error": str(exc), "next_run_at": (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()}
                                        else:
                                            outcome = {"status": "manual", "error": str(exc)}
                                    except Exception:
                                        clean = False
                                        logger.exception("得物比较出现未预期错误", extra=_log_fields(job))
                                        outcome = {"status": "manual", "error": "查询异常，请稍后重试或检查服务日志。"}
                                    saved = await _io(finish, job, outcome)
                                    result = outcome.get("result") or {}
                                    price_result = ""
                                    if isinstance(result.get("net_price_cents"), (int, float)):
                                        price_result = f"，得物到手价={result['net_price_cents'] / 100:.2f}元"
                                        listing_price = (job.get('values') or {}).get('price_cents')
                                        if isinstance(listing_price, (int, float)):
                                            price_result += f"，闲鱼标价={listing_price / 100:.2f}元"
                                    finish_job_operation(job, "得物比较", success=bool(saved and clean and outcome.get("status") in {"complete", "manual"}),
                                                         pending=outcome.get("status") == "queued",
                                                         result=f"结果={outcome.get('status')}，原因={outcome.get('error') or '比较完成'}{price_result}，保存={'成功' if saved else '未确认'}")
                                except BaseException:
                                    finish_job_operation(job, "得物比较", result="比较中断或未确认结果落地")
                                    raise
                    finally:
                        _active = False
                    # 限制后台请求节奏，同时允许退出及时打断。
                    if job:
                        try:
                            await asyncio.wait_for(stop.wait(), timeout=1)
                        except asyncio.TimeoutError:
                            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("得物比较后台任务失败")
        try:
            await asyncio.wait_for(stop.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass


async def startup() -> None:
    global _task, _stop
    if _task and not _task.done():
        return
    set_admission_paused(False)
    _stop = asyncio.Event()
    _task = asyncio.create_task(worker(_stop), name="dewu-comparison")


async def shutdown() -> None:
    global _task
    set_admission_paused(True)
    if _stop:
        _stop.set()
    if _task:
        try:
            await asyncio.wait_for(_task, timeout=5)
        except asyncio.TimeoutError:
            _task.cancel()
            await asyncio.gather(_task, return_exceptions=True)
        _task = None
