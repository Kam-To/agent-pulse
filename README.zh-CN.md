# Agent Pulse

在终端里查看、创建、继续和停止本机 Codex、Antigravity CLI（agy）和 DeepSeek Harness（dsh）会话。观测功能无需调用模型。创建或续聊会使用相应客户端的模型和工具权限。

[English](README.md) · [安装](#安装) · [客户端支持](#客户端支持) · [使用](#使用)

## 安装

### 让 Agent 帮你安装

复制下面这段话给能使用终端的编程 Agent。

```text
请为当前用户安装 https://github.com/Kam-To/agent-pulse。
先检查是否已有 agpulse 命令，优先用 uv tool install 从 Git 安装。
没有 uv 时使用独立的 Python 虚拟环境。
用 agpulse --help 和 agpulse list --json 验证，只汇报命令路径、
可用客户端及会话数量。会话数据留在本机，不改客户端设置，
不启动后台服务，不向会话发送消息。
```

### 自己安装

已安装 Git 和 [uv](https://docs.astral.sh/uv/) 时，运行以下命令。

```bash
uv tool install "git+https://github.com/Kam-To/agent-pulse.git"
agpulse --help
```

如果找不到命令，将 `uv tool dir --bin` 输出的目录加入 `PATH`。Agent Pulse 使用本机已有客户端和登录状态，按需安装相应客户端即可。

macOS 或其他支持 Unix 套接字和 flock 的系统，Python 3.10+。Python 3.14 可直接读取 Zstandard 压缩的 dsh 日志，较早版本需要 PATH 中有 `zstd`。macOS 已实测。

在项目目录直接运行 `./agpulse`。需要在任意目录使用时，可将可执行文件软链接到 PATH（例如 `ln -s "$PWD/agpulse" ~/.local/bin/agpulse`），或者在虚拟环境中使用 `python3 -m pip install .`。

## 客户端支持

| 能力 | Codex | Antigravity CLI | DeepSeek Harness |
| --- | --- | --- | --- |
| 发现、读取、观测会话 | 支持 | 支持 | 支持 |
| 创建新会话 | `codex exec` | Print 模式 | Headless 模式 |
| 发送消息 | 窗口、app-server 或队列 | 按会话 ID | 按会话 ID |
| 继续上次工作 | `codex exec resume` | 按会话 ID | 按会话 ID |
| 停止 Pulse 启动的任务 | 支持 | 支持 | 支持 |
| 停止外部启动的任务 | 本地服务能控制该轮次时支持 | 不支持 | 不支持 |
| 识别等待审批或输入 | 实时状态标记 | 取决于本地索引 | 暂无 |

## 使用

```bash
agpulse list
agpulse list --agent codex --limit 10
agpulse list --workspace "$PWD" --json
agpulse list --include-children
agpulse read codex:01234567 -n 6
agpulse watch
agpulse watch --agent agy --initial --json
agpulse watch --session codex:01234567 --interval 2
agpulse watch --once --json
```

- `list` 按最近更新倒序。默认过滤已归档的 Codex 线程和可识别的子会话（含 Codex 附属线程），可用 `--include-children` 加回子会话。工作区按完整路径（含子目录）或目录名匹配，不读取其他应用的工作区别名。
- `read` 接受列表中的短标识、完整 ID 或唯一前缀。默认最后 10 条可见消息，包含助手进度和最终回答。无可用正文时 JSON 返回空数组及 `has_messages: false`。前缀冲突时给出错误。程序调用建议使用 JSON 中的完整 `key`。
- `watch` 每 3 秒取样，默认先建立基线，之后才输出变化。Ctrl+C 停止。`--initial` 先输出快照，`--once` 输出一次快照后退出。`--json` 输出每行一个 JSON 对象，无额外日志。警告输出到 stderr。重启不补发离线期间的历史事件。
- 三个命令都支持 `--agent codex|agy|dsh`、`--json`、`--include-children` 和 `--files-only`。时间在 JSON 中是 UTC ISO 8601，终端列表和监控显示本地时间。输出含本机路径、标题或预览，阅读正文时可能含敏感信息，请勿直接转发。默认不导出工具调用、系统指令或模型思考字段。

## 按轮次读取与增量续读

```bash
agpulse read codex:01234567 --turn "$TURN_ID" --json
agpulse read codex:01234567 --since "$NEXT_CURSOR" -n 20 --json
agpulse read codex:01234567 --since start -n 20 --json
```

- **精确读取**　用 Codex 或 dsh 回执中的完整 `turn_id` 指定轮次。`--turn` 只返回该轮最后 N 条可见消息，默认 10 条。没有可见消息时返回错误，不会用最新一轮代替。Codex 的进度消息可能标有 `phase: commentary`。agy 消息使用显式输入的本地 `step_index` 作为轮次标识，不能用会话时间戳代替。无法确定轮次的消息会返回空的 `turn_id`。
- **区分状态**　使用 `--turn` 时，`turn_id`、`turn_state` 对应指定轮次。`latest_turn_id`、`state` 和 `delivery` 对应当前会话。历史状态缺少依据时返回 `unknown`。轮次已完成不代表测试通过。
- **增量读取**　保存 JSON 中的 `next_cursor`，下次传入 `--since`，从上一页最后一条消息之后按先后顺序读取。普通读取从最近 N 条开始，`--since start` 从头回放。`--turn` 返回的游标可用于跟进该轮之后的全部会话消息。两个参数不能同时使用。
- **分页**　当 `has_more` 为真时继续读取下一页。处理成功后再保存新游标。没有新消息时返回 `messages: []`，游标保持不变。重复使用旧游标会重读同一批消息。无需后台服务，工具不保存读位点。
- **恢复**　游标绑定会话和可见消息。原记录消失或改变时会报错，需核对后重新选取起点。Codex 从 JSONL 定位或按 SQLite 历史位置查询。agy 和 dsh 可能扫描前面的记录以确定轮次边界。

## 创建、继续和停止

```bash
agpulse create codex -w "$HOME/projects/demo" "只读检查测试失败原因" --json
agpulse create agy "阅读当前目录的 README"
agpulse create dsh "总结这个项目" --dry-run

agpulse resume codex:01234567
agpulse resume agy:89abcdef "接着核对最后一项"
agpulse stop dsh:session-12345678 --dry-run
agpulse stop dsh:session-12345678
```

- `create` 在现有目录执行首轮，省略工作区时使用当前目录。支持位置参数或 `--agent`。调用原生 CLI 的非交互模式，返回新会话 ID 和首轮结果。Codex 使用 `exec --skip-git-repo-check` 支持普通目录，请选择可信目录。命令运行时可在另一个终端用 `list` 查看新 ID。
- `resume` 会真实发起新一轮。省略消息时会请 Agent 在原授权范围内继续未完成的工作，已完成或需要确认时只报告状态。Codex 使用 `exec resume`，agy 和 dsh 使用与 `send` 相同的精确 ID 续聊方式。Codex 原队列中未消费的消息可能随后执行，先核实再继续。
- `create` 和 `resume` 支持 `--json`、`--dry-run`、`--timeout 秒`（默认 120）及用 `-` 从标准输入读取。只通过实际客户端回执核对会话，不保证已有 GUI 窗口实时刷新。
- `stop` 只中断当前任务，保留历史。对 Pulse 正在管理的前台客户端，请求其父进程先发送中断信号，超时后结束该子进程。对 Codex 队列投递和外部会话，尝试用本地 app-server 按线程及轮次 ID 中断。`stopped` 表示受管客户端已退出或原轮次已确认中断，`interrupt_requested` 表示服务已接受、尚未确认。操作不会撤销已经发生的更改，也无法保证独立后台工具已退出。
- 不根据进程名或工作区猜测目标。外部自行启动的 agy、dsh 会话缺乏可精确控制的句柄时返回 `unsupported`。没有可停止的任务时返回 `not_running`。以上两种情形退出码为 1。用 `--dry-run` 可预览目标，不保证实际中断成功。

## 后台共享观测

```bash
agpulse daemon start --interval 3
agpulse daemon status --json
agpulse list --daemon
agpulse watch --daemon --initial --json
agpulse daemon stop
```

单独运行 `agpulse daemon` 相当于 `start`，`daemon run` 留在前台。多个订阅者共享一次扫描。使用 `--daemon` 后由服务控制取样间隔，支持按客户端、工作区和会话筛选。此模式只提供默认主会话快照，不支持 `--files-only` 或 `--include-children`。不带 `--daemon` 时仍可独立运行。停止观测服务不会停止任何 Agent。

服务不监听网络端口，通过当前用户私有目录 `~/.agpulse`（可设 `AGPULSE_HOME`，权限 700）中的 Unix socket 通信。运行任务与停止命令需共用该目录。只在内存保留最新会话快照，不保存对话正文。目录内可能保留用于防止重复启动的空锁文件。服务不配置开机自启。

## 向原会话发消息

先用 `agpulse list` 找到目标。下面的 ID 仅为示例，请换成实际会话 ID。支持完整 ID 或唯一前缀（去掉固定的 `session-`、`cmhub-` 后至少 6 位），建议使用客户端名和完整 ID。

```bash
agpulse send codex:01234567 "继续复测" --dry-run
agpulse send codex:01234567 "继续复测" --json
agpulse send agy:89abcdef "汇总刚才的结论"
printf '%s' '继续上一轮测试' | agpulse send dsh:session-12345678 - --timeout 180
```

- 只向已发现、工作区存在且处于空闲或终止状态的主会话发送。拒绝执行中、待审批、待输入、状态未知的目标。不会退回最近会话或自动创建新会话。状态来自发送前快照，避免并发向同一 ID 发送。
- `--dry-run` 仅核对本地目标和状态。实际发送会在原工作区使用该客户端自身的配置、工具权限与模型，可能产生费用或执行操作。请只发送可信指令。Codex 和 agy 的 CLI 参数可能包含消息文本。
- Codex 会核对原线程新轮次内的用户文本和最终答复。agy 通过 `--conversation` 恢复，核对 JSON 中的 conversation_id。dsh 通过 `headless --session-id` 恢复，核对 sessionId、turn_end 和 final。agy 与 dsh 的非交互进程不保证同步刷新已有客户端窗口。
- 默认等待 120 秒，可用 `--timeout` 指定 1 到 86400 秒。`--json` 输出回执，包含目标 key、状态以及可用的 reply、queue_id 或 turn_id。仅 `completed` 和 `dry_run` 返回退出码 0。completed 仅代表本轮已回复。
- `queued` 表示确认入队但尚未核实完成。`unknown` 表示超时或无法验证回执。等待结束后客户端仍可能继续工作。请先用 `agpulse read` 或 `agpulse watch --session` 核实，避免重复发送。程序不自动重试。客户端失败或中断时可能返回 `failed` 或 `interrupted`。

### 选择投递路径与查询回执

```bash
agpulse send codex:01234567 "继续复测" --dry-run --json
agpulse send codex:01234567 "继续复测" --message-id check-42 --json
agpulse receipt check-42 --json
```

会话 `state` 描述执行状态。`list`、`read` 和 `watch` 的 JSON 中，`delivery.availability` 单独表示可投递性。可能值为 `blocked`（禁止发送）、`live`（发现直接路径）、`unconfirmed`（仅可尝试入队）、`resumable`（agy/dsh 可尝试 CLI 续聊）。

`originator` 记录创建来源。macOS 也会通过持有线程写锁文件的内置进程识别 `host: desktop`。只有桌面 IPC 明确确认归属时才有 `window_owner`。IPC 依赖客户端版本，列表和共享快照最多探测最近 40 个 Codex 会话的窗口。旧线程可用独立的 `read` 按需检查。`--files-only` 跳过实时探测。

Codex 默认依次考虑原窗口、已加载且空闲的 app-server 线程和 `codex queue --resume`。可用 `--route gui`、`--route app-server` 或 `--route queue` 限定路径。直投前重新确认目标，路径已变化可能返回 `refused`。已经发起投递后遇到超时不会改走其他路径重发。`started` 表示新轮次已启动，仍需核对结果。

自动化调用应为每次逻辑发送指定唯一且不敏感的 `--message-id`（1–128 位英文字母、数字及 `._:-`，字母或数字开头）。省略时每次生成新 UUID。相同 ID、目标和原文返回已有回执及 `duplicate: true`，换内容或目标会报错。跨进程须共用同一个 `AGPULSE_HOME`。去重仅适用于 `send`，不含 `create` 和 `resume`。

私有目录 `~/.agpulse` 下的 `deliveries.sqlite3` 持久保存 ID、输入摘要哈希与投递元数据，不保存原文和回复。查询未完成的 Codex 回执会按需核对新增日志。直投按轮次或客户端消息 ID 识别，队列依赖发送后唯一匹配的用户输入，若多人同时发送相同文本仍可能混淆。必要时用 `read` 核实。无需启动后台服务。

## 事件语义

`watch --json` 每行包含 `event`、观测时间 `timestamp` 及会话元数据（`key`、`agent`、`id`、`title`、`cwd`、`updated_at`、`state`、`turn_id`、`child`、`delivery`）。没有消息正文数组。标题可能由首条消息或预览生成。

| 事件 | 含义 |
| --- | --- |
| session.snapshot / session.created / session.removed | 初始记录、新出现在筛选范围内、离开筛选范围 |
| session.updated / session.idle | 文件或元数据更新、进入空闲 |
| turn.started / turn.resumed | 观测到执行中、等待后恢复 |
| turn.completed / turn.interrupted / turn.failed | 最新一轮已结束、中断、失败 |
| approval.requested / input.requested | 客户端明确报告正在等审批或输入 |

轮询是快照差分。每个会话每次最多输出一个变化；两次检测之间连续发生多次变化时只报告最后观测到的结果。若轮次 ID 改变，即使前后都是已完成，仍会输出本轮完成。日志更新可能由工具执行或客户端维护引起。`completed` 只表示本轮结束，`idle` 表示客户端空闲，`unknown` 表示证据不足。不会根据对话猜测工作是否已交付、是否等同事回复。

## 数据来源与边界

| 客户端 | 读取方式 |
| --- | --- |
| Codex | `CODEX_HOME` 或 `~/.codex` 下的 state 和 thread_history 只读 SQLite 索引、sessions 中的 JSONL。优先取未压缩日志，历史正文可回退到数据库。默认通过已有 Unix socket 查询已加载线程的状态（不请求对话），用 `--files-only` 禁用。仅依靠文件无法可靠识别审批。 |
| agy | `ANTIGRAVITY_HOME` 或 `~/.gemini/antigravity-cli` 的 conversation_summaries.db 及 brain 下的 transcript.jsonl。只有索引的会话保留元数据。空闲状态来自索引，轮次标记使用最后输入时间或步骤。 |
| dsh | `DSH_HOME` 或 `~/.dsh` 下 sessions/项目/会话 中最新版本的 session[.vN].jsonl[.zstd]。按文件签名缓存状态，变化时重新解析相应文件。实测 v4。若头部记录了运行中的轮次但没有结束事件，且既有 session.lock 可取得共享锁，则视为写入进程已退出、该轮中断。 |

观测命令只读本机数据，缓存留在当前进程。Codex 与 dsh 未结束且超过 30 分钟无更新的文件状态降级为未知。各客户端的内部存储格式可能随版本变化。默认只查上述目录。未启用任何自动化。

## 测试

```bash
python3 -B -m unittest discover -s tests -v
```

测试使用临时目录和合成记录，不会操作实际会话。
