# GrokSearch 上游 PR 与社区 Fork 优化全景调研

> 调研基准时间：2026-11-27  
> 对照本地仓库：`zhaoge0202/GrokSearch` @ `aa62cc5`（`v1.13.1`：已合并 `Cody-Xue/GrokSearch` + 社区 Batch 1+2）  
> 上游仓库：`GuDaStudio/GrokSearch`（★1844，200+ Forks；`main` 停在 `afcdbcc` / 2026-03-09，`grok-with-tavily` 停在 `8f0ae3c` / 2026-03-09）

---

## 一、本地当前底座已包含的能力（避免重复造轮子）

在对比外部 PR 与 Fork 前，先确认你本地当前版本（`aa62cc5`）已经具备的增强能力：

| 模块 / 能力 | 来源 | 本地现状 |
|---|---|---|
| 核心协议与 Responses 支持 | `Cody-Xue v1.13.1` + Batch 1 | 支持 `GROK_API_MODE=chat \| responses \| auto`（遇 404/405/501 等自动回退并记忆 `/chat/completions`），支持 `GROK_REASONING_EFFORT` |
| 学术与链接校验层 | `Cody-Xue v1.10–v1.13.1` | `verify.py`：arXiv / DOI / Crossref / DataCite / URL 可达性 / 标题一致性 / SSRF 目标校验 / compact 精简输出 |
| 引用解析与清洗 | `Cody-Xue` + PR #37 / #48 / #50 | 区分 `cited` 与 `consulted`（空 span 0/0 仅浏览未引用页面）、`sanitize_answer_text` 清理 `<think>`、`delta.content=null` 容错、粗体 `**## Sources**` 标题、Markdown 链接掩码防脏 URL |
| 网页抓取 `web_fetch` | `Cody-Xue` + `CironaSIe` (Batch 2) | 垂直站点 API 抽取器 `specialists/`（GitHub Repo/Issue/PR/Release/Gist、HuggingFace、PyPI、npm、Crates、NuGet、Wikipedia、MediaWiki、HN、SO）、本地直连源码 (`direct.py`) + 代码损坏检测、Firecrawl live-first + Tavily 兜底、分页快照 `snapshot_id`、CJK 字符上限保护 |
| 并发与容错 | `Cody-Xue` + Batch 1 | `GROK_MAX_CONCURRENCY=16`、模型级熔断器 `breaker`、`/models` 校验与 `(high)` 思考后缀兼容、`GROK_SSL_VERIFY`（PR #23）、`TAVILY_API_KEYS` 轮询切换 |
| 客户端兼容 | 上游 + `Cody-Xue` | `GROK_TOOL_PREFIX` 工具名前缀、`web_map` 独立子进程正则沙箱、`toggle_builtin_tools` 项目级安全写入 |

---

## 二、上游 `GuDaStudio/GrokSearch` 全部 PR 盘点

### 2.1 已合并的上游 PR（本地均已包含）

| PR | 作者 | 内容摘要 | 本地状态 |
|---|---|---|---|
| #1 | Nick-Hogo | v1.2.7 模型切换 `switch_model` | ✅ 已包含 |
| #2 / #3 | Nick-Hogo | `dev` 分支合并 | ✅ 已包含 |
| #4 | Jielumoon | `web_fetch` 兼容非流式 API 响应 | ✅ 已包含 |
| #5 | shuiyell | 流式响应空 `choices` 容错 | ✅ 已包含 |
| #7 | xjetry | 自动注入本地时间上下文 | ✅ 已包含 |
| #8 | code-wangdi | 兼容无空格 SSE 格式（`data:{...}`） | ✅ 已包含 |
| #9 | GreenHatHG | 返回空时自动重试 | ✅ 已包含 |
| #27 | Nick-Hogo | `grok-with-tavily-clean` 主线合并 | ✅ 已包含 |

### 2.2 未合并的上游 PR（Open / Closed）

