---
name: everos-memory
description: Doubao Work（豆包办公）harness 上的 EverOS 长期记忆读写入口。harness 不支持 agent 注册 MCP，也没有生命周期 hook；需要在会话开始读用户画像、每条提问默认用 context 检索相关记忆（核查最新反转或时间线盘点时可补查 agentic）、任务中按证据缺口补查与展开、任务交付/纠错/偏好/决策/排障闭环时写入结构化记录、每轮结束前把对话原文入库时使用。Use for context-default recall of the user's long-term memory on every prompt and for storing durable facts, decisions and troubleshooting practices on Doubao Work.
---

# EverOS 记忆 · Doubao Work（豆包办公）

Doubao Work 没有 MCP 注册入口和生命周期 hook，读写都通过本仓的两个命令完成，规则以
`~/.everos/PROTOCOL.md`（软链到本仓 `PROTOCOL.md`）为唯一依据。记忆只是背景参考，不是当前
授权或实时状态；与当前对话冲突时以当前对话和已核实事实为准。

首次使用按 `docs/doubao-integration.md` 安装：`install.sh` 会把 `everos-mcp` 和
`everos-doubao-ingest` 链到 `~/.local/bin`，并在检测到用户 skill 目录时同步本 skill。
仅更新豆包用 `install.sh --only doubao`，不改变其他宿主或凭据。旧独立入口只在内容精确匹配时备份迁移。
旧无单位偏移须区分 bridge 字节账本和独立采集器行账本；来源不明时核对后对单会话指定 `--legacy-offset-unit bytes-v1|rows-v1`，先 dry-run，禁止按数值猜测或批量指定。迁移前保留原始备份，成功后使用 bytes-v1。同轮重放去重，完成回复后同文请求保留。测试只用隔离合成数据。
采集不隐式 sweep；维护其他会话须单独授权。凭据与内部信息不得上传。

```bash
bash <本skill目录>/scripts/check.sh   # 环境自检；缺什么会给修复提示
everos-mcp list                       # 应包含 memory_flush 等 memory_* 工具
```

## 读（L3，没有 hook，每轮主动执行）

- 遇到不熟悉的概念、缩写、项目/系统、人物关系或任务背景时，主动结合当前任务查询 EverOS；摘要不足用 memory_open 读正文，再沿一两条关键线索补查。证据充分或无新增时停止，不必等用户要求回忆。

- 首轮先读画像：`everos-mcp memory_profile '{}'`
- **每条用户消息的首次检索默认使用 `context`**（省略 `method` 也默认 `context`；`memory_search` 支持 `hybrid | agentic | context`，不要先跑 `hybrid` 再决定是否深查）。
  **一律用 Bash 后台运行**（`run_in_background: true`），拿到任务 ID 后继续干活：
  - 常规提问、压缩/重置恢复、话题转向或跨会话多跳难题，默认用 `context`：
    `everos-mcp memory_search '{"query":"<按当前提问改写>","kind":"all","top_k":5,"method":"context","session_id":"dw_<会话id>"}'`
  - 需要核查近期最新反转、实体增量盘点或交叉校验全量时间线时，可主动补查 `agentic`：
    `everos-mcp memory_search '{"query":"<按当前提问改写>","kind":"all","top_k":5,"method":"agentic","session_id":"dw_<会话id>"}'`
  - 豆包上 `context` 与 `agentic` 的总预算均默认 **600 秒**（含按轨道降级 `agentic` 与切换 `/api/v2/memory/search` 回退 `hybrid`），客户端等 630 秒；可用 `EVEROS_DOUBAO_AGENTIC_TIMEOUT` 或按次 `"timeout"` 改。实测通常 10–30 秒返回。
  - 问“以前怎么做的”用 `"kind":"practices"`（省略 `method` 默认直接走做法轨道 `agentic`；显式传 `method="context"` 时也会路由到做法轨道 `agentic` 并附带提示；`POST /api/v2/memory/context` 仅支持云端用户情景轨道，`kind="all"` 时与做法轨道 `agentic` 并行，若用户轨道返回 `[cited]` 而做法轨道未命中则自动接力补查一次做法 `hybrid`）。自托管返回 HTTP 404/405/501 时按轨道降级，`quota_exceeded` 硬配额熔断不回退。
- `<会话id>` 取主项目目录 `~/Doubao/chats/<会话id>` 的末段；同一会话内保持不变。
- 本轮同一问题已有充分证据时复用，不为凑调用次数重复检索。

### 等还是先做（由 agent 判断）

检索在后台跑时，先做**不依赖历史结论**的工作：读本地记忆仓、git fetch、读代码/文档/配置、
定位文件、跑只读诊断。用 `TaskOutput(block=false)` 看一眼是否完成，到下面这些节点前用
`TaskOutput(block=true, timeout=…)` 等结果：

- 要定方案、改文件、提交/推送/部署，或做其他写操作和外部操作前；
- 要向用户追问，或问题本身就是“以前怎么做/上次结论/某个决定”时；
- 准备给出最终回复前（交付自检要说明读了什么）。

拿到结果后若与已做的工作冲突，以核实过的当前事实为准，并修正先做的部分。600 秒到了仍无结果
或报错（含 harness 返回的 `http timeout`），说明“EverOS 检索未完成”，不当作无记忆，按当前事实继续。

## 任务中补查与展开

首次检索只覆盖当时的问题。制定方案、动手前，出现新报错/新实体/失败，准备向用户追问旧决定，
或上下文被压缩恢复时，先判断历史证据是否已覆盖；有缺口再定向补查，证据已在上下文里就复用。

