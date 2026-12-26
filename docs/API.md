# 同席 API 接入

其他应用可以调用本机 REST、SSE 或 MCP。玩家可在面板开启[实时陪玩](实时陪玩.md)，授权的本机应用能读取主动短评。另行启用的 `/v1/ask` 使用单独配置的模型服务，可能计费。

## 先读本机记录

双击 [魔裁陪玩.cmd](../魔裁陪玩.cmd)。正式服务只监听 `127.0.0.1:31040`。已注册的 stdio 客户端无需 API 令牌。

下面的 PowerShell 示例在进程内读取令牌，只打印案号、游标和新记录。如果服务启动时用了 `MANOSABA_API_TOKEN`，客户端也要设置同一个环境变量。

```powershell
$base = 'http://127.0.0.1:31040'
$dataDir = $env:MANOSABA_HOME
if (-not $dataDir) { $dataDir = [Environment]::GetEnvironmentVariable('MANOSABA_HOME','User') }
if (-not $dataDir) { $dataDir = Join-Path $env:LOCALAPPDATA 'ManosabaMCP' }
$token = if ($env:MANOSABA_API_TOKEN) { $env:MANOSABA_API_TOKEN } else {
    [IO.File]::ReadAllText((Join-Path $dataDir 'api.key')).Trim()
}
$headers = @{ Authorization = "Bearer $token" }
$page = Invoke-RestMethod -Uri "$base/v1/sync" -Headers $headers
$page | Select-Object case_id, cursor, has_more
$next = Invoke-RestMethod -Uri "$base/v1/sync?after=$($page.cursor)&wait=5" -Headers $headers
$next.events | Select-Object seq, speaker, text
```

- [openapi.json](./openapi.json) 可导入 API 客户端。服务运行时可取 `GET /openapi.json` 与 `GET /health`，均不含案件内容。`/ui/*` 仅供玩家面板使用。
- `/v1/*` 和 `/mcp` 使用请求头 `Authorization: Bearer <本机令牌>`。不要把令牌放进 URL、聊天、日志或代码库。服务拒绝跨站浏览器请求。请求体上限为 128 KiB，使用 UTF-8 JSON。
- Streamable HTTP 端点为 `http://127.0.0.1:31040/mcp`，工具和 stdio 相同。令牌可以读本案、在同步时请求画面、写入已见记录、写搭档笔记、代搭档交卷，并在你启用模型后请求回答。令牌不能换案、控制采集、代玩家交卷或揭晓。只把它交给可信本机进程。

## 接口速查

| 请求 | 用途 |
| --- | --- |
| `GET /v1/status` | 获取 `case_id`、记录数、`capture.state` 与当前启用的模型服务。 |
| `GET /v1/sync` | 省略 `after` 取近况。`after=0` 从头读取，也可传 `after=1:12`。`limit` 为 1 到 100，默认 12。`wait` 为 0 到 30 秒。 |
| `GET /v1/find` | 查询 `q`、`speaker`、`kind`、`at`、`before`、`limit`、`case_id`。关键词用空格分开，最多取十个且全部匹配。`at` 查看编号附近的记录和修订。 |
| `GET /v1/stream` | SSE 订阅新增记录。省略游标时从连接时起接收。 |
| `GET /v1/comments` | 获取本案最近的主动短评和协助补充，按时间从早到晚返回。可选 `case_id`、`limit`，默认 20 条，范围 1 到 100。 |
| `GET /v1/screen?area=dialogue` | 取游戏窗口 JPEG。`dialogue`、`scene`、`detail` 最宽分别为 1120、1024、1920 像素。同步时有效。 |
| `POST /v1/observations` | 接收已见内容。必须传布尔值 `visible: true`。 |
| `POST /v1/notes` | 写入搭档笔记。`refs` 最多 12 个案内编号。 |
| `POST /v1/context` | 本机筛选原文，返回 `text`、`ids`、`cursor`、`kept`、`total` 和 `mode`。 |
| `POST /v1/ask` | 可选。向已启用的模型提问，返回回答、引用编号和上游报告的 token 用量。 |
| `POST /v1/guess` | 搭档一次性交卷。传 `case_id`、`suspect`、`method`、`motive`、整数 `confidence`（0 到 100）。成功返回回执，不能撤销。 |
| `GET /v1/seals` | 先返回双方是否交卷、是否揭晓。揭晓后附双方答案和玩家确认的真相。 |

### 接收实时陪玩的短评

沿用上方的 `$base`、`$headers` 和 `$page`。这次读取不会调用模型。

```powershell
$comments = Invoke-RestMethod -Uri "$base/v1/comments?case_id=$($page.case_id)&limit=20" -Headers $headers
$comments | Select-Object id, case_id, provider, mode, deep, text, refs, at, elapsed_ms
```