| PR | 状态 | 作者 | 核心改动 | 本地状态与评价 |
|---|---|---|---|---|
| **#51** | CLOSED | `karlorz` | ① **Tavily `/search` 查询 400 字符截断（`TAVILY_MAX_QUERY_CHARS = 400`）**；② `extra_sources` 双引擎分配修正（`N=1` 不再把 Tavily 归零）；③ 新增可选 **Streamable HTTP MCP（`127.0.0.1:8800/mcp` + Bearer Token 鉴权）** 与本地 `cursor-plugin/` | ⚠️ **强烈建议吸收**：你本地 `server.py` 的 `_call_tavily_search` 仍未对 `query` 做 400 字符截断；长 query 调 `extra_sources` 会 400 失败。HTTP 传输可按需引入。 |
| **#50** | OPEN | `linglong233` | 强化 `search_prompt` 要求输出 `## Sources`，兼容 `**## Sources**` / `**引用：**` 标题 | ✅ 标题正则已在本地 `sources.py` 覆盖。 |
| **#49** | OPEN | `fengshao1227` | 可配置读超时/连接超时；**流式解析累加 `reasoning_content`，正文为空时回退使用推理内容** | ⚠️ **部分缺失**：本地读超时已为 `180s`（`GROK_READ_TIMEOUT_S`），但 `providers/grok.py` 的 `collect()` 仍忽略 `reasoning_content`，部分推理模型正文为空时会直接报 `empty_response`。 |
| **#48** | CLOSED | `damieai` | `delta.content=null` 崩溃修复、520-524 重试、180s 超时、`reasoning_content` 兜底 | ✅ 空分片与超时/52x 已包含；`reasoning_content` 兜底未包含。 |
| **#44** | OPEN | `keenlin` | `Dockerfile` + `docker-compose.yml`（多阶段构建、非 root 用户、端口 8000）+ `MCP_TRANSPORT`（`http`/`streamable-http`/`sse`/`stdio`）+ `MCP_AUTH_TOKEN` | ❌ **未合入**：本地 `server.py` 仍写死 `mcp.run(transport="stdio")`，有远程/Docker 需求可直接借鉴。 |
| **#40** | CLOSED | `Boulea7` | ① 非流式 completion 优先 + `choices=null` 空占位帧识别 + 保留 `request_id`；② `plan_*` 严格前置顺序校验与 `level=1/2` 完成态拦截；③ **清洗模型拒绝/注入前缀（`I cannot comply...` / `I'm Grok...`）**；④ Windows `WindowsSelectorEventLoopPolicy()` | ⚠️ **部分缺失**：本地 `sanitize_answer_text` 只删 `<think>`，未清洗模型拒答前缀；`planning.py` 无阶段前置顺序校验。 |
| **#37** | OPEN | `drunkduckdrown` | 清理返回结果中的 `<think>` 标签 | ✅ 已合入本地（Batch 1）。 |
| **#35** | CLOSED | `Boulea7` | #40 的前身：`plan_*` 加固 + `GROK_OUTPUT_CLEANUP` / `GROK_FILTER_THINK_TAGS` | ⚠️ 同 #40。 |
| **#34** | OPEN | `dztabel-happy` | 切换 `stream=False` 非流式请求解决某些中转站流式空返回/截断问题 | ℹ️ 本地靠 `Cody-Xue` 的完整 SSE 解析与 `truncated_stream` 检测解决，无需整套回退非流式（否则无法防止长推理 524）。 |
| **#23** | OPEN | `c00134744` | `GROK_SSL_VERIFY` 禁用 HTTPS 证书验证（内网自签名代理） | ✅ 已合入本地（Batch 1）。 |
| **#19** | OPEN | `yuhxuiao` | 新增 `search_followup`（多轮会话追问）+ `search_reflect`（反思检索缺口与交叉验证）+ `1MCP` 简化 schema + CI release wheel | ❌ **未合入**：适合深度调研，见下文详细拆解。 |
| **#14** | CLOSED | `summerKK` | `GROK_MODEL`、多平台识别、OpenRouter `:online` 自动补全与 `annotations` 解析 | ✅ 已由 `models.py` + `platforms.py` + `sources.py` 更完善地覆盖。 |

---

## 三、社区 Fork 与衍生项目硬核优化全览

按功能维度整理（涵盖 Python Fork 与重要生态衍生项目）：

### 3.1 底层性能、Key 池与连接管理（强烈推荐合入）

