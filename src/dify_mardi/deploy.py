"""部署到既有本机 Dify；不把令牌或 MCP 地址写入源码。"""

from __future__ import annotations

import argparse
import base64
import copy
import json
import os
import secrets
import shutil
import subprocess
import uuid
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import requests
from dotenv import dotenv_values

from .common import CREDENTIALS, PROJECT, TASK_ID, atomic_json, read_json
from .graphs import AUTHENTICITY_PROMPT_LABEL, DEFINITIONS, field
from .source import Source
from .prompts import AUTHENTICITY_PROMPT, CONDITION_PROMPT


def protect(path):
    if os.name == "nt":
        user = os.environ["USERDOMAIN"] + "\\" + os.environ["USERNAME"]
        result = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", user + ":(F)",
                                 "*S-1-5-18:(F)", "*S-1-5-32-544:(F)"], capture_output=True)
        if result.returncode:
            raise RuntimeError("无法保护本机连接凭据文件")
    else:
        path.chmod(0o600)


class Console:
    def __init__(self, base="http://127.0.0.1:18080"):
        self.base = base
        self.session = requests.Session()
        self.session.trust_env = False
        credentials = read_json(CREDENTIALS.parent / "admin-credentials.json")
        data = self.request("POST", "/login", {"email": credentials["email"],
                  "password": base64.b64encode(credentials["password"].encode()).decode(), "remember_me": False})
        if data.get("result") != "success":
            raise RuntimeError("Dify 管理员登录未成功")
        csrf = self.session.cookies.get("csrf_token")
        if not csrf:
            raise RuntimeError("Dify 登录未返回 CSRF 凭据")
        self.session.headers["X-CSRF-Token"] = csrf

    def request(self, method, path, data=None, allow404=False):
        try:
            response = self.session.request(method, self.base + "/console/api" + path, json=data, timeout=90)
        except requests.RequestException:
            raise RuntimeError("无法连接本机 Dify 管理服务") from None
        if response.status_code == 404 and allow404:
            return None
        if response.status_code not in {200, 201}:
            raise RuntimeError("Dify 管理接口 " + path + " 返回 HTTP " + str(response.status_code))
        try:
            return response.json()
        except ValueError:
            raise RuntimeError("Dify 管理接口未返回 JSON") from None


def settings():
    if CREDENTIALS.exists():
        return read_json(CREDENTIALS)
    source = Source()
    try:
        task = source.task()
        source.owner = task["owner_id"]
        source.model()
        value = {"owner_id": task["owner_id"], "task_id": TASK_ID, "token": secrets.token_urlsafe(48),
                 "state_root": str(PROJECT / "state" / "dify_mardi"), "apps": {}}
        CREDENTIALS.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(CREDENTIALS, value)
        protect(CREDENTIALS)
        return value
    finally:
        source.engine.dispose()


def configure_proxy(dify_dir):
    directory = Path(dify_dir) / "docker"
    original = directory / "ssrf_proxy" / "squid.conf.template"
    generated = directory / "ssrf_proxy" / "mardi-squid.conf.template"
    text = original.read_text(encoding="utf-8")
    marker = "http_access deny to_private_networks"
    if text.count(marker) != 1:
        raise ValueError("Dify 代理模板格式变化，请人工核对")
    rule = ("# Mardi 只允许连接本机专用服务端口\n"
            "acl mardi_bridge_host dstdomain host.docker.internal\n"
            "acl mardi_bridge_port port 18081\n"
            "http_access allow client_localnet mardi_bridge_host mardi_bridge_port\n")
    generated.write_text(text.replace(marker, rule + marker), encoding="utf-8")
    override = directory / "docker-compose.override.yaml"
    content = override.read_text(encoding="utf-8") if override.exists() else "services:\n"
    mount = "./ssrf_proxy/mardi-squid.conf.template:/etc/squid/squid.conf.template:ro"
    if mount not in content:
        if "  ssrf_proxy:" in content or not content.startswith("services:"):
            raise ValueError("Compose 覆盖文件已有代理自定义，请先合并指定端口规则")
        content += "\n  ssrf_proxy:\n    volumes:\n      - " + mount + "\n"
        override.write_text(content, encoding="utf-8")
    check = subprocess.run(["docker", "compose", "config", "--quiet"], cwd=directory, capture_output=True)
    if check.returncode:
        raise RuntimeError("Dify Compose 配置校验失败")
    result = subprocess.run(["docker", "compose", "up", "-d", "--no-deps", "ssrf_proxy"], cwd=directory, capture_output=True)
    if result.returncode:
        raise RuntimeError("Dify 专用代理规则加载失败")


