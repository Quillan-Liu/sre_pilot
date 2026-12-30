# 多 Agent 分层架构

本文以问答、考试、简历和模拟面试为例，说明 Service 层的位置与职责。SRE Pilot 的具体实现方案见 [首版开发设计](SRE%20Pilot%20开发设计.md)。

## 调用关系

Service 位于 FastAPI 与编排层之间，负责业务用例。只有需要判断意图或协调多个 Agent 的请求才进入编排层。各层先在同一 Python 后端中按模块组织。

~~~mermaid
flowchart TD
    UI["Vue 3 单页应用"] -->|HTTP / SSE| API["FastAPI"]
    API --> S["Service 业务服务层"]
    S -->|开放式对话| O["意图识别与任务编排"]
    S -->|已指定功能| A["LangGraph · QA / Exam / Resume / Interview Agent"]
    O --> A
    S -->|业务读写| R["Repository 数据访问层"]
    R --> PG["PostgreSQL"]
    O --> C["公共能力 · 模型适配、检查点、重试与降级"]
    A --> C
    A --> T["MCP Client"]
    T --> K["知识库 MCP Server"]
    T --> W["Web 搜索 MCP Server"]
    K --> F["知识检索 · Embedding / Reranker"]
    F --> V["Milvus"]
    F --> PG
    W --> E["外部搜索引擎"]
    style S fill:#dcfce7,stroke:#16a34a,stroke-width:2px
~~~

## 模块边界

| 目录 | 职责 |
|---|---|
| `../backend/api` | 解析 JWT、校验参数、处理文件上传、将业务事件编码为 SSE |
| `services/` | 校验资源归属与额度，管理业务状态、事务和幂等，选择调用路径 |
| `orchestration/` | 识别意图、选择 Agent、协调多步任务 |
| `agents/` | 实现各自的 LangGraph 状态图，负责推理、工具调用和结构化输出 |
| `common/` | 共享 LLM Factory、向量化、重排、检查点和重试策略，按需调用 |
| `mcp/` | 管理工具客户端与服务端，分别封装知识库和外部搜索能力 |
| `repositories/`、`db/` | 封装查询、持久化和数据库连接，支持多个 Repository 参与同一事务 |

## 三条典型路径

| 场景 | 调用路径 |
|---|---|
| 查询历史会话 | API → ChatService → 会话 Repository → PostgreSQL |
| 自由对话中请求修改简历 | API → ChatService → 意图路由 → Resume Agent |
| 点击开始面试 | API → InterviewService → Interview Agent |

UserService 管理用户资料，ExamService 管理考试与成绩，ResumeService 管理简历文件和版本。不同入口共用同一套业务校验。例如从聊天进入简历修改时，路由只选择处理任务的 Agent，读取或保存简历仍须通过 ResumeService 校验归属。

## 面试流程与持久化

1. InterviewService 校验简历归属和剩余额度，在短事务中创建面试记录并预留额度。
2. 事务提交后调用 Interview Agent。Agent 分析简历、检索知识、出题和追问。API 将进度通过 SSE 发给前端。
3. InterviewService 按面试编号幂等保存报告、更新状态并结算额度。任务失败时记录失败状态，按业务规则释放预留额度。

PostgreSQL 保存用户、会话、成绩和报告等业务事实，Milvus 保存检索向量。LangGraph 检查点用于恢复推理过程。开发时可用 MemorySaver，需要跨进程恢复时使用持久化检查点。重试模型请求时避免重复扣减额度或写入报告。