#### 1. 全引擎多 Key 轮询池 + 30 分钟冷却熔断
- **代表项目**：`chenyuxiaojin/cyxj-groksearch`（★22，`src/grok_search/key_pool.py`）、`Episkey-G/GrokSearch-rs`（★455，`src/providers/keyring.rs`）
- **解决痛点**：本地目前仅 `TAVILY_API_KEYS` 支持轮询与单次重试，且**没有冷却机制**（额度耗尽的 Key 每次轮询仍会先发请求撞墙再切换）；**Grok 和 Firecrawl 仍为单 Key**。
- **实现思路**：
  - 支持 `GROK_API_KEYS` / `TAVILY_API_KEYS` / `FIRECRAWL_API_KEYS`（逗号/分号/换行分隔，launcher 也可自动聚合 `TAVILY_API_KEY*`）。
  - 线程安全的 round-robin 轮询；遇到 `401 / 403 / 429 / 432` 自动把该 Key 标记进 `_cooldown`（默认 1800 秒），活跃池直接跳过冷却中的 Key；全部冷却时明确报错而非盲目重试。
  - `get_config_info` 输出各个 Key 的健康/冷却状态，方便排查配额。

#### 2. 进程级共享 `httpx.AsyncClient` 连接池 + 优雅退出清理
- **代表项目**：`chenyuxiaojin/cyxj-groksearch`（`http_client.py`）、`JARVIS-no1/GrokSearch`（`5f5d9c1`、`80ccdc5`）
- **解决痛点**：本地在 `providers/grok.py`、`fetching.py`、`server.py` 等处每次工具调用都新建并销毁 `httpx.AsyncClient`，每次请求都重新做 TCP + TLS 握手。
- **实现思路**：
  - 按 `asyncio.get_running_loop()` 缓存共享客户端（`httpx.Limits(max_connections=64, max_keepalive_connections=20, keepalive_expiry=30.0)`），兼容 pytest 多 event loop。
  - 注意：`JARVIS-no1` 强调共享池 `follow_redirects=False`，防止携带上游 `Authorization: Bearer` 头被重定向泄漏；并在 FastMCP `lifespan` 退出钩子中调用 `await aclose_shared_client()`。

#### 3. 对冲式抓取（Hedged Fetch）
- **代表项目**：`chenyuxiaojin/cyxj-groksearch`（`server.py` 中的 `_hedged_fetch`）
- **解决痛点**：本地 `web_fetch` 遇到主引擎（Firecrawl 或 Tavily）卡死或极慢站点时，必须等满 30~90 秒超时失败后才开始调用第二个引擎，总耗时变成 `T1 + T2`。
- **实现思路**：
  - 先发起主引擎任务，等待一个较短的对冲窗口（如 `GROK_FETCH_HEDGE_DELAY`，3~5 秒）。
  - 如果主引擎在窗口内返回有效正文，**直接返回，不触发第二个引擎（零额外额度消耗）**。
  - 若超时未回，立即并发创建备用引擎 task 赛跑，任一方先拿到有效结果即 `cancel()` 另一方。

---

### 3.2 中转站 / 网关极端兼容性补丁（小改动大收益）

