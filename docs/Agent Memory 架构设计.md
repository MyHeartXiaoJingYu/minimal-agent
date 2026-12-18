# Agent Memory 架构设计

**关键词**　跨会话召回、意图路由、混合检索、时态版本、来源追溯、后台归并、按需注入

**设计目标**　用户半个月后重问同一个问题时，Agent 能找回当时的说法，也能依据后续变化回答当前问题。首版采用**按轮保存原文 + 版本化事实 + 混合检索**。半个月用于定位历史，事实有效期由实际变更决定。

## 1. 召回决策

以筹备一场线上工作坊为例。第 1 天用户问「工作坊议程怎么排？」当时预计 10 人、90 分钟，Agent 建议分组练习。第 9 天用户确认人数增至 40 人、时长缩短为 60 分钟。第 15 天，用户再次问「工作坊议程怎么排？」

| 用户意图 | 召回与回答 |
| --- | --- |
| **学概念**「线上工作坊的议程一般怎么排？」 | 直接讲常用结构。已知偏好可用于选例子。 |
| **查历史**「上次你建议怎么排？」 | 找回第 1 天原文，注明分组练习是按 10 人、90 分钟设计的。 |
| **问当前**「这场工作坊的议程怎么排？」 | 召回第 9 天确认的 40 人、60 分钟，按新约束安排，例如用全员投票和短练习控制互动时间。 |
| **查决策**「最后定的议程是哪套？」 | 查用户确认的议程。现有记录只确认了人数和时长，若没有议程定稿，就明确说明。 |