- 补查：query 写当前要核实的问题和新标识，`context` 补现场线索（合计 ≤500 字）；常规与多跳补查默认 `"method":"context"`，核查近期反转或全量时间线盘点可用 `"method":"agentic"`，已知明确线索的快速补查可显式用 `"method":"hybrid"` 换速度。
- 展开：结果行带 `[cited]` 标记或 `id=em_…` 且 `truncated=true` 时，优先用
  `everos-mcp memory_open '{"memory_id":"em_…","offset":0,"limit":4000}'` 读正文（快照保留 `cited` 字段），`next_offset`
  非空就接着读。返回的是本机服务端记忆快照，不是原始聊天，也不代表实时事实。
- 长任务转阶段：`everos-mcp memory_context '{"session_id":"dw_<会话id>","goal":"…","stage":"plan|act|new_evidence|recover","clues":"…"}'`（各字段 ≤500 字）。
  只更新本机上下文，不检索、不写 EverOS；压缩恢复用 `stage=recover` 清掉过期覆盖。
- 回顾近期在做什么：`everos-mcp memory_recent '{"days":3}'`。

| 场景 | 做法 |
| --- | --- |
| 出现新错误码 | 查“错误码＋组件”的历史排障，不因首轮已查就直接反复重试 |
| 要问用户旧决定 | 先查既有决定，摘要缺适用条件就 memory_open，不让用户重复已存信息 |
| 证据已齐 | 直接用已读证据 |
| 历史方案与现场冲突 | 标明历史日期/版本，核对当前事实；历史记忆不产生执行授权 |

## 写（结构化记录，关键节点主动调用）

- 结论、决策、纠错、偏好、项目事实：`everos-mcp memory_remember @<args.json>`，参数
  `{"topic","content","user_said","conversation_id":"dw_<会话id>"}`；同一话题沿用同一个 topic。已采集过本会话时自动并入同一 `dw_...` 会话缓冲，首轮尚未采集时归入 `doubao_work_<YYYYMMDD>` 当日连续缓冲，不再按 topic 拆碎成 2 条消息一个 MemCell。
- 排障/工具用法闭环：`everos-mcp memory_record_practice @<args.json>`，至少 3 个真实步骤；
  失败的步骤标 `"outcome":"failed"`，意外标 `"unexpected"`，用户纠正原话填 `user_correction`；排障若产出需跨会话沿用的长期业务事实或约束，另用 `memory_remember` 在主会话留 1–2 句结论并标注 `topic`。
- v2 写入确认 add 后不自动 flush；交接、流程完成、话题转移或检索必须依赖最新内容时，由 agent 判断必要性，调用 `memory_flush` 或 `everos flush` 指定一个目标并说明 `reason`，不要每次写入后机械调用。其余交给服务端处理；Cloud 两小时无新消息的自动抽取不代表所有自托管或旧版服务都有此保证。hook 注入的原生 `session_id` 传 `conversation_id`；结构化写入回执中的 EverOS ID 传 `session_id`，二选一。只抽取已送达的内容，不采集当前尚未保存的最终回复。v1 保留兼容抽取行为。
- `everos-mcp memory_flush @<args.json>`：使用写入回执中的 EverOS `session_id` 和必要性 `reason`。Doubao 采集也可对指定会话显式使用 `everos-doubao-ingest --current --flush`，但不要每轮默认开启；它不能采集尚未产生的最终回复。
- 画像写错或过期：先 `memory_profile` 拿 item_id，再 `memory_fix_profile`，每条写 reason。
- 参数含中文/引号时先把 JSON 写成文件再用 `@/abs/path.json`。
- `EVEROS_WRITE=0` 或 `EVEROS_WRITE_MODE=off` 时所有写工具与采集都不能入库；`EVEROS_WRITE_MODE=curated` 或触发 `EVEROS_DAILY_WRITE_BUDGET` 软上限时仅暂停自动背景采集，`memory_remember` / `memory_record_practice` / `memory_fix_profile` / `memory_flush` 仍照常写入；`-32602` 参数校验失败表示请求没发出，不算已写入。

## 对话原文入库（L4，每轮最终回复前主动执行）

```bash
everos-doubao-ingest --all        # 增量写入接入时间点之后有更新的会话
everos-doubao-ingest --current    # 只写当前会话
```

只写用户原话（自动去掉 system-reminder）和助手最终回复；工具调用、工具结果、过程旁白不
上传。同一请求被 harness 记录两次会自动去重；账本只在写入被接受后推进，失败可重试。本轮
的最终回复要到下一轮执行时才会补写，这是无 hook 宿主的固有局限。

## 局限

- 没有平台级注入/采集钩子，读写是否每轮执行取决于 agent 是否按本 skill 行动，无法强制。
- `agentic` 与 `context` 首查预算均为 600 秒，是 owner 认可的质量换时间；前台同步调用会被 Bash 默认 120 秒超时或
  harness 通道打断，所以一律后台运行、按上面的节点决定何时等结果。
- 会话记录格式是 harness 内部布局（`~/.doubao/agent_mode/workspace/.sessions/<sid>/agents/
  <main>/system/`），harness 改版可能需要同步更新 `plugin/doubao/doubao.py`。

## 交付自检

结尾单行简报记忆写入：写了用一行概括目标与主题（正常写入省略 `session_id`、`deferred` 等底层回执细节，异常时注明失败项）；没写输出「记忆写入：无」。不要在回复里复述 API key。
