# codex 插件

把钉钉请求交给远程或本地 Codex CLI 执行。命令立即返回“已提交”，任务在后台完成后
通过钉钉 Webhook 异步发送结果。插件不引入第三方 Python 依赖。

推荐用 SSH 连接已经配置好 Codex 的机器，在该机器的 docker compose 项目中执行
`codex exec`，这样会复用远程的 `CODEX_HOME`、模型配置和线程记录。

## 命令

```text
codex <请求>                       续聊当前线程并提交请求
codex new <请求>                   独立执行，不覆盖默认会话
codex @部署 <请求>                 按名称创建或续聊，不同会话可并行
codex @部署 --lock api <请求>      与其他声明同一资源锁的任务互斥
codex ps / codex ls / codex limit  查看任务看板、历史、并发及队列限制
codex logs T001                    查看最近 50 条进度摘要，不包含原始命令输出
codex cancel T001                  取消排队或运行中的任务，已产生的更改不会回滚
codex retry T001                   重新提交终态任务，产生新任务号
codex continue T001 <请求>         在已有任务线程上继续
codex run <请求>                   强制把保留字当作请求内容
codex result [任务ID]              查看指定任务详情或最近完成的结果
codex sessions                     查看已保存的会话名称
codex reset                        重置默认会话，不影响命名会话
codex help                         显示帮助
```

管理命令和已移除的旧命令不会作为请求执行。需要原样提交时，使用 `codex run status ...`。

## 工作方式

1. 命令进程把请求写入 `CODEX_JOB_DIR/queue.sqlite3`，生成 `T001` 等短 ID。
2. 命令进程启动一个脱离当前会话的 worker 后立即返回。
3. worker 通过 SQLite 事务领取可运行的任务，多进程共享并发限制。同一会话、线程或显式声明的同一资源锁按提交顺序执行，互不冲突的任务可以并行。远程模式通过 SSH 在远端 docker compose 项目里运行
   `docker compose run --rm ... codex exec` 或 `codex exec resume`。
4. 完成后先持久化结果，再通过 `DINGTALK_WEBHOOK_URL` 通知。
5. 插件注册 `codex-jobs` 监控项，周期性唤醒 worker；容器重启后排队任务会自动继续。

同一钉钉会话尽量复用同一个 Codex 线程。会话键优先读取
`CODEX_CONVERSATION_KEY`，否则依次尝试 `DWS_SESSION_ID`、`DWS_CONVERSATION_ID`、
`DWS_OPEN_CONVERSATION_ID` 等 DWS 环境变量，最后回退到 `default`。

升级前先停止提交、排空旧队列，备份数据目录，再一起更新 bridge 与 monitor。
首次访问自动导入旧 JSON 任务及默认会话，旧 ID 可继续查询。JSON 原件保留，不再更新；
不要让新旧版本同时运行。两个服务需共享同一个支持文件锁的本地数据卷及相同并发配置。
中断任务通过心跳和执行锁核对；SSH 模式仅清理匹配本次执行标签的容器。
未确认清理时保留槽位，确认后标记失败或已取消，不自动重复执行有副作用的请求。
`--lock` 仅协调显式使用同名锁的任务，不隔离共享工作区；操作同一服务或仓库时请统一锁名。
未提供稳定会话键时，所有请求共享默认会话，不能依靠会话名作为访问控制。

## 远程 SSH 模式

远程机器上的 Codex 由 docker compose 项目管理时，在 `.env` 中配置：

```text
CODEX_SSH_HOST=172.31.8.205
CODEX_SSH_USER=test
CODEX_SSH_PASSWORD='your-password'
CODEX_SSH_PORT=22
CODEX_SSH_STRICT_HOST_KEY=no
CODEX_REMOTE_PROJECT_DIR=/home/test/codex
CODEX_REMOTE_COMPOSE_SERVICE=codex
CODEX_REMOTE_WORKDIR=/workspace
```