| 优化项 | 代表项目 | 具体解决的问题与实现 |
|---|---|---|
| **`DecodingError` 降级 `Accept-Encoding: identity` 重试** | `Vincentchen2001/GrokSearch` (`ce8ecce`) | 部分代理声明了 gzip/br `Content-Encoding` 但响应体压缩损坏，导致 `httpx.DecodingError: incorrect header check`。捕获该异常后，下次重试请求头注入 `Accept-Encoding: identity` 绕开压缩。 |
| **`GROK_WEB_SEARCH_TOOL` 开关** | `wu452148993/GrokSearch` (`7de4c76`) | 实测部分 `grok2api` 代理在 reasoning 模型路径会在服务端**自动注入** `web_search` 工具；客户端再传 `tools: [{"type": "web_search"}]` 会触发 `400 "Multiple web search tools are not supported"`。增加环境变量按部署画像控制是否下发 `tools`。 |
| **`GROK_EXTRA_HEADERS` 自定义请求头** | `wu452148993/GrokSearch` (`e315e57`) | 支持以 JSON 字符串注入附加 HTTP Header（如 Cloudflare Access、粘性会话头 `x-opencode-session`、自定义 `User-Agent`）。 |
| **`GROK_RETRY_EXTRA_STATUS_CODES` 可配置重试码** | `GreenHatHG/GrokSearch` (`d1f88ff`) | 部分中转站把上游号池限流/封禁透传成 `403` 或 `409`，支持通过逗号分隔环境变量将其加入可重试状态码。 |
| **收到首个 SSE 事件后禁止无脑重放** | `WCL114/GrokSearch` (`01847d0`) | Responses 长流中途断连时，如果已经收到服务端开始检索/输出事件，再从头重发请求会重复扣费并翻倍等待时间；应区分建连前失败与流中途断连，保留已收到的部分文本与引用。 |
| **`multi-agent` 的 effort 映射与空响应拒绝** | `Techd81/GrokSearch`、`karlorz/GrokSearch` (`9347dc3`) | `Techd81` 记录了 `grok-4.20-multi-agent` 下 `low`/`medium` 对应 4 agents、`high`/`xhigh` 对应 16 agents；`karlorz` 对仅含推理痕迹或明确不完整的输出显式拒绝返回假成功。 |
| **拒绝/越狱提示前缀清洗** | 上游 PR #40 (`Boulea7`) | 清洗模型偶发在开头吐出的 `"I cannot comply..." / "I'm Grok ... I don't follow..."` 等政策噪声前缀（配合 `GROK_OUTPUT_CLEANUP` 开关）。 |
| **`plan_intent` Schema 兼容修复** | `MoonWeSif/GrokSearch` (`915e86f`) | 将本地 `server.py` 中 `plan_intent` 的 `premise_valid: Annotated[Optional[bool], ...] = None` 改为 `bool = True`，解决 Codex / 部分客户端不支持 `anyOf: [boolean, null]` Schema 的问题。 |
| **Tavily `query` 400 字符截断** | 上游 PR #51 (`karlorz`) | Tavily `/search` 接口对 query 有 400 字符上限，本地 `_call_tavily_search` 应安全截断防止长问题导致 `extra_sources` 400 报错。 |

---

### 3.3 搜索后端扩展与原生过滤能力

#### 4. xAI 原生 X / Web 精准过滤参数 & 独立 `x_search` 工具
- **代表项目**：`zhehaosun717/sunami-grok-search`（★4）、`FireSpoonYZ/GrokSearch`、`zc-libre/grok-search`（★2）、`Techd81/GrokSearch`
- **实现亮点**：
  - `sunami-grok-search` 在 `web_search` 开放原生参数：`x_handles` / `exclude_x_handles`（最多 20 个）、`from_date` / `to_date`（ISO8601，在 X 上为硬时间界限）、`allowed_domains` / `excluded_domains`。
  - **关键避坑经验**：当传入 `x_handles` 时，必须只发送 `tools: [{"type": "x_search"}]` 而关闭 `web_search`，否则无关网页结果会淹没指定账号的推文。
  - `FireSpoonYZ` 和 `zc-libre` 则额外拆分出独立的 `x_search(query, ...)` MCP 工具，避免网页与推文搜索互扰。

#### 5. 零 API Key 路线：本机 Grok CLI / OAuth / 自建 SearXNG
- **本机 `grok` CLI 后端（`chenyuxiaojin/cyxj-groksearch` `grok_cli_client.py`）**：
  - 自动探测本机是否安装了 xAI 官方 `grok` CLI 并登录 `grok.com` 账号（支持 `GROK_BACKEND=auto|cli|api`）。
  - 执行 `grok -p <query> --output-format streaming-json`，流式解析 NDJSON 文本与 `tool_call_update.rawOutput.sources`。
  - **防递归机制**：子进程自动注入 `GROK_SEARCH_NESTED=1`，避免 `grok` CLI 启动后又加载本地 MCP 的 `web_search` 造成无限嵌套。
- **xAI OAuth PKCE 登录（`Episkey-G/GrokSearch-rs` `src/oauth/`）**：
  - 通过 `login / status / logout` 子命令保存本地 xAI OAuth 凭据走 Responses API，免填 API Key。
