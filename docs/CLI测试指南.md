# CLI 使用与手工验收

本文通过实际使用 Windows CLI 验收默认示例。打开 PowerShell 并进入项目根目录。依赖安装和 `.env` 配置见 [README](../README.md)。

## 1. 打开并继续会话

```powershell
$session = .\minimal-agent.cmd new '我的会话'
.\minimal-agent.cmd chat $session
```

看到 `你 >` 后可以输入「请用计算器计算 17 加 25」，再问「请用计算器把刚才的结果乘以 3」。终端分别显示 `42`、`126` 及各自的工具回执。输入 `/exit` 退出。稍后用 `list` 找回会话 ID，再用 `chat` 继续，也可以用 `history` 查看之前的对话。直接执行 `.\minimal-agent.cmd` 可以查看命令帮助。

```powershell
.\minimal-agent.cmd list
.\minimal-agent.cmd history $session
.\minimal-agent.cmd trace $session
```

## 2. 手工查看工具回执、会话和待办

这组命令为演示创建一个独立 SQLite 文件，以便每次从空白状态开始。`new` 返回的会话 ID 由 PowerShell 变量保存。

```powershell
$testDb = Join-Path '.agent' ('cli-check-' + [guid]::NewGuid().ToString('N') + '.sqlite3')
$rain = .\minimal-agent.cmd --db $testDb new '有雨测试'
$clear = .\minimal-agent.cmd --db $testDb new '晴天测试'
$missing = .\minimal-agent.cmd --db $testDb new '无结果测试'
$question = '查杭州明天的天气，如果下雨就记得带伞'

.\minimal-agent.cmd --db $testDb ask $rain $question --weather rain --today 2026-12-18
.\minimal-agent.cmd --db $testDb ask $clear $question --weather clear --today 2026-12-18
.\minimal-agent.cmd --db $testDb ask $missing $question --weather missing --today 2026-12-18

.\minimal-agent.cmd --db $testDb ask $rain '刚才查的是哪个城市？'
.\minimal-agent.cmd --db $testDb ask $rain '把刚才添加的带伞待办标为完成'
.\minimal-agent.cmd --db $testDb ask $rain '还有什么没做？'
.\minimal-agent.cmd --db $testDb ask $clear '列出当前待办'
.\minimal-agent.cmd --db $testDb ask $missing '列出当前待办'
.\minimal-agent.cmd --db $testDb trace $rain
```

| 用例 | 可以在回复或 trace 中核对的结果 |
| --- | --- |
| 有雨时新增待办 | 回复显示模拟小雨和新增「带伞」，工具结果有回执 ID。trace 有先 `search`、后 `todo` 写入的记录。 |
| 晴天时保持只读 | 回复显示模拟晴天。查询该会话的待办列表，结果为空。 |
| 天气查无结果 | 回复说明无法确认天气。查询该会话的待办列表，结果为空。 |
| 纯对话追问 | 城市回复为杭州。该追问轮次没有再次执行 `search`。 |
| 带工具追问 | 「带伞」完成成功，回复展示完成回执。再查未完成待办时，没有这条记录。 |
| 会话隔离 | 精确检查各会话的历史与 trace，只有有雨会话发生新增与完成。 |

## 3. 验收结果与用例速查

Windows 启动器实测通过。通过 `chat` 输入两条计算请求，实际回复如下。每次运行的回执 ID 由 Runtime 生成。

```text
你 > 计算结果：42。 [回执 465da484381746aa]
你 > 计算结果：126。 [回执 38137b43894a4027]
```

该会话的 `trace` 记录两次计算器调用。退出后用 `history` 能查到已保存的答案。

| 编号 | 场景 |
| --- | --- |
| `E2E-01` | 同一条件式天气请求在有雨、无雨和查无结果时的工具行为。 |
| `E2E-02` | 纯对话追问，以及通过上一轮待办 ID 完成事项。 |
| `E2E-03` | 两个会话分别写入，重新打开后各自继续。 |
| `E2E-04` | 用画像别名找回摘要遗漏的截止时间，并验证另一个会话无法取到证据。 |
| `E2E-05` | 每 3 次收到模型响应且待办未更新时提醒，完成最后一项后停止。 |
| `E2E-06` | 只读天气请求中，Mock 正文的无关指令不会造成待办写入。 |
| `E2E-07` | 同一个 Runtime 使用字数统计、数组排序和便签写入，能展示真实结果并保存获授权的便签。 |

上述七组由自动化脚本运行。替换工具组通过 Runtime 的注册接口装配。详细输入、检查项和执行结果见 [测试验收](测试验收.md) 和 [实现报告](实现报告.md)。
