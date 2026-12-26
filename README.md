# Agent Pulse

本机 Agent 会话观测与续聊 CLI，支持 Codex、Antigravity CLI（agy）和 DeepSeek Harness（dsh）。list、read、watch 只读。只有显式执行 send 才会调用本机客户端向已有会话投递消息。

## 使用

Python 3.10+。Python 3.14 可直接读取 Zstandard 压缩的 dsh 日志，较早版本需要 PATH 中有 `zstd`。macOS 已实测。

在项目目录直接运行 `./agpulse`。需要在任意目录使用时，可将可执行文件软链接到 PATH（例如 `ln -s "$PWD/agpulse" ~/.local/bin/agpulse`），或者在虚拟环境中使用 `python3 -m pip install .`。

```bash
agpulse list
agpulse list --agent codex --limit 10
agpulse list --workspace "$HOME/projects/demo" --json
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
- Codex 通过 `codex queue --resume` 入队，再核对原线程新轮次内的用户文本和最终答复。agy 通过 `--conversation` 恢复，核对 JSON 中的 conversation_id。dsh 通过 `headless --session-id` 恢复，核对 sessionId、turn_end 和 final。agy 与 dsh 的非交互进程不保证同步刷新已有客户端窗口。
- 默认等待 120 秒，可用 `--timeout` 指定 1 到 86400 秒。`--json` 输出回执，包含目标 key、状态以及可用的 reply、queue_id 或 turn_id。仅 `completed` 和 `dry_run` 返回退出码 0。completed 仅代表本轮已回复。
- `queued` 表示确认入队但尚未核实完成。`unknown` 表示超时或无法验证回执。等待结束后客户端仍可能继续工作。请先用 `agpulse read` 或 `agpulse watch --session` 核实，避免重复发送。程序不自动重试。客户端失败或中断时可能返回 `failed` 或 `interrupted`。

## 事件语义

`watch --json` 每行包含 `event`、观测时间 `timestamp` 及会话元数据（`key`、`agent`、`id`、`title`、`cwd`、`updated_at`、`state`、`turn_id`、`child`）。没有消息正文数组。标题可能由首条消息或预览生成。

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
| dsh | `DSH_HOME` 或 `~/.dsh` 下 sessions/项目/会话 中最新版本的 session[.vN].jsonl[.zstd]。按文件签名缓存状态，变化时重新解析相应文件。实测 v4。 |

观测命令只读本机数据，缓存留在当前进程。Codex 与 dsh 未结束且超过 30 分钟无更新的文件状态降级为未知。各客户端的内部存储格式可能随版本变化。默认只查上述目录。未启用任何自动化。

## 测试

```bash
python3 -B -m unittest discover -s tests -v
```

测试使用临时目录和合成记录，不会操作实际会话。
