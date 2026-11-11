"""四个 Dify 原生画布定义；凭据仅引用秘密环境变量。"""

from __future__ import annotations

import textwrap
import copy

from .prompts import AUTHENTICITY_PROMPT, CONDITION_PROMPT

BASE = "http://host.docker.internal:18081/v1/mardi"
AUTHENTICITY_PROMPT_LABEL = "正品判定提示词（可自行编辑；无参考图时按图片条件筛选）"
COMPACT_BATCH_RENDER_CODE = textwrap.dedent('''
    import json
    def main(body, status):
        data = json.loads(body)
        if status != 200 or not data.get("counts"):
            return {"result": json.dumps(data, ensure_ascii=False), "summary": "操作未完成：" + data.get("error", "无法取得结果")}
        counts = data["counts"]
        summary = "通过：{} 件\\n\\n未通过：{} 件\\n\\n待复核：{} 件".format(counts["pass"], counts["exclude"], counts["review"])
        if data.get("status") == "completed":
            if data.get("download_url"):
                summary += "\\n\\n[下载 Excel](" + data["download_url"] + ")"
            else:
                summary += "\\n\\n" + (data.get("report_error") or "Excel 暂未生成，请稍后重试。")
        elif data.get("status") in ("queued", "running"):
            summary = "正在分析，已完成 {}/{} 件。".format(counts["processed"], counts["total"])
            if data.get("report_url"):
                summary += "\\n\\n[查看自动更新进度](" + data["report_url"] + ")"
        else:
            summary = {"paused": "分析已暂停。", "cancelled": "分析已取消。"}.get(data.get("status"), "分析尚未完成。") + "\\n\\n" + summary
            if data.get("error"):
                summary += "\\n\\n" + data["error"]
        return {"result": json.dumps(data, ensure_ascii=False), "summary": summary}
    ''').strip()


def field(name, label, kind="text-input", required=False, default=None, **extra):
    value = {"variable": name, "label": label, "type": kind, "required": required, **extra}
    if default is not None:
        value["default"] = default
    if kind in {"paragraph", "text-input"}:
        value["max_length"] = 20000 if kind == "paragraph" else 300
    return value


