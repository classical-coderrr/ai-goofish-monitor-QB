"""复用现有用户AI配置；工作流运行期间固定连接和模型。"""

import httpx

from src import config
from src.ai_response import extract_final_text
from src.prompt_utils import _resolve_criteria_ai_runtime, CRITERIA_REQUEST_TIMEOUT_SECONDS


class WorkflowAIRuntime:
    def __init__(self, owner_id):
        self.client, self.model, self.http_client, self.codex = _resolve_criteria_ai_runtime(owner_id)
        if self.codex:
            self.model = self.codex.model_name
        self.model_info = {"provider": "codex" if self.codex else "openai_compatible", "name": self.model or "当前默认模型"}
        self.request_params = config.get_ai_request_params(model=self.model, temperature=0.5) if self.client else {}

    async def generate(self, prompt):
        if self.codex is not None:
            return await self.codex.generate_text_with_timeout(prompt, timeout_seconds=int(CRITERIA_REQUEST_TIMEOUT_SECONDS))
        client = self.client.with_options(timeout=httpx.Timeout(CRITERIA_REQUEST_TIMEOUT_SECONDS), max_retries=0)
        response = await client.chat.completions.create(**{
            **self.request_params, "messages": [{"role": "user", "content": prompt}],
        })
        return extract_final_text(response)

    async def close(self):
        if self.http_client is not None:
            await self.http_client.aclose()