插件实际执行的命令等价于：

```bash
ssh test@172.31.8.205 \
  "cd /home/test/codex && \
   docker compose run --rm --name codex-bridge-<执行标识> -T --no-deps \
   codex exec ... -"
```

- 密码通过 `sshpass -e` 的 `SSHPASS` 环境变量传入，不会出现在命令行或进程列表。
- 也支持 `CODEX_SSH_PASSWORD_FILE` 指向密码文件；密码和密码文件不能同时设置。
- 远程 compose 项目负责挂载 `CODEX_HOME` 和工作区。例如
  `/home/test/codex` 作为 `CODEX_HOME`，`/home/test/workspace_cangying` 作为
  `/workspace`，因此线程记录和代码都保存在远程机器。
- 远程容器必须能访问 Codex 配置里的模型地址；如果远端 `curl` 模型地址失败，
  `codex exec` 会停在 `turn.started`，任务最终按超时失败。
- 如果远端容器不允许非特权 user namespace，`workspace-write` 沙箱会报
  `bwrap: No permissions to create a new namespace`，所有 shell 命令都会失败。
  这种环境应设置 `CODEX_SANDBOX=danger-full-access`，与远端 `config.toml` 保持一致，
  或在宿主机/容器上允许非特权 user namespace。
- 本地超时会杀掉 SSH 进程，并尽力通过 SSH 执行 `docker rm -f` 清理远端容器。

## 本地模式

不设置 `CODEX_SSH_HOST` 时，插件直接调用本机或 bridge 容器内的 `codex`：

```text
CODEX_BIN=codex
CODEX_WORKDIR=/app/data/codex-bridge/workspace
```

这种方式要求 bridge 环境里能执行 Codex，并且模型配置可用。

