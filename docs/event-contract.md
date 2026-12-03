# 事件契约 v1

本文件冻结客户端与服务端之间通过 SSE 传递的事件语义。变更必须更新本文件并升版。

## 传输

- 端点：`GET /api/events`（Cookie 会话鉴权）
- 格式：标准 SSE；事件以空行分帧，事件内多个 `data:` 行按换行拼接后作为 JSON 载荷
- 续传：浏览器自动携带 `Last-Event-ID`；服务端从该游标之后继续推送
- 心跳：空闲时服务端发送注释行（`: ping`），客户端忽略
- 兼容性：**未知事件类型必须被忽略**，字段只增不改

## 事件信封

每个 `data:` 载荷为 JSON 对象，至少包含 `type` 字段。

## v1 事件

| type | 载荷 | 语义 |
|---|---|---|
| `conversation.created` | `conversation`（完整快照） | 新会话出现 |
| `conversation.updated` | `conversation`（完整快照） | 标题/模型/压缩边界等变化 |
| `conversation.deleted` | `id` | 会话被删除 |
| `compression.started` | `conversation_id`, `kind` | 压缩任务开始 |
| `compression.progress` | `conversation_id`, `chunk`, `total` | 分块进度 |
| `compression.finished` | `conversation_id`, `until_message_id`, `summary_from_offset`, `summary_tokens`, `kind`；可含 `skipped: true` | 压缩完成或被策略跳过（前端对 skipped 展示提示） |
| `compression.failed` | `conversation_id`, `message` | 压缩失败（原因可展示） |

客户端处理约定：

- `conversation.*` 事件携带的是**快照**，按 `id` 合并/替换即可，幂等
- 压缩完成/失败后，若事件属于当前打开的会话，客户端应拉取最新消息与用量
- `compression.finished(skipped)` 不得视为错误

## 投递语义（v1）

- 传输为按用户的 Redis Stream（`MAXLEN ≈ 500`）
- 窗口内：至少一次（at-least-once）；事件可能重复，客户端必须幂等
- 窗口外：游标失效，v1 依赖客户端聚焦/错误时的全量刷新兜底
- v2 计划：新增 `resync_required` 显式重同步信号与聊天广播事件（见下）

## v2（已实现）

| type | 载荷 | 语义 |
|---|---|---|
| `chat.started` | `conversation_id`, `generation_id` | 其他标签页进入"生成中" |
| `chat.delta` | `conversation_id`, `generation_id`, `text`（批量） | 跨标签预览增量，易失 |
| `chat.completed` | `conversation_id`, `generation_id`, `message`（权威快照） | 生成完成，客户端合并消息并刷新用量 |
| `chat.cancelled` | `conversation_id`, `generation_id` | 生成被取消/失败 |
| `resync_required` | 无 | 游标早于窗口，客户端必须全量刷新 |

压缩边界语义（v2 起）：`summary_until_id` 消息是**部分折叠**时，`summary_from_offset` 表示该消息被计入摘要的前缀字符数；历史重建 = 摘要 + 边界消息后缀 + 其后全部消息。旧数据（v1）迁移时 offset 回填为边界消息全长，语义等价于整条折叠。

v2 权威性规则：`chat.delta` 仅作预览（可丢、可乱序风险由客户端限频），`chat.completed.message` 为唯一权威事实。
