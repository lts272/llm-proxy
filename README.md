# 时雨LLM API Proxy

> 一个轻量级的本地 LLM API 中转站 / 代理服务，零外部依赖，开箱即用。

## ✨ 功能

- **多协议兼容** — 同时支持 OpenAI 兼容协议和 Anthropic 协议
- **同一 Provider 多协议** — 一个 Provider 可同时勾选 OpenAI 兼容 + Anthropic，自动按请求协议选 base_url
- **协议覆写**（`protocol_urls`）— 给同一 Provider 的不同协议分别指定 base_url
- **智能模型路由** — 按模型名匹配 Provider，支持通配符 `deepseek-*` 和模型映射 `model_map`
- **Provider 开关** — 每个 Provider 可独立启用/禁用，一键切换不删配置
- **流式转发** — SSE 流式请求完整转发，延迟低
- **用量监控** — 每条请求的 Token 消耗和费用自动记录
- **Web 仪表盘** — 本地 Dashboard 实时查看统计、请求历史、日志和定价
- **Provider 管理** — 通过 UI 界面添加/编辑/测试/开关多个 API Provider
- **价格配置** — Dashboard 上直接配置各 Provider/模型的价格（$/1M tokens）
- **费用统计** — 按 Provider 和模型自动计算费用，今日/累计一目了然
- **自动发现模型** — Dashboard 一键向上游拉取模型列表，勾选后批量写入 `models`
- **⚡ 一键发现所有** — 并发拉取所有 enabled Provider 的模型 + 自动匹配参考价
- **💰 参考价表** — 内置 9 家厂商的定价参考（OpenAI / Anthropic / DeepSeek / Kimi / MiniMax 等）
- **💴 币种切换** — 顶部一键 USD ⇄ CNY 切换显示（汇率 1 USD = 7.2 CNY，localStorage 记忆）
- **📦 卡片内编辑** — 点编辑直接在 Provider 卡片下方展开表单，无需跳转
- **开机自启** — macOS launchd 托管，后台静默运行
- **零依赖** — 仅需 Python 3 标准库（及系统自带 curl），无需 pip install

## ✨ 适用场景

| 场景 | 说明 |
|------|------|
| 统一入口 | 多个 AI 工具（OpenClaw、Claude Code、Cursor）共用一套 API Key，统一走中转站 |
| 用量追踪 | 想知道每天用了多少 Token、花了多少钱？Dashboard 一目了然 |
| 成本控制 | 按模型和 Provider 设定单价，实时查看费用累计 |
| 多 Provider 切换 | 一键开关不同 Provider，随时试试新模型不删旧配置 |
| 本地开发 | 在本地测试不同 LLM API，不需要改代码里的 endpoint |

## 📋 架构

```
┌──────────────┐     ┌─────────────────┐     ┌──────────────┐
│  OpenClaw    │────▶│                 │────▶│  DeepSeek    │
├──────────────┤     │  时雨LLM API     │     ├──────────────┤
│  Claude Code │────▶│  Proxy          │────▶│  Agnes       │
├──────────────┤     │  :8899          │     ├──────────────┤
│  其他工具     │────▶│                 │────▶│  更多...      │
└──────────────┘     └───────┬─────────┘     └──────────────┘
                             │
                    ┌────────▼────────┐
                    │  Web Dashboard  │
                    │  :8899/dashboard│
                    └─────────────────┘
```

## 🚀 安装

### 前置要求

- Python 3.6+
- curl（macOS 自带）
- macOS / Linux

### 一键安装

```bash
# 1. 克隆或下载到本地
mkdir -p ~/llm-proxy && cd ~/llm-proxy

# 2. 创建数据目录
mkdir -p data

# 3. 将 proxy.py、dashboard.html 放入当前目录

# 4. 配置 Provider（首次运行后通过 Dashboard 配置，或手动编辑 config.json）
```

## 🏃 使用

### 启动