class Graph:
    def __init__(self, fields):
        self.nodes, self.edges = [], []
        self.node("start", "start", "输入与操作", variables=fields)

    def node(self, name, kind, title, parent=None, **data):
        value = {"id": name, "type": "custom", "data": {"type": kind, "title": title, "desc": "", **data},
                 "position": {"x": 80 + 320 * len([n for n in self.nodes if not n.get("parentId")]), "y": 240},
                 "targetPosition": "left", "sourcePosition": "right", "width": 260, "height": 110}
        if parent:
            value.update(parentId=parent, extent="parent", position={"x": 60, "y": 140})
            value["data"].update(loop_id=parent, isInLoop=True)
            value["zIndex"] = 1002
        if kind == "loop-start":
            value.update(type="custom-loop-start", selectable=False, draggable=False)
        self.nodes.append(value)
        return name

    def edge(self, source, target, handle="source"):
        self.edges.append({"id": source + ":" + handle + ":" + target, "source": source, "target": target,
                           "sourceHandle": handle, "targetHandle": "target", "type": "custom"})

    def code(self, name, title, variables, code, outputs=None):
        return self.node(name, "code", title, variables=[{"variable": key, "value_selector": selector} for key, selector in variables.items()],
                         code_language="python3", code=textwrap.dedent(code).strip(),
                         outputs={key: {"type": kind} for key, kind in (outputs or {"json": "string"}).items()})

    def http(self, name, title, path, payload=None, parent=None):
        return self.node(name, "http-request", title, parent=parent, method="post" if payload else "get", url=BASE + path,
                         authorization={"type": "no-auth"}, headers="Authorization:Bearer {{#env.MARDI_TOKEN#}}\nContent-Type:application/json",
                         params="", body={"type": "raw-text", "data": [{"key": "", "type": "text", "value": "{{#" + payload + ".json#}}"}]} if payload else {"type": "none", "data": []},
                         timeout={"connect": 10, "read": 110, "write": 30},
                         retry_config={"retry_enabled": False, "max_retries": 0, "retry_interval": 1000}, ssl_verify=True)

    def poll(self, prefix, previous):
        parsed = self.code(prefix + "_id", "读取阶段任务编号", {"body": [previous, "body"], "status": [previous, "status_code"]},
                           '''
                           import json
                           def main(body, status):
                               data = json.loads(body)
                               if status != 200 or not data.get("job_id"):
                                   raise ValueError(data.get("error", "阶段启动失败"))
                               return {"job_id": data["job_id"]}
                           ''', {"job_id": "string"})
        loop = prefix + "_loop"
        poll = prefix + "_poll"
        assign = prefix + "_remember"
        self.node(loop, "loop", "等待分析完成（可查看阶段输出）", start_node_id=prefix + "_start", loop_count=90,
                  break_conditions=[{"id": prefix + "_done", "varType": "string", "variable_selector": [loop, "stage_response"], "comparison_operator": "contains", "value": '"done":true'}],
                  logical_operator="and", width=940, height=340,
                  loop_variables=[{"id": prefix + "_response", "label": "stage_response", "var_type": "string", "value_type": "constant", "value": "{}"}],
                  _children=[{"nodeId": prefix + "_start", "nodeType": "loop-start"}, {"nodeId": poll, "nodeType": "http-request"}, {"nodeId": assign, "nodeType": "assigner"}])
        self.nodes[-1].update(width=940, height=340)
        self.node(prefix + "_start", "loop-start", "短轮询入口", parent=loop)
        self.nodes[-1]["position"] = {"x": 30, "y": 70}
        self.http(poll, "查询进度及阶段证据", "/jobs/{{#" + parsed + ".job_id#}}?wait=20", parent=loop)
        self.nodes[-1]["position"] = {"x": 280, "y": 130}
        self.node(assign, "assigner", "记录阶段状态并判断是否结束等待", parent=loop, version="2", items=[{
            "variable_selector": [loop, "stage_response"], "input_type": "variable", "operation": "over-write", "value": [poll, "body"]}])
        self.nodes[-1]["position"] = {"x": 610, "y": 130}
        self.edge(previous, parsed)
        self.edge(parsed, loop)
        self.edge(prefix + "_start", poll)
        self.edge(poll, assign)
        return loop

    def end(self, previous, result_node):
        code = self.code("render", "结果与使用说明", {"body": [result_node, "body"], "status": [result_node, "status_code"]}, '''
            import json
            def main(body, status):
                data = json.loads(body)
                if status != 200:
                    return {"result": json.dumps(data, ensure_ascii=False), "summary": "操作未完成：" + data.get("error", "连接服务返回错误")}
                return {"result": json.dumps(data, ensure_ascii=False), "summary": data.get("summary") or json.dumps(data, ensure_ascii=False)}
            ''', {"result": "string", "summary": "string"})
        self.edge(previous, code)
        self.node("end", "end", "输出结果", outputs=[{"variable": key, "value_selector": [code, key], "value_type": "string"} for key in ("summary", "result")])
        self.edge(code, "end")
        cursor = 80
        for node in self.nodes:
            if node.get("parentId"):
                continue
            node["position"] = {"x": cursor, "y": 240}
            cursor += node["width"] + 90
        return {"nodes": self.nodes, "edges": self.edges, "viewport": {"x": 0, "y": 0, "zoom": .65}}


def batch_graph():
    fields = [field("operation", "批次操作", "select", True, "开始分析", options=["开始分析", "查询进度", "取消批次", "恢复批次"]),
              field("condition_prompt", "成色提示词（开始分析时必填，可自行编辑）", "paragraph", default=CONDITION_PROMPT),
              field("authenticity_prompt", AUTHENTICITY_PROMPT_LABEL, "paragraph", default=AUTHENTICITY_PROMPT),
              field("limit", "商品数量（1至20）", "number", False, 5), field("batch_id", "批次编号（查询、取消或恢复时填写）"),
              field("reference_id", "正品参考版本编号（当前图片筛选可留空）"),
              field("date_from", "开始时间（上海时间，如2026-11-04）"), field("date_to", "结束时间（含时间，如2026-11-04T23:59:59）"),
              field("item_ids", "指定商品ID（可选，逗号或换行分隔）", "paragraph"),
              field("request_id", "请求编号（可选，重试开始操作时复用）")]
    graph = Graph(fields)
    graph.code("payload", "校验标准与选择范围", {f["variable"]: ["start", f["variable"]] for f in fields}, '''
        import json
        import uuid
        def main(**values):
            if values.get("operation") == "开始分析":
                values["request_id"] = values.get("request_id") or str(uuid.uuid4())
            return {"json": json.dumps(values, ensure_ascii=False)}
        ''')
    graph.http("submit", "固定快照并创建、查询或控制批次", "/batches/action", "payload")
    graph.edge("start", "payload")
    graph.edge("payload", "submit")
    return compact_batch_output(add_batch_automation(graph.end("submit", "submit")))


