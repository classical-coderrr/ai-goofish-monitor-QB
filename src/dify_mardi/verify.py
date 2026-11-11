"""可重复执行的本机联调；--live 才会创建三件商品验收批次并消耗模型用量。"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import time
import uuid

import requests
from openpyxl import load_workbook

from .common import CREDENTIALS, Store, atomic_json, identity, load_settings
from .deploy import protect


def call(config, key, arguments, timeout=180):
    session = requests.Session()
    session.trust_env = False
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
    def rpc(i, method, params):
        try:
            response = session.post(config["apps"][key]["mcp_url"], headers=headers, timeout=timeout,
                                    json={"jsonrpc": "2.0", "id": i, "method": method, "params": params})
            response.raise_for_status()
            data = response.json()
        except (requests.RequestException, ValueError):
            raise RuntimeError("本机 MCP 连接或返回协议失败：" + key) from None
        if data.get("error"):
            raise RuntimeError("MCP 工作流失败：" + str(data["error"].get("message", ""))[:500])
        return data["result"]
    try:
        rpc(0, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "mardi-acceptance", "version": "1"}})
        name = rpc(1, "tools/list", {})["tools"][0]["name"]
        data = rpc(2, "tools/call", {"name": name, "arguments": arguments})
        if data.get("isError"):
            raise RuntimeError("Dify 工具执行失败：" + key)
        structured = data.get("structuredContent") or json.loads(data["content"][0]["text"])
        if key in {"batch", "export"} and structured and "result" not in structured and "summary" in structured:
            summary = structured["summary"]
            if summary.startswith("操作未完成："):
                return {"error": summary.split("：", 1)[1]}
            match = re.search(r"http://127\.0\.0\.1:18081/(download|report)/([0-9a-f-]{36})", summary)
            batch_id = arguments.get("batch_id")
            if match:
                record_id = identity(match[2])
                if match[1] == "download":
                    store = Store(config["state_root"], config["owner_id"])
                    batch_id = store.get("exports", record_id)["batch_id"]
                else:
                    batch_id = record_id
            if not batch_id:
                raise RuntimeError("简洁结果未包含可查询的批次或报表")
            try:
                response = session.get("http://127.0.0.1:18081/v1/mardi/batches/" + identity(batch_id) + "/result",
                    headers={"Authorization": "Bearer " + config["token"]}, timeout=30)
                response.raise_for_status()
                value = response.json()
                if key == "export" and match and match[1] == "download":
                    url = re.search(r"http://127\.0\.0\.1:18081/download/[0-9a-f-]{36}\?[^)\s]+", summary)
                    return {"export_id": record_id, "download_url": url[0], "counts": value["counts"]}
                return value
            except (requests.RequestException, ValueError):
                raise RuntimeError("无法读取批次的结构化结果") from None
        if not structured or "result" not in structured:
            raise RuntimeError("Dify 工作流未生成输出，请查看画布运行日志")
        return json.loads(structured["result"])
    finally:
        session.close()


def verify(config, live=False, new_acceptance=False):
    if new_acceptance and not live:
        raise ValueError("新建真实验收批次须同时指定 --live")
    reference = call(config, "reference", {"operation": "列出参考版本"})
    if reference["status"] != "completed":
        raise RuntimeError("参考库画布未执行完成")
    print("参考库 MCP 与轮询节点验证通过")
    # Dify 开始节点已有默认提示词时，空参数可能被自动补齐。
    # 空值拦截直接验证连接接口，避免验收意外启动默认批次。
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.post("http://127.0.0.1:18081/v1/mardi/batches/action",
                headers={"Authorization": "Bearer " + config["token"]},
                json={"operation": "开始分析", "condition_prompt": "", "limit": 3}, timeout=10)
            rejected = response.json()
            if response.status_code != 400:
                raise RuntimeError("空提示词校验未返回预期错误")
    except (requests.RequestException, ValueError):
        raise RuntimeError("空提示词接口验证失败") from None
    if "提示词" not in rejected.get("error", "") or rejected.get("batch_id"):
        raise RuntimeError("空提示词未被拦截")
    print("空提示词校验通过")
    batch_id = config.get("acceptance_batch")
    if live and (not batch_id or new_acceptance):
        result = call(config, "batch", {"operation": "开始分析", "limit": 3,
            "condition_prompt": "这是本次联调专用的成色标准，不是用户正式标准。只核验图片中能看到衣物主体且描述是衣物相关；满足则pass。不要自行要求全新、吊牌、红吊牌或特定价格。模糊、缺图或图文矛盾则unknown。列出实际可见状态和图片证据。",
            "request_id": str(uuid.uuid4() if new_acceptance else uuid.uuid5(uuid.NAMESPACE_URL, "mardi-live-acceptance-20261104-v1"))})
        if batch_id:
            config.setdefault("acceptance_history", []).append(batch_id)
        batch_id = result["batch_id"]
        config["acceptance_batch"] = batch_id
        atomic_json(CREDENTIALS, config)
        protect(CREDENTIALS)
        print("真实验收批次：" + batch_id)
    if not batch_id:
        print("未启动真实商品分析；使用 --live 进行授权的三件商品联调")
        return
    previous = None
    for _ in range(600):
        result = call(config, "batch", {"operation": "查询进度", "batch_id": batch_id})
        progress = (result["status"], result["counts"]["processed"])
        if progress != previous:
            print("进度：" + json.dumps({"status": result["status"], "counts": result["counts"]}, ensure_ascii=False), flush=True)
            previous = progress
        if result["status"] not in {"queued", "running"}:
            break
        time.sleep(3)
    if result["status"] != "completed" or result["counts"]["processed"] != 3:
        raise RuntimeError("真实验收批次未完成")
    if any(item.get("error") for item in result["items"]):
        raise RuntimeError("真实识图阶段存在错误，须检查批次记录")
    downloaded = {}
    with requests.Session() as session:
        session.trust_env = False
        for format_name in ("Excel", "CSV", "JSON"):
            report = call(config, "export", {"batch_id": batch_id, "format": format_name})
            try:
                response = session.get(report["download_url"], timeout=30)
                response.raise_for_status()
            except requests.RequestException:
                raise RuntimeError("验收报表下载失败：" + format_name) from None
            downloaded[format_name] = response.content
    book = load_workbook(io.BytesIO(downloaded["Excel"]))
    try:
        if book.sheetnames != ["全部结果", "通过", "排除", "待复核"]:
            raise RuntimeError("Excel 工作表不完整")
        excel_results = {row[0]: row[6] for row in book["全部结果"].iter_rows(min_row=2, values_only=True)}
        classified = [row for sheet in list(book)[1:] for row in sheet.iter_rows(min_row=2, values_only=True)]
        if len(classified) != len(excel_results) or {row[0]: row[6] for row in classified} != excel_results:
            raise RuntimeError("Excel 总表与分类页不一致")
    finally:
        book.close()
    csv_results = {row[0]: row[6] for row in list(csv.reader(io.StringIO(downloaded["CSV"].decode("utf-8"))))[1:]}
    data = json.loads(downloaded["JSON"])
    if excel_results != csv_results or excel_results != {row[0]: row[6] for row in data["rows"]} or len(excel_results) != 3:
        raise RuntimeError("三种格式的导出商品或结论不一致")
    if data["reference_id"] or data["counts"]["review"] != 3:
        raise RuntimeError("无参考验收批次未全部进入待复核，请检查证据分流")
    print("三件真实商品 Codex 识图、缺参考分流、MCP 导出与三种文件下载验证通过")


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="没有验收批次时新建三件真实识图批次，否则复用已有批次")
    parser.add_argument("--new-acceptance", action="store_true", help="配合 --live 新建三件验收批次，会消耗模型用量")
    args = parser.parse_args()
    verify(load_settings(), args.live, args.new_acceptance)