```bash
# 前台运行
python3 ~/llm-proxy/proxy.py

# 后台运行（macOS launchd，开机自启）
cp ~/llm-proxy/com.shiyu.llm-proxy.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.shiyu.llm-proxy.plist
```

启动后访问 **http://localhost:8899/dashboard** 打开仪表盘。

### 配置 Provider

通过 Dashboard → **API 配置** 标签页添加 Provider：

| 字段 | 说明 | 示例 |
|------|------|------|
| 名称 | 自定义标识 | `DeepSeek` / `Agnes` |
| 协议 | 可多选 `OpenAI 兼容` / `Anthropic` | 两者都勾 |
| 默认 Base URL | 上游 API 地址（两个协议共用的兜底） | `https://api.deepseek.com` |
| 协议覆写 | 各协议单独指定 URL（可选，留空用默认） | `{"openai":"...", "anthropic":"..."}` |
| API Key | 你的 API 密钥 | `sk-...` |
| 模型匹配 | 哪些模型路由到此 Provider（逗号分隔，支持 `*` 通配） | `deepseek-*` / `agnes-*` |

点击 **保存并测试** 验证连通性，然后 **保存所有配置** 持久化。

### Provider 开关

Dashboard 中每个 Provider 卡片左侧有开关按钮：
- ⬤ **绿色** = 已启用
- ⬤ **灰色** = 已禁用，不会被路由到，配置保留

### 模型路由规则

中转站按以下优先级匹配 Provider：

| 优先级 | 规则 | 示例 |
|--------|------|------|
| 1️⃣ | **模型名通配符匹配** | `deepseek-v4-pro` → 匹配 `deepseek-*` → DeepSeek |
| 2️⃣ | **模型映射**（`model_map`） | `deepseek-v4-pro` → `{"deepseek-v4-pro":"agnes-2.0-flash"}` → Agnes |
| 3️⃣ | 协议类型匹配 | Anthropic 请求 → Anthropic Provider |
| 4️⃣ | URL 路径匹配 | 请求路径以 base_url 路径开头 |
| 5️⃣ | 兜底 | 第一个启用的 Provider |

> **模型映射**：当你想让某个 provider 替代另一个模型时使用。比如配置 `Agnes` 的 `model_map` 为 `{"deepseek-v4-pro": "agnes-2.0-flash"}`，关掉 DeepSeek 后，所有 `deepseek-v4-pro` 请求会自动转发给 Agnes。

### 接入 AI 工具

#### curl 测试

```bash
# OpenAI 协议
curl -X POST http://localhost:8899/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer proxy" \
  -d '{"model":"deepseek-v4-pro","messages":[{"role":"user","content":"你好"}]}'

# Anthropic 协议（流式）
curl -X POST http://localhost:8899/v1/messages \
  -H "Content-Type: application/json" \
  -H "x-api-key: proxy" \
  -H "anthropic-version: 2023-06-01" \
  -d '{"model":"deepseek-v4-pro","max_tokens":100,"messages":[{"role":"user","content":"你好"}]}'
```

## 📊 Dashboard 功能

### 📊 用量监控

| 卡片 | 说明 |
|------|------|
| 今日请求 | 今日请求次数 |
| 今日 Token | 今日 Token 消耗 |
| 今日费用 | 今日预估费用 |
| 累计请求 | 历史总请求数 |
| 累计 Token | 历史总 Token |
| 累计费用 | 历史总费用 |

- 支持分页浏览请求记录（10/20/50 条）
- 可按全部/旧记录清空请求历史
- **💴 币种切换**：顶部 USD ⇄ CNY 切换，监控卡和请求记录均跟随

### 🔑 API 配置