def compact_batch_output(original):
    """只改批次结果展示；商品分析仍保留机器可读输出。"""
    graph = copy.deepcopy(original)
    nodes = {node["id"]: node for node in graph["nodes"]}
    if not {"render", "end", "auto_render", "auto_end"} <= set(nodes):
        raise ValueError("批量画布缺少结果节点，请先核对一键导出流程")
    for render, end in (("render", "end"), ("auto_render", "auto_end")):
        nodes[render]["data"]["code"] = COMPACT_BATCH_RENDER_CODE
        nodes[render]["data"]["title"] = "只显示三类数量和 Excel"
        nodes[end]["data"]["outputs"] = [{"variable": "summary", "value_selector": [render, "summary"], "value_type": "string"}]
    return graph


def add_batch_automation(original):
    """增量接入等待和自动报表，保留已编辑的提示词及其他节点。"""
    graph = copy.deepcopy(original)
    if any(node["id"] == "batch_wait_route" for node in graph["nodes"]):
        return graph
    ids = {node["id"] for node in graph["nodes"]}
    if not {"start", "submit", "render", "end"} <= ids:
        raise ValueError("批量画布结构已自定义，无法自动接入等待节点")
    if not any(edge["source"] == "submit" and edge["target"] == "render" for edge in graph["edges"]):
        raise ValueError("批量结果连线已自定义，请核对后再接入自动报表")
    extra = Graph([])
    extra.nodes.clear()
    extra.code("batch_wait_route", "决定自动等待或直接返回操作结果",
               {"body": ["submit", "body"], "status": ["submit", "status_code"], "operation": ["start", "operation"]}, '''
        import json
        def main(body, status, operation):
            data = json.loads(body)
            wait = status == 200 and operation in ("开始分析", "恢复批次") and data.get("status") in ("queued", "running")
            return {"batch_id": data.get("batch_id", ""), "wait": "yes" if wait else "no"}
        ''', {"batch_id": "string", "wait": "string"})
    extra.node("batch_wait_decision", "if-else", "开始后自动等待，查询与取消即时返回", cases=[{
        "case_id": "true", "logical_operator": "and", "conditions": [{"id": "batch_should_wait", "varType": "string",
            "variable_selector": ["batch_wait_route", "wait"], "comparison_operator": "is", "value": "yes"}]}])
    loop = "batch_wait_loop"
    extra.node(loop, "loop", "自动等待全部商品分析完成", start_node_id="batch_wait_start", loop_count=100,
        break_conditions=[{"id": "batch_ready", "varType": "string", "variable_selector": [loop, "stage_response"],
            "comparison_operator": "contains", "value": '"done":true'}], logical_operator="and", width=940, height=340,
        loop_variables=[{"id": "batch_wait_response", "label": "stage_response", "var_type": "string", "value_type": "constant", "value": "{}"}],
        _children=[{"nodeId": "batch_wait_start", "nodeType": "loop-start"}, {"nodeId": "batch_wait_poll", "nodeType": "http-request"},
                   {"nodeId": "batch_wait_remember", "nodeType": "assigner"}])
    extra.nodes[-1].update(width=940, height=340)
    extra.node("batch_wait_start", "loop-start", "自动查询入口", parent=loop)
    extra.nodes[-1]["position"] = {"x": 30, "y": 70}
    extra.http("batch_wait_poll", "读取逐件进度（每次最多等待20秒）", "/batches/{{#batch_wait_route.batch_id#}}/wait?wait=20", parent=loop)
    extra.nodes[-1]["position"] = {"x": 280, "y": 130}
    extra.node("batch_wait_remember", "assigner", "记录批次状态", parent=loop, version="2", items=[{
        "variable_selector": [loop, "stage_response"], "input_type": "variable", "operation": "over-write", "value": ["batch_wait_poll", "body"]}])
    extra.nodes[-1]["position"] = {"x": 610, "y": 130}
    extra.http("batch_result", "获取自动生成的 Excel 及全部结果", "/batches/{{#batch_wait_route.batch_id#}}/result")
    extra.code("auto_render", "显示统计、Excel 下载及自动报表页",
        {"body": ["batch_result", "body"], "status": ["batch_result", "status_code"]}, '''
        import json
        def main(body, status):
            data = json.loads(body)
            return {"result": json.dumps(data, ensure_ascii=False), "summary": data.get("summary") or "操作未完成：" + data.get("error", "无法取得报表")}
        ''', {"result": "string", "summary": "string"})
    extra.node("auto_end", "end", "分析完成并交付 Excel", outputs=[{"variable": key, "value_selector": ["auto_render", key], "value_type": "string"} for key in ("summary", "result")])
    for source, target in [("submit", "batch_wait_route"), ("batch_wait_route", "batch_wait_decision"),
        ("batch_wait_start", "batch_wait_poll"), ("batch_wait_poll", "batch_wait_remember"),
        (loop, "batch_result"), ("batch_result", "auto_render"), ("auto_render", "auto_end")]:
        extra.edge(source, target)
    extra.edge("batch_wait_decision", loop, "true")
    extra.edge("batch_wait_decision", "render", "false")
    graph["edges"] = [edge for edge in graph["edges"] if not (edge["source"] == "submit" and edge["target"] == "render")] + extra.edges
    graph["nodes"].extend(extra.nodes)
    fields = next(node for node in graph["nodes"] if node["id"] == "start")["data"]["variables"]
    for value in fields:
        if value["variable"] == "request_id":
            value["label"] = "高级：重试请求编号（通常留空，不是批次编号）"
    positions = {"start": (80, 240), "payload": (430, 240), "submit": (780, 240), "batch_wait_route": (1130, 240),
        "batch_wait_decision": (1480, 240), loop: (1830, 240), "batch_result": (2860, 240), "auto_render": (3210, 240),
        "auto_end": (3560, 240), "render": (1830, 750), "end": (2180, 750)}
    for node in graph["nodes"]:
        if node["id"] in positions:
            x, y = positions[node["id"]]
            node["position"] = {"x": x, "y": y}
    return graph