def repair_local_broker(dify_dir):
    """同步既有 Redis 密码，修复初次安装遗留的队列连接串；不改密码。"""
    directory = Path(dify_dir) / "docker"
    env_path = directory / ".env"
    values = dotenv_values(env_path)
    broker = values.get("CELERY_BROKER_URL") or ""
    password = values.get("REDIS_PASSWORD")
    parsed = urlsplit(broker)
    if not password or not broker or unquote(parsed.password or "") == password:
        return False
    if parsed.scheme != "redis" or parsed.hostname != "redis" or parsed.username:
        raise ValueError("Dify 队列使用自定义连接，请先核对 Redis 配置")
    fixed = parsed._replace(netloc=":" + quote(password, safe="") + "@redis:" + str(parsed.port or 6379)).geturl()
    content = env_path.read_text(encoding="utf-8")
    lines = content.splitlines()
    matches = [index for index, line in enumerate(lines) if line.startswith("CELERY_BROKER_URL=")]
    if len(matches) != 1:
        raise ValueError("Dify 队列配置条目不唯一，未修改")
    lines[matches[0]] = "CELERY_BROKER_URL=" + fixed
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for arguments in (["config", "--quiet"], ["up", "-d", "--no-deps", "api", "api_websocket", "worker", "worker_beat"]):
        result = subprocess.run(["docker", "compose", *arguments], cwd=directory, capture_output=True)
        if result.returncode:
            raise RuntimeError("Dify 队列配置已同步，但服务重新加载失败，请重新启动 Dify")
    return True


def deploy(dify_dir="D:/dify", register=True):
    config = settings()
    repair_local_broker(dify_dir)
    configure_proxy(dify_dir)
    console = Console()
    for key, (name, description, factory) in DEFINITIONS.items():
        app_id = config["apps"].get(key, {}).get("id")
        if not app_id:
            app = console.request("POST", "/apps", {"name": name, "description": description, "mode": "workflow", "icon_type": "emoji", "icon": "🔎", "icon_background": "#D1FADF"})
            app_id = app["id"]
            config["apps"][key] = {"id": app_id}
            atomic_json(CREDENTIALS, config)
            protect(CREDENTIALS)
        prefix = "/apps/" + app_id
        old = console.request("GET", prefix + "/workflows/draft", allow404=True)
        token_id = next((entry["id"] for entry in (old or {}).get("environment_variables", []) if entry["name"] == "MARDI_TOKEN"), str(uuid.uuid4()))
        console.request("POST", prefix + "/workflows/draft", {
            "graph": factory(), "features": {"file_upload": {"enabled": False, "allowed_file_types": ["image"],
                  "allowed_file_extensions": [".jpg", ".jpeg", ".png", ".webp"], "allowed_file_upload_methods": ["local_file"], "number_limits": 9}},
            "hash": old.get("hash") if old else None,
            "environment_variable_patch": {"environment_variables": [{"id": token_id, "name": "MARDI_TOKEN", "value": config["token"], "value_type": "secret"}], "deleted_environment_variable_ids": []}})
        console.request("POST", prefix + "/workflows/publish", {"marked_name": "Mardi工作流第一版"})
        server = console.request("GET", prefix + "/server")
        params = {"batch_id": "本机批次编号", "item_id": "该批次商品编号"} if key == "item" else {}
        if not server.get("id"):
            server = console.request("POST", prefix + "/server", {"description": description, "parameters": params})
        elif server["status"] != "active":
            server = console.request("PUT", prefix + "/server", {"id": server["id"], "description": description, "parameters": params, "status": "active"})
        detail = console.request("GET", prefix)
        site_code = (detail.get("site") or {}).get("code") or (detail.get("site") or {}).get("access_token")
        mcp_url = console.base + "/mcp/server/" + server["server_code"] + "/mcp"
        config["apps"][key].update(studio_url=console.base + "/app/" + app_id + "/workflow",
                                  web_url=console.base + "/workflow/" + site_code if site_code else console.base + "/app/" + app_id + "/workflow",
                                  mcp_url=mcp_url)
        if key == "item":
            config["item_mcp_url"] = mcp_url
        atomic_json(CREDENTIALS, config)
        protect(CREDENTIALS)
        if register:
            cli = shutil.which("codex.exe") or shutil.which("codex")
            if not cli:
                raise RuntimeError("找不到 Codex CLI，无法登记 MCP")
            result = subprocess.run([cli, "mcp", "add", "mardi-" + key, "--url", mcp_url], capture_output=True)
            if result.returncode:
                raise RuntimeError("Codex MCP 登记失败：" + key)
        print(name + "：" + config["apps"][key]["web_url"])
    return config