- 添加/编辑/删除/开关 Provider
- **🌐 多协议**：一个 Provider 可同时勾选 OpenAI 兼容 + Anthropic，自动按请求协议路由
- **🔀 协议覆写**：同一 Provider 的不同协议可分别指定 base_url（如 Anthropic 用 `https://api.moonshot.cn/anthropic`，OpenAI 用默认 URL）
- **🟢 状态点持久化**：点 🔍 测试后，绿点/黄点保存到 config.json，刷新页面后保留
- **📊 多协议测试**：多协议 Provider 点测试时，逐一测每个协议，分别返回结果（如 `openai:✓; anthropic:✗ 404`）
- 一键测试连通性
- 配置模型匹配规则
- **📦 卡片内编辑**：点 ✏️ 编辑按钮直接在当前卡片下方展开编辑面板，无需跳转
- **🔍 发现模型**：在编辑面板内一键向上游拉取模型列表，勾选后自动写入"模型匹配"
- **🏷️ 标签式模型编辑**：模型匹配用 tag 显示，点 ✕ 单个移除；多模型时 `+N more` 折叠展开
- **全选/单选**：模型复选框一键全选，勾选自动同步到输入框
- 编辑后需点击 **💾 保存** 持久化（保存后编辑框自动收起）

### 💲 价格配置

- 添加/编辑/删除 Provider 定价
- 每个 Provider 下可配置多个模型的价格
- 每个 Provider 有"默认"价格（未匹配模型的 fallback）
- 单位：$/百万 tokens（1M tokens）
- **💰 拉取参考价格**：按厂商名从内置参考价表取数据
- **⚡ 一键发现所有**：并发拉取所有 enabled Provider 的上游模型 + 自动匹配参考价
- 删除定价时**自动保存**，无需手动点保存
- 价格修改实时生效，无需重启
- **💴 币种切换**：监控卡、表格、拉价格面板均跟随 USD/CNY 切换

### 📜 代理日志

- 查看最近 200 行代理运行日志
- 点击刷新获取最新日志

## ⚙️ 管理命令

```bash
# 启动
launchctl load ~/Library/LaunchAgents/com.shiyu.llm-proxy.plist

# 停止
launchctl unload ~/Library/LaunchAgents/com.shiyu.llm-proxy.plist

# 重启
launchctl unload ~/Library/LaunchAgents/com.shiyu.llm-proxy.plist
launchctl load ~/Library/LaunchAgents/com.shiyu.llm-proxy.plist

# 查看状态
launchctl list | grep shiyu

# 查看日志
tail -f ~/llm-proxy/data/proxy.log
tail -f ~/llm-proxy/data/proxy-error.log
```

## 📁 文件结构

```
~/llm-proxy/
├── proxy.py              # 主程序（纯 Python 标准库）
├── dashboard.html        # Web 仪表盘
├── config.json           # Provider、定价和模型映射配置
├── icon.jpg              # 仪表盘图标
├── README.md             # 本文件
├── com.shiyu.llm-proxy.plist  # macOS launchd 配置
└── data/
    ├── usage.db          # SQLite 用量数据库
    ├── proxy.log         # 运行日志
    ├── proxy-error.log   # 错误日志
    └── pricing_reference.json  # 参考价表（gitignored）
```

## 📝 配置参考

### config.json

```json
{
  "providers": [
    {
      "name": "DeepSeek",
      "type": ["openai", "anthropic"],
      "base_url": "https://api.deepseek.com",
      "api_key": "sk-xxx",
      "enabled": true,
      "models": ["deepseek-*"],
      "protocol_urls": {
        "openai": "https://api.deepseek.com",
        "anthropic": "https://api.deepseek.com"
      }
    },
    {
      "name": "Kimi",
      "type": "anthropic",
      "base_url": "https://api.moonshot.cn/anthropic",
      "api_key": "sk-xxx",
      "enabled": true,
      "models": ["kimi-*"]
    },
    {
      "name": "Agnes",
      "type": "openai",
      "base_url": "https://apihub.agnes-ai.com/v1",
      "api_key": "sk-xxx",
      "enabled": false,
      "models": ["agnes-*"],
      "model_map": {
        "deepseek-v4-pro": "agnes-2.0-flash",
        "deepseek-v4-flash": "agnes-2.0-flash"
      }
    }
  ],
  "pricing": {
    "DeepSeek": {
      "deepseek-v4-pro": {"input": 0.55, "output": 2.19},
      "deepseek-v4-flash": {"input": 0.27, "output": 1.1},
      "default": {"input": 0.55, "output": 2.19}
    },
    "Agnes": {
      "agnes-2.0-flash": {"input": 0.27, "output": 1.1},
      "default": {"input": 0.27, "output": 1.1}
    }
  }
}
```