按 `id` 去重，`refs` 是案内原文编号，可用 `/v1/find?at=编号` 取回。`at` 是 Unix 毫秒时间戳。`provider` 保留 `astra`、`neon`、`helium` 和 `demo`，还可返回 `codex:模型`、`agy:模型系列` 和 `api:服务ID:模型`。接收时将它当作完整标识，避免按固定枚举过滤。API 模型名本身可含斜杠或冒号。`deep` 标记是否由深度搭档主答。`mode` 为 `clue`、`moment`、`remark` 或 `review`。背景复核使用 `review`。玩家追问及对应回复属于私聊，不会出现在此接口中。短评是模型看法，请核对原文。

自 0.3.3 起，`confidence` 记录 OCR 正文的置信度。姓名难辨时，`speaker` 可以为空。旧版记录的分数可能包含姓名评分，升级不会重算历史数据。

`elapsed_ms` 是耗时毫秒数，可为空。0.3 起主聊自动短评从本机采到这句稳定对白的第一帧计至短评通过校验，含等待识别和生成的时间。手写补录、外部补录或取不到帧时间时，从写入原文开始计时。它不含系统绘制、面板刷新或 API 拉取所花的时间。协助从启动独立复核计时。旧版记录保留原生成流程耗时。超过 5 秒且已经翻页的短评可能只显示在聊天中，接口仍会返回。

聊天和案件记录分开保存。`/v1/stream` 与 `/v1/sync` 只返回案件记录。`/v1/comments` 不包含玩家留言和豆子的私聊回复。只有玩家面板可以启动、暂停、改搭档、查询订阅余额或向陪玩发送消息。外部程序写入的 `/v1/observations` 默认不进入陪玩的上下文。玩家明确打开「允许 API 补录的对白触发陪玩」后才会纳入，可能消耗订阅额度或产生 API 费用。换案后使用旧案号查询会返回 409。

### 事件与游标

`seq` 是案内递增编号，`case_id:seq` 组成游标。处理完一页再保存 `cursor`。`has_more=true` 时立即续取。`highlights` 只供首次恢复上下文使用。用 `replaces` 和 `superseded_by` 处理修订。普通检索和模型提问使用有效版本。

写接口建议总是传当前 `case_id`，避免玩家恰好换案时写错位置。同案、同来源重试同一条记录时复用 `event_key`，内容一致会返回原记录。相同键对应不同内容会返回 409。自然重复的对白要用新键。`visible=true` 是接入方的声明，接入方必须自行确保只读取已经显示的内容。若桥接程序也会写入同一批对白，请暂停面板 OCR。

以下为原创示例。替换成当前案号和真实内容再提交。写操作会保存在当前案件。

```json
{"case_id":1,"visible":true,"event_key":"session-7:visible-36","speaker":"值班员","kind":"testimony","text":"雨停以后我才离开门厅。"}
```

已见内容支持 `line`、`testimony`、`evidence`、`scene`、`choice`。正文最长 1200 字符。笔记支持 `clue`、`question`、`hypothesis`、`conflict`、`alibi`、`relation`。用 `kind=notes` 与 `kind=observations` 可分别查笔记和已见内容。

```json
{"case_id":1,"kind":"conflict","refs":[3,7],"text":"两处记录里的离开时间互相矛盾，还需核对雨停时间。"}
```

疑点需引用两条不同的依据。传 `replaces` 可修订自己的有效笔记。

### 实时订阅

[示例程序](../examples/subscribe.py) 会把新记录显示在本机终端，按 Ctrl+C 退出。默认只收新增，加 `--after 0` 从头接收。

```powershell
.\.venv\Scripts\python.exe examples\subscribe.py
```

事件名 `record`，`id` 是游标，`data` 是一条 JSON 记录。断线重连传 `Last-Event-ID`，它优先于 `after`。按案号及编号去重。收到 `reset` 或用旧游标重连遇到 409 时，清空上案上下文，重新获取当前案件。单方封存不会产生公开事件，可查询 `/v1/seals`。

### 获取提问上下文

案件有记录后，沿用前面的 PowerShell 变量。这个例子不调用模型。

```powershell
$json = @{case_id=$page.case_id; question='谁提到过离开门厅的时间？'; full=$false} | ConvertTo-Json
$body = [Text.Encoding]::UTF8.GetBytes($json)
$ctx = Invoke-RestMethod -Method Post -Uri "$base/v1/context" -Headers $headers -ContentType 'application/json; charset=utf-8' -Body $body
$ctx | Select-Object mode, kept, total, text
```

问题最长 400 字符。`selected` 表示筛选了原文，`wide` 表示全局问题，`unclear` 表示关联信号不足，后两种会扩大到本案有效记录。短案件或明确指定 `full=true` 返回 `full`。正文超过 24,000 字符时会要求缩小范围，不会静默截断。提问时可点名人物、物证或 `#编号`。

## 实时陪玩的 API 搭档

在「实时陪玩」里选择 **API**，接着选服务和模型。主聊、智能分工的深度搭档、背景复核的协助搭档都能使用。每次开始或应用 API 设置都要单独勾选确认。只使用订阅时无需配置任何密钥。实时陪玩不会自动打开下文的 `/v1/ask`。

