"""复用现有用户AI配置；工作流运行期间固定连接和模型。"""

import base64
import logging
import mimetypes

import httpx

from src import config
from src.ai_response import AIResponseContentError, extract_final_text
from src.ai_parameter_fallback import unsupported_optional_parameter
from src.prompt_workflow import WorkflowError, agent_response_schema
from src.prompt_utils import _get_owner_default_api_config, _resolve_criteria_ai_runtime, CRITERIA_REQUEST_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)


class WorkflowAIRuntime:
    def __init__(self, owner_id):
        self.client, self.model, self.http_client, self.codex = _resolve_criteria_ai_runtime(owner_id)
        if self.codex:
            self.model = self.codex.model_name
        self.model_info = {"provider": "codex" if self.codex else "openai_compatible", "name": self.model or "当前默认模型"}
        if config.STORAGE_BACKEND() == "postgres":
            configured = _get_owner_default_api_config(owner_id)
            config_id = str(configured.get("id") or "default")
        else:
            config_id = "environment"
        self.configuration_identity = f"{self.model_info['provider']}|{config_id}|{self.model or ''}"
        self.request_params = config.get_ai_request_params(model=self.model, temperature=0.5) if self.client else {}

    async def generate_stage(self, prompt, stage, image_paths=None, on_event=None):
        return await self.generate(prompt, image_paths=image_paths, response_schema=agent_response_schema(stage), on_event=on_event)

    async def generate(self, prompt, image_paths=None, response_schema=None, on_event=None):
        image_paths = list(image_paths or [])
        if self.codex is not None:
            options = {"timeout_seconds": int(CRITERIA_REQUEST_TIMEOUT_SECONDS)}
            if response_schema is not None:
                options["response_schema"] = response_schema
                if on_event:
                    await on_event("已启用阶段JSON结构约束", {"output_mode": "json_schema", "response_schema": response_schema})
            if image_paths:
                return await self.codex.generate_text_with_images_with_timeout(prompt, image_paths, **options)
            return await self.codex.generate_text_with_timeout(prompt, **options)
        client = self.client.with_options(timeout=httpx.Timeout(CRITERIA_REQUEST_TIMEOUT_SECONDS), max_retries=0)
        content = [{"type": "text", "text": prompt}]
        for path in image_paths:
            mime = mimetypes.guess_type(path)[0]
            if mime not in {"image/jpeg", "image/png", "image/webp"}:
                raise RuntimeError("当前工作流模型收到的图片格式不受支持。")
            try:
                with open(path, "rb") as source:
                    encoded = base64.b64encode(source.read()).decode("ascii")
            except OSError as exc:
                raise RuntimeError("读取工作流图片失败，请重新上传图片后重试。") from exc
            content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}", "detail": "high"}})
        params = {**self.request_params, "messages": [{"role": "user", "content": content if image_paths else prompt}]}
        if response_schema is not None and config.ENABLE_RESPONSE_FORMAT():
            params["response_format"] = {"type": "json_schema", "json_schema": {"name": "prompt_workflow_stage", "strict": True, "schema": response_schema}}
        if on_event:
            mode = "json_schema" if "response_format" in params else "text"
            await on_event("已启用阶段JSON结构约束" if mode == "json_schema" else "当前配置使用文本返回，执行阶段协议校验", {"output_mode": mode, "response_schema": response_schema})
        try:
            response = await client.chat.completions.create(**params)
        except Exception as error:
            # 只对网关明确拒绝可选参数的400响应使用已有兼容开关；网络、鉴权和未知错误不重试。
            if not config.AI_PARAMETER_FALLBACK_ENABLED() or unsupported_optional_parameter(error, params) != "response_format":
                raise
            logger.warning("工作流接口不支持response_format，按已有兼容设置改用文本协议", extra={"event": "workflow_response_format_fallback"})
            if on_event:
                await on_event("模型接口明确不支持结构化参数，按兼容设置改用文本返回（仅重试一次）", {"output_mode": "text_fallback"})
            params.pop("response_format")
            response = await client.chat.completions.create(**params)
        try:
            return extract_final_text(response)
        except AIResponseContentError as error:
            raise WorkflowError(str(error)) from error

    async def close(self):
        if self.http_client is not None:
            await self.http_client.aclose()