| 字段 | 说明 |
|------|------|
| `name` | Provider 名称，用于显示和路由 |
| `type` | `openai`（OpenAI 兼容）/ `anthropic`，**支持字符串或数组**（同时支持多协议） |
| `base_url` | 上游 API 地址（默认 base_url，兜底） |
| `protocol_urls` | 可选，各协议单独的 base_url 覆写，`{"openai":"...", "anthropic":"..."}` |
| `api_key` | API 密钥 |
| `enabled` | 是否启用（开关） |
| `models` | 模型匹配规则，支持通配符 `*` |
| `model_map` | 模型名映射表，`{"请求模型": "实际发送模型"}` |
| `strip_cache` | 可选，默认 `true`：转发前剥离 `cache_control`。官方 Anthropic 等支持 prompt caching 的上游可设为 `false`（Dashboard 编辑面板里有对应复选框） |
| `last_test` | 最近一次测试结果（`ok`/`summary`/`at`），自动写入 |
| `pricing` | 按 Provider → 模型配置价格，`default` 为兜底 |

> **多协议 Provider 示例**：当一个 Provider 同时支持 OpenAI 和 Anthropic 请求时，`type` 用 `["openai", "anthropic"]`，中转站会根据客户端请求协议自动选择对应的 base_url。如果某个协议需要不同的 endpoint，用 `protocol_urls` 单独覆写。

### 价格配置

价格支持通过 Dashboard 💲 价格配置标签页直接编辑，单位 **$/百万 Token（1M tokens）**。

也可以直接编辑 `config.json` 的 `pricing` 字段，修改后下次请求自动生效，无需重启。

### 参考价表

`data/pricing_reference.json` 维护了 9 家主流厂商的定价参考数据，用于：
- 「⚡ 一键发现所有」自动匹配 Provider 名称
- 「💰 拉取参考价格」按厂商名查询

该文件被 `.gitignore` 忽略，需要手动维护或直接通过 Dashboard 写入。

## ❓ 常见问题

**Q: 为什么 API Key 填 "proxy" 就行？**  
A: 中转站不验证客户端传来的 API Key。它将请求转发给上游 Provider 时使用 `config.json` 中配置的真实 Key。

**Q: 流式请求的 Token 能统计吗？**  
A: 能。中转站会解析 SSE 流中的 `usage` 字段来获取 Token 消耗。

**Q: 删除请求列表后累计统计会归零吗？**  
A: 不会。累计值存在独立的 `counters` 表中，清空请求记录不影响累计统计。

**Q: Base URL 带 `/v1` 路径时怎么填？**  
A: 两种都可以。中转站会智能拼接 URL，避免出现 `/v1/v1/chat/completions` 的重复路径。比如填 `https://apihub.agnes-ai.com/v1` 和 `http://preview.hangeek.tech` 都能正确工作。

**Q: 如何让请求自动从 DeepSeek 切换到 Agnes？**  
A: 配置 Agnes 的 `model_map`（把需要的模型名映射过去），然后关掉 DeepSeek 的开关。所有匹配的请求会自动走向 Agnes。

**Q: 如何修改端口？**  
A: 修改 `com.shiyu.llm-proxy.plist` 中的 `PORT` 环境变量，然后 `launchctl unload` + `load` 重启。

**Q: 币种切换汇率从哪里来？**  
A: 固定