def item_graph():
    graph = Graph([field("batch_id", "所属批次编号", required=True), field("item_id", "商品ID", required=True),
                   field("condition_prompt", "自动联动：成色标准（修改默认值后发布）", "paragraph", default=CONDITION_PROMPT),
                   field("authenticity_prompt", "自动联动：图片或正品风险标准", "paragraph", default=AUTHENTICITY_PROMPT),
                   field("reference_id", "自动联动：参考版本编号", default="")])
    path = "/items/context?batch_id={{#start.batch_id#}}&item_id={{#start.item_id#}}"
    graph.http("context", "读取商品快照、图片与提示词", path)
    graph.code("context_data", "检查输入与读取成色标准", {"body": ["context", "body"], "status": ["context", "status_code"]}, '''
        import json
        def main(body, status):
            data = json.loads(body)
            if status != 200:
                raise ValueError(data.get("error", "读取商品失败"))
            return {"prompt": data["condition_prompt"]}
        ''', {"prompt": "string"})
    graph.node("condition_prompt", "template-transform", "成色提示词（来自批次冻结标准）", template="{{ prompt }}",
               variables=[{"variable": "prompt", "value_selector": ["context_data", "prompt"]}])
    phase_payload(graph, "condition", ["condition_prompt", "output"])
    graph.http("condition_submit", "成色审核：描述关键词或自定义标准", "/phases", "condition_payload")
    for a, b in [("start", "context"), ("context", "context_data"), ("context_data", "condition_prompt"),
                 ("condition_prompt", "condition_payload"), ("condition_payload", "condition_submit")]:
        graph.edge(a, b)
    loop = graph.poll("condition", "condition_submit")
    graph.http("after_condition", "读取成色结论及分流条件", path)
    graph.code("routing", "成色分流", {"body": ["after_condition", "body"], "status": ["after_condition", "status_code"]}, '''
        import json
        def main(body, status):
            data = json.loads(body)
            if status != 200:
                raise ValueError(data.get("error", "阶段读取失败"))
            return {"proceed": data["proceed"], "prompt": data["authenticity_prompt"]}
        ''', {"proceed": "string", "prompt": "string"})
    graph.node("decision", "if-else", "成色通过才进行正品条件筛选", cases=[{"case_id": "true", "logical_operator": "and", "conditions": [
        {"id": "condition_pass", "varType": "string", "variable_selector": ["routing", "proceed"], "comparison_operator": "is", "value": "yes"}]}])
    graph.node("authenticity_prompt", "template-transform", "正品判定提示词（来自批次冻结标准）", template="{{ prompt }}",
               variables=[{"variable": "prompt", "value_selector": ["routing", "prompt"]}])
    phase_payload(graph, "authenticity", ["authenticity_prompt", "output"])
    graph.http("authenticity_submit", "Codex 图片条件或正品参考分析", "/phases", "authenticity_payload")
    for a, b in [(loop, "after_condition"), ("after_condition", "routing"), ("routing", "decision"),
                 ("authenticity_prompt", "authenticity_payload"), ("authenticity_payload", "authenticity_submit")]:
        graph.edge(a, b)
    graph.edge("decision", "authenticity_prompt", "true")
    auth_loop = graph.poll("authenticity", "authenticity_submit")
    graph.code("finish_payload", "合并证据与生成最终分类", {"batch_id": ["start", "batch_id"], "item_id": ["start", "item_id"]}, '''
        import json
        def main(batch_id, item_id):
            return {"json": json.dumps({"batch_id": batch_id, "item_id": item_id})}
        ''')
    graph.edge("decision", "finish_payload", "false")
    graph.edge(auth_loop, "finish_payload")
    graph.http("finish", "保存通过、排除或待复核结果", "/items/finish", "finish_payload")
    graph.edge("finish_payload", "finish")
    return graph.end("finish", "finish")