def add_prompt_input(graph):
    """只补一个开始输入及其传递绑定，保留用户编辑的其他节点。"""
    graph = copy.deepcopy(graph)
    nodes = {node["id"]: node for node in graph["nodes"]}
    variables = nodes["start"]["data"]["variables"]
    payload = nodes["payload"]["data"]
    if "**values" not in payload.get("code", ""):
        raise ValueError("批量请求节点已自定义，请先核对提示词传递逻辑")
    if not any(value["variable"] == "authenticity_prompt" for value in variables):
        position = next((i + 1 for i, value in enumerate(variables) if value["variable"] == "condition_prompt"), len(variables))
        variables.insert(position, field("authenticity_prompt", AUTHENTICITY_PROMPT_LABEL, "paragraph"))
    if not any(value["variable"] == "authenticity_prompt" for value in payload["variables"]):
        payload["variables"].append({"variable": "authenticity_prompt", "value_selector": ["start", "authenticity_prompt"]})
    return graph


def apply_prompt_defaults(graph):
    graph = add_prompt_input(graph)
    fields = next(node for node in graph["nodes"] if node["id"] == "start")["data"]["variables"]
    for value in fields:
        if value["variable"] == "condition_prompt":
            value.update(default=CONDITION_PROMPT, label="成色提示词（开始分析时必填，可自行编辑）")
        elif value["variable"] == "authenticity_prompt":
            value.update(default=AUTHENTICITY_PROMPT, label=AUTHENTICITY_PROMPT_LABEL)
        elif value["variable"] == "reference_id":
            value["label"] = "正品参考版本编号（当前图片筛选可留空）"
    return graph


def apply_condition_keywords(graph):
    """仅替换成色默认值，保留正品提示词、数量与自动导出节点。"""
    graph = copy.deepcopy(graph)
    fields = next(node for node in graph["nodes"] if node["id"] == "start")["data"]["variables"]
    target = next(value for value in fields if value["variable"] == "condition_prompt")
    target["default"] = CONDITION_PROMPT
    return graph


def update_condition_keywords():
    config, console = settings(), Console()
    prefix = "/apps/" + config["apps"]["batch"]["id"]
    draft = console.request("GET", prefix + "/workflows/draft")
    console.request("POST", prefix + "/workflows/draft", {"graph": apply_condition_keywords(draft["graph"]),
        "features": draft["features"], "hash": draft["hash"], "_is_collaborative": True})
    console.request("POST", prefix + "/workflows/publish", {"marked_name": "Mardi成色关键词与冲突否决"})
    item_prefix = "/apps/" + config["apps"]["item"]["id"]
    draft = console.request("GET", item_prefix + "/workflows/draft")
    changed = False
    for node in draft["graph"]["nodes"]:
        if node["id"] == "condition_submit" and node["data"].get("title") == "Codex 成色图文分析":
            node["data"]["title"] = "成色审核：描述关键词或自定义标准"
            changed = True
    if changed:
        console.request("POST", item_prefix + "/workflows/draft", {"graph": draft["graph"], "features": draft["features"],
            "hash": draft["hash"], "_is_collaborative": True})
        console.request("POST", item_prefix + "/workflows/publish", {"marked_name": "Mardi成色规则审核"})
    print("成色关键词规则已发布：" + config["apps"]["batch"]["web_url"])


def update_compact_output():
    from .graphs import compact_batch_output
    config, console = settings(), Console()
    prefix = "/apps/" + config["apps"]["batch"]["id"]
    draft = console.request("GET", prefix + "/workflows/draft")
    console.request("POST", prefix + "/workflows/draft", {"graph": compact_batch_output(draft["graph"]),
        "features": draft["features"], "hash": draft["hash"], "_is_collaborative": True})
    console.request("POST", prefix + "/workflows/publish", {"marked_name": "Mardi简洁统计与Excel结果"})
    print("简洁结果页已发布：" + config["apps"]["batch"]["web_url"])