### 登记服务

1. 程序默认读取 `%USERPROFILE%\.config\ai\api-registry.json`。已有清单时只在 `apis` 下增加条目，保留其他配置。新建清单可参考[两种协议的配置示例](../examples/api-registry.example.json)。示例地址和型号是占位符，使用前请换成实际服务的值。也可让 `MANOSABA_REGISTRY` 指向自己的清单文件。
2. `keyEnv` 填环境变量的**名称**。在 Windows「编辑账户的环境变量」中设置对应变量，然后重启启动窗口。不要把密钥写进清单、项目文件或面板。若主密钥缺失或收到 HTTP 401，且同一条目有 `backupKeyEnv`，最多再用它试一次。其他错误不自动重试。
3. 在「实时陪玩」点「刷新模型」。这会重新读取本机清单及订阅目录，不向 API 提交请求。仅列出支持的文本服务，清单里的 `model` 和 `chatModels` 会去重。
4. 要从某个服务获取更多型号，选中它再点「查询模型」。这一步仅向该服务发送经认证的模型目录 GET 请求，不附案件或聊天。返回的型号可能有额外权限要求。目录不可用时，沿用之前的选项。长列表可搜索。
5. 选择模型，核对每小时总次数，勾选费用确认，再点「开始陪玩」或「应用设置」。面板就绪表示本机配置和密钥变量就绪。模型权限及实际可用性以服务响应为准。更改地址后，重新刷新并应用设置才会切换已启动的会话。

### 清单字段

| 字段 | 用途 |
|---|---|
| 服务 ID 和 `label` | `apis` 下的键是服务 ID，建议用英文、数字和短横线。`label` 可用来显示友好的服务名。 |
| `baseUrl`、`path` | 拼出生成接口地址。外部地址要求 HTTPS，本机回环支持 HTTP。请勿填含账户密码、密钥或查询参数的 URL。 |
| `protocol` | `openai-chat-completions` 使用消息数组。`google-generate-content` 使用原生内容格式，路径里的 `{model}` 替换为所选型号。 |
| `model`、`chatModels` | 默认模型和可选的文本模型 ID 数组。目录接口不可用时，可以在这里维护列表。 |
| `modelsPath` | 相对于 `baseUrl` 的模型目录。OpenAI 兼容服务默认为 `/models`，Google 原生服务需要显式配置。空字符串关闭在线查询。 |
| `keyEnv`、`backupKeyEnv`、`apiKeyHeader` | 主、备用密钥的环境变量名，后者可省略。默认用 Bearer 认证。设置自定义头时，把密钥原值放入该头。 |

主聊和搭档共享每小时 API 次数上限，默认 12 次，可调为 1–240 次。订阅额度和 API 次数分开统计。计次面向一次生成尝试，包含沉默、出错或中断的请求。服务返回 token 时，缓存包含在总量内。**次数上限不等于费用上限**，实际费用以所选服务账单为准。手动 `/v1/ask` 另行启用，不计入陪玩次数。

## 单独启用手动提问

`/v1/ask` 默认关闭。实时陪玩无需这个接口，订阅不可用时也不会转到这里。若要单独启用它，先了解该服务的费用，再关闭原服务，从项目目录运行下面的命令。把占位文字换成你已登记并允许使用的服务 ID。

```powershell
.\.venv\Scripts\python.exe -m manosaba_mcp serve --watch --open --service "服务ID"
```

- 程序读取 `%USERPROFILE%\.config\ai\api-registry.json` 下的 `apis[服务ID]`，可用 `MANOSABA_REGISTRY` 修改清单位置，也可用 `MANOSABA_SERVICE` 选择服务。支持 `openai-chat-completions` 和 `google-generate-content`。使用条目中的 `baseUrl`、`path`、`model`、`keyEnv` 及可选的 `apiKeyHeader`。远端地址需要 HTTPS。
- 由运行进程从环境中读取密钥。主密钥不存在或返回 401 时，才尝试同条目的 `backupKeyEnv` 一次。缺少密钥会报告变量名。不要把真实密钥写进项目。
- 对这个手动接口，只有主动点击「向模型提问」或调用 `POST /v1/ask` 时，才发送问题、规则和所选原文。请求体与 `/v1/context` 相同。不会附上截图或未公开的答卷。答复必须引用本次上下文内的记录号。编号检查不能证明结论正确，请回查原文。练习模式禁用外部提问。
- 排查时先看 `detail`。401 检查本机令牌，403 检查权限或模型开关，409 检查案号、同步状态和重复提交，422 检查字段、上下文长度或引用，429 表示已有问题在处理，502 与 503 请检查上游或本机配置。

重新生成接口规范可运行 `.\.venv\Scripts\python.exe scripts\export_openapi.py`。脚本使用临时案件，不访问真实手记。