- **SearXNG 自托管搜索后端（`FireSpoonYZ/GrokSearch` `searxng-support` 分支）**：
  - 配置 `SEARXNG_BASE_URL`、`SEARXNG_ENGINES`、`SEARXNG_SUMMARIZE` 后，先请求自建 SearXNG `/search?format=json` 获取零成本真实搜索结果并映射 `platform` 为 `site:` 语法，再交由 Grok 汇总（无 Grok 或设 `SEARXNG_SUMMARIZE=false` 时直接返回原始结果）。适合普通不带联网能力的 Chat Completions 中转站。

#### 6. Exa 语义搜索 & TinyFish 免费信源链
- **代表项目**：`Episkey-G/GrokSearch-rs`（★455）、`CironaSIe/GrokSearch`（`src/grok_search/providers/exa.py`）
- **实现亮点**：
  - `Episkey-G/GrokSearch-rs` 设计了统一 `SourceProvider` 抽象和可配置有序链 `GROK_SEARCH_SOURCE_PROVIDERS`：**Tavily → Exa → TinyFish → Firecrawl**。
  - **Exa**：语义嵌入搜索，技术文档、论文、官方博客召回率极高，原生支持日期下限与域名过滤（`/search` + `/contents`）。
  - **TinyFish**：不消耗 credits（仅限速），支持实时检索与 JS 渲染网页抓取，适合做免费兜底通道。

#### 7. 其它搜索增强（批量并发 / 站点深挖 / 脚注解析 / 反思追问）
- **单次服务端并发批量搜索（`CamelliaV/GrokSearch`）**：允许 `web_search` 的 `query` 传 JSON 数组，针对不主动并行发工具调用的客户端（如部分桌面端），在服务端并发跑多条查询后合并返回。
- **专项站点搜索 `site_search`（`jasonliu2333/GrokSearch`）**：接受 `urls` 列表或 `urls_file`，执行“严格站内搜索 + 全文抓取”两步法，并输出每条 URL 的 `url_report` 状态。
- **Markdown 脚注来源解析（`laiwenqiang/GrokSearch`）**：在 `sources.py` 中增加 `[^1]: https://url 描述` 脚注格式解析。
- **`search_followup` + `search_reflect`（上游 PR #19 `yuhxuiao`）**：维护会话历史实现多轮追问；`ReflectEngine` 自动分析首轮答案的知识缺口（`gap`）并发起补充搜索、做冲突一致性评估（带防 prompt 注入安全约束）。
- **`ask_grok` 顾问工具（`SammySnake-d/GrokSearch`）**：独立的多轮 LLM-to-LLM 咨询工具，带请求体超长预检与自动截断，防止 400 payload too large。
- **`local_search` 本地代码并行检索（`zcw199604/GrokSearch`）**：内置 `rg` + 本地索引检索（对于 Claude Code / Cursor 用户通常与内置工具重叠，适合纯桌面客户端）。

---

### 3.4 上下文控制与抓取体验优化

#### 8. `web_fetch` 落盘持久化（`raw_path` + `sha256`）
- **代表项目**：`Vincentchen2001/GrokSearch`（`35ff8fa`）
- **痛点与优势**：遇到 100KB+ 的长文档或源码，即使分页也要来回调用多次 `web_fetch(snapshot_id, offset)` 把对话上下文填满。将抓回的完整 Markdown 原文落盘到受控的 session 目录，只向模型返回摘要头 + `raw_path` + `sha256`，让 Agent 直接用本地 `Read` / `Grep` 精准检索，同时满足证据审计留痕。

#### 9. `web_search` 一步富化 + 响应体预算控制 + `get_sources` 分页
- **代表项目**：`Episkey-G/GrokSearch-rs`（`model/tool.rs`）、`JARVIS-no1/GrokSearch`、`Huan-zhaojun/GrokSearch`
- **实现亮点**：
  - `web_search` 支持 `include_content` / `response_format: "concise" | "detailed"`，需要时一次返回正文 + Top N 信源完整抽取内容，省去额外一轮 `web_fetch`。
  - 全响应硬预算 `response_max_chars`（`GrokSearch-rs` 默认 45k）和字节级裁剪（`JARVIS-no1`），防止触发 Claude Code 等客户端的 25k token 输出上限。
  - `get_sources` 支持 `offset` / `limit` 分页（返回 `next_offset`），避免信源过多时撑爆上下文；`Huan-zhaojun` 则直接将 `get_sources` 输出改为紧凑 Markdown 纯文本替代冗长 JSON 数组。