def update_streaming():
    """仅增加单商品默认输入与结果查询入口，保留用户的商品分析节点。"""
    from .graphs import item_graph, export_graph
    from sqlalchemy import text
    config, console = settings(), Console()
    try:
        batch = console.request("GET", "/apps/" + config["apps"]["batch"]["id"] + "/workflows/publish")
        batch_fields = next(node for node in batch["graph"]["nodes"] if node["data"]["type"] == "start")["data"]["variables"]
        defaults = {field["variable"]: field.get("default", "") for field in batch_fields}
        prefix = "/apps/" + config["apps"]["item"]["id"]
        draft = console.request("GET", prefix + "/workflows/draft")
        variables = next(node for node in draft["graph"]["nodes"] if node["data"]["type"] == "start")["data"]["variables"]
        existing = {value["variable"] for value in variables}
        for value in item_graph()["nodes"][0]["data"]["variables"]:
            if value["variable"] not in existing:
                variables.append({**value, "default": defaults.get(value["variable"], value.get("default", ""))})
        console.request("POST", prefix + "/workflows/draft", {"graph": draft["graph"], "features": draft["features"],
            "hash": draft["hash"], "_is_collaborative": True})
        console.request("POST", prefix + "/workflows/publish", {"marked_name": "监控联动单商品标准入口"})
        prefix = "/apps/" + config["apps"]["export"]["id"]
        draft = console.request("GET", prefix + "/workflows/draft")
        if {node["id"] for node in draft["graph"]["nodes"]} != {node["id"] for node in export_graph()["nodes"]}:
            raise ValueError("结果导出画布已有额外节点，请先核对后增量接入")
        console.request("POST", prefix + "/workflows/draft", {"graph": export_graph(), "features": draft["features"],
            "hash": draft["hash"], "_is_collaborative": True})
        console.request("POST", prefix + "/workflows/publish", {"marked_name": "最近监控会话与整轮Excel"})
        source = Source(config["owner_id"])
        try:
            source.task()
            with source.engine.begin() as connection:
                connection.execute(text("UPDATE tasks SET filters=COALESCE(filters,'{}'::jsonb) || CAST(:binding AS jsonb) "
                    "WHERE id=:task AND owner_id=:owner"), {"task": config["task_id"], "owner": config["owner_id"],
                    "binding": __import__("json").dumps({"workflow_binding": {"enabled": True, "workflow_id": config["apps"]["item"]["id"]}})})
        finally:
            source.engine.dispose()
        config["streaming_enabled"] = True
        atomic_json(CREDENTIALS, config)
        protect(CREDENTIALS)
        write_stream_template(console, config)
        print("监控联动已配置：" + config["apps"]["export"]["web_url"])
    finally:
        console.session.close()


def write_stream_template(console, config):
    from .common import PROJECT
    exported = console.request("GET", "/apps/" + config["apps"]["item"]["id"] + "/export?format=yaml&include_secret=false")
    serialized = exported["data"]
    if not isinstance(serialized, str) or config["token"] in serialized or any(app.get("mcp_url") and app["mcp_url"] in serialized for app in config["apps"].values()):
        raise RuntimeError("模板仍含连接秘密，拒绝保存")
    target = PROJECT / "docs/dify/单商品自动筛选模板.yml"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(serialized + "\n", encoding="utf-8")
    except OSError:
        from .common import logger
        logger.exception("保存无凭据工作流模板失败")
        raise


def register_workflow(app_id):
    from .common import identity
    from .catalog import contract
    config, console = settings(), Console()
    try:
        prefix = "/apps/" + identity(app_id)
        draft = console.request("GET", prefix + "/workflows/draft")
        contract(draft["graph"])
        token_id = next((entry["id"] for entry in draft.get("environment_variables", []) if entry["name"] == "MARDI_TOKEN"), str(uuid.uuid4()))
        console.request("POST", prefix + "/workflows/draft", {"graph": draft["graph"], "features": draft["features"], "hash": draft["hash"],
            "_is_collaborative": True, "environment_variable_patch": {"environment_variables": [{"id":token_id,"name":"MARDI_TOKEN","value":config["token"],"value_type":"secret"}], "deleted_environment_variable_ids":[]}})
        console.request("POST", prefix + "/workflows/publish", {"marked_name":"单商品监控接入"})
        server = console.request("GET", prefix + "/server")
        parameters = {"batch_id":"本机商品快照批次", "item_id":"商品编号"}
        if server.get("id"):
            console.request("PUT", prefix + "/server", {"id":server["id"],"status":"active","description":"逐件监控筛选","parameters":parameters})
        else:
            console.request("POST", prefix + "/server", {"description":"逐件监控筛选","parameters":parameters})
        print("单商品工作流已接入，可在项目任务设置中选择。")
    finally:
        console.session.close()


