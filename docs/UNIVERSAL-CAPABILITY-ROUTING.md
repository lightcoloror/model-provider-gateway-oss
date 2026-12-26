# 统一 7 能力路由（宿主 Agent 优先 + 极简 Key / 最少字段）

本文档说明 `model-provider-gateway` 的增量 v2 路由层。它与既有 v1/v2 `catalog`、`profile`、`route`、`consent`、`execution`、`adapter_contract` 及 `_SEMANTIC_BASELINE` **完全并行、零破坏兼容**。

## 核心能力与三级模式

全部 7 类大模型能力统一纳入 `model_provider_gateway.capability_routing.v1`：

- `text`、`vision`、`asr`、`ocr`、`tts`、`embedding`、`image_gen`

每个能力槽位显式绑定以下三种模式之一，**绝不静默跨模式或跨供应商回退**：

1. **`host_agent`（宿主 AI Agent 直替）**：通过统一 `RC=11`（`AWAITING_HOST_AGENT`）暂停-回填协议交由当前宿主 Agent（Antigravity / Codex / Claude Code / Cursor）直接代工，覆盖能力无需额外配置 API Key。
2. **`online_api`（在线模型预设）**：
   - **20 家 `api_key_only` 供应商**（OpenAI、Anthropic、Gemini、DeepSeek、阿里云百炼、火山方舟、智谱、Moonshot/Kimi、MiniMax、AssemblyAI、SiliconFlow、ModelScope、OpenRouter、Groq、Mistral、Together AI、Fireworks AI、Perplexity、Cerebras、xAI）：只需选供应商并填写 1 个 API Key；同一供应商的 Key 存于系统 keyring（`provider/<provider_id>`），保存一次即可复用其下全部能力预设。
   - **3 家 `minimal_fields` 云平台**（Azure OpenAI、Google Vertex AI、AWS Bedrock）：在 v2 目录中可执行，仅填写严格受正则校验的最小必需字段（如 `resource_name` + `deployment_name`、`project_id`、`region` + `model_id`），禁用任意 URL。
3. **`local`（本地 Owner 适配器）**：用于 `--strict-local` 或 `privacy_tier="sensitive"` 隐私红线输入。

## 宿主预设（一键切换）

| 预设 | 宿主直替（`host_agent`） | 缺口走 `online_api` 或 `local` |
| --- | --- | --- |
| `antigravity` | `text`, `vision`, `ocr`, `image_gen` | `asr`, `tts`, `embedding` → `online_api` |
| `codex` | `text`, `vision`, `ocr`, `image_gen` | `asr`, `tts`, `embedding` → `online_api` |
| `claude_code` | `text`, `vision`, `ocr` | `image_gen`, `asr`, `tts`, `embedding` → `online_api` |
| `cursor` | `text`, `vision`, `ocr` | `image_gen`, `asr`, `tts`, `embedding` → `online_api` |
| `headless_online` | 无 | 全 7 项 → `online_api` |
| `strict_local` | 无 | 全 7 项 → `local`（零字节外传） |

切换宿主预设时默认保留已配置好的供应商绑定，避免重复填写。

## 安全与隐私红线

- **保存 Key 不等于授权外发**：`execute_capability_via_router` 的 `online_api` 路径必须显式传入 `authorized=True` 及正数 `max_cost_usd` 上限，并通过原子 ledger 防重与费用封顶。
- **敏感和生物识别数据优先本地**。`privacy_tier="sensitive"` 或 `biometric_data=True`（CLI 的 `--biometric-data`）适用同一策略。
  1. 默认只允许 `local`，请求云端模式时返回 `privacy_requires_local`。`strict_local=True` 优先于所有云端放行参数。
  2. 显式设 `allow_cloud_override=True` 后，保留已选的本地模式。宿主可用且支持该能力时优先返回 `host_agent`（RC=11），即使槽位已绑定在线供应商。
  3. 宿主不可用、不支持该能力，或显式设 `override_mode="online_api"` 时，在线路由仍要求 `authorized=True`、显式提供有限的正数 `max_cost_usd`，并完成供应商和凭据配置。显式指定宿主而宿主无法承担时，返回阻断。
- 敏感路由决定始终包含 `local_first_recommended: true` 和 `privacy_advisory`。执行回执在 `metadata` 中保留这两项。
- **无明文 CLI 密钥参数**：`router onboard` 支持交互式隐藏输入、`--api-key-env` 或 `--api-key-stdin`。
- **零重试、零静默切换**：HTTP 调用超时/429/5xx 统一归一化并脱敏，不自动重试、不偷偷换商。
- **原生线上协议适配**：已对齐 OpenAI Responses（`/responses`、`input_text`/`input_image`、`output_text` 与 `output[].content[].text` 回退）、Anthropic Messages（`/v1/messages`、`x-api-key` + `anthropic-version`、无 `Authorization`）以及 AssemblyAI 3 步异步转写（`/upload` → `/transcript` → 轮询，裸 `Authorization` 无 `Bearer`）。

## CLI 常用命令

```powershell
# 初始化宿主预设并查看 7 项路由状态
model-provider-gateway router init-host antigravity
model-provider-gateway router status

# 按目录选择供应商、填写配置并将隐藏输入的 Key 存入系统 keyring
model-provider-gateway router onboard --interactive

# 仅通过环境变量读取 Key 保存供应商并自动绑定能力槽位
model-provider-gateway router onboard dashscope --preset dashscope-qwen3-6-flash --api-key-env DASHSCOPE_API_KEY --bind-capability text --bind-capability vision

# 最少字段云平台示例（Azure OpenAI）
model-provider-gateway router onboard azure-openai --preset azure-openai-chat --field resource_name=my-res --field deployment_name=gpt-4o --api-key-env AZURE_API_KEY --bind-capability text

# 绑定缺口槽位（不指定 --preset 时自动选该供应商首个匹配预设）
model-provider-gateway router bind asr --mode online_api --provider siliconflow

# 解析某能力路由（sensitive 默认阻断云端；显式加 --allow-cloud-override 才放行）
model-provider-gateway router resolve ocr --privacy-tier public
model-provider-gateway router resolve ocr --privacy-tier sensitive
model-provider-gateway router resolve ocr --privacy-tier sensitive --allow-cloud-override
model-provider-gateway router resolve asr --biometric-data --allow-cloud-override --authorized --max-cost-usd 0.25

# 离线回环/宿主交接自检
model-provider-gateway router mock-smoke --capability asr --mode online_api
model-provider-gateway router mock-smoke --capability vision --mode host_agent

# 统一 RC=11 宿主交接协议
model-provider-gateway handoff prepare --consumer-id content_studio --task rewrite --capability text --instruction "Summarize" --output-dir ./handoff
model-provider-gateway handoff submit --packet ./handoff/host-handoff-packet.json --output-dir ./handoff --result-json ./result.json
```

## Web 控制台 API（`/api/v2/*`）

- `GET /api/v2/routing`：返回 7 大能力路由状态、23 家供应商目录（含 `credential_ready`）及已保存配置。
- `POST /api/v2/routing/host-preset`：切换宿主预设（需 `X-MPG-CSRF`）。
- `POST /api/v2/routing/bind`：绑定单个能力槽位模式/供应商/预设（需 `X-MPG-CSRF`）。
- `POST /api/v2/profiles`：保存 v2 配置（支持同一供应商留空复用 Key、最少字段云平台、`bind_capabilities` 自动绑定）。
- `POST /api/v2/mock-smoke`：按能力运行纯离线 loopback / `host_agent` 自检。

原有 `/healthz` 与 `/api/v1/*` 接口保持 100% 不变。