- **上下文压缩（`Nanboom233/GrokSearch` `8887fcb`）**：在 Responses 多轮循环接近 360k/400k token 上限时，调用 `/responses/compact` 压缩上下文。

#### 10. `CironaSIe/GrokSearch` 尚未移植到你本地的其余特性
Batch 2 移植了 `CironaSIe` 的 `specialists/`，但原仓库还包含：
- **Python 原生 `trafilatura` 抓取 + `provider` 参数**：`web_fetch(url, provider="auto|python|tavily|firecrawl|grok")`，普通网页优先用本地免费库抽取，无 Key 也能抓一般网页；另支持 `SPECIALIST_HTTP_PROXY` / `SPECIALIST_HTTPS_PROXY` 独立代理。
- **搜索视角控制 `direction`**：通过 `SEARCH_FRAMINGS` 切分主流、多元、批判、目击者、对抗性等搜索框架。
- **信息去污管线 `decon_*`**：针对高怀疑度话题检测信源集中、激励不对称、定义漂移、数字异常、信源洗白。

#### 11. `web_screenshot` 网页截图
- **代表项目**：`chenyuxiaojin/cyxj-groksearch`
- **能力**：复用同一个 `FIRECRAWL_API_KEYS` 池，提供 `web_screenshot(url, full_page=false)` 工具，支持 JS 渲染等待后截取首屏或整页，返回临时签名 PNG URL，适合核对图表、前端 UI 或复杂排版页面。

#### 12. 异步深度研究 Job & 可配置工具组
- **代表项目**：`Boulea7/GrokSearchTool`（★3）
- **实现亮点**：
  - **`deep_research_*` 后台异步引擎 + CLI `grok-search-research`**：用 SQLite 持久化研究状态、证据账本（`deep_research_evidence.py`）和章节结构图（`deep_research_section_graph.py`），支持长达数分钟（默认预算 240s / 硬超时 600s）的可查询、可断点续跑深度调研任务。
  - **`GROK_MCP_DISABLED_TOOL_GROUPS`**：支持按组禁用 `planning`、`deep_research`、`host_controls` 等非核心工具，解决工具膨胀导致的系统提示词 token 浪费。

---

### 3.5 部署架构、协议升级与无 MCP 轻量化形态