def phase_payload(graph, phase, prompt):
    graph.code(phase + "_payload", "准备" + ("成色" if phase == "condition" else "参考比对") + "请求",
               {"batch_id": ["start", "batch_id"], "item_id": ["start", "item_id"], "prompt": prompt},
               "import json\ndef main(batch_id,item_id,prompt):\n    return {\"json\":json.dumps({\"batch_id\":batch_id,\"item_id\":item_id,\"phase\":\"" + phase + "\",\"prompt\":prompt},ensure_ascii=False)}")


def reference_graph():
    fields = [field("operation", "参考库操作", "select", True, "列出参考版本", options=["列出参考版本", "生成参考草稿", "确认规则入库"]),
              field("style", "款式或货号（生成草稿时必填）"), field("season", "季节或年份"),
              field("source", "来源及正品确认依据（生成草稿时必填）", "paragraph"),
              field("known_genuine", "确认上传的是已确认正品", "checkbox", False, False),
              field("reference_id", "草稿编号（确认入库时填写）"), field("confirm", "确认已人工核对规则", "checkbox", False, False),
              field("rules_text", "人工修订规则（可选，每行一条必需特征）", "paragraph"),
              field("files", "正品参考图片（1至9张）", "file-list", allowed_file_types=["image"],
                    allowed_file_extensions=[".jpg", ".jpeg", ".png", ".webp"], allowed_file_upload_methods=["local_file"], max_length=9)]
    graph = Graph(fields)
    graph.code("payload", "组织参考图和人工确认资料", {f["variable"]: ["start", f["variable"]] for f in fields}, '''
        import json
        def main(**values):
            return {"json": json.dumps(values, ensure_ascii=False)}
        ''')
    graph.http("submit", "生成草稿、列出版本或确认入库", "/references/action", "payload")
    graph.edge("start", "payload")
    graph.edge("payload", "submit")
    loop = graph.poll("reference", "submit")
    graph.http("result", "读取规则与参考版本编号", "/jobs/{{#reference_id.job_id#}}")
    graph.edge(loop, "result")
    return graph.end("result", "result")


def export_graph():
    fields = [field("operation", "结果操作", "select", False, "查看最近10轮", options=["查看最近10轮", "恢复暂停会话", "重试Excel", "结束剩余并标为待复核", "按旧批次导出"]),
              field("task_name", "任务名称（留空查看所有已绑定任务）"),
              field("date_from", "开始时间（可选，上海时间）"), field("date_to", "结束时间（可选，含具体时间）"),
              field("session_id", "高级：恢复或重试时填写会话编号"),
              field("batch_id", "高级：旧手动批次编号"),
              field("format", "旧批次导出格式", "select", True, "Excel", options=["Excel", "CSV", "JSON"])]
    graph = Graph(fields)
    graph.code("payload", "选择报表格式", {f["variable"]: ["start", f["variable"]] for f in fields}, '''
        import json
        def main(**values):
            return {"json": json.dumps(values, ensure_ascii=False)}
        ''')
    graph.http("export", "读取整轮报表或导出旧批次", "/exports/query", "payload")
    graph.edge("start", "payload")
    graph.edge("payload", "export")
    result = graph.end("export", "export")
    next(node for node in result["nodes"] if node["id"] == "end")["data"]["outputs"] = [
        {"variable": "summary", "value_selector": ["render", "summary"], "value_type": "string"}]
    return result


DEFINITIONS = {
    "item": ("Mardi卫衣·商品分析", "单商品核心画布：图片与描述→成色→参考比对→分类。由批次通过MCP逐件调用。", item_graph),
    "batch": ("Mardi卫衣·批量清洗", "日常入口：全新未使用成色筛选及衣领红色吊绳或吊牌图片条件筛选。两段提示词可自行编辑。", batch_graph),
    "reference": ("Mardi卫衣·正品参考库", "保存已确认正品细节图，生成规则草稿并经人工确认后发布参考版本。", reference_graph),
    "export": ("Mardi卫衣·结果导出", "分析结束后选择Excel、CSV或JSON，原始商品保持不变。", export_graph),
}