仅命中相似旧问句时，以这次问题的意图为准。项目指代不清且会改变答案时，先问一个具体问题。 [LongMemEval](https://arxiv.org/abs/2410.10813)

## 2. 核心架构

| 经典记忆类型 | 承载内容 | 首版对应 |
| --- | --- | --- |
| **工作记忆** Working | 当前对话与任务进度 | 最近消息、线程状态 |
| **情景记忆** Episodic | 哪次发生了什么 | 按轮保存的原始消息和确认记录 |
| **语义记忆** Semantic | 目前已知的事实与偏好 | 带来源和有效期的事实表 |
| **程序性记忆** Procedural | 某类任务怎么做 | 有重复执行需求时接入规则、手册或 Skills |

记忆类型按用途划分，原文和事实可以共用关系库。 [LangGraph Memory](https://langchain-ai.github.io/langgraph/concepts/memory/) · [Agent Memory 综述](https://arxiv.org/abs/2512.13564)

**写入**　对话按轮落库 → 建关键词与向量索引 → 从允许留存的记录提取事实。用户明确更正时即时更新事实版本，旧版本仍可用于授权的历史查询。后台负责去重、归并和补索引。 [LangMem](https://langchain-ai.github.io/langmem/concepts/conceptual_guide/)

**读取**　判断意图、对象与目标时间 → 按用户、项目及访问权限过滤 → 并行查关键词、向量和事实表 → 按时间、有效性与来源重排 → 必要时回查原文 → 只注入会影响答案的证据。关键词抓专名和编号，向量抓改写，事实表判断当前版本。 [LongMemEval](https://arxiv.org/abs/2410.10813) · [OpenClaw 混合检索](https://docs.openclaw.ai/concepts/memory-builtin)

| 数据 | 最少保留的信息 |
| --- | --- |
| **事件** | 用户与项目范围、会话或轮次 ID、发言角色、原文、记录时间 |
| **事实** | 主体、属性和值、确认状态、来源引用、事实生效与失效时间 |
| **索引** | 事件引用、原问题、关键词与向量 |

**关键约束**　记录时间与事实生效时间分别保存。保留「助手建议」「用户确认」等来源状态。证据不足时说明缺口。删除时同步撤回原文、派生事实、索引与缓存的读取资格。

## 3. 演进路线

| 阶段 | 核心思想 | 适用场景与问题 | 局限 | 对本架构的借鉴 |
| --- | --- | --- | --- | --- |
| **窗口与摘要** | 最近若干轮直读，旧对话滚动压缩 | 短会话、同一任务延续 | 丢原话和低频细节。 | 当前对话足够时跳过历史检索。摘要用于续接，原文按轮保存供回查。 [Lost in the Middle](https://arxiv.org/abs/2307.03172) |
| **检索增强 · 2020 起** | 历史建索引，按需取回证据 | 跨会话查原话、改写后的旧问句 | 相似候选可能属于不同项目或版本。 | 关键词找精确名称，向量找语义改写。先按权限和项目过滤，命中后取回原文。 [RAG](https://arxiv.org/abs/2005.11401) · [LongMemEval](https://arxiv.org/abs/2410.10813) |
| **分层、反思与技能 · 2023** | MemGPT 调度上下文，Generative Agents 检索并归纳经历，Voyager 复用技能 | 长任务续跑、角色连续性、重复任务 | 工具会漏调，归纳有偏差，技能可能过期。 | 工作状态常驻，历史按需加载。显式查历史由路由触发，执行流程有复用需求时再沉淀为 Skills。 [MemGPT](https://arxiv.org/abs/2310.08560) · [Generative Agents](https://arxiv.org/abs/2304.03442) · [Voyager](https://arxiv.org/abs/2305.16291) |
| **事实维护与时序图 · 2025** | Mem0 抽取和更新事实，Graphiti 保存带时间的实体关系 | 稳定偏好、事实更新、跨实体时间推理 | 抽取有损，图模型增加消歧与维护成本。 | 首版用带来源和有效期的事实表，同时支持「当时」与「现在」。跨实体多跳成为主要需求时再评估时序图。 [Mem0](https://arxiv.org/abs/2504.19413) · [Zep / Graphiti](https://arxiv.org/abs/2501.13956) |
| **后台整理与策略学习 · 2025–2026** | Sleep-time Compute 预处理上下文，Hindsight 分开写入、召回和反思，AgeMem 学习记忆操作 | 长期个性化、历史归并、可评估的跨会话任务 | 后台有延迟和成本，自动写入可能积累错误。 | 明确更正即时生效，去重和归并放后台。先用可解释的路由规则，积累任务与评测数据后再比较学习型策略。 [Sleep-time Compute](https://arxiv.org/abs/2504.13171) · [Hindsight](https://aclanthology.org/2026.acl-demo.27/) · [AgeMem](https://aclanthology.org/2026.acl-long.981/) |

**发展趋势**　把在线召回与后台整理分开调度，按任务分配记忆预算。评测也开始从聊天问答扩展到跨会话执行和多模态证据使用。长上下文仍值得作为基线。 [EvoMemBench](https://arxiv.org/abs/2605.18421) · [Beyond Recall](https://arxiv.org/abs/2612.18117)

## 4. 头部产品与开源 Harness

公开资料截至 2026 年 12 月 18 日。局限栏为架构选型中的边界和代价。

| 产品 | 核心思想 | 适用场景与问题 | 局限 | 对本架构的借鉴 |
| --- | --- | --- | --- | --- |
| **OpenAI · ChatGPT** | Dreaming 在后台整理多次聊天，用户可审阅和纠正记忆 | 长期个性化、跨对话延续项目背景 | 摘要粒度有限，核对原话仍要看证据。 | 事实条目保留来源和确认状态，为以后提供查看、纠正和删除入口打基础。 [Dreaming](https://openai.com/index/chatgpt-memory-dreaming/) · [Memory 帮助](https://help.openai.com/en/articles/8590148-memory-in-chatgpt) |
| **OpenAI · Codex** | 项目文件放规则，Skills 放重复流程，本地记忆沉淀经验 | 团队规范、相似工程任务复用 | 团队规则和技能需要版本维护。 | 团队规则走显式配置，已验证的流程进入技能库，聊天提取的偏好和事实按原作用域使用。 [Codex Customization](https://learn.chatgpt.com/docs/customization/overview) |
| **Anthropic · Claude / Claude Code** | 聊天侧按需搜索旧对话，编码侧用进度文件恢复任务，后台可对照原文纠错 | 历史溯源、跨窗口或跨会话继续任务 | 恢复效果依赖进度质量，托管 Dreams 仍处研究预览。 | 历史问答从索引定位原文。任务恢复另存目标、已完成步骤和待办，避免从整段聊天推测进度。 [Claude 聊天记忆](https://support.claude.com/en/articles/11817273-use-claude-s-chat-search-and-memory-to-build-on-previous-context) · [长任务 Harness](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents) · [Dreams](https://platform.claude.com/docs/en/managed-agents/dreams) |
| **Google · Gemini / Memory Bank** | 按身份隔离记忆，提供事实修订和过期控制，可结合已授权的应用数据 | 托管个人助手、结合最新数据回答现状 | 依赖身份映射和应用授权。 | 读取和写入都校验用户与项目范围。临时安排可设有效期，问现状时可核对已授权的数据源。 [Memory Bank](https://docs.cloud.google.com/gemini/platform/scale/memory-bank) · [Gemini](https://blog.google/innovation-and-ai/products/gemini-app/new-gemini-agent/) |
| **OpenClaw · 开源参考** | 可审阅的 Markdown 笔记配合关键词与向量索引 | 本地助手、调试检索链路 | 多用户共享需另做授权与版本管理。 | 让索引从原始记录重建。用可追溯的命中记录区分关键词没找着、语义召回跑偏和版本选错。 [Memory](https://docs.openclaw.ai/concepts/memory) · [内置引擎](https://docs.openclaw.ai/concepts/memory-builtin) |

## 5. 上线范围与验收

首版交付**按轮原文、混合召回、版本化事实**。历史增长导致重复或冲突时，加后台归并。跨实体多跳问题成为主要失败项时，再评估时序图。需要跨会话续跑时，补任务 checkpoint 和已验证的 Skills。

| 验收用例 | 预期结果 |
| --- | --- |
| 半月后换个说法问「上次怎么排议程」 | 定位分组练习的原建议，注明当时是 10 人、90 分钟 |
| 中途更正后再问「这次怎么排」 | 使用 40 人、60 分钟的新约束，并区分旧建议与确认记录 |
| 无记录、项目串线或历史已删除 | 如实说明缺证据，权限外和删除数据召回为零 |
| 相同问句只是复习概念 | 直接回答，避免无关历史注入 |

同一批样例对照近期上下文、混合检索、混合检索加版本化事实。记录**证据召回率、正确版本使用率、旧事实误用率、P95 延迟**，分别判断检索和回答环节的问题。