## 配置

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `CODEX_SSH_HOST` | 空 | 设置后启用 SSH 远程模式 |
| `CODEX_SSH_USER` | 空 | SSH 用户 |
| `CODEX_SSH_PASSWORD` | 空 | SSH 密码；建议在 `.env` 中用单引号包裹特殊字符 |
| `CODEX_SSH_PASSWORD_FILE` | 空 | SSH 密码文件，与密码二选一 |
| `CODEX_SSH_PORT` | `22` | SSH 端口 |
| `CODEX_SSH_STRICT_HOST_KEY` | `accept-new` | `yes`、`no` 或 `accept-new` |
| `CODEX_SSH_KNOWN_HOSTS` | `DATA_DIR/known_hosts` | known_hosts 路径 |
| `CODEX_SSH_CONNECT_TIMEOUT` | `10` | SSH 连接超时 |
| `CODEX_REMOTE_PROJECT_DIR` | 空 | 远程 docker compose 项目目录，SSH 模式必填 |
| `CODEX_REMOTE_COMPOSE_SERVICE` | `codex` | 远程 compose 服务名 |
| `CODEX_REMOTE_WORKDIR` | `/workspace` | 远程容器内 Codex 工作目录 |
| `CODEX_BIN` | `codex` | 本地模式 Codex 可执行文件 |
| `CODEX_WORKDIR` | `DATA_DIR/codex-bridge/workspace` | 本地模式工作目录 |
| `CODEX_SANDBOX` | `workspace-write` | `read-only`、`workspace-write`、`danger-full-access`；远程容器不支持 bwrap 时用 `danger-full-access` |
| `CODEX_APPROVAL_POLICY` | `never` | 异步任务不能人工审批，通常保持 `never` |
| `CODEX_MODEL` | 空 | 覆盖模型 |
| `CODEX_PROFILE` | 空 | 新建线程时使用 Codex profile |
| `CODEX_EXTRA_ARGS` | 空 | 追加给 `codex exec` 的参数，按 shell 规则拆分 |
| `CODEX_SKIP_GIT_CHECK` | `true` | 非 Git 目录也允许运行 |
| `CODEX_TIMEOUT_SECONDS` | `1800` | 单次执行超时；`0` 表示不限制 |
| `CODEX_MAX_OUTPUT_CHARS` | `12000` | Webhook 和查询结果保留的最大字符数 |
| `CODEX_MAX_PROMPT_CHARS` | `200000` | 单条请求最大字符数 |
| `CODEX_NOTIFY` | `true` | 是否异步发送 Webhook |
| `CODEX_NOTIFY_MSGTYPE` | `text` | `text` 使用聊天文本气泡；`markdown` 使用机器人卡片 |
| `CODEX_STATE_FILE` | `DATA_DIR/codex-bridge/state.json` | 旧会话映射，仅首次导入 |
| `CODEX_JOB_DIR` | `DATA_DIR/codex-bridge/jobs` | 任务队列 |
| `CODEX_LOG_DIR` | `DATA_DIR/codex-bridge/logs` | worker 日志和本地临时输出 |
| `CODEX_LAST_RESULT_FILE` | `DATA_DIR/codex-bridge/last-result.md` | 最近一次结果 |
| `CODEX_RECLAIM_SECONDS` | `120` | worker 异常退出后重新接管任务的等待时间 |
| `CODEX_JOB_RETENTION_DAYS` | `30` | 已完成任务记录保留天数 |
| `CODEX_MAX_CONCURRENCY` | `4` | 全局并发任务数上限 |
| `CODEX_MAX_QUEUE_SIZE` | `50` | 全局待执行任务数上限 |
| `CODEX_PROGRESS_INTERVAL_SECONDS` | `300` | 进度通知间隔，0 关闭 |
| `CODEX_WORKER_INTERVAL_SECONDS` | `30` | `codex-jobs` 监控唤醒 worker 的间隔 |
| `CODEX_CONVERSATION_KEY` | 自动 | 固定当前钉钉会话的会话键 |
| `CODEX_WEBHOOK_URL` | `DINGTALK_WEBHOOK_URL` | 结果通知地址 |
| `CODEX_WEBHOOK_SECRET` | `DINGTALK_WEBHOOK_SECRET` | 加签密钥 |
| `CODEX_WEBHOOK_KEYWORD` | `DINGTALK_WEBHOOK_KEYWORD` | 关键词 |
| `CODEX_WEBHOOK_TIMEOUT_SECONDS` | `10` | Webhook 超时 |

结果通知复用框架已有的 `DINGTALK_WEBHOOK_*` 配置，不需要额外准备机器人。

## 结果通知

任务完成后默认发送钉钉 `text` 消息，包含任务 ID、状态、线程、耗时、请求摘要和结果，
避免机器人 Markdown 卡片过窄和表格被裁切。需要卡片样式时可设置
`CODEX_NOTIFY_MSGTYPE=markdown`。Webhook 未配置或发送失败时，任务结果仍然保存在
`DATA_DIR`，可用 `codex result <任务ID>` 查询；失败原因会显示在结果里。

## 安全提示

- 只把机器人开放给可信用户和群，`codex` 会执行模型生成的命令。
- SSH 密码写入 `.env` 后对容器内进程可见；限制 `.env` 和宿主机访问权限。
- 远程工作区不要包含 `.env`、`data/secrets/` 或 SSH 私钥；Codex 能读取工作区内容，
  结果也可能被发送到 Webhook 群。
- 默认使用 `workspace-write` 沙箱；只有确认环境隔离时才使用 `danger-full-access`。
- 异步任务无法人工确认审批，默认 `approval_policy=never`。
- 请求和结果会写入 `DATA_DIR`，同时可能包含敏感信息；请限制目录权限和日志访问。
- 结果通知走 Webhook，Webhook 指向的群能看到结果；不要把 Webhook 配置成公开地址。

## 测试

```bash
PYTHONPATH=../src python3 -m unittest discover -s codex/tests -v
```

测试使用假的 `codex` 脚本、假的 SSH 参数和本地 Webhook 服务，不会调用真实模型。
