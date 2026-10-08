# 提示词生成工作流

首页导航中的“提示词生成工作流”支持独立生成商品分析标准。默认四个Agent依次执行需求解析、规则与权重设计、提示词编写、质量审查；每个Agent实际调用一次当前用户默认模型。

## 使用

1. 填写购买需求，选择参考模板。
2. 在画布添加模块、修改名称和指令，拖动节点右端到下游左端建立连线。点击模块也可添加；选择节点后可点击“连接到下游”，再点击目标节点。键盘可用Tab选中端口、Enter连接，方向键移动节点，Delete删除选中Agent或连线。
3. 保存流程。允许保存尚未连好的草稿，运行前必须通过连接检查。
4. 点击“运行工作流”。支持无环分支和汇合，最多20个Agent、同时两个模型调用，每位用户同时运行一个工作流。各节点等待全部直接上游完成；一个节点失败会停止该次运行。
5. 展开节点查看实际输入、执行事件、摘要和产物。“全部展开／全部收起”控制节点详情；生成文本在阶段完成后展示。
6. 通过检查后复制提示词，或选择自己的已有任务并“应用到任务”。任务运行中、正在生成标准或已被其他操作修改时会拒绝应用，刷新任务列表后再选择。

旧任务页面的生成按钮继续使用原有单次生成流程。新页面每次运行冻结需求、模板和模型信息；修改流程不影响已有运行历史。

## 存储与运行

- 配置、输入输出、事件、结果和应用历史存放于 `state/prompt_workflows/<用户作用域散列>/`，按用户隔离。便携版使用Launcher指定的数据根目录，Docker Compose单独挂载此子目录。
- 记录使用UTF-8无BOM、文件锁及同目录原子替换；不保存连接凭据。目录及普通文件继承父目录权限。
- 运行记录持续保留，不自动删除。运行中的工作流可以取消，已完成阶段仍可查看；服务重启或正常关闭后的未完成运行显示“已中断”。
- 每个Agent最长等待15分钟；不自动重试。一个数据目录只能由一个工作流服务实例使用，通过排他锁防止多个Web进程同时执行和错误恢复；工作流初始化失败时仅禁用工作流接口，运行日志记录原因。
- 最终检查要求提示词非空、无占位符、标准权重表第二列为百分数且各维度合计100%，显式合计行必须为100%且不会重复计入维度，并包含商品分析必需的JSON字段。检查证明格式完整，实际需求覆盖仍由质量审查Agent与使用者评估。
- 应用生成独立版本化标准文件，再在任务锁内更新引用；任务更新失败不覆盖旧标准。标准已应用但应用历史或调度刷新失败时，页面会明确说明。

## 接口

所有接口位于 `/api/prompt-workflows`，要求任务权限，用户作用域从登录状态获取：

| 路径 | 方法 | 用途 |
| --- | --- | --- |
| `/presets` | GET | 默认模块、默认流程、可用参考模板 |
| `/validate` | POST | 检查节点连线，返回可定位的节点ID和问题 |
| `/definitions` | GET / POST | 列出配置、保存新配置 |
| `/definitions/{id}` | GET / PUT | 读取、更新流程 |
| `/runs` | GET / POST | 分页历史、启动新运行 |
| `/runs/{id}` | GET | 完整记录；`after_revision`可获得未改变响应 |
| `/runs/{id}/cancel` | POST | 取消自己的运行 |
| `/targets` | GET | 可应用任务及原值指纹 |
| `/runs/{id}/apply` | POST | 使用任务标识和原值指纹应用结果 |

定义包含`name`、`nodes`、`edges`。节点包含`id`、`type`（input/agent/output）、`name`、`instructions`、`position`（x/y）；边包含`source`和`target`。运行提交`definition`、`description`和`reference_name`。模型输出使用`summary`和`artifact`两个字符串，输出节点取唯一上游artifact作为最终提示词。

## 验收

使用仓库已有Python环境，无需安装依赖：

```powershell
venv/Scripts/python.exe -m unittest tests.test_prompt_workflow tests.test_prompt_workflow_api tests.test_prompt_workflow_runtime -v
venv/Scripts/python.exe tests/prompt_workflow_ui_smoke.py
```

模拟服务使用独立临时目录和模拟AI，不读取仓库`.env`、不访问真实模型或业务记录。浏览器验收使用现有Playwright及系统Edge，截图存入`.tmp/prompt-workflow/20261008/browser/`。PostgreSQL应用测试验证行锁、用户过滤和字段更新；未以真实PostgreSQL业务数据库进行验收。