| 方向 | 代表项目 | 核心设计 |
|---|---|---|
| **HTTP/SSE 远程 MCP + 安全加固** | 上游 PR #44 (`keenlin`)、PR #51 (`karlorz`)、`JARVIS-no1/GrokSearch`、`starlight02/GrokSearch` | 支持 `stdio / http / streamable-http / sse`；非本机监听时**强制 Bearer Token 鉴权**；远程模式下**默认关闭 `switch_model` / `toggle_builtin_tools` 等写入工具**（`GROK_ENABLE_ADMIN_TOOLS`）；Docker 多阶段非 root 构建 + `exec` PID1 接收 SIGTERM + `/health` 健康检查 + 双栈 IPv4/IPv6 绑定；`karlorz` 还配套了网关内部校验 `GatewayTokenVerifier`、OAuth Protected Resource Metadata、REST `/api/v1/{search,fetch,map}` 与 `cursor-plugin/`。 |
| **Web 配置双源热生效** | `123aliez/GrokSearch` (`http-admin`) | 支持环境变量作初始种子、`config.json` 接管全量上游配置（含 `GROK_CONFIG_DIR` 挂载目录），通过文件 `mtime` 失效机制实现管理页写入热生效免重启。 |
| **Cloudflare Workers 原生部署** | `riprayx/GrokSearch` (`cf-workers-native-mcp`) | TypeScript 重写网关 + Durable Object (`GrokSearchStore`) 实现无服务器部署与跨会话缓存共享。 |
| **MCP 2026-07-28 协议支持** | `5uX1a0ma0/GrokSearch` (`9af0150`) | 升级 `mcp>=2.3.0`、`fastmcp>=4.1.1`，支持无状态 server/discover 与 `_meta serverInfo`。 |
| **CLI + Skill 化（0 常驻 MCP Token）** | `DTSFO/searchcli`、`wwwisme/GrokSearch`、`oDaiSuno/groksearch-skill` | 把搜索/抓取做成纯命令行（`search` / `grok-search-cli`）+ `SKILL.md` 按需触发；`oDaiSuno/groksearch-skill` 还将调研拆为 `AtomicProblem` 并自动沉淀 `ReuseNotes.md` 复用历史研究结论。 |
| **去 MCP 变成通用搜索网关** | `Huakira/ClaudeSearchMCP`、`MeowLynxSea/GrokSearch` | 把 Grok `web_search` 包装成标准 **SearXNG JSON 接口**（供 LobeHub / Open WebUI 直接接入）或 **SERP API**（含 Open WebUI POST 兼容）。 |
| **客户端定向适配** | `losalexandra/GrokSearch-Codex-MCP`、`hanazaki05/GrokSearch` (★2)、`TheWiseWolfHolo/GrokSearch` | Codex 裸域名补 `/v1` 与 `get_codex_setup` 辅助；`hanazaki05` 提供英文 prompt 改造与语言保留回归测试；`TheWiseWolfHolo` 提供三档严格模型白名单策略。 |

---

## 四、给当前本地仓库的优先合入建议路线

结合你本地已经具备 `Cody-Xue v1.13.1 + specialists` 的坚实底座，建议按收益/成本比分三步挑选移植：

1. **第一批（低风险、直接提升稳定性与速度，建议优先做）**：
   - **Tavily 400 字符查询截断**（PR #51）
   - **进程级共享 `httpx.AsyncClient` 连接池 + 生命周期关闭**（`cyxj` / `JARVIS-no1`）
   - **`DecodingError` 自动切换 `Accept-Encoding: identity` 重试**（`Vincentchen2001`）
   - **全引擎（Grok / Tavily / Firecrawl）带 30 分钟冷却的 Key 轮询池**（`cyxj`）
   - **`GROK_WEB_SEARCH_TOOL` 开关 + `GROK_EXTRA_HEADERS` + `GROK_RETRY_EXTRA_STATUS_CODES`**（应对各类奇怪中转站）
   - **`plan_intent` 的 `Optional[bool]` 修复**（`MoonWeSif`）+ **拒答前缀清洗**（PR #40）+ **`reasoning_content` 正文兜底**（PR #49）

2. **第二批（显著增强实用能力，按你的使用场景挑选）**：
   - **对冲式抓取 `_hedged_fetch`**：如果你同时配了 Firecrawl 和 Tavily，延迟改善极明显（`cyxj`）
   - **X / Web 原生过滤参数 + 传 `x_handles` 自动只开 `x_search`**（`sunami-grok-search`）
   - **`web_fetch` 落盘返回 `raw_path`**（`Vincentchen2001`）：写代码查超长文档时极大节省上下文
   - **新搜索源按需接入**：无 Key 白嫖党优先看 **本机 `grok` CLI 后端**（`cyxj`）或 **SearXNG**（`FireSpoonYZ`）；追求学术/语义检索质量看 **Exa / TinyFish**（`GrokSearch-rs` / `CironaSIe`）
   - **`trafilatura` 本地零成本 HTML 抓取**（`CironaSIe`）与 **`web_screenshot`**（`cyxj`）

3. **第三批（按部署形态需要再上）**：
   - 需要多设备 / Cursor HTTP / Docker 远程挂载：补上 **Streamable HTTP + Bearer 鉴权 + `GROK_ENABLE_ADMIN_TOOLS=false`**（PR #51 / PR #44 / `JARVIS-no1`）
   - 需要无人值守跑数分钟级研究报告：引入 **Async Deep Research Job** 思路（`Boulea7/GrokSearchTool`）或 **`GROK_MCP_DISABLED_TOOL_GROUPS`** 控制工具暴露面。
