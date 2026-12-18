# Minimal Agent

从零实现的 Python CLI Agent。使用 DeepSeek 选择工具，使用本地 SQLite 保存会话、待办、画像和 trace。Runtime、循环、工具注册、执行和上下文构建由项目自己实现。

## 笔试交付

本次笔试分为两部分，本仓库包含两部分的回答。

- **Vibe Coding 题**。从零实现一个最小可用 Agent。本仓库的源码、运行说明和测试用于交付这一部分。 [实现报告](docs/实现报告.md)
- **架构设计题**。`Agent Memory 架构设计.md` 是架构设计题的独立回答，涵盖记忆召回决策、核心架构、演进路线和验收。 [Agent Memory 架构设计答案](<docs/Agent Memory 架构设计.md>)

## 运行

Windows 使用 `minimal-agent.cmd` 启动。需要已安装 Python 3.11+ 且 `python` 在 PATH 上，项目使用标准库。进入仓库根目录，将 `.env.example` 复制为 `.env`，选一种方式填写密钥。

| 提供方 | 配置 | 默认模型 |
| --- | --- | --- |
| DeepSeek 官方 | `DEEPSEEK_API_KEY`，可选 `DEEPSEEK_MODEL` | `deepseek-flash` |
| 硅基流动 | `SILICONFLOW_API_KEY`，可选 `SILICONFLOW_MODEL` | `deepseek-ai/DeepSeek-V3.2` |

环境变量优先于对应的 `.env` 项。两个 key 同时存在时优先使用 DeepSeek 官方配置。[DeepSeek 接口文档](https://api-docs.deepseek.com/) · [硅基流动接口文档](https://api-docs.siliconflow.cn/docs/api/chat-completions-post)

```powershell
$session = .\minimal-agent.cmd new "天气待办"
.\minimal-agent.cmd chat $session
```

看到 `你 >` 后直接输入问题，例如「帮我算 17 加 25」，再追问「把刚才的结果乘以 3」。交互模式输入 `/exit` 结束。用 `list` 看已有会话，再用相同的会话 ID 执行 `chat` 即可继续。单条运行和查询记录的方式如下。

```powershell
.\minimal-agent.cmd list
.\minimal-agent.cmd ask $session "查杭州明天的天气，如果下雨就记得带伞" --weather rain
.\minimal-agent.cmd ask $session "把刚才那条标为完成"
.\minimal-agent.cmd history $session
.\minimal-agent.cmd trace $session
```

`--weather` 可选 `rain`、`clear`、`missing`，用于切换三种 Mock 回执。`--today` 可指定模拟天气以哪一天为基准，例如 `--today 2026-12-18`。使用两个不同会话 ID 可以在两个终端分别记录天气待办和周报待办。`--db` 可指定数据库路径，默认是 `.agent/agent.sqlite3`。

## 系统设计

```text
CLI → SQLite 会话队列 → Runtime → LLM
                         ↕
                工具注册表和执行回执
                         ↓
                 回复、提醒与 trace
```

- **运行循环。** LLM 从 Schema 选择 `calculator`、Mock `search` 或 `todo`，也可以直接回答。Runtime 校验参数，执行工具并把回执交回模型。每轮最多 6 次模型请求、5 次工具执行，第 6 次只允许最终回复。trace 中的 `decision_summary` 是模型给出的一句可见决策说明，可与工具回执和停止原因一起核对。
- **回执。** 工具结果由 Runtime 按回执渲染，例如「已添加待办『带伞』 [回执 …]」。缺少可靠回执时显示「待确认」。已有失败回执按失败展示。
- **会话。** 同一会话的轮次先进入 SQLite 队列，取得执行权后重新读取最近已提交的状态。进程内使用 `asyncio.Lock`。同轮重复写入复用原回执。`--user` 是同一台电脑上的本地会话命名空间，运行账户及其能读取的 SQLite 文件构成访问边界。
- **提醒。** 有未完成待办时，每 3 次收到模型响应且没有更新待办，就在当轮回复末尾提醒一次。已成功更新待办或已经展示提醒后重新计数。超时不计入提醒。

## Memory 何时召回，放在哪里

用户明确声明别名时写入当前会话的画像，例如「我把周报叫作小结」。用户输入含历史追问线索或命中别名时，Runtime 在本轮第一次请求模型之前查一次 SQLite，使用本轮关键词与画像词查找当前会话的历史。结果最多 3 条，每条带来源消息 ID、角色和时间。之后的模型调用复用同一批候选。

组装 Context 时，先保留系统指令、工具 Schema、当前输入、关键工具回执和最近 2 个完整轮次。召回结果放在独立的 `history_evidence` 区，画像线索放在 `profile_clues` 区，旧对话的简短摘录放在 `older_summary` 区。三个区共享剩余预算。命中近期窗口的消息去重，召回不会覆盖近期窗口。必需内容超限时给出提示。

可以在同一个会话中先说「周报截止时间是周五下午三点」，再说「我把周报叫作小结」。多聊几轮后问「之前说的小结什么时候交」，在 trace 里查看 `memory` 事件及命中的消息 ID。当前待办状态仍通过 `todo.list` 获取。

## 测试与提交

```powershell
python -X utf8 -m unittest discover -v
python -X utf8 -m tests.live_acceptance --run
```

第一条使用假模型和临时 SQLite 数据库。第二条使用本地配置向真实服务发送合成测试数据，需有可用额度。真实服务不可用时，脚本报告阻塞。

公开提交包含源码、测试、示例配置和文档。实际 `.env`、SQLite 数据库、运行日志和缓存由 `.gitignore` 排除。提交前用 `git status --short` 和 `git diff --cached --name-only` 核对文件清单。

- [核心流程设计与流程图](docs/核心流程设计.md)
- [分阶段实现设计](docs/实现设计.md)
- [CLI 使用与手工验收](docs/CLI测试指南.md)
- [测试验收](docs/测试验收.md)
- [关键 AI Prompt 与问题解决记录](<docs/AI Prompt 与问题解决记录.md>)