def update_prompt_inputs(apply_standards=False):
    config = settings()
    console = Console()
    prefix = "/apps/" + config["apps"]["batch"]["id"]
    draft = console.request("GET", prefix + "/workflows/draft")
    console.request("POST", prefix + "/workflows/draft", {
        "graph": apply_prompt_defaults(draft["graph"]) if apply_standards else add_prompt_input(draft["graph"]),
        "features": draft["features"], "hash": draft["hash"],
        "_is_collaborative": True})
    console.request("POST", prefix + "/workflows/publish", {"marked_name": "Mardi全新与红色吊牌标准" if apply_standards else "Mardi双提示词编辑入口"})
    if apply_standards:
        item_prefix = "/apps/" + config["apps"]["item"]["id"]
        item_draft = console.request("GET", item_prefix + "/workflows/draft")
        titles = {"decision": ("成色通过才进行参考比对", "成色通过才进行正品条件筛选"),
                  "authenticity_prompt": ("正品参考比对提示词", "正品判定提示词（来自批次冻结标准）"),
                  "authenticity_submit": ("Codex 正品参考细节比对", "Codex 图片条件或正品参考分析")}
        changed = False
        for node in item_draft["graph"]["nodes"]:
            previous, updated = titles.get(node["id"], (None, None))
            if previous and node["data"].get("title") == previous:
                node["data"]["title"] = updated
                changed = True
        if changed:
            console.request("POST", item_prefix + "/workflows/draft", {"graph": item_draft["graph"],
                "features": item_draft["features"], "hash": item_draft["hash"], "_is_collaborative": True})
            console.request("POST", item_prefix + "/workflows/publish", {"marked_name": "Mardi图片条件分析"})
    print("双提示词入口已发布：" + config["apps"]["batch"]["web_url"])


def main():
    parser = argparse.ArgumentParser(description="部署 Mardi 专用 Dify 工作流")
    parser.add_argument("--dify-dir", default="D:/dify")
    parser.add_argument("--no-register", action="store_true")
    parser.add_argument("--prompt-inputs-only", action="store_true", help="只补充批量入口的提示词字段，保留其他画布修改")
    parser.add_argument("--apply-mardi-standards", action="store_true", help="将用户指定的全新与红色吊牌标准保存为两个默认提示词")
    parser.add_argument("--one-click-only", action="store_true", help="只接入批次自动等待与 Excel，保留已编辑提示词和其他应用")
    parser.add_argument("--condition-keywords-only", action="store_true", help="只更新成色关键词默认值，保留正品提示词及一键导出")
    parser.add_argument("--compact-output-only", action="store_true", help="只精简批量结果页，保留提示词和分析流程")
    parser.add_argument("--streaming-only", action="store_true", help="接入监控会话与整轮报表，仅首次绑定Mardi任务")
    parser.add_argument("--register-workflow", help="为指定Dify单商品应用配置连接并启用MCP")
    args = parser.parse_args()
    if args.register_workflow:
        register_workflow(args.register_workflow)
    elif args.streaming_only:
        update_streaming()
    elif args.compact_output_only:
        update_compact_output()
    elif args.condition_keywords_only:
        update_condition_keywords()
    elif args.one_click_only:
        from .graphs import add_batch_automation
        config, console = settings(), Console()
        prefix = "/apps/" + config["apps"]["batch"]["id"]
        draft = console.request("GET", prefix + "/workflows/draft")
        console.request("POST", prefix + "/workflows/draft", {"graph": add_batch_automation(draft["graph"]),
            "features": draft["features"], "hash": draft["hash"], "_is_collaborative": True})
        console.request("POST", prefix + "/workflows/publish", {"marked_name": "Mardi一键分析并导出Excel"})
        print("一键分析导出已发布：" + config["apps"]["batch"]["web_url"])
    elif args.prompt_inputs_only or args.apply_mardi_standards:
        update_prompt_inputs(args.apply_mardi_standards)
    else:
        deploy(args.dify_dir, not args.no_register)


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    main()
