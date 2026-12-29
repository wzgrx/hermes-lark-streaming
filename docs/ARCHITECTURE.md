# 架构

目标:让 Hermes 的飞书回复成为一张持续更新的 CardKit 2.0 卡片。卡片样式见 README 截图。

## 分层与依赖方向

```
hooks ──▶ session ──▶ card (纯函数渲染)
              │  └──▶ details (用量 / 资源 / 账户 → Section, Footer)
              └─────▶ transport (CardKit 客户端、投递台账、节流、媒体)
config ◀── 所有层只读
```

下层不得 import 上层。`card` 与 `details` 不做网络 I/O 之外的副作用;`card` 完全无 I/O。

| 包 | 职责 |
|---|---|
| `card/` | `TurnView → card JSON`(时间线、页脚、详情面板、定时任务卡片),Markdown 规整,脱敏 |
| `details/` | 一轮遥测、历史用量台账、资源采样、订阅账户 → `Footer` / `Section` |
| `transport/` | CardKit 客户端、序号通道、重试、投递台账、运行中卡片登记、节流、图片、媒体 |
| `session/` | 每条消息的状态机、时间线块、工具追踪、换卡、打断/审批/clarify、定时任务与后台投递 |
| `hooks/` | 对 Hermes 的唯一接入点(声明式 AST 注入表 + 引擎 + 原生观察钩子) |
| `compat/` | 日志脱敏、OpenCode Go 403/429 分类、技能索引精简和嵌套重置时间提取 |
| `config.py` `__main__.py` | 配置解析、`--run-module` 命令(verify / install / uninstall / status) |

## 会话与投递

- `session/controller.py` 保留 `Controller` 的公开入口，协调创建、收尾、打断和跨线程调度，并将额度巡检（`quota_watch.py`）、回合元数据（`turn_metadata.py`）、收尾与媒体补投（`completion.py`）以及后台子代理/分卡协调（`background.py`）拆分为独立组合模块。
- `card/render.py` 保留对外渲染入口与最终卡片组装，底层纯函数按职责拆分为 `primitives.py`、`timeline.py`、`footer.py` 与 `detail_panel.py`（全程零 I/O，输出与原时间线卡片逐字一致）。
- `transport/reply_route.py` 统一隔离消息锚点（`om_`）与话题 ID（`omt_`），确保话题回复携带 `reply_in_thread=True` 且禁止无条件降级到群主聊天。
- `session/registry.py` 的 `SessionRegistry` 管理消息与会话索引、折叠别名、打断重定向、近期会话、后台子代理跟踪和超时清理。控制器与注册表共享索引和锁。
- 文本回退按轮次登记原消息、回复锚点和所有折叠别名。消费任一 ID 时，只清理仍指向同一组的键。没有外部消息 ID 的 synthetic 轮次另用会话键查找回退组，清除运行中映射后仍能消费一次。
- `session/notices.py` 的 `NoticeRouter` 处理平台提示的折入、编辑和删除，缓冲后台 review 并在收尾时决定是否交还原发送方。后台任务和 Cron 的独立投递交给 `StaticDelivery`。
- `session/pipeline.py` 的 `Pipeline` 负责流式卡片写入。换到不同 `card_id` 时清零恢复次数和待同步标记，同卡重建保留恢复次数，连续恢复最多一次。

## 数据契约

- `card.model`:`TurnView`、`Step`、`Footer`、`Section`、`Metric`、`RenderOptions`。`details` 只产出 `Footer` 与 `Section`,不关心布局。
- `card.render`:`render_streaming(view)`、`render_final(view)`、`streaming_elements(view)`(带 id 的全部元素,供按 id 对比)、`details_element`;实时状态行 `STATUS_ID`,块元素 id 为 `块键_卡片键`(卡片键按消息与换卡代数生成,飞书按元素 id 记住面板展开状态)。
- 流式阶段按块对比:新块插在实时状态行之前,回答块用打字机更新,面板局部更新;终态用整卡更新。
- 空内容的 markdown 元素 CardKit 可能丢弃,新增元素用 insert 而不是预占位。

## 不变的行为约束(来自 legacy 测试与线上事故)

1. 单写通道:一张卡片同一时间只有一个写入者,`sequence` 严格递增;飞书明确拒绝时序号可重用,结果不明(超时、取消)时跳过该序号,遇 300317 跳号重试一次。
2. 明确建卡失败且未挂卡时交还 Hermes 文本回复。已挂卡、投递结果为 `UNKNOWN`、台账不可用或撤回保护触发时，均不额外登记文本回退。
3. 流式窗口结束后默认在原卡上局部更新。启用轮转时可在 8 分钟换卡，旧卡保留完整终态。
4. 元素上限 200:接近时拆卡,旧卡封存,仅最后一张带页脚/详情。
5. 打断(A→B→C)、`/stop`、排队后续、审批/clarify 边界、后台任务、Cron 投递均保持语义。
6. 消息被删除/撤回后停止更新。
7. 所有进入卡片的外部文本先脱敏再转义;缺失数据显示“未知”,不补造。
8. 卡片不会永远停在“处理中”:运行中的回合不按时长清理(只清理已结束或静默 6 小时的会话,后者收尾为“已停止”);会话失败时仍尝试一次终态更新;挂上的卡片登记在 `state/hermes-lark-streaming-open-cards.json`,收尾后删除,网关被杀或崩溃遗留的卡片在下一条消息到来时被标记为“已中断”(保留已显示的内容)。
9. 不阻塞网关事件循环:飞书令牌在线程里预取(SDK 的异步调用会同步刷新令牌);`nvidia-smi` 卡死时等待有上限;所有写入共用一个退避时间,限流时放慢刷新。

## 接入层(hooks)

插件要求 Hermes `>=0.22`。原生观察钩子和执行中间件转发遥测。当前卡片投递由可逆 AST 注入接管，`hooks/table.py` 声明 23 处注入点，由同一引擎定位、编译、写入、校验和回滚。

其中 17 处为必需项，6 处为可选项，分别是 `CRON_DELIVER`、`OUTBOUND_SEND`、`OUTBOUND_EDIT`、`OUTBOUND_DELETE`、`SKILLS_INDEX` 和 `NESTED_RESET`。自动定位优先使用内置飞书适配器，显式指定 Hermes 根目录时只使用该目录或显式指定的飞书根目录。

`compat.register` 只安装日志过滤器并注册 OpenCode Go 错误分类钩子，无运行期核心函数重绑定。`SKILLS_INDEX` 在技能索引函数入口调整 `compact_categories`，`NESTED_RESET` 在过期时间兜底前补充缺失的 `reset_at`。
