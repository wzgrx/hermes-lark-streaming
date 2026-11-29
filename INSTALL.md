# 安装与更新

需要 Hermes ≥ 0.22.5(包含 run_turn_progress.py 的模块化网关)、Python ≥ 3.11。Hermes 的包管理器为每代依赖建独立环境,请通过托管插件安装,不要只装进 `venv`。

## 安装

在交互式终端中执行并确认依赖:

```bash
hermes plugins install wzgrx/hermes-lark-streaming --enable --force
hermes plugins doctor hermes-lark-streaming --ci
hermes pm install
```

用托管启动器检查并安装钩子(网关空闲或停止时):

```bash
HERMES_LAUNCHER="$HOME/.local/bin/hermes"
"$HERMES_LAUNCHER" --run-module hermes_lark_streaming verify
"$HERMES_LAUNCHER" --run-module hermes_lark_streaming install
"$HERMES_LAUNCHER" --run-module hermes_lark_streaming status
hermes gateway restart
```

飞书凭据沿用 Hermes 现有配置或受保护的 `.env`,不要重复写入。配置见 [docs/CONFIG.md](docs/CONFIG.md)。

## 更新

```bash
hermes plugins update hermes-lark-streaming
hermes pm install
```

插件更新后在网关空闲时运行 `install`:引擎会重写内容变化的标记块,并拒绝在锚点缺失或不唯一时写入任何文件。`verify` 会提示已注入的钩子是否落后于当前插件版本。

## 随 Hermes 更新

Hermes 保持纯上游,不带本地提交;本插件的行为全部在插件内:钩子由引擎注入,日志脱敏、OpenCode Go 403 轮换、`skills.index_mode: names_only` 通过插件入口注册。更新 Hermes 的完整流程:

```bash
hermes gateway stop
"$HERMES_LAUNCHER" --run-module hermes_lark_streaming uninstall   # 还原当前版本注入过的文件
hermes update --no-gateway-restart
hermes pm install
"$HERMES_LAUNCHER" --run-module hermes_lark_streaming verify      # 锚点变化时在这里失败,不会写入任何文件
"$HERMES_LAUNCHER" --run-module hermes_lark_streaming install
hermes gateway start
```

`verify` 失败说明上游改动了注入锚点,修 `hermes_lark_streaming/hooks/table.py` 后再 `install`。验收可运行 `python scripts/live_acceptance.py <chat_id>`,它用真实飞书接口走一轮模拟对话,不需要人工发消息。

## 回滚

```bash
"$HERMES_LAUNCHER" --run-module hermes_lark_streaming uninstall
hermes plugins disable hermes-lark-streaming
hermes gateway restart
```

`uninstall` 只移除带标记的注入块;`restore` 在标记损坏时才用 `.hermes_lark.bak` 备份还原。从 0.21.x 升级见 [docs/MIGRATION.md](docs/MIGRATION.md)。


### Hermes background mixin layout

Recent Hermes main extracts background delivery to `gateway/run_background.py`.
The declarative BG_DELIVER entry declares that destination; the engine resolves
the layout against the selected target root. Older hosts keep run_turn.py.
Verify still requires the anchor, and uninstall strips old markers from the
remaining turn module as well as the extracted file. Do not skip the background
hook to make a failed compatibility check pass.


### Verified host matrix (1.15.2)

CI tests main and the exact reviewed pre/post-upgrade hosts 717447e4217 and
90d6b98fd86. The September 0.21.x tags lacked run_turn_progress.py and were
incorrectly retained in the old matrix; they are not supported by this fork's
current hook table. This corrects the support claim, not a skipped regression.

### 官方独立飞书平台（1.15.4）

新版 Hermes 把原 `plugins/platforms/feishu/adapter.py` 移到官方托管插件
`feishu`。更新核心前保留凭据，更新后先按 Hermes 的官方迁移/安装流程确认
`hermes plugins doctor feishu --ci` 通过，再验证和安装 Card。

默认托管 CLI 会定位当前 Hermes home 的 `plugins/feishu/adapter.py`。对显式
候选源码，必须同时传入相应候选平台插件根目录：

```bash
hermes --run-module hermes_lark_streaming verify --root /PATH/TO/HERMES --feishu-root /PATH/TO/FEISHU
hermes --run-module hermes_lark_streaming install --root /PATH/TO/HERMES --feishu-root /PATH/TO/FEISHU
```

21 个钩子仍完整：18 个核心/定时钩子加 3 个实际飞书收发钩子。不要仅凭核心
18 个钩子通过就声明完整迁移。卸载也走相同根目录，恢复独立插件原文；不要在核心中
重建已移除的飞书目录。旧版仍内置适配器时保留原布局支持。
开发测试使用 `HERMES_MODULAR_SOURCE` 和 `HERMES_FEISHU_SOURCE` 指向审核过的
真实候选源码，测试只操作临时副本。